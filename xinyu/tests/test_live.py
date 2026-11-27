"""Offline tests for live Discord export modes."""

import contextlib
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from xinyu.cli import main
from xinyu.dataset import stats_path, validate_path
from xinyu.jsonl import load_jsonl


def message(id_, author="7", content=None, **extra):
    return {
        "id": id_, "author": {"id": author}, "timestamp": "2024-01-01T00:00:00+00:00",
        "content": f"Message {id_}" if content is None else content, **extra,
    }


class HistoryAPI:
    def __init__(self, messages):
        self.messages = messages
        self.calls = []

    def get(self, path, params=None, forbidden_ok=False):
        params = params or {}
        self.calls.append((path, params.copy()))
        if path == "/users/@me/channels":
            return [{"id": "10", "type": 1}, {"id": "20", "type": 3}]
        if path == "/users/@me/guilds":
            return [{"id": "1"}, {"id": "2"}]
        if path.startswith("/guilds/") and path.endswith("/channels"):
            return [{"id": path.split("/")[2] + "0", "type": 0}]
        if path.endswith("/threads/active") or "archived/" in path:
            return None
        if path.startswith("/channels/") and path.endswith("/messages"):
            self.assert_limit(params)
            rows = self.messages[path.split("/")[2]]
            before = int(params.get("before", "999999"))
            return [row for row in rows if int(row["id"]) < before][:2]
        raise AssertionError((path, params))

    @staticmethod
    def assert_limit(params):
        if params["limit"] != 100:
            raise AssertionError(params)


class LiveExportTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.output = Path(folder) / "messages.jsonl"
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def export(self, api, *flags):
        with mock.patch("xinyu.export.load_dotenv"), mock.patch("xinyu.cli.load_dotenv"), \
             mock.patch.dict("os.environ", {"DISCORD_USER_TOKEN": "test"}, clear=True), \
             mock.patch("xinyu.export.DiscordAPI", return_value=api):
            main(["export", "--user-id", "7", "--output", str(self.output), *flags])

    def rows(self):
        return load_jsonl(self.output, repair=False)

    def test_dm_includes_private_and_group_channels_but_only_target_author(self):
        api = HistoryAPI({"10": [message("99"), message("98", "8"), message("97")],
                          "20": [message("91")]})
        self.export(api, "--dm")
        self.assertEqual([(r["id"], r["guild_id"], r["channel_id"]) for r in self.rows()],
                         [("99", "dm", "10"), ("97", "dm", "10"), ("91", "dm", "20")])
        self.assertIn(("/channels/10/messages", {"limit": 100, "before": "98"}), api.calls)

    def test_all_guilds_resumes_each_channel_independently(self):
        self.export(HistoryAPI({"10": [message("98")], "20": [message("88")]}), "--all-guilds")
        api = HistoryAPI({"10": [message("98"), message("97")],
                          "20": [message("88"), message("85")]})
        self.export(api, "--all-guilds", "--resume")
        self.assertEqual([(r["id"], r["guild_id"]) for r in self.rows()],
                         [("98", "1"), ("88", "2"), ("97", "1"), ("85", "2")])
        for channel, cursor in (("10", "98"), ("20", "88")):
            params = next(params for path, params in api.calls if path == f"/channels/{channel}/messages")
            self.assertEqual(params, {"limit": 100, "before": cursor})

    def test_conflicting_scopes_and_search_for_dm_fail_before_network(self):
        api = HistoryAPI({})
        for flags in (("--dm", "--all-guilds"), ("--dm", "--method", "search")):
            with self.subTest(flags=flags), self.assertRaises(SystemExit) as error:
                self.export(api, *flags)
            self.assertEqual(error.exception.code, 2)
        self.assertEqual(api.calls, [])
        self.assertFalse(self.output.exists())

    def test_full_history_preserves_all_text_authors_and_reference_across_resume(self):
        reference = {"message_id": "96", "channel_id": "10", "guild_id": "1", "type": 0}
        reply = message("99", "8", message_reference=reference)
        self.export(HistoryAPI({"10": [reply, message("98", content=" ")]}),
                    "--guild-id", "1", "--full-history")
        api = HistoryAPI({"10": [reply, message("98", content=" "), message("96")]})
        self.export(api, "--guild-id", "1", "--full-history", "--resume")
        rows = self.rows()
        self.assertEqual([(r["id"], r["author_id"]) for r in rows], [("99", "8"), ("96", "7")])
        self.assertEqual(rows[0]["message_reference"], reference)
        self.assertNotIn("message_reference", rows[1])
        self.assertIn(("/channels/10/messages", {"limit": 100, "before": "99"}), api.calls)
        self.assertFalse(validate_path(self.output, "messages", True)["failed"])
        self.assertEqual(stats_path(self.output)["kind"], "messages")

    def test_full_history_rejects_mixed_resume_and_search(self):
        for first, second in (((), ("--full-history",)), (("--full-history",), ())):
            with self.subTest(first=first):
                self.export(HistoryAPI({"10": [message("99")]}),
                            "--guild-id", "1", "--method", "history", *first)
                api = HistoryAPI({})
                original = self.output.read_bytes()
                with self.assertRaises(SystemExit) as error:
                    self.export(api, "--guild-id", "1", "--method", "history", "--resume", *second)
                self.assertEqual(error.exception.code, 1)
                self.assertEqual(api.calls, [])
                self.assertEqual(self.output.read_bytes(), original)
                self.output.unlink()
        with self.assertRaises(SystemExit) as error:
            self.export(HistoryAPI({}), "--guild-id", "1", "--method", "search", "--full-history")
        self.assertEqual(error.exception.code, 2)
