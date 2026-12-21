"""数量关系个性化推荐引擎（纯函数，不读写数据库，便于测试与论文说明）。

推荐分三步，全部可解释、可复现：

1. 知识点掌握度估计（Beta-Bernoulli + 时间衰减 + 用时惩罚）
   - 每条作答记录按“距今天数”衰减：weight = 0.5 ** (age_days / HALF_LIFE_DAYS)，
     越近的记录越能代表现在的水平。
   - 做对但用时超过建议用时 SLOW_FACTOR 倍，只记半个“对”——考场上超时等于没拿分。
   - 跳过记为错。
   - mastery = (A0 + Σw·c) / (A0 + B0 + Σw)，先验 A0/B0 让“只做 1 题”不会直接变成 0% 或 100%。
   - confidence = Σw / (Σw + K)，证据越多越可信。

2. 题型优先级（薄弱程度 × 考试价值 + 不确定性奖励）
   priority = (1 - mastery) × importance + EXPLORE_BONUS × (1 - confidence)
   importance 来自题库中该题型“必做/可做/先跳”的平均价值，未练过的题型通过不确定性奖励得到探索机会。

3. 选题（三类来源按配额组合）
   - 错题复习（Leitner 间隔重复）：最近一次做错或超时 → 1 天后到期；之后连续做对，间隔依次为
     1 / 3 / 7 / 15 天，连续对 GRADUATE_STREAK 次视为掌握，不再推送。
   - 薄弱题型新题：从优先级最高的题型中挑没做过的题；掌握度低时先给建议用时短（较易）的题，
     掌握度高时给较难的题，避免一上来就被难题劝退。
   - 探索题：给一个还没有证据、但考试价值高的题型一道题，防止推荐只围着已知弱项打转。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from collections.abc import Callable, Iterable
from typing import Any

HALF_LIFE_DAYS = 14.0
SLOW_FACTOR = 1.5
PRIOR_A, PRIOR_B = 1.2, 0.8  # 先验均值 0.6，强度 2 题
CONFIDENCE_K = 3.0
EXPLORE_BONUS = 0.25
REVIEW_INTERVALS_DAYS = (1, 3, 7, 15)
GRADUATE_STREAK = 3
DECISION_VALUE = {"must_do": 1.0, "can_do": 0.7, "skip_first": 0.35}
DECISION_LABELS = {"must_do": "必做", "can_do": "可做", "skip_first": "先跳"}


@dataclass(frozen=True)
class Attempt:
    question_id: str
    correct: bool | None  # None 表示跳过
    elapsed_ms: int
    answered_at: datetime
    stuck_step: str | None = None


@dataclass
class TopicState:
    topic: str
    importance: float
    weighted_n: float = 0.0
    weighted_correct: float = 0.0
    attempts: int = 0
    raw_correct: int = 0
    stuck: dict[str, int] = field(default_factory=dict)

    @property
    def mastery(self) -> float:
        return (PRIOR_A + self.weighted_correct) / (PRIOR_A + PRIOR_B + self.weighted_n)

    @property
    def confidence(self) -> float:
        return self.weighted_n / (self.weighted_n + CONFIDENCE_K)

    @property
    def priority(self) -> float:
        return (1 - self.mastery) * self.importance + EXPLORE_BONUS * (1 - self.confidence)

    @property
    def status(self) -> str:
        if self.attempts == 0:
            return "未测"
        if self.attempts < 3:
            return "证据不足"
        if self.mastery < 0.5:
            return "薄弱"
        if self.mastery < 0.75:
            return "待巩固"
        return "较稳"


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _credit(attempt: Attempt, estimated_seconds: Any) -> float:
    """一次作答记多少个“对”：对=1，超时的对=0.5，错/跳过=0。"""
    if not attempt.correct:
        return 0.0
    if (
        isinstance(estimated_seconds, (int, float))
        and estimated_seconds > 0
        and attempt.elapsed_ms > estimated_seconds * SLOW_FACTOR * 1000
    ):
        return 0.5
    return 1.0


def build_topic_states(
    bank: dict[str, dict],
    attempts: Iterable[Attempt],
    topic_of: Callable[[dict], str],
    now: datetime,
) -> dict[str, TopicState]:
    now = _as_utc(now)
    states: dict[str, TopicState] = {}
    totals: dict[str, list[float]] = {}
    for question in bank.values():
        topic = topic_of(question)
        decision = question.get("tags", {}).get("exam_decision")
        totals.setdefault(topic, []).append(DECISION_VALUE.get(decision, 0.5))
    for topic, values in totals.items():
        states[topic] = TopicState(topic=topic, importance=sum(values) / len(values))

    for attempt in attempts:
        found = bank.get(attempt.question_id)
        if not found:
            continue
        question = found
        state = states[topic_of(question)]
        age_days = max(0.0, (now - _as_utc(attempt.answered_at)).total_seconds() / 86400)
        weight = 0.5 ** (age_days / HALF_LIFE_DAYS)
        credit = _credit(attempt, question.get("tags", {}).get("estimated_seconds"))
        state.weighted_n += weight
        state.weighted_correct += weight * credit
        state.attempts += 1
        state.raw_correct += int(bool(attempt.correct))
        if attempt.stuck_step:
            state.stuck[attempt.stuck_step] = state.stuck.get(attempt.stuck_step, 0) + 1
    return states


def review_schedule(
    bank: dict[str, dict], attempts: Iterable[Attempt], now: datetime
) -> list[dict]:
    """Leitner 间隔重复：返回已到期、需要重做的错题（按逾期程度排序）。"""
    now = _as_utc(now)
    history: dict[str, list[Attempt]] = {}
    for attempt in attempts:
        if attempt.question_id in bank:
            history.setdefault(attempt.question_id, []).append(attempt)
    due: list[dict[str, Any]] = []
    for question_id, items in history.items():
        items.sort(key=lambda item: _as_utc(item.answered_at))
        question = bank[question_id]
        estimated = question.get("tags", {}).get("estimated_seconds")
        credits = [_credit(item, estimated) for item in items]
        if all(value == 1.0 for value in credits):
            continue  # 从未错过，不进入复习队列
        streak = 0
        for value in reversed(credits):
            if value < 1.0:
                break
            streak += 1
        if streak >= GRADUATE_STREAK:
            continue
        interval = REVIEW_INTERVALS_DAYS[min(streak, len(REVIEW_INTERVALS_DAYS) - 1)]
        last = _as_utc(items[-1].answered_at)
        due_at = last + timedelta(days=interval)
        if due_at > now:
            continue
        wrong_times = sum(1 for value in credits if value < 1.0)
        due.append(
            {
                "question_id": question_id,
                "streak": streak,
                "wrong_times": wrong_times,
                "overdue_days": (now - due_at).total_seconds() / 86400,
                "last_slow_correct": credits[-1] == 0.5,
            }
        )
    due.sort(key=lambda item: (-int(item["wrong_times"]), -float(item["overdue_days"]), str(item["question_id"])))
    return due


def _item(question: dict, topic: str, kind: str, reason: str, score: float) -> dict:
    tags = question.get("tags", {})
    return {
        "question_id": question["id"],
        "set_no": question["set_no"],
        "question_no": question["question_no"],
        "topic": topic,
        "kind": kind,
        "reason": reason,
        "score": round(score, 4),
        "exam_decision_label": DECISION_LABELS.get(tags.get("exam_decision")),
        "estimated_seconds": tags.get("estimated_seconds"),
    }


def recommend(
    bank: dict[str, dict],
    attempts: list[Attempt],
    topic_of: Callable[[dict], str],
    now: datetime,
    limit: int = 5,
) -> dict:
    now = _as_utc(now)
    states = build_topic_states(bank, attempts, topic_of, now)
    seen = {attempt.question_id for attempt in attempts}
    chosen: list[dict] = []
    chosen_ids: set[str] = set()

    def take(item: dict) -> None:
        chosen.append(item)
        chosen_ids.add(item["question_id"])

    # 1) 到期错题：最多占 40%
    review_quota = max(1, round(limit * 0.4)) if attempts else 0
    for entry in review_schedule(bank, attempts, now)[:review_quota]:
        question = bank[entry["question_id"]]
        topic = topic_of(question)
        if entry["streak"] == 0:
            why = f"你做错过这题 {entry['wrong_times']} 次" if not entry["last_slow_correct"] else "上次做对但明显超时"
            reason = f"{why}，按间隔复习规则今天该重做了"
        else:
            reason = f"错过后已连续做对 {entry['streak']} 次，再巩固一次（连续 {GRADUATE_STREAK} 次就不再推送）"
        take(_item(question, topic, "review", reason, 1.0 + entry["wrong_times"]))

    ranked = sorted(states.values(), key=lambda s: (-s.priority, s.topic))
    # “薄弱”只看掌握度低的题型；只做过一两题的不确定题型交给探索位，不冒充弱项
    tested = sorted(
        (s for s in ranked if s.attempts > 0 and s.mastery < 0.75),
        key=lambda s: (s.mastery, -s.importance, s.topic),
    ) or [s for s in ranked if s.attempts > 0]
    # 探索：先试从未做过的题型，其次是只做过一两题、还看不出水平的题型
    untested = [s for s in ranked if s.attempts == 0] + [
        s for s in ranked if 0 < s.attempts < 3 and s not in tested[:2]
    ]
    explore_slots = 1 if tested and untested and limit >= 3 else 0

    def pick_new(state: TopicState) -> dict | None:
        pool = [
            q
            for q in bank.values()
            if topic_of(q) == state.topic and q["id"] not in seen and q["id"] not in chosen_ids
        ]
        if not pool:
            return None
        easy_first = state.mastery < 0.5

        def key(q: dict) -> tuple:
            tags = q.get("tags", {})
            value = DECISION_VALUE.get(tags.get("exam_decision"), 0.5)
            seconds = tags.get("estimated_seconds") or 90
            return (-value, seconds if easy_first else -seconds, q["set_no"], q["question_no"])

        return min(pool, key=key)

    # 2) 薄弱题型新题：在前两个高优先级题型之间轮流取
    focus = (tested[:2] or ranked[:2]) if attempts else ranked[:3]
    rounds = 0
    while len(chosen) < limit - explore_slots and focus and rounds < limit * 3:
        state = focus[rounds % len(focus)]
        rounds += 1
        picked = pick_new(state)
        if picked is None:
            focus = [s for s in focus if s is not state]
            continue
        question = picked
        if state.attempts == 0:
            reason = f"还没有{state.topic}的作答记录，先做一道{DECISION_LABELS.get(question.get('tags', {}).get('exam_decision'), '')}题建立基线"
        else:
            reason = (
                f"{state.topic}估计掌握度 {round(state.mastery * 100)}%"
                f"（近期 {state.attempts} 题对 {state.raw_correct} 题）"
            )
            top_stuck = sorted(state.stuck.items(), key=lambda p: (-p[1], p[0]))
            if top_stuck:
                reason += f"，常卡在「{top_stuck[0][0]}」"
            reason += "，先给较易的题打稳" if state.mastery < 0.5 else "，提升到更难的题"
        take(_item(question, state.topic, "weakness" if state.attempts else "baseline", reason, state.priority))

    # 3) 探索题
    for state in untested:
        if len(chosen) >= limit or explore_slots == 0:
            break
        extra = pick_new(state)
        if extra:
            why = (
                f"{state.topic}属于考试价值较高、但你还没练过的题型，试一道看看是否也需要补"
                if state.attempts == 0
                else f"{state.topic}只做过 {state.attempts} 题，还看不出真实水平，再做一道确认"
            )
            take(_item(extra, state.topic, "explore", why, state.priority))
            explore_slots -= 1

    # 4) 不足时按优先级补齐
    for state in ranked:
        if len(chosen) >= limit:
            break
        filler = pick_new(state)
        if filler:
            take(_item(filler, state.topic, "weakness", f"按题型优先级补充：{state.topic}", state.priority))

    mastery = [
        {
            "topic": s.topic,
            "mastery": round(s.mastery, 3),
            "confidence": round(s.confidence, 3),
            "priority": round(s.priority, 3),
            "attempts": s.attempts,
            "correct": s.raw_correct,
            "status": s.status,
        }
        for s in ranked
    ]
    return {
        "generated_at": now.isoformat(),
        "evidence_count": len(attempts),
        "cold_start": not attempts,
        "items": chosen[:limit],
        "topic_mastery": mastery,
        "method": {
            "half_life_days": HALF_LIFE_DAYS,
            "slow_factor": SLOW_FACTOR,
            "review_intervals_days": list(REVIEW_INTERVALS_DAYS),
            "graduate_streak": GRADUATE_STREAK,
        },
    }
