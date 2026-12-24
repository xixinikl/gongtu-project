"""申论要点计分规则：分数只由程序计算，且可复现。"""
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from src.models import ScoringPoint  # noqa: E402
from src.scoring import (  # noqa: E402
    CoverageError,
    completeness_level,
    parse_point_coverage,
    score_points,
)
from decimal import Decimal  # noqa: E402


def item(index, coverage, evidence="调整绿化", suggestion="补充"):
    return {
        "index": index,
        "coverage": coverage,
        "evidence": evidence,
        "suggestion": suggestion,
    }


class ScoringTests(unittest.TestCase):
    points = [ScoringPoint(point=f"要点{i}", score=2) for i in range(1, 6)]

    def score(self, levels, answer="一是调整绿化。"):
        raw = [item(i, level) for i, level in enumerate(levels, start=1)]
        coverage = parse_point_coverage(raw, point_count=len(levels))
        return score_points(self.points, coverage, student_answer=answer)

    def test_slide_example_scores_seven_of_ten(self):
        result = self.score(["完全", "部分", "完全", "未覆盖", "完全"])
        self.assertEqual((result.totalScore, result.maxScore), (7, 10))
        self.assertEqual([p.score for p in result.points], [2, 1, 2, 0, 2])
        self.assertEqual(result.completeness, "良好")

    def test_same_judgement_always_gives_same_score(self):
        levels = ["部分", "部分", "完全", "未覆盖", "完全"]
        self.assertEqual(
            len({self.score(levels).model_dump_json() for _ in range(20)}), 1
        )

    def test_order_from_provider_does_not_matter(self):
        raw = [item(2, "未覆盖"), item(1, "完全")]
        parsed = parse_point_coverage(raw, point_count=2)
        self.assertEqual([p.coverage for p in parsed], ["完全", "未覆盖"])
        self.assertEqual(parsed[1].evidence, "")

    def test_completeness_boundaries(self):
        for rate, level in (
            ("1", "优秀"), ("0.8", "优秀"), ("0.79", "良好"), ("0.6", "良好"),
            ("0.59", "一般"), ("0.4", "一般"), ("0.39", "较差"), ("0", "较差"),
        ):
            self.assertEqual(completeness_level(Decimal(rate)), level)

    def test_incomplete_or_invalid_judgements_are_rejected(self):
        bad = (
            None,
            [item(1, "完全")],
            [item(1, "完全"), item(1, "完全")],
            [item(1, "完全"), item(3, "完全")],
            [item(1, "完全"), item(True, "完全")],
            [item(1, "完全"), item(2, "基本覆盖")],
            [item(1, "完全", evidence=""), item(2, "完全")],
            [item(1, "部分", suggestion=""), item(2, "完全")],
        )
        for raw in bad:
            with self.subTest(raw=raw), self.assertRaises(CoverageError):
                parse_point_coverage(raw, point_count=2)

    def test_fabricated_evidence_is_flagged_not_hidden(self):
        result = self.score(["完全"] * 5, answer="完全无关的内容")
        self.assertFalse(result.points[0].evidenceVerified)
        ok = self.score(["完全"] * 5, answer="一是调整，绿化")
        self.assertTrue(ok.points[0].evidenceVerified)

    def test_every_stored_question_can_be_fully_scored(self):
        data = json.loads(
            (ROOT / "backend/data/questions.json").read_text(encoding="utf-8")
        )
        self.assertEqual(len(data["questions"]), 10)
        for question in data["questions"]:
            with self.subTest(question=question["id"]):
                points = [ScoringPoint(**p) for p in question["scoringPoints"]]
                raw = [item(i, "完全") for i in range(1, len(points) + 1)]
                result = score_points(
                    points,
                    parse_point_coverage(raw, point_count=len(points)),
                    student_answer="调整绿化",
                )
                self.assertEqual(result.totalScore, question["score"])
                self.assertEqual(result.maxScore, question["score"])


if __name__ == "__main__":
    unittest.main()
