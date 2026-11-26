import contextlib
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.error import HTTPError
import unittest
from unittest import mock

from xinyu import contexts
from xinyu import dataset
from xinyu import env as scraper_env
from xinyu.api import DiscordAPI
from xinyu.export import _load_resume_records, export_messages, export_search
from xinyu.jsonl import load_jsonl
from xinyu.prepare import prepare
from xinyu.text import clean_text


def load_texts(path):
    with open(path, encoding="utf-8") as file:
        return [json.loads(line)["text"] for line in file if line.strip()]


class FakeDiscordAPI:
    def get(self, path, params=None, forbidden_ok=False):
        params = params or {}
        if path == "/guilds/1/channels":
            return [{"id": "10", "type": 0}, {"id": "20", "type": 15}]
        if path == "/guilds/1/threads/active":
            return {"threads": [{"id": "30"}]}
        if "archived/" in path:
            if path == "/channels/20/threads/archived/public":
                return {"threads": [{"id": "40"}], "has_more": False}
            return None
        if path == "/channels/10/messages":
            if params.get("before") == "102":
                return []
            return [
                {"id": "104", "author": {"id": "2"}, "timestamp": "2024-01-04", "content": "  ", "attachments": [{"id": "a"}]},
                {"id": "103", "author": {"id": "2"}, "timestamp": "2024-01-03", "content": "contacte moi@exemple.fr <@45>"},
                {"id": "102", "author": {"id": "5"}, "timestamp": "2024-01-02", "content": "pas le compte cible"},
            ]
        if path == "/channels/30/messages":
            if params.get("before") == "101":
                return []
            return [{"id": "101", "author": {"id": "2"}, "timestamp": "2024-01-01", "content": "Bonjour https://example.org/test"}]
        if path == "/channels/40/messages":
            return None  # A thread may be listed but its history forbidden.
        raise AssertionError((path, params))


class FakeSearchAPI:
    def __init__(self):
        self.calls = 0

    def get(self, path, params=None, forbidden_ok=False):
        if path == "/guilds/1/channels":
            return [{"id": "10", "type": 0}]
        if path != "/guilds/1/messages/search":
            raise AssertionError(path)
        params = params or {}
        self.calls += 1
        if "max_id" not in params:
            return {"total_results": 4, "messages": [
                [{"id": "503", "channel_id": "10", "author": {"id": "2"}, "timestamp": "2024-01-05", "content": "Cinquième"}],
                [{"id": "501", "channel_id": "10", "author": {"id": "2"}, "timestamp": "2024-01-03", "content": "Troisième"}],
                [{"id": "500", "channel_id": "10", "author": {"id": "5"}, "timestamp": "2024-01-02", "content": "Pas la cible"}],
            ]}
        if params["max_id"] == "501":
            return {"total_results": 4, "messages": [
                [{"id": "499", "channel_id": "20", "author": {"id": "2"}, "timestamp": "2024-01-01", "content": " ", "attachments": [{"id": "a"}]}],
                [{"id": "498", "channel_id": "20", "author": {"id": "2"}, "timestamp": "2023-12-31", "content": "Premier"}],
            ]}
        if params["max_id"] == "498":
            return {"total_results": 4, "messages": []}
        raise AssertionError(params)


