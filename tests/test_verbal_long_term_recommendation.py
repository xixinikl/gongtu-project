"""言语阅读长期薄弱推荐：画像、推荐、接口隔离。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

_TEMP_DIR = tempfile.TemporaryDirectory()
os.environ["GONTU_DB_PATH"] = str(Path(_TEMP_DIR.name) / "verbal-long-term.db")

from auth import create_token, hash_password  # noqa: E402
from database import get_db, init_db  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from verbal_reading import _load_bank, router  # noqa: E402
from verbal_reading_recommender import (  # noqa: E402
    VerbalAttempt,
    recommend_from_history,
    recommend_original_questions,
    weakness_profile,
)

NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)


def _trap_history(bank, trap="片面", n=6):
    """模拟：在中心理解题上反复选中带 trap 陷阱的错误选项。"""
    history = []
    for set_id in sorted(bank)[:10]:
        for q in bank[set_id]["questions"]:
            tags = q["learning_tags"]
            if tags.get("question_type") != "中心理解题":
                continue
            wrong = [k for k, v in (tags.get("option_trap_tags") or {}).items() if trap in (v or []) and k != q["answer"]]
            if wrong:
                history.append(VerbalAttempt(q["id"], False, wrong[0], NOW - timedelta(days=1)))
                break
        if len(history) == n:
            break
    return history


class ProfileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bank = _load_bank()

    def test_chosen_trap_becomes_weak_point(self):
        history = _trap_history(self.bank)
        self.assertGreaterEqual(len(history), 4)
        profile = weakness_profile(self.bank, history, NOW)
        self.assertIn("陷阱:片面", profile)
        self.assertIn("题型:中心理解题", profile)
        self.assertGreater(profile["陷阱:片面"]["error_rate"], 0.5)

    def test_single_mistake_is_not_a_weak_point(self):
        self.assertEqual(weakness_profile(self.bank, _trap_history(self.bank, n=1), NOW), {})

    def test_old_mistakes_fade(self):
        recent = _trap_history(self.bank)
        old = [VerbalAttempt(a.question_id, a.is_correct, a.final_answer, NOW - timedelta(days=90)) for a in recent]
        fresh = weakness_profile(self.bank, recent, NOW)["陷阱:片面"]["error_rate"]
        faded = weakness_profile(self.bank, old, NOW).get("陷阱:片面", {"error_rate": 0})["error_rate"]
        self.assertGreater(fresh, faded)

    def test_long_term_recommendations_target_weakness_and_skip_done(self):
        history = _trap_history(self.bank)
        result = recommend_from_history(self.bank, history, now=NOW, limit=5)
        self.assertEqual(len(result["items"]), 5)
        done = {a.question_id for a in history}
        for item in result["items"]:
            self.assertNotIn(item["question_id"], done)
            self.assertTrue(item["reason"].startswith("你在「"))
        self.assertTrue(any(i["question_type"] == "中心理解题" for i in result["items"]))
        self.assertEqual(result, recommend_from_history(self.bank, history, now=NOW, limit=5))

    def test_empty_history(self):
        result = recommend_from_history(self.bank, [], now=NOW)
        self.assertEqual((result["items"], result["weak_points"]), ([], []))

    def test_session_recommendation_skips_answered_questions(self):
        history = _trap_history(self.bank)
        current = sorted(self.bank)[-1]
        evidence = [self.bank[current]["questions"][0]["id"]]
        base = recommend_original_questions(self.bank, current_set_id=current, evidence_question_ids=evidence)
        target = base[0]["question_id"]
        extra = [*history, VerbalAttempt(target, True, "A", NOW)]
        again = recommend_original_questions(
            self.bank, current_set_id=current, evidence_question_ids=evidence, history=extra, now=NOW
        )
        self.assertNotIn(target, {i["question_id"] for i in again})


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        with get_db() as conn:
            conn.executemany(
                "INSERT INTO users (id, username, password_hash) VALUES (?, ?, ?)",
                [(401, "vlt-a", hash_password("x" * 10)), (402, "vlt-b", hash_password("y" * 10))],
            )
            bank = _load_bank()
            for i, attempt in enumerate(_trap_history(bank)):
                sid = f"s{i}"
                set_id = next(k for k, v in bank.items() if attempt.question_id in v["by_id"])
                answer = bank[set_id]["by_id"][attempt.question_id]["answer"]
                conn.execute(
                    """INSERT INTO verbal_practice_sessions (id,user_id,set_id,status,started_at,submitted_at)
                       VALUES (?,?,?,'submitted',?,?)""",
                    (sid, 401, set_id, NOW.isoformat(), NOW.isoformat()),
                )
                conn.execute(
                    """INSERT INTO verbal_attempt_items
                       (session_id,question_id,final_answer,correct_answer,is_correct,answered_at)
                       VALUES (?,?,?,?,0,?)""",
                    (sid, attempt.question_id, attempt.final_answer, answer, NOW.isoformat()),
                )
            conn.commit()
        app = FastAPI()
        app.include_router(router)
        cls.client = TestClient(app)
        cls.ha = {"Authorization": f"Bearer {create_token(401, 'vlt-a')}"}
        cls.hb = {"Authorization": f"Bearer {create_token(402, 'vlt-b')}"}

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        _TEMP_DIR.cleanup()

    def test_requires_login(self):
        self.assertEqual(self.client.get("/api/verbal-reading/recommendations").status_code, 401)

    def test_user_gets_own_long_term_recommendations_only(self):
        a = self.client.get("/api/verbal-reading/recommendations", headers=self.ha)
        self.assertEqual(a.status_code, 200, a.text)
        data = a.json()
        self.assertGreaterEqual(data["evidence_count"], 4)
        self.assertTrue(any(w["tag"] == "陷阱:片面" for w in data["weak_points"]))
        self.assertEqual(len(data["items"]), 5)
        for item in data["items"]:
            self.assertNotIn("answer", item)
            self.assertNotIn("official_analysis", item)
            self.assertIsInstance(item["content"]["options"], list)
        b = self.client.get("/api/verbal-reading/recommendations", headers=self.hb).json()
        self.assertEqual((b["evidence_count"], b["items"]), (0, []))


if __name__ == "__main__":
    unittest.main()
