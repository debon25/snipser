import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import Mock, patch

import gemini_review as review


class GeminiReviewTests(unittest.TestCase):
    def test_only_technical_fragments_leave_the_database(self):
        body = (
            "Камера иногда тупит. Максим, звонить +375 29 123-45-67. "
            "Ссылка https://example.com/телефон. Экран временами тускнеет."
        )
        self.assertEqual(
            review.safe_phrases(body), ["камера иногда тупит", "экран временами тускнеет"]
        )

    def test_gemini_suggestions_require_exact_evidence(self):
        good = Mock(status_code=200)
        good.json.return_value = {"candidates": [{
            "finishReason": "STOP",
            "content": {"parts": [{"text": json.dumps({"candidates": [
                {"phrase": "камера иногда тупит", "category": "камера"},
                {"phrase": "не работает аккумулятор", "category": "акб"},
                {"phrase": "экран временами тускнеет", "category": "экран"},
            ]})}]},
        }]}
        with patch.object(review.requests, "post", side_effect=[Mock(status_code=429), good]) as post:
            result = review.candidate_rules("stub", [
                "камера иногда тупит", "не бывает что экран временами тускнеет",
            ])
        self.assertEqual(post.call_count, 2)
        self.assertNotIn("stub", post.call_args.args[0])
        self.assertEqual(result, [{"phrase": "камера иногда тупит", "category": "камера"}])

    def test_daily_run_keeps_last_report_on_provider_failure(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            with patch.object(review, "select_phrases", return_value=["камера иногда тупит"] * 8), \
                 patch.object(review, "candidate_rules", side_effect=[[], ValueError("provider")]) as request:
                self.assertEqual(review.refresh(conn, "stub", 100), "report_saved")
                stored = conn.execute("SELECT value FROM meta WHERE key=?", (review.REPORT_KEY,)).fetchone()[0]
                self.assertEqual(review.refresh(conn, "stub", 101), "cooldown")
                with self.assertRaises(ValueError):
                    review.refresh(conn, "stub", 86500)
                self.assertEqual(request.call_count, 2)
                self.assertEqual(conn.execute("SELECT value FROM meta WHERE key=?",
                                              (review.REPORT_KEY,)).fetchone()[0], stored)
                self.assertIn("Проверено фрагментов: 8", review.format_report(stored))
