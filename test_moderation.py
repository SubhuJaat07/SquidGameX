import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import main


class ModerationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        env = patch.dict(os.environ, STATE_DIR=folder.name, TELEGRAM_BOT_TOKEN="test",
                         TELEGRAM_CHAT_ID="17", TELEGRAM_WEBHOOK_SECRET="test-hook", clear=True)
        env.start()
        self.addCleanup(env.stop)
        for fn in ("get_user_info", "send"):
            stub = patch.object(main, fn, return_value="Test")
            stub.start()
            self.addCleanup(stub.stop)
        self.client = main.app.test_client()

    def update(self, num, text):
        return self.client.post("/", json={"update_id": num, "message": {"chat": {"id": 17}, "text": text}},
                                headers={"X-Telegram-Bot-Api-Secret-Token": "test-hook"})

    def test_webhook_requires_configuration_and_header(self):
        self.assertEqual(self.client.post("/", json={}).status_code, 403)
        del os.environ["TELEGRAM_BOT_TOKEN"]
        self.assertEqual(self.client.post("/", json={}).status_code, 503)

    def test_reason_survives_retries_and_non_text_messages(self):
        self.assertEqual(self.update(1, "/add 25").status_code, 200)
        self.update(1, "/add 25")
        self.update(2, None)
        self.update(3, "class hours")
        self.assertEqual(self.client.get("/check/25").text, "true")
        reason = self.client.get("/reason/25")
        self.assertEqual((reason.text, reason.mimetype), ("class hours", "text/plain"))
        self.update(4, "/remove 25")
        self.assertEqual(self.client.get("/check/25").text, "false")

    def test_duration_and_empty_input(self):
        for i, value in enumerate(("  ", "/tempban 25 abc", "/tempban 25 -1", "/tempban 25 0", "/add abc")):
            self.assertEqual(self.update(i, value).status_code, 200)
        self.assertEqual(self.client.get("/check/25").text, "false")
        self.update(10, "/tempban 25 5")
        self.update(11, "break")
        self.assertEqual(self.client.get("/check/25").text, "true")

    def test_legacy_import_is_atomic_and_shared(self):
        (self.root / "blocked.json").write_text(json.dumps({"30": {"perm": True, "msg": "old"}}))
        def run(_):
            with main.app.test_client() as c:
                return c.get("/reason/30").text
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(run, range(8))), ["old"] * 8)

    def test_tracking_disabled_by_default(self):
        self.assertEqual(self.client.get("/track/20/Test/Sample").status_code, 403)
        self.assertFalse((self.root / "moderation.sqlite3").exists())