class DatasetQualityTest(unittest.TestCase):
    def test_stats_detects_duplicates_and_placeholders(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "messages.jsonl"
            path.write_text(
                json.dumps({"id": "1", "channel_id": "10", "author_id": "2",
                            "created_at": "2024-01-01", "content": "hello"}) + "\n"
                + json.dumps({"id": "2", "channel_id": "10", "author_id": "2",
                              "created_at": "2024-01-02", "content": "hello"}) + "\n"
                + json.dumps({"id": "3", "channel_id": "20", "author_id": "3",
                              "created_at": "2024-01-03", "content": "[lien]"}) + "\n",
                encoding="utf-8",
            )
            report = dataset.stats_path(path)
            self.assertEqual(report["kind"], "messages")
            summary = report["splits"]["input"]
            self.assertEqual(summary["records"], 3)
            self.assertEqual(summary["duplicate_contents"], 1)
            self.assertEqual(summary["placeholder_only"], 1)
            self.assertEqual(summary["channels"], 2)
            self.assertEqual(summary["authors"], 2)
            self.assertIn("records: 3", dataset.format_stats(report))

    def test_validate_detects_cross_split_leakage(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "train.jsonl").write_text(
                json.dumps({"text": "shared"}) + "\n"
                + json.dumps({"text": "train only"}) + "\n",
                encoding="utf-8",
            )
            (root / "validation.jsonl").write_text(
                json.dumps({"text": "shared"}) + "\n"
                + json.dumps({"text": "validation only"}) + "\n",
                encoding="utf-8",
            )
            report = dataset.validate_path(root, kind="style")
            self.assertTrue(report["failed"])
            self.assertTrue(any("shared content" in error for error in report["errors"]))
            self.assertIn("FAILED", dataset.format_validation(report))

    def test_validate_strict_promotes_warnings(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "train.jsonl").write_text(
                json.dumps({"text": "[lien]"}) + "\n"
                + json.dumps({"text": "train"}) + "\n",
                encoding="utf-8",
            )
            (root / "validation.jsonl").write_text(
                json.dumps({"text": "validation"}) + "\n",
                encoding="utf-8",
            )
            self.assertFalse(dataset.validate_path(root, kind="style")["failed"])
            self.assertTrue(dataset.validate_path(root, kind="style", strict=True)["failed"])

    def test_validate_fails_empty_split(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "train.jsonl").write_text(
                json.dumps({"text": "train"}) + "\n",
                encoding="utf-8",
            )
            (root / "validation.jsonl").write_text("", encoding="utf-8")
            report = dataset.validate_path(root, kind="style")
            self.assertTrue(report["failed"])
            self.assertTrue(any("split is empty" in error for error in report["errors"]))

    def test_prepare_dedupes_and_writes_manifest(self):
        with TemporaryDirectory() as folder:
            raw = Path(folder) / "messages.jsonl"
            dataset_dir = Path(folder) / "dataset"
            raw.write_text(
                json.dumps({"id": "1", "created_at": "2024-01-01", "content": "bonjour"}) + "\n"
                + json.dumps({"id": "2", "created_at": "2024-01-02", "content": "bonjour"}) + "\n"
                + json.dumps({"id": "3", "created_at": "2024-01-03", "content": "salut"}) + "\n"
                + json.dumps({"id": "4", "created_at": "2024-01-04", "content": "autre"}) + "\n",
                encoding="utf-8",
            )
            prepare(SimpleNamespace(
                input=str(raw), output=str(dataset_dir), validation_fraction=0.5,
                dedupe="exact", split_by="hash", seed=7,
            ))
            manifest = json.loads((dataset_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["kind"], "style")
            self.assertEqual(manifest["records"], 3)
            self.assertEqual(manifest["options"]["dedupe"], "exact")
            self.assertEqual(manifest["options"]["duplicates_dropped"], 1)
            self.assertEqual(len(manifest["source"]["sha256"]), 64)
            train = load_texts(dataset_dir / "train.jsonl")
            validation = load_texts(dataset_dir / "validation.jsonl")
            self.assertEqual(len(train) + len(validation), 3)

    def test_write_pairs_splits_by_channel_and_dedupes(self):
        with TemporaryDirectory() as folder:
            output = Path(folder) / "replies"
            source = Path(folder) / "messages.jsonl"
            source.write_text(
                json.dumps({"id": "1", "channel_id": "1", "created_at": "2024-01-01",
                            "content": "hello"}) + "\n",
                encoding="utf-8",
            )
            rows = [
                {"id": "1", "channel_id": "1", "conversation": "1:2024-01-01",
                 "created_at": "2024-01-01", "context": "Ami : question", "reply": "réponse"},
                {"id": "2", "channel_id": "1", "conversation": "1:2024-01-01",
                 "created_at": "2024-01-02", "context": "Ami : question", "reply": "réponse"},
                {"id": "3", "channel_id": "2", "conversation": "2:2024-01-03",
                 "created_at": "2024-01-03", "context": "Ami : autre", "reply": "seconde"},
            ]
            contexts.write_pairs(
                rows, output, seed=42, split_by="channel",
                validation_fraction=0.5, dedupe="exact", source=source,
            )
            train = [json.loads(line) for line in (output / "train.jsonl").read_text(encoding="utf-8").splitlines()]
            validation = [json.loads(line) for line in (output / "validation.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(train) + len(validation), 2)
            self.assertTrue(
                {row["channel_id"] for row in train}.isdisjoint(
                    {row["channel_id"] for row in validation}
                )
            )
            manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["options"]["duplicates_dropped"], 1)
            self.assertEqual(manifest["options"]["split_by"], "channel")

    def test_context_limits(self):
        message = {"author": {"id": "5"}, "content": "abcdefghij"}
        self.assertEqual(contexts.context_line(message, "2", max_chars=4), "Ami : abcd")

        class FakeAPI:
            def get(self, path, params=None, forbidden_ok=False):
                return [
                    {"id": "10", "author": {"id": "2"}, "type": 0,
                     "timestamp": "2024-01-01T00:10:00+00:00", "content": "réponse"},
                    {"id": "9", "author": {"id": "5"}, "type": 0,
                     "timestamp": "2024-01-01T00:09:00+00:00", "content": "question longue"},
                    {"id": "8", "author": {"id": "5"}, "type": 0,
                     "timestamp": "2024-01-01T00:08:00+00:00", "content": "autre question"},
                ]

        target = {"id": "10", "channel_id": "1", "created_at": "2024-01-01T00:10:00+00:00",
                  "content": "réponse"}
        context = contexts.build_context(
            FakeAPI(), target, "2", 30, 4,
            max_line_chars=5, max_context_chars=20, min_context_messages=2,
        )
        self.assertIsNone(context)
        context = contexts.build_context(
            FakeAPI(), target, "2", 30, 4,
            max_line_chars=5, max_context_chars=20, min_context_messages=1,
        )
        self.assertIsNotNone(context)
        self.assertLessEqual(len(context), 20)
        context = contexts.build_context(
            FakeAPI(), target, "2", 30, 4,
            max_line_chars=50, max_context_chars=5, min_context_messages=1,
        )
        self.assertEqual(context, "Ami :")


class ApiTest(unittest.TestCase):
    def test_401_has_a_clear_message(self):
        error = HTTPError(
            "https://discord.com/api/v10/users/@me", 401, "Unauthorized", {},
            io.BytesIO(b'{"message": "401: Unauthorized"}'),
        )
        with mock.patch("xinyu.api.urlopen", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, "Jeton Discord invalide"):
                DiscordAPI("token").get("/users/@me")

    def test_forbidden_ok_returns_none(self):
        error = HTTPError(
            "https://discord.com/api/v10/channels/1/messages", 403, "Forbidden", {},
            io.BytesIO(b"{}"),
        )
        with mock.patch("xinyu.api.urlopen", side_effect=error):
            self.assertIsNone(DiscordAPI("token").get("/channels/1/messages", forbidden_ok=True))


class JsonlAndTextTest(unittest.TestCase):
    def test_load_jsonl_repairs_truncated_tail(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "pairs.jsonl"
            path.write_text(
                '{"id": "1", "content": "ok"}\n'
                '{"id": "2", "content": "tronq',
                encoding="utf-8",
            )
            rows = load_jsonl(path, required=("id",))
            self.assertEqual([row["id"] for row in rows], ["1"])
            self.assertTrue(path.read_text(encoding="utf-8").endswith("\n"))

    def test_load_jsonl_reports_missing_fields(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "pairs.jsonl"
            path.write_text('{"id": "1"}\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "context"):
                load_jsonl(path, required=("id", "context"))

    def test_clean_text_masks_phone_invite_and_zero_width(self):
        cleaned = clean_text("06 12 34 56 78\ndiscord.gg/abc\n\u200bsecret")
        self.assertIn("[téléphone]", cleaned)
        self.assertIn("[invitation]", cleaned)
        self.assertIn("secret", cleaned)
        self.assertNotIn("\u200b", cleaned)


class PipelineTest(unittest.TestCase):
    def test_export_filter_pages_threads_and_prepare_chronological(self):
        with TemporaryDirectory() as folder:
            raw = Path(folder) / "messages.jsonl"
            dataset = Path(folder) / "dataset"
            progress = io.StringIO()
            with contextlib.redirect_stderr(progress):
                export_messages(SimpleNamespace(guild_id="1", user_id="2", output=str(raw)), FakeDiscordAPI())
            self.assertIn("1 sans texte", progress.getvalue())
            self.assertIn("1 avec pièce jointe", progress.getvalue())
            exported = [json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()]
            self.assertEqual({row["id"] for row in exported}, {"101", "103"})
            self.assertEqual({row["channel_id"] for row in exported}, {"10", "30"})
            self.assertEqual({row["guild_id"] for row in exported}, {"1"})
            self.assertEqual({row["author_id"] for row in exported}, {"2"})
            prepare(SimpleNamespace(input=str(raw), output=str(dataset), validation_fraction=0.5))
            train = load_texts(dataset / "train.jsonl")
            validation = load_texts(dataset / "validation.jsonl")
            self.assertEqual(train, ["Bonjour [lien]"])
            self.assertEqual(validation, ["contacte [email] [mention]"])
            with self.assertRaises(FileExistsError):
                export_messages(SimpleNamespace(guild_id="1", user_id="2", output=str(raw)), FakeDiscordAPI())

    def test_prepare_skips_placeholder_only_messages(self):
        with TemporaryDirectory() as folder:
            raw = Path(folder) / "messages.jsonl"
            dataset = Path(folder) / "dataset"
            rows = [
                {"id": "1", "created_at": "2024-01-01", "content": "Bonjour"},
                {"id": "2", "created_at": "2024-01-02", "content": "https://example.org"},
                {"id": "3", "created_at": "2024-01-03", "content": "<@42>"},
                {"id": "4", "created_at": "2024-01-04", "content": "Deuxième"},
            ]
            raw.write_text(
                "\n".join(json.dumps(row) for row in rows) + "\n",
                encoding="utf-8",
            )
            prepare(SimpleNamespace(input=str(raw), output=str(dataset), validation_fraction=0.5))
            self.assertEqual(load_texts(dataset / "train.jsonl"), ["Bonjour"])
            self.assertEqual(load_texts(dataset / "validation.jsonl"), ["Deuxième"])

    def test_interrupted_export_is_kept_and_resumed(self):
        class InterruptedAPI(FakeDiscordAPI):
            def get(self, path, params=None, forbidden_ok=False):
                if path == "/channels/10/messages" and params and params.get("before") == "102":
                    raise RuntimeError("Historique interrompu")
                return super().get(path, params, forbidden_ok)

        class ResumeAPI:
            def get(self, path, params=None, forbidden_ok=False):
                params = params or {}
                if path == "/guilds/1/channels":
                    return [{"id": "10", "type": 0}]
                if path == "/guilds/1/threads/active":
                    return {"threads": []}
                if "archived/" in path:
                    return None
                if path == "/channels/10/messages":
                    if params.get("before") == "103":
                        return [
                            {"id": "99", "author": {"id": "2"}, "timestamp": "2023-12-01", "content": "Plus ancien"},
                            {"id": "98", "author": {"id": "5"}, "timestamp": "2023-11-30", "content": "Autre"},
                        ]
                    if params.get("before") in ("99", "98"):
                        return []
                raise AssertionError((path, params))

        with TemporaryDirectory() as folder:
            raw = Path(folder) / "messages.jsonl"
            args = SimpleNamespace(guild_id="1", user_id="2", output=str(raw))
            with self.assertRaisesRegex(RuntimeError, "Historique interrompu"):
                export_messages(args, InterruptedAPI())
            self.assertTrue(raw.exists())
            first = [json.loads(line)["id"] for line in raw.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(first, ["103"])
            args.resume = True
            progress = io.StringIO()
            with contextlib.redirect_stderr(progress):
                export_messages(args, ResumeAPI())
            rows = [json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([row["id"] for row in rows], ["103", "99"])
            self.assertIn("Reprise", progress.getvalue())
            self.assertIn("ajouts=1", progress.getvalue())

    def test_search_export_pages_by_oldest_match(self):
        with TemporaryDirectory() as folder:
            raw = Path(folder) / "messages.jsonl"
            api = FakeSearchAPI()
            progress = io.StringIO()
            with contextlib.redirect_stderr(progress):
                export_search(SimpleNamespace(guild_id="1", user_id="2", output=str(raw)), api)
            exported = [json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([row["id"] for row in exported], ["503", "501", "498"])
            self.assertEqual({row["guild_id"] for row in exported}, {"1"})
            self.assertEqual({row["author_id"] for row in exported}, {"2"})
            self.assertEqual(api.calls, 3)
            self.assertIn("1 sans texte", progress.getvalue())

    def test_search_waits_for_indexation(self):
        class IndexingAPI:
            def __init__(self):
                self.calls = 0

            def get(self, path, params=None, forbidden_ok=False):
                self.calls += 1
                if self.calls == 1:
                    return {
                        "message": "Index not yet available. Try again later",
                        "code": 110000, "documents_indexed": 0, "retry_after": 0,
                    }
                return {"total_results": 0, "messages": []}

        with TemporaryDirectory() as folder:
            raw = Path(folder) / "messages.jsonl"
            api = IndexingAPI()
            with mock.patch("xinyu.export.time.sleep") as sleep:
                export_search(SimpleNamespace(guild_id="1", user_id="2", output=str(raw)), api)
            self.assertEqual(api.calls, 2)
            sleep.assert_called_once()
            self.assertEqual(raw.read_text(encoding="utf-8"), "")

    def test_search_resume_skips_existing_and_continues(self):
        with TemporaryDirectory() as folder:
            raw = Path(folder) / "messages.jsonl"
            raw.write_text(
                json.dumps({"id": "503", "channel_id": "10", "created_at": "2024-01-05", "content": "Cinquième"}) + "\n"
                + json.dumps({"id": "501", "channel_id": "10", "created_at": "2024-01-03", "content": "Troisième"}) + "\n",
                encoding="utf-8",
            )
            api = FakeSearchAPI()
            progress = io.StringIO()
            with contextlib.redirect_stderr(progress):
                export_search(
                    SimpleNamespace(guild_id="1", user_id="2", output=str(raw), resume=True), api
                )
            rows = [json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([row["id"] for row in rows], ["503", "501", "498"])
            self.assertEqual(api.calls, 3)
            self.assertIn("2 messages déjà exportés", progress.getvalue())
            self.assertIn("ajouts=1", progress.getvalue())

    def test_search_resume_from_oldest_skips_known_range(self):
        with TemporaryDirectory() as folder:
            raw = Path(folder) / "messages.jsonl"
            raw.write_text(
                json.dumps({"id": "503", "channel_id": "10", "created_at": "2024-01-05", "content": "Cinquième"}) + "\n"
                + json.dumps({"id": "501", "channel_id": "10", "created_at": "2024-01-03", "content": "Troisième"}) + "\n",
                encoding="utf-8",
            )
            api = FakeSearchAPI()
            progress = io.StringIO()
            with contextlib.redirect_stderr(progress):
                export_search(
                    SimpleNamespace(
                        guild_id="1", user_id="2", output=str(raw), resume=True, from_oldest=True
                    ),
                    api,
                )
            rows = [json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([row["id"] for row in rows], ["503", "501", "498"])
            self.assertEqual(api.calls, 2)
            self.assertIn("recherche avant 501", progress.getvalue())

    def test_from_oldest_uses_oldest_message_of_target_guild(self):
        class MixedAPI:
            def __init__(self):
                self.max_ids = []

            def get(self, path, params=None, forbidden_ok=False):
                params = params or {}
                if path == "/guilds/1/channels":
                    return [{"id": "10", "type": 0}]
                if path == "/guilds/1/messages/search":
                    self.max_ids.append(params.get("max_id"))
                    return {"messages": []}
                raise AssertionError(path)

        with TemporaryDirectory() as folder:
            raw = Path(folder) / "messages.jsonl"
            raw.write_text(
                json.dumps({"id": "503", "channel_id": "10", "created_at": "2024-01-05", "content": "Local"}) + "\n"
                + json.dumps({"id": "100", "channel_id": "99", "created_at": "2023-01-01", "content": "Autre serveur"}) + "\n",
                encoding="utf-8",
            )
            api = MixedAPI()
            with contextlib.redirect_stderr(io.StringIO()):
                export_search(
                    SimpleNamespace(
                        guild_id="1", user_id="2", output=str(raw), resume=True, from_oldest=True
                    ),
                    api,
                )
            self.assertEqual(api.max_ids, ["503"])

    def test_from_oldest_uses_guild_metadata_for_threads(self):
        class MetadataAPI:
            def __init__(self):
                self.max_ids = []

            def get(self, path, params=None, forbidden_ok=False):
                params = params or {}
                if path == "/guilds/1/channels":
                    raise AssertionError("les métadonnées guild_id doivent éviter cet appel")
                if path == "/guilds/1/messages/search":
                    self.max_ids.append(params.get("max_id"))
                    return {"messages": []}
                raise AssertionError(path)

        with TemporaryDirectory() as folder:
            raw = Path(folder) / "messages.jsonl"
            raw.write_text(
                json.dumps({"id": "503", "guild_id": "1", "channel_id": "10", "author_id": "2",
                            "created_at": "2024-01-05", "content": "Salon"}) + "\n"
                + json.dumps({"id": "100", "guild_id": "1", "channel_id": "99", "author_id": "2",
                              "created_at": "2023-01-01", "content": "Fil"}) + "\n"
                + json.dumps({"id": "50", "guild_id": "2", "channel_id": "10", "author_id": "2",
                              "created_at": "2022-01-01", "content": "Autre serveur"}) + "\n",
                encoding="utf-8",
            )
            api = MetadataAPI()
            with contextlib.redirect_stderr(io.StringIO()):
                export_search(
                    SimpleNamespace(
                        guild_id="1", user_id="2", output=str(raw), resume=True, from_oldest=True
                    ),
                    api,
                )
            self.assertEqual(api.max_ids, ["100"])

    def test_resume_requires_existing_file(self):
        with TemporaryDirectory() as folder:
            args = SimpleNamespace(
                guild_id="1", user_id="2", output=str(Path(folder) / "absent.jsonl"), resume=True
            )
            with self.assertRaisesRegex(ValueError, "--resume"):
                export_search(args, FakeSearchAPI())

    def test_resume_repairs_truncated_last_line(self):
        with TemporaryDirectory() as folder:
            raw = Path(folder) / "messages.jsonl"
            raw.write_text(
                '{"id": "1", "channel_id": "10", "created_at": "2024-01-01", "content": "ok"}\n'
                '{"id": "2", "channel_id": "10", "content": "tronq',
                encoding="utf-8",
            )
            records = _load_resume_records(raw)
            self.assertEqual([record["id"] for record in records], ["1"])
            self.assertTrue(raw.read_text(encoding="utf-8").endswith("\n"))

    def test_resume_drops_valid_json_tail_missing_required_fields(self):
        with TemporaryDirectory() as folder:
            raw = Path(folder) / "messages.jsonl"
            raw.write_text(
                '{"id": "1", "channel_id": "10", "created_at": "2024-01-01", "content": "ok"}\n'
                '{"id": "2"}',
                encoding="utf-8",
            )
            records = _load_resume_records(raw)
            self.assertEqual([record["id"] for record in records], ["1"])
            self.assertTrue(raw.read_text(encoding="utf-8").endswith("\n"))

    def test_dotenv_fills_missing_and_keeps_environment(self):
        with TemporaryDirectory() as folder:
            env_file = Path(folder) / ".env"
            env_file.write_text(
                "# commentaire\n"
                "export DISCORD_USER_TOKEN=\"abc=def\"\n"
                "HF_TOKEN='quoted value'\n"
                "EXISTING=file\n"
                "INVALID KEY=value\n"
                "SANS_EGAL\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"EXISTING": "env"}, clear=True):
                scraper_env.load_dotenv(env_file)
                self.assertEqual(os.environ["DISCORD_USER_TOKEN"], "abc=def")
                self.assertEqual(os.environ["HF_TOKEN"], "quoted value")
                self.assertEqual(os.environ["EXISTING"], "env")
                self.assertNotIn("INVALID KEY", os.environ)
                self.assertNotIn("SANS_EGAL", os.environ)
            scraper_env.load_dotenv(Path(folder) / "absent.env")


class ReplyDataTest(unittest.TestCase):
    def test_usable_rejects_emoji_and_links(self):
        self.assertTrue(contexts.usable("salut ça va ?"))
        self.assertFalse(contexts.usable("🥀"))
        self.assertFalse(contexts.usable("https://example.org"))

    def test_build_context_orders_and_windows(self):
        class FakeAPI:
            def get(self, path, params=None, forbidden_ok=False):
                return [
                    {"id": "10", "author": {"id": "2"}, "timestamp": "2024-01-01T00:10:00+00:00", "content": "réponse"},
                    {"id": "9", "author": {"id": "5"}, "timestamp": "2024-01-01T00:09:00+00:00", "content": "question"},
                    {"id": "8", "author": {"id": "2"}, "timestamp": "2024-01-01T00:08:00+00:00", "content": "moi avant"},
                    {"id": "7", "author": {"id": "5"}, "timestamp": "2023-12-31T23:00:00+00:00", "content": "trop vieux"},
                ]

        target = {"id": "10", "channel_id": "1", "author": {"id": "2"},
                  "created_at": "2024-01-01T00:10:00+00:00", "content": "réponse"}
        context = contexts.build_context(FakeAPI(), target, "2", 5, 4)
        self.assertEqual(context, "Moi : moi avant\nAmi : question")

    def test_build_context_uses_referenced_message(self):
        class FakeAPI:
            def get(self, path, params=None, forbidden_ok=False):
                return [
                    {"id": "10", "author": {"id": "2"}, "timestamp": "2024-01-01T00:10:00+00:00", "content": "réponse",
                     "referenced_message": {"id": "11", "author": {"id": "5"}, "timestamp": "2024-01-01T00:07:00+00:00", "content": "question ref", "type": 0}},
                    {"id": "9", "author": {"id": "5"}, "timestamp": "2024-01-01T00:09:00+00:00", "content": "question", "type": 0},
                ]
        target = {"id": "10", "channel_id": "1", "author": {"id": "2"},
                  "created_at": "2024-01-01T00:10:00+00:00", "content": "réponse"}
        context = contexts.build_context(FakeAPI(), target, "2", 30, 4)
        self.assertEqual(context, "Ami : question ref\nAmi : question")

    def test_build_context_rejects_target_from_another_author(self):
        class FakeAPI:
            def get(self, path, params=None, forbidden_ok=False):
                return [
                    {"id": "10", "author": {"id": "5"}, "timestamp": "2024-01-01T00:10:00+00:00", "content": "réponse"},
                    {"id": "9", "author": {"id": "6"}, "timestamp": "2024-01-01T00:09:00+00:00", "content": "question"},
                ]

        target = {"id": "10", "channel_id": "1",
                  "created_at": "2024-01-01T00:10:00+00:00", "content": "réponse"}
        self.assertIsNone(contexts.build_context(FakeAPI(), target, "2", 30, 4))

    def test_build_contexts_writes_pairs_and_splits(self):
        class FakeAPI:
            def get(self, path, params=None, forbidden_ok=False):
                target_id = params["around"]
                if path == "/channels/1/messages" and target_id == "10":
                    return [
                        {"id": "10", "author": {"id": "2"}, "type": 0,
                         "timestamp": "2024-01-01T00:10:00+00:00", "content": "réponse 1"},
                        {"id": "9", "author": {"id": "5"}, "type": 0,
                         "timestamp": "2024-01-01T00:09:00+00:00", "content": "question 1"},
                    ]
                if path == "/channels/2/messages" and target_id == "20":
                    return [
                        {"id": "20", "author": {"id": "2"}, "type": 0,
                         "timestamp": "2024-01-02T00:20:00+00:00", "content": "réponse 2"},
                        {"id": "19", "author": {"id": "5"}, "type": 0,
                         "timestamp": "2024-01-02T00:19:00+00:00", "content": "question 2"},
                    ]
                raise AssertionError((path, target_id))

        with TemporaryDirectory() as folder:
            messages = Path(folder) / "messages.jsonl"
            messages.write_text(
                json.dumps({"id": "10", "author_id": "2", "channel_id": "1",
                            "created_at": "2024-01-01T00:10:00+00:00", "content": "réponse 1"}) + "\n"
                + json.dumps({"id": "20", "author_id": "2", "channel_id": "2",
                              "created_at": "2024-01-02T00:20:00+00:00", "content": "réponse 2"}) + "\n",
                encoding="utf-8",
            )
            output = Path(folder) / "replies"
            args = SimpleNamespace(
                messages=str(messages), output=str(output), user_id="2", limit=10, seed=42,
                window_minutes=10, max_context=4, min_reply_chars=0,
                references_only=False, resume=False,
            )
            with mock.patch("xinyu.contexts.DiscordAPI", return_value=FakeAPI()), \
                    mock.patch("xinyu.contexts.token_from_env", return_value="token"):
                contexts.build_contexts(args)
            pairs = [
                json.loads(line)
                for line in (output / "pairs.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual({pair["reply"] for pair in pairs}, {"réponse 1", "réponse 2"})
            train = [
                json.loads(line)
                for line in (output / "train.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            validation = [
                json.loads(line)
                for line in (output / "validation.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(train) + len(validation), 2)
            self.assertTrue(all({"context", "reply"} <= set(row) for row in train + validation))
            manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["kind"], "pairs")
            self.assertEqual(manifest["records"], 2)
            self.assertEqual(manifest["source"]["name"], "messages.jsonl")
            self.assertEqual(manifest["options"]["split_by"], "conversation")
            self.assertEqual(manifest["options"]["skipped_this_run"], 0)

    def test_context_line_labels(self):
        message = {"author": {"id": "5"}, "content": "hello"}
        self.assertEqual(contexts.context_line(message, "2"), "Ami : hello")
        message["author"]["id"] = "2"
        self.assertEqual(contexts.context_line(message, "2"), "Moi : hello")

    def test_context_line_skips_system_and_bots(self):
        self.assertIsNone(contexts.context_line(
            {"author": {"id": "5"}, "content": "x", "type": 7}, "2"))
        self.assertIsNone(contexts.context_line(
            {"author": {"id": "5", "bot": True}, "content": "x"}, "2"))


if __name__ == "__main__":
    unittest.main()
