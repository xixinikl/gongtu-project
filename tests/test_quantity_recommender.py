"""数量关系个性化推荐：算法单元测试 + 接口测试（含 A/B 用户隔离）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

_TEMP_DIR = tempfile.TemporaryDirectory()
os.environ["GONTU_DB_PATH"] = str(Path(_TEMP_DIR.name) / "quantity-rec.db")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from auth import create_token, hash_password  # noqa: E402
from database import get_db, init_db  # noqa: E402
from quantity import router  # noqa: E402
from quantity_recommender import Attempt, build_topic_states, recommend, review_schedule  # noqa: E402

NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)


def _q(qid, topic, decision="must_do", seconds=60, set_no=1, no=1):
    return {
        "id": qid,
        "set_no": set_no,
        "question_no": no,
        "tags": {"primary_topic": topic, "exam_decision": decision, "estimated_seconds": seconds},
    }


def _bank():
    items = []
    for i in range(6):
        items.append(_q(f"gc{i}", "工程", seconds=40 + i * 20, set_no=i + 1, no=1))
        items.append(_q(f"xc{i}", "行程", set_no=i + 1, no=2))
        items.append(_q(f"pl{i}", "排列", decision="can_do", set_no=i + 1, no=3))
    return {q["id"]: q for q in items}


TOPIC = staticmethod(lambda q: q["tags"]["primary_topic"])


def _a(qid, correct, days_ago=0.0, seconds=30, stuck=None):
    return Attempt(qid, correct, seconds * 1000, NOW - timedelta(days=days_ago), stuck)


class AlgorithmTests(unittest.TestCase):
    topic = TOPIC

    def test_small_sample_is_smoothed(self):
        one_wrong = build_topic_states(_bank(), [_a("gc0", False)], self.topic, NOW)["工程"]
        self.assertGreater(one_wrong.mastery, 0.3)  # 只错 1 题不会被判为 0%
        self.assertLess(one_wrong.mastery, 0.6)

    def test_recent_evidence_outweighs_old(self):
        improved = [_a("gc0", False, 60), _a("gc1", False, 60), _a("gc2", True, 1), _a("gc3", True, 1)]
        declined = [_a("gc0", True, 60), _a("gc1", True, 60), _a("gc2", False, 1), _a("gc3", False, 1)]
        up = build_topic_states(_bank(), improved, self.topic, NOW)["工程"].mastery
        down = build_topic_states(_bank(), declined, self.topic, NOW)["工程"].mastery
        self.assertGreater(up, down)

    def test_slow_correct_counts_half(self):
        fast = build_topic_states(_bank(), [_a("xc0", True, seconds=30)], self.topic, NOW)["行程"]
        slow = build_topic_states(_bank(), [_a("xc0", True, seconds=200)], self.topic, NOW)["行程"]
        self.assertGreater(fast.mastery, slow.mastery)

    def test_leitner_review_schedule(self):
        bank = _bank()
        self.assertEqual(review_schedule(bank, [_a("gc0", False, 0.5)], NOW), [])  # 未到 1 天
        due = review_schedule(bank, [_a("gc0", False, 2)], NOW)
        self.assertEqual([d["question_id"] for d in due], ["gc0"])
        # 错后连续做对 1 次，3 天间隔：2 天时不到期，4 天时到期
        self.assertEqual(review_schedule(bank, [_a("gc0", False, 5), _a("gc0", True, 2)], NOW), [])
        self.assertEqual(len(review_schedule(bank, [_a("gc0", False, 9), _a("gc0", True, 4)], NOW)), 1)
        graduated = [_a("gc0", False, 40), _a("gc0", True, 30), _a("gc0", True, 20), _a("gc0", True, 10)]
        self.assertEqual(review_schedule(bank, graduated, NOW), [])
        self.assertEqual(review_schedule(bank, [_a("gc0", True, 9)], NOW), [])  # 从未错不复习

    def test_recommend_targets_weak_topic_with_review_and_explore(self):
        attempts = [
            _a("gc0", False, 3, stuck="设量建模"), _a("gc1", False, 3), _a("gc2", True, 3),
            _a("xc0", True, 3), _a("xc1", True, 3), _a("xc2", True, 3),
        ]
        result = recommend(_bank(), attempts, self.topic, NOW, limit=5)
        items = result["items"]
        self.assertEqual(len(items), 5)
        kinds = [i["kind"] for i in items]
        self.assertEqual(kinds[0], "review")
        self.assertIn(items[0]["question_id"], {"gc0", "gc1"})
        self.assertIn("explore", kinds)
        self.assertEqual(next(i for i in items if i["kind"] == "explore")["topic"], "排列")
        weakness = [i for i in items if i["kind"] == "weakness"]
        self.assertTrue(weakness and weakness[0]["topic"] == "工程")
        self.assertIn("设量建模", weakness[0]["reason"])
        # 不推荐已做过的题作为新题；不重复
        new_ids = {i["question_id"] for i in items if i["kind"] != "review"}
        self.assertFalse(new_ids & {a.question_id for a in attempts})
        self.assertEqual(len({i["question_id"] for i in items}), 5)
        # 掌握度低时先给较易（建议用时短）的题
        self.assertEqual(weakness[0]["question_id"], "gc3")

    def test_cold_start_and_determinism(self):
        first = recommend(_bank(), [], self.topic, NOW, limit=4)
        self.assertTrue(first["cold_start"])
        self.assertEqual(len(first["items"]), 4)
        self.assertEqual(first, recommend(_bank(), [], self.topic, NOW, limit=4))


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        with get_db() as conn:
            conn.executemany(
                "INSERT INTO users (id, username, password_hash) VALUES (?, ?, ?)",
                [(301, "rec-a", hash_password("secret-a")), (302, "rec-b", hash_password("secret-b"))],
            )
            conn.commit()
        app = FastAPI()
        app.include_router(router)
        cls.client = TestClient(app)
        cls.ha = {"Authorization": f"Bearer {create_token(301, 'rec-a')}"}
        cls.hb = {"Authorization": f"Bearer {create_token(302, 'rec-b')}"}

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        _TEMP_DIR.cleanup()

    def test_requires_login(self):
        self.assertEqual(self.client.get("/api/quantity/recommendations").status_code, 401)

    def test_recommendations_follow_user_history_and_are_isolated(self):
        cold = self.client.get("/api/quantity/recommendations", headers=self.hb).json()
        self.assertTrue(cold["cold_start"])

        session = self.client.post("/api/quantity/single-sessions", json={}, headers=self.ha).json()
        question = session["question"]
        options = [o["key"] for o in question["options"]]
        # 先提交一个答案拿到正确答案，再确定错误选项
        submitted = self.client.post(
            f"/api/quantity/single-sessions/{session['id']}/submit",
            json={"answer": options[0], "elapsed_ms": 30000, "stuck_step": "列式关系"},
            headers=self.ha,
        ).json()
        self.assertEqual(submitted["status"], "submitted")

        data = self.client.get("/api/quantity/recommendations?limit=5", headers=self.ha).json()
        self.assertFalse(data["cold_start"])
        self.assertEqual(data["evidence_count"], 1)
        self.assertEqual(len(data["items"]), 5)
        tested = [t for t in data["topic_mastery"] if t["attempts"]]
        self.assertEqual([t["topic"] for t in tested], [session["topic"]])
        self.assertTrue(all(i["reason"] for i in data["items"]))

        # 用户 B 看不到 A 的记录
        still_cold = self.client.get("/api/quantity/recommendations", headers=self.hb).json()
        self.assertTrue(still_cold["cold_start"])
        self.assertEqual(still_cold["evidence_count"], 0)

        # 点推荐里的某道题，可以精确打开这一题
        target = data["items"][0]["question_id"]
        opened = self.client.post(
            "/api/quantity/single-sessions", json={"question_id": target}, headers=self.ha
        ).json()
        self.assertEqual(opened["question_id"], target)
        missing = self.client.post(
            "/api/quantity/single-sessions", json={"question_id": "nope"}, headers=self.ha
        )
        self.assertEqual(missing.status_code, 404)


if __name__ == "__main__":
    unittest.main()
