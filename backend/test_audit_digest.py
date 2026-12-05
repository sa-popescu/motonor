import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import audit_digest

NOW = datetime(2026, 12, 6, 6, 20, tzinfo=timezone.utc)


class DigestTests(unittest.TestCase):
    def log(self, rows):
        fh = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        fh.write("".join(json.dumps(r) + "\n" for r in rows))
        fh.close()
        self.addCleanup(os.unlink, fh.name)
        return fh.name

    def test_groups_the_last_day_worst_first(self):
        path = self.log([
            {"at": "2026-12-04T06:20", "station": "LRBS", "check": "fog", "severity": "bad"},
            {"at": "2026-12-05T12:20", "station": "LRBS", "check": "temperature", "severity": "warn"},
            {"at": "2026-12-05T12:20", "station": "LRTR", "check": "freezing", "severity": "bad"},
            {"at": "2026-12-05T15:20", "station": "LRTR", "check": "freezing", "severity": "bad"},
        ])
        grouped = audit_digest.groups(audit_digest.recent(path, NOW))
        self.assertEqual([(g["station"], g["check"], g["runs"]) for g in grouped],
                         [("LRTR", "freezing", 2), ("LRBS", "temperature", 1)])

    def test_without_secrets_no_model_is_asked(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch("httpx.post") as post:
            self.assertIsNone(audit_digest.ask_model([{"station": "LRTR"}]))
            post.assert_not_called()

    def test_the_model_reading_is_added(self):
        reply = mock.Mock(status_code=200, json=lambda: {"result": {"response": " Cauza comună: burnița. "}})
        reply.raise_for_status = lambda: None
        env = {"CLOUDFLARE_ACCOUNT_ID": "a", "CLOUDFLARE_AI_TOKEN": "t"}
        with mock.patch.dict(os.environ, env), mock.patch("httpx.post", return_value=reply):
            reading = audit_digest.ask_model([{"station": "LRTR"}])
        self.assertEqual(reading, "Cauza comună: burnița.")
        self.assertIn("Cauza comună", audit_digest.markdown([{"station": "LRTR", "check": "freezing",
                                                              "runs": 2, "bad": 2}], reading, NOW))


if __name__ == "__main__":
    unittest.main()
