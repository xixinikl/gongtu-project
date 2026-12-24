"""申论要点计分：大模型只判断要点覆盖情况，分数全部由本模块计算。

分工原则
--------
* 大模型输出：每个评分要点的覆盖判定（完全 / 部分 / 未覆盖）、原文依据、修改建议。
* 程序计算：要点得分、总分、得分率、「内容完整性」等级。

本模块不调用大模型、不读写数据库；同样的判定永远得到同样的分数，
因此评分过程可解释、可复现，也便于单独测试。
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
import re
from typing import Any

from src.models import PointCoverage, PointResult, PointScore, ScoringPoint

COVERAGE_FULL = "完全"
COVERAGE_PARTIAL = "部分"
COVERAGE_NONE = "未覆盖"

# 覆盖判定 → 得分比例。「部分」按一半计分为初始规则，
# 后续依据评分一致性实验调整时，只需改这里。
COVERAGE_RATIO: dict[str, Decimal] = {
    COVERAGE_FULL: Decimal("1"),
    COVERAGE_PARTIAL: Decimal("0.5"),
    COVERAGE_NONE: Decimal("0"),
}

# 得分率 → 「内容完整性」等级，与 feiyang-skill 批改标准的分档一致。
_COMPLETENESS_LEVELS = (
    (Decimal("0.8"), "优秀"),
    (Decimal("0.6"), "良好"),
    (Decimal("0.4"), "一般"),
)

_IGNORED_IN_QUOTE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff]+")


class CoverageError(ValueError):
    """大模型给出的要点判定不完整或不合法。"""


def parse_point_coverage(raw: Any, *, point_count: int) -> list[PointCoverage]:
    """校验大模型的判定：每个要点必须且只能判定一次，返回按要点顺序排列。"""
    if not isinstance(raw, list) or len(raw) != point_count:
        raise CoverageError("coverage_count_mismatch")
    by_index: dict[int, PointCoverage] = {}
    for item in raw:
        if hasattr(item, "model_dump"):
            item = item.model_dump()
        if not isinstance(item, dict):
            raise CoverageError("coverage_item_invalid")
        index = item.get("index")
        # bool 是 int 的子类，需要单独排除。
        if isinstance(index, bool) or not isinstance(index, int):
            raise CoverageError("coverage_index_invalid")
        if not 1 <= index <= point_count or index in by_index:
            raise CoverageError("coverage_index_invalid")
        coverage = item.get("coverage")
        if not isinstance(coverage, str) or coverage.strip() not in COVERAGE_RATIO:
            raise CoverageError("coverage_value_invalid")
        coverage = coverage.strip()
        evidence = item.get("evidence") or ""
        suggestion = item.get("suggestion") or ""
        if not isinstance(evidence, str) or not isinstance(suggestion, str):
            raise CoverageError("coverage_text_invalid")
        evidence, suggestion = evidence.strip(), suggestion.strip()
        if coverage == COVERAGE_NONE:
            evidence = ""  # 未覆盖的要点不存在原文依据
        elif not evidence:
            raise CoverageError("coverage_evidence_missing")
        if coverage == COVERAGE_FULL:
            suggestion = ""
        elif not suggestion:
            raise CoverageError("coverage_suggestion_missing")
        by_index[index] = PointCoverage(
            index=index, coverage=coverage, evidence=evidence, suggestion=suggestion
        )
    return [by_index[index] for index in range(1, point_count + 1)]


def _quote_in_answer(quote: str, answer: str) -> bool:
    """忽略标点和空白，检查依据是否确实出自考生作答。"""
    normalized = _IGNORED_IN_QUOTE.sub("", quote)
    return bool(normalized) and normalized in _IGNORED_IN_QUOTE.sub("", answer)


def _number(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def completeness_level(score_rate: Decimal) -> str:
    for threshold, level in _COMPLETENESS_LEVELS:
        if score_rate >= threshold:
            return level
    return "较差"


def score_points(
    points: list[ScoringPoint],
    coverage: list[PointCoverage],
    *,
    student_answer: str,
) -> PointScore:
    """按要点分值计算各要点得分、总分和得分率。"""
    if not points or len(points) != len(coverage):
        raise CoverageError("coverage_count_mismatch")
    results: list[PointResult] = []
    total = Decimal("0")
    maximum = Decimal("0")
    for point, item in zip(points, coverage, strict=True):
        point_max = Decimal(str(point.score))
        earned = point_max * COVERAGE_RATIO[item.coverage]
        total += earned
        maximum += point_max
        results.append(
            PointResult(
                index=item.index,
                point=point.point,
                maxScore=_number(point_max),
                coverage=item.coverage,
                score=_number(earned),
                evidence=item.evidence,
                evidenceVerified=(
                    None
                    if item.coverage == COVERAGE_NONE
                    else _quote_in_answer(item.evidence, student_answer)
                ),
                suggestion=item.suggestion,
            )
        )
    if maximum <= 0:
        raise CoverageError("scoring_points_invalid")
    rate = total / maximum
    return PointScore(
        totalScore=_number(total),
        maxScore=_number(maximum),
        scoreRate=float(rate.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
        completeness=completeness_level(rate),
        points=results,
    )
