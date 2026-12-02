import hashlib
import hmac
import json
import time
import unittest
from urllib.parse import urlencode

import moderation
import security


def make_init_data(bot_token: str, user: dict, auth_date: int | None = None) -> str:
    fields = {
        "auth_date": str(int(auth_date if auth_date is not None else time.time())),
        "query_id": "AAH-test",
        "user": json.dumps(user, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class SecurityTests(unittest.TestCase):
    def test_init_data_valid(self):
        token = "123456:TEST-TOKEN"
        data = make_init_data(token, {"id": 42, "first_name": "Ada"})
        result = security.validate_init_data(data, token)
        self.assertIsNotNone(result)
        self.assertEqual(result["user"]["id"], 42)

    def test_init_data_rejects_wrong_token(self):
        data = make_init_data("123:AAA", {"id": 42})
        self.assertIsNone(security.validate_init_data(data, "123:BBB"))

    def test_init_data_rejects_stale(self):
        token = "123:AAA"
        data = make_init_data(token, {"id": 42}, auth_date=int(time.time()) - 999999)
        self.assertIsNone(security.validate_init_data(data, token))

    def test_init_data_rejects_tampering(self):
        token = "123:AAA"
        data = make_init_data(token, {"id": 42})
        tampered = data.replace("id%22%3A+42", "id%22%3A+43").replace("id%22%3A42", "id%22%3A43")
        self.assertEqual(tampered, data) if tampered == data else self.assertIsNone(
            security.validate_init_data(tampered, token))

    def test_session_roundtrip_and_tamper(self):
        token = security.issue_session(77, "secret", ttl_seconds=60)
        self.assertEqual(security.verify_session(token, "secret"), 77)
        self.assertIsNone(security.verify_session(token, "other"))
        self.assertIsNone(security.verify_session(token + "x", "secret"))

    def test_session_expiry(self):
        token = security.issue_session(77, "secret", ttl_seconds=-1)
        self.assertIsNone(security.verify_session(token, "secret"))

    def test_webhook_secret(self):
        self.assertTrue(security.verify_webhook_secret("abc", "abc"))
        self.assertFalse(security.verify_webhook_secret("abc", "abcd"))
        self.assertFalse(security.verify_webhook_secret(None, "abc"))
        self.assertFalse(security.verify_webhook_secret("abc", None))

    def test_domains(self):
        self.assertEqual(security.normalize_domain("https://www.Example.COM/path"), "example.com")
        self.assertIsNone(security.normalize_domain("not a domain"))
        self.assertTrue(security.is_probable_phishing("https://telegram.com.verify-login.xyz"))
        self.assertFalse(security.is_probable_phishing("https://telegram.org"))

    def test_durations(self):
        self.assertEqual(security.parse_duration_seconds("10m"), 600)
        self.assertEqual(security.parse_duration_seconds("2h"), 7200)
        self.assertEqual(security.parse_duration_seconds("30"), 1800)
        self.assertEqual(security.parse_duration_seconds("-5m", 0), 0)
        self.assertEqual(security.parse_duration_seconds("junk", 7), 7)

    def test_safe_int_and_split(self):
        self.assertEqual(security.safe_int("12"), 12)
        self.assertIsNone(security.safe_int("x"))
        self.assertEqual(security.split_callback("cp_-100_5_ok"), ("cp", ["-100", "5", "ok"]))
        self.assertEqual(security.split_callback(None), ("", []))

    def test_escape_html(self):
        self.assertEqual(security.escape_html('<b a="x">&</b>'),
                         "&lt;b a=&quot;x&quot;&gt;&amp;&lt;/b&gt;")


class ModerationTests(unittest.TestCase):
    def setUp(self):
        self.flood = moderation.FloodTracker()
        self.raid = moderation.RaidTracker()

    def test_flood_threshold(self):
        for i in range(7):
            count, repeated = self.flood.hit(1, 2, f"hello {i}", 8, 10)
        self.assertEqual(count, 7)
        self.assertFalse(repeated)
        count, _ = self.flood.hit(1, 2, "last", 8, 10)
        self.assertGreaterEqual(count, 8)

    def test_repeated_text(self):
        for _ in range(3):
            _, repeated = self.flood.hit(1, 2, "buy now", 20, 10)
        self.assertTrue(repeated)

    def test_flood_windows_are_per_user(self):
        self.flood.hit(1, 2, "a", 8, 10)
        count, _ = self.flood.hit(1, 3, "b", 8, 10)
        self.assertEqual(count, 1)

    def test_raid_threshold(self):
        for _ in range(5):
            count = self.raid.record(9, 60)
        self.assertEqual(count, 5)

    def test_spam_score(self):
        score, reasons = moderation.score_spam(
            "FREE crypto airdrop! connect wallet https://evil.xyz/claim now",
            set(), {"evil.xyz"})
        self.assertGreaterEqual(score, 0.75)
        self.assertIn("blocked domain", reasons)

    def test_clean_message_scores_low(self):
        score, _ = moderation.score_spam("Good morning everyone, how are you?")
        self.assertLess(score, 0.3)


if __name__ == "__main__":
    unittest.main()
