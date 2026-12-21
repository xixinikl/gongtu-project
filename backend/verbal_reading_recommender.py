"""Deterministic same-type original-question retrieval from the approved bank.

两种推荐：
- ``recommend_original_questions``：针对“本次练习”的错题找同类原题；传入 ``history`` 后，
  会排除做过的题，并给符合“长期薄弱点”的题加分。
- ``recommend_from_history``：不依赖 AI 诊断，只用用户全部历史作答生成长期薄弱画像并推荐。

长期薄弱画像：对每个标签（题型 / 方法 / 弱步骤 / 陷阱）统计带时间衰减的错误率，
做错时只记“用户实际选中的那个错误选项”上的陷阱标签——这才是她真正踩过的坑。
错误率用 Beta 先验平滑（先验错误率 30%，强度 2 题），避免一两题就下结论。
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone

HALF_LIFE_DAYS = 14.0
PRIOR_ERROR, PRIOR_STRENGTH = 0.3, 2.0
MIN_EVIDENCE = 1.5  # 加权证据少于此值的标签不算“薄弱”


@dataclass(frozen=True)
class VerbalAttempt:
    question_id: str
    is_correct: bool
    final_answer: str | None
    answered_at: datetime


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _index(bank: dict[str, dict]) -> dict[str, tuple[str, dict]]:
    return {q["id"]: (set_id, q) for set_id, data in bank.items() for q in data["questions"]}


def weakness_profile(
    bank: dict[str, dict], history: Iterable[VerbalAttempt], now: datetime
) -> dict[str, dict]:
    """返回 {"维度:标签": {"error_rate", "evidence", "wrong", "total"}}，只含证据足够且偏弱的标签。"""
    index = _index(bank)
    stats: dict[str, list[float]] = {}  # key -> [weighted_wrong, weighted_total, wrong, total]
    now = _utc(now)
    for attempt in history:
        found = index.get(attempt.question_id)
        if not found:
            continue
        tags = found[1].get("learning_tags") or {}
        age = max(0.0, (now - _utc(attempt.answered_at)).total_seconds() / 86400)
        weight = 0.5 ** (age / HALF_LIFE_DAYS)
        wrong = 0.0 if attempt.is_correct else 1.0
        keys = [f"题型:{tags.get('question_type')}"] if tags.get("question_type") else []
        keys += [f"方法:{t}" for t in tags.get("method_tags") or []]
        keys += [f"弱步骤:{t}" for t in tags.get("weak_steps") or []]
        for key in keys:
            item = stats.setdefault(key, [0.0, 0.0, 0, 0])
            item[0] += weight * wrong
            item[1] += weight
            item[2] += int(wrong)
            item[3] += 1
        if not attempt.is_correct and attempt.final_answer:
            chosen = (tags.get("option_trap_tags") or {}).get(attempt.final_answer) or []
            for trap in chosen:
                if trap and not str(trap).startswith("正确"):
                    item = stats.setdefault(f"陷阱:{trap}", [0.0, 0.0, 0, 0])
                    item[0] += weight
                    item[1] += weight
                    item[2] += 1
                    item[3] += 1
    profile = {}
    for key, (ww, wt, wrong_n, total_n) in stats.items():
        error = (ww + PRIOR_ERROR * PRIOR_STRENGTH) / (wt + PRIOR_STRENGTH)
        if wt >= MIN_EVIDENCE and wrong_n >= 2 and error > PRIOR_ERROR:
            profile[key] = {
                "error_rate": round(error, 3),
                "evidence": round(wt, 3),
                "wrong": wrong_n,
                "total": total_n,
            }
    return profile


def _question_keys(question: dict) -> set[str]:
    values = _values(question)
    return {f"{dim}:{v}" for dim, vals in values.items() if dim != "结构" for v in vals}


def _weak_score(question: dict, profile: dict[str, dict]) -> tuple[float, list[str]]:
    hits = sorted(
        (k for k in _question_keys(question) if k in profile),
        key=lambda k: (-profile[k]["error_rate"], k),
    )
    score = sum(profile[k]["error_rate"] - PRIOR_ERROR for k in hits)
    if any(k.startswith("题型:") for k in hits):
        score *= 1.5
    return score, hits


def _values(question: dict) -> dict[str, set[str]]:
    tags = question.get("learning_tags") or {}
    traps = tags.get("option_trap_tags") or {}
    return {
        "题型": {tags.get("question_type")} - {None, ""},
        "结构": {tags.get("passage_type")} - {None, ""},
        "方法": set(tags.get("method_tags") or []),
        # Correct-option labels describe why an answer is right; they are not
        # distractor traps and must not drive weakness matching or UI reasons.
        "陷阱": {
            tag
            for values in traps.values()
            for tag in (values or [])
            if tag and not str(tag).startswith("正确")
        },
        "弱步骤": set(tags.get("weak_steps") or []),
    }


def recommend_original_questions(
    bank: dict[str, dict],
    *,
    current_set_id: str,
    evidence_question_ids: list[str],
    limit: int = 5,
    history: list[VerbalAttempt] | None = None,
    now: datetime | None = None,
) -> list[dict]:
    answered = {a.question_id for a in history or []}
    profile = weakness_profile(bank, history or [], now or datetime.now(timezone.utc))
    targets = []
    for set_data in bank.values():
        for question in set_data["questions"]:
            if question["id"] in evidence_question_ids:
                targets.append(_values(question))
    if not targets:
        return []

    candidates = []
    weights = {"题型": 5, "结构": 2, "方法": 4, "陷阱": 3, "弱步骤": 2}
    for set_id, set_data in bank.items():
        if set_id == current_set_id:
            continue
        for question in set_data["questions"]:
            if question["id"] in answered:
                continue
            values = _values(question)
            dimensions: dict[str, set[str]] = {}
            score = 0
            for dimension, weight in weights.items():
                shared = set().union(*(target[dimension] & values[dimension] for target in targets))
                if shared:
                    dimensions[dimension] = shared
                    score += weight + min(2, len(shared) - 1)
            if len(dimensions) < 2:
                continue
            reason_tags = [
                f"{dimension}:{value}"
                for dimension, shared in dimensions.items()
                for value in sorted(shared)[:2]
            ]
            long_term, hits = _weak_score(question, profile)
            score += round(4 * long_term)
            candidates.append(
                {
                    "question_id": question["id"],
                    "set_id": set_id,
                    "question_no": question["question_no"],
                    "score": score,
                    "reason_tags": reason_tags,
                    "long_term_tags": hits[:3],
                }
            )

    candidates.sort(key=lambda item: (-item["score"], item["set_id"], item["question_no"]))
    selected = []
    used_sets: set[str] = set()
    for candidate in candidates:
        if candidate["set_id"] in used_sets and len(used_sets) < limit:
            continue
        selected.append(candidate)
        used_sets.add(candidate["set_id"])
        if len(selected) == limit:
            break
    if len(selected) < min(3, limit):
        selected_ids = {item["question_id"] for item in selected}
        for candidate in candidates:
            if candidate["question_id"] not in selected_ids:
                selected.append(candidate)
                if len(selected) == min(limit, 3):
                    break
    return selected[:limit]


def recommend_from_history(
    bank: dict[str, dict],
    history: list[VerbalAttempt],
    *,
    now: datetime,
    limit: int = 5,
) -> dict:
    """跨练习的长期推荐：不需要 AI 诊断，只用真实作答记录。"""
    profile = weakness_profile(bank, history, now)
    answered = {a.question_id for a in history}
    weak_points = sorted(
        ({"tag": k, **v} for k, v in profile.items()),
        key=lambda item: (-item["error_rate"], -item["evidence"], item["tag"]),
    )
    candidates = []
    for set_id, data in bank.items():
        for question in data["questions"]:
            if question["id"] in answered:
                continue
            score, hits = _weak_score(question, profile)
            if score <= 0 or not hits:
                continue
            candidates.append((score, set_id, question, hits))
    candidates.sort(key=lambda c: (-c[0], c[1], c[2]["question_no"]))
    items, used_sets = [], set()
    for score, set_id, question, hits in candidates:
        if set_id in used_sets and len(candidates) > limit * 3:
            continue  # 尽量分散到不同套题
        used_sets.add(set_id)
        top = hits[0]
        items.append(
            {
                "question_id": question["id"],
                "set_id": set_id,
                "question_no": question["question_no"],
                "question_type": (question.get("learning_tags") or {}).get("question_type"),
                "score": round(score, 4),
                "reason_tags": hits[:3],
                "reason": (
                    f"你在「{top}」上近期错误率约 {round(profile[top]['error_rate'] * 100)}%"
                    f"（{profile[top]['total']} 次中错 {profile[top]['wrong']} 次），这题同样考查"
                    + "、".join(h.split(":", 1)[1] for h in hits[:3])
                ),
            }
        )
        if len(items) == limit:
            break
    return {
        "evidence_count": len(history),
        "weak_points": weak_points[:6],
        "items": items,
    }
