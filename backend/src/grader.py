"""LLM grading module with strict provider-boundary validation."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Callable
from typing import Any, TypeVar

from openai import OpenAI

from src.models import GradingResult
from src.prompt_builder import build_chat_prompt, build_grading_prompt
from src.scoring import CoverageError, parse_point_coverage, score_points

logger = logging.getLogger("grader")

# Load config from environment
API_KEY = os.getenv("LLM_API_KEY") or os.getenv("DEEPSEEK_API_KEY", "")
BASE_URL = os.getenv("LLM_BASE_URL", "https://api.deepseek.com")
MODEL = os.getenv("LLM_MODEL", "deepseek-flash")  # "deepseek-chat" 已于 2026-07-24 下线
TIMEOUT = int(os.getenv("LLM_TIMEOUT", "30"))
# 一次批改（含全部重试）的总时限，对应“单次申论批改响应时间不超过60秒”的要求。
GRADE_DEADLINE = int(os.getenv("LLM_GRADE_DEADLINE", "55"))
MIN_ATTEMPT_SECONDS = 5

GRADING_DIMENSIONS = (
    "内容完整性",
    "逻辑结构",
    "语言表达",
    "对策可行性",
    "格式规范",
)
GRADING_RATINGS = frozenset({"优秀", "良好", "一般", "较差"})
PROVIDER_ERROR_CODES = frozenset(
    {"provider_timeout", "provider_invalid_output", "provider_unavailable"}
)

T = TypeVar("T")


class ProviderFailure(RuntimeError):
    """Safe provider error whose string form never contains provider payloads."""

    def __init__(self, code: str):
        safe_code = code if code in PROVIDER_ERROR_CODES else "provider_unavailable"
        self.code = safe_code
        super().__init__(safe_code)


def _require_api_key() -> None:
    if not API_KEY or API_KEY == "your-api-key-here":
        raise ProviderFailure("provider_unavailable")


def _require_text(content: str | None) -> str:
    """Reject empty provider payloads without preserving their content."""
    if not isinstance(content, str) or not content.strip():
        raise ProviderFailure("provider_invalid_output")
    return content.strip()


def _response_text(response: Any) -> str:
    """Read the SDK response shape as untrusted provider output."""
    try:
        content = response.choices[0].message.content
    except (AttributeError, IndexError, KeyError, TypeError):
        raise ProviderFailure("provider_invalid_output") from None
    return _require_text(content)


def _extract_json(text: str) -> str:
    """Extract one JSON object from a provider response."""
    text = text.strip()
    if text.startswith("{"):
        return text
    match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if match:
        return match.group(1)
    match = re.search(r"\{.*\}", text, re.DOTALL)
    return match.group(0) if match else text


def _nonempty_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def validate_grading_result(
    payload: Any, *, question: Any = None, student_answer: str = ""
) -> GradingResult:
    """Validate the grading contract and compute the score.

    When ``question`` is given, every scoring point must be judged exactly
    once and the score is always computed here from the stored point values.
    Any score supplied by the provider is discarded.

    Provider JSON is flat, while the internal model nests values under
    ``dimensions``. Both shapes are accepted; every returned result is
    normalized to the internal model before it can reach persistence.
    """
    if isinstance(payload, GradingResult):
        data: Any = payload.model_dump()
    elif hasattr(payload, "model_dump"):
        data = payload.model_dump()
    else:
        data = payload
    if not isinstance(data, dict):
        raise ProviderFailure("provider_invalid_output")

    dimensions = data.get("dimensions")
    if dimensions is None:
        dimensions = {key: data.get(key) for key in GRADING_DIMENSIONS}
    if not isinstance(dimensions, dict) or set(dimensions) != set(GRADING_DIMENSIONS):
        raise ProviderFailure("provider_invalid_output")

    normalized_dimensions: dict[str, str | None] = {}
    for key in GRADING_DIMENSIONS:
        rating = _nonempty_text(dimensions.get(key))
        allowed = GRADING_RATINGS | ({"N/A"} if key == "对策可行性" else set())
        if rating not in allowed:
            raise ProviderFailure("provider_invalid_output")
        normalized_dimensions[key] = rating

    overall_comment = _nonempty_text(data.get("overallComment"))
    suggestions = data.get("suggestions")
    if (
        overall_comment is None
        or not isinstance(suggestions, list)
        or len(suggestions) != 3
    ):
        raise ProviderFailure("provider_invalid_output")
    normalized_suggestions = [_nonempty_text(item) for item in suggestions]
    if any(item is None for item in normalized_suggestions):
        raise ProviderFailure("provider_invalid_output")

    coverage = []
    point_score = None
    if question is not None:
        points = question.referenceAnswer.scoringPoints
        try:
            coverage = parse_point_coverage(
                data.get("pointCoverage"), point_count=len(points)
            )
            point_score = score_points(points, coverage, student_answer=student_answer)
        except CoverageError as exc:
            logger.warning("coverage_rejected reason=%s", exc)
            raise ProviderFailure("provider_invalid_output") from None
        # 「内容完整性」按得分率定级，避免等级与总分互相矛盾。
        normalized_dimensions["内容完整性"] = point_score.completeness

    return GradingResult(
        dimensions=normalized_dimensions,
        overallComment=overall_comment,
        suggestions=[item for item in normalized_suggestions if item is not None],
        pointCoverage=coverage,
        pointScore=point_score,
    )


def _failure_from_exception(exc: Exception) -> ProviderFailure:
    if isinstance(exc, ProviderFailure):
        return exc
    # The provider SDK uses several timeout subclasses. Inspecting the local
    # exception is necessary for classification, but its text is never logged,
    # returned, chained, or persisted.
    error_type = type(exc).__name__.lower()
    error_text = str(exc).lower()
    if "timeout" in error_type or "timeout" in error_text or "timed out" in error_text:
        return ProviderFailure("provider_timeout")
    return ProviderFailure("provider_unavailable")


def _retry_provider(
    operation: str, call: Callable[[], T], *, deadline: float | None = None
) -> T:
    """Retry a provider operation and expose only stable, redacted failures.

    ``deadline`` is a ``time.monotonic()`` value after which no new attempt starts.
    """
    last_failure = ProviderFailure("provider_unavailable")
    for attempt in range(1, 4):
        try:
            return call()
        except Exception as exc:
            last_failure = _failure_from_exception(exc)
            logger.warning(
                "provider_attempt_failed operation=%s attempt=%s code=%s error_type=%s",
                operation,
                attempt,
                last_failure.code,
                type(exc).__name__,
            )
            if attempt < 3:
                pause = 2 ** (attempt - 1)
                if (
                    deadline is not None
                    and time.monotonic() + pause + MIN_ATTEMPT_SECONDS > deadline
                ):
                    break
                time.sleep(pause)
    raise ProviderFailure(last_failure.code) from None


def grade(question: Any, student_answer: str) -> GradingResult:
    """Judge point coverage with the model, then score it in code."""
    _require_api_key()
    system_prompt, user_prompt = build_grading_prompt(question, student_answer)
    start_time = time.time()
    deadline = time.monotonic() + GRADE_DEADLINE

    def run_once() -> GradingResult:
        logger.info(
            "grading_request question_id=%s answer_chars=%s",
            question.id,
            len(student_answer),
        )
        remaining = deadline - time.monotonic()
        client = OpenAI(
            api_key=API_KEY,
            base_url=BASE_URL,
            timeout=max(MIN_ATTEMPT_SECONDS, min(TIMEOUT, remaining)),
            max_retries=0,  # 重试次数只由 _retry_provider 控制
        )
        response = client.chat.completions.create(
            model=MODEL,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.3,
            max_tokens=3000,  # 要点较多的公文题需要更长输出
        )
        raw_output = _response_text(response)
        logger.info(
            "grading_response elapsed_seconds=%.1f output_chars=%s",
            time.time() - start_time,
            len(raw_output),
        )
        try:
            data = json.loads(_extract_json(raw_output))
        except (json.JSONDecodeError, TypeError, ValueError):
            raise ProviderFailure("provider_invalid_output") from None
        return validate_grading_result(
            data, question=question, student_answer=student_answer
        )

    return _retry_provider("grade", run_once, deadline=deadline)


def call_llm_api(prompt: str, system_prompt: str | None = None) -> str:
    """Call the provider for an arbitrary prompt with redacted failures."""
    _require_api_key()

    def run_once() -> str:
        client = OpenAI(api_key=API_KEY, base_url=BASE_URL, timeout=TIMEOUT)
        response = client.chat.completions.create(
            model=MODEL,
            messages=[
                {
                    "role": "system",
                    "content": system_prompt
                    or "你是一个专业的AI助手。请根据用户要求给出详细、准确的回答。",
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.5,
            max_tokens=2000,
        )
        return _response_text(response)

    return _retry_provider("generic", run_once)


def chat(question: Any, user_message: str) -> str:
    """Reply as the Feiyang teacher without exposing provider failures."""
    _require_api_key()
    system_prompt, user_prompt = build_chat_prompt(question, user_message)

    def run_once() -> str:
        logger.info("chat_request message_chars=%s", len(user_message))
        client = OpenAI(api_key=API_KEY, base_url=BASE_URL, timeout=TIMEOUT)
        response = client.chat.completions.create(
            model=MODEL,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.7,
            max_tokens=1500,
        )
        reply = _response_text(response)
        logger.info("chat_response reply_chars=%s", len(reply))
        return reply

    return _retry_provider("chat", run_once)
