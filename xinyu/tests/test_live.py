"""Offline tests for live Discord export modes."""

import contextlib
from email.message import Message
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
from urllib.error import HTTPError

from xinyu.api import DiscordAPI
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
        resources = contextlib.ExitStack()
        self.addCleanup(resources.close)
        self.output = Path(resources.enter_context(TemporaryDirectory())) / "messages.jsonl"
        resources.enter_context(contextlib.redirect_stdout(io.StringIO()))
        resources.enter_context(contextlib.redirect_stderr(io.StringIO()))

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
        class InaccessibleTail(HistoryAPI):
            def get(self, path, params=None, forbidden_ok=False):
                if path.endswith("/messages") and (params or {}).get("before"):
                    return None
                return super().get(path, params, forbidden_ok)

        self.export(InaccessibleTail({"10": [message("98")], "20": [message("88")]}), "--all-guilds")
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

    def test_full_history_to_offline_pairs(self):
        api = HistoryAPI({"10": [message("99"), message("98", "8", "Une question ?")],
                          "20": [message("97"), message("96", "8", "Une autre question ?")]})
        self.export(api, "--all-guilds", "--full-history")
        dest = self.output.with_name("replies")
        calls = api.calls.copy()
        with mock.patch("xinyu.api.urlopen", side_effect=AssertionError("Appel réseau interdit")), \
             mock.patch("xinyu.cli.load_dotenv", side_effect=AssertionError("Pas de jeton")):
            main(["pairs", "--messages", str(self.output), "--author-id", "7", "--output", str(dest)])
        self.assertEqual(api.calls, calls)
        self.assertEqual(len(load_jsonl(dest / "pairs.jsonl")), 2)
        self.assertFalse(validate_path(dest, "pairs", True)["failed"])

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

    def test_history_prunes_only_verified_tail_and_recovers_from_interruption(self):
        class Interrupted(HistoryAPI):
            def get(self, path, params=None, forbidden_ok=False):
                if path == "/channels/20/messages" and (params or {}).get("before") == "88":
                    raise RuntimeError("Historique interrompu")
                return super().get(path, params, forbidden_ok)

        messages = {"10": [message("99"), message("96", "8"), message("95", "8")],
                    "20": [message("89", "8"), message("88"), message("85")]}
        with self.assertRaises(SystemExit) as error:
            self.export(Interrupted(messages), "--all-guilds")
        self.assertEqual(error.exception.code, 1)
        api = HistoryAPI(messages)
        self.export(api, "--all-guilds", "--resume")
        self.assertNotIn("/channels/10/messages", [path for path, _ in api.calls])
        self.assertIn(("/channels/20/messages", {"limit": 100, "before": "88"}), api.calls)
        self.assertEqual([row["id"] for row in self.rows()], ["99", "88", "85"])

    def test_search_from_oldest_ignores_other_authors_in_same_guild(self):
        self.output.write_text("\n".join(json.dumps(row) for row in [
            {"id": "99", "guild_id": "1", "channel_id": "10", "author_id": "7"},
            {"id": "90", "guild_id": "1", "channel_id": "10", "author_id": "8"},
        ]) + "\n", encoding="utf-8")
        api = mock.Mock()
        api.get.return_value = {"messages": []}
        self.export(api, "--guild-id", "1", "--resume", "--from-oldest")
        self.assertEqual(api.get.call_args.args[1]["max_id"], "99")

    def test_history_damaged_state_falls_back_to_pagination(self):
        messages = {"10": [message("99"), message("96", "8")]}
        self.export(HistoryAPI(messages), "--guild-id", "1", "--method", "history")
        state_path = self.output.with_name(self.output.name + ".history-1.json")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["authors"], {"7": {"10": "99"}})
        state_path.write_text("{", encoding="utf-8")
        api = HistoryAPI(messages)
        self.export(api, "--guild-id", "1", "--method", "history", "--resume")
        self.assertIn(("/channels/10/messages", {"limit": 100, "before": "99"}), api.calls)
        self.assertEqual([row["id"] for row in self.rows()], ["99"])


class RateLimitTest(unittest.TestCase):
    def test_waits_before_next_request_on_same_route_and_keeps_429_fallback(self):
        events = []
        now = [0.0]
        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-After": "1.5"}
        retry_headers = Message()
        retry = HTTPError("https://discord.com", 429, "Too Many Requests", retry_headers,
                          io.BytesIO(b'{"retry_after":0.5}'))
        responses = iter([headers, {}, retry, {"X-RateLimit-Remaining": "0",
                                                "X-RateLimit-Reset-After": "nan"}, {}])

        def urlopen(request, timeout):
            events.append(request.full_url.split("/v10")[1])
            headers_or_error = next(responses)
            if isinstance(headers_or_error, Exception):
                raise headers_or_error
            response = mock.MagicMock()
            response.__enter__.return_value = response
            response.headers = headers_or_error
            response.read.return_value = b"[]"
            return response

        def sleep(delay):
            events.append(delay)
            now[0] += delay

        route = "/channels/10/messages"
        other = "/channels/20/messages"
        api = DiscordAPI("test")
        with mock.patch("xinyu.api.urlopen", side_effect=urlopen), \
             mock.patch("xinyu.api.time.monotonic", side_effect=lambda: now[0]), \
             mock.patch("xinyu.api.time.sleep", side_effect=sleep), \
             contextlib.redirect_stderr(io.StringIO()):
            api.get(route)
            api.get(other)
            api.get(route, {"before": "99"})
            api.get(route, {"before": "95"})
        self.assertEqual(events, [route, other, 1.5, f"{route}?before=99", 0.5,
                                  f"{route}?before=99", f"{route}?before=95"])
