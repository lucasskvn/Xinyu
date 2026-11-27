"""Offline tests for the Discord data package importer."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from xinyu.cli import main
from xinyu.jsonl import load_jsonl


class ImportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / "data" / "messages.jsonl"
        self.package = self.root / "package"
        self.package.mkdir()
        self.stdout = io.StringIO()
        self.stderr = io.StringIO()

    def write(self, name, value):
        file = self.package / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")

    def cli(self, *args):
        with redirect_stdout(self.stdout), redirect_stderr(self.stderr):
            main(list(map(str, args)))

    def run_import(self, *args, source=None):
        with patch("xinyu.cli.load_dotenv", side_effect=AssertionError("dotenv")), patch(
            "socket.create_connection", side_effect=AssertionError("network")
        ):
            self.cli("import", "--input", source or self.package, "--output", self.output, *args)

    def failed_import(self, *args, source=None):
        with self.assertRaises(SystemExit) as ctx:
            self.run_import(*args, source=source)
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("Erreur :", self.stderr.getvalue())

    def test_legacy_csv_directory_to_style_dataset(self):
        self.write("account/user.json", {"id": "99"})
        self.write("messages/index.json", {"42": "general"})
        self.write("messages/c42/channel.json", {"id": "42", "guild": {"id": "7"}})
        self.write(
            "messages/c42/messages.csv",
            '\ufeffID,Timestamp,Contents,Attachments\r\n'
            '100,2024-01-01 11:00:00,"Bonjour, ça va ?\nUne autre ligne",\r\n'
            '101,2024-01-02 11:00:00,Voilà une deuxième phrase.,\r\n'
            '102,2024-01-03 11:00:00,,https://example.invalid/file\r\n',
        )
        self.run_import()
        rows = load_jsonl(self.output, repair=False)
        self.assertEqual([r["id"] for r in rows], ["100", "101"])
        self.assertEqual(rows[0], {
            "id": "100", "guild_id": "7", "channel_id": "42", "author_id": "99",
            "created_at": "2024-01-01T11:00:00+00:00", "content": "Bonjour, ça va ?\nUne autre ligne",
        })
        self.cli("stats", "--input", self.output, "--json")
        self.assertIn('"kind": "messages"', self.stdout.getvalue())
        self.cli("validate", "--kind", "messages", "--input", self.output, "--strict")
        dataset = self.root / "dataset"
        self.cli("prepare", "--input", self.output, "--output", dataset)
        self.cli("validate", "--input", dataset, "--kind", "style", "--strict")

    def test_import_normalizes_mixed_newlines_in_message_content(self):
        csv_payload = b'ID,Timestamp,Contents\r\n100,2024-01-01 11:00:00,"a\r\nb\rc\nd"\r\n'
        json_payload = json.dumps([
            {"ID": "100", "Timestamp": "2024-01-01 11:00:00", "Contents": "a\r\nb\rc\nd"},
        ]).encode("utf-8")
        for layout, extension, payload in (
            ("directory", "csv", csv_payload),
            ("zip", "csv", csv_payload),
            ("zip", "json", json_payload),
        ):
            with self.subTest(layout=layout, extension=extension):
                self.output = self.root / f"{layout}-{extension}.jsonl"
                member = f"messages/c42/messages.{extension}"
                if layout == "directory":
                    source = self.package
                    path = source / member
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(payload)
                else:
                    source = self.root / f"{extension}.zip"
                    with ZipFile(source, "w") as archive:
                        archive.writestr(member, payload)
                self.run_import("--author-id", "99", source=source)
                self.assertEqual([r["content"] for r in load_jsonl(self.output, repair=False)], ["a\nb\nc\nd"])

    def test_json_zip_wrapped_package_and_metadata_fallbacks(self):
        archive = self.root / "package.zip"
        with ZipFile(archive, "w") as z:
            z.writestr("package/Account/user.json", json.dumps({"id": 99}))
            z.writestr("package/Messages/index.json", json.dumps({"43": {"guild_id": "8"}}))
            for folder, message_id in (("c43", 101), ("c44", 102), ("unknown", 103)):
                z.writestr(f"package/Messages/{folder}/messages.json", json.dumps([
                    {"ID": message_id, "Timestamp": "2024-01-01T10:30:00-02:00", "Contents": "Salut"},
                ]))
            z.writestr("package/Activity/messages.json", "not a message file")
        self.run_import(source=archive)
        rows = load_jsonl(self.output, repair=False)
        self.assertEqual([(r["guild_id"], r["channel_id"]) for r in rows], [
            ("8", "43"), ("import", "44"), ("import", "import"),
        ])
        self.assertEqual(rows[0]["created_at"], "2024-01-01T12:30:00+00:00")
        self.assertFalse((self.root / "Account").exists())

    def test_resume_appends_and_is_idempotent(self):
        messages = "messages/c42/messages.json"
        first = {"ID": "100", "Timestamp": "2024-01-01 11:00:00", "Contents": "Bonjour"}
        self.write(messages, [first, first])
        self.run_import("--author-id", "99")
        initial = self.output.read_bytes()
        self.failed_import("--author-id", "99")
        self.assertEqual(self.output.read_bytes(), initial)
        self.write(messages, [first, dict(first, ID="101", Contents="Bonsoir")])
        self.run_import("--author-id", "99", "--resume")
        expected = self.output.read_bytes()
        self.assertTrue(expected.startswith(initial))
        self.assertEqual([row["id"] for row in load_jsonl(self.output)], ["100", "101"])
        self.run_import("--author-id", "99", "--resume")
        self.assertEqual(self.output.read_bytes(), expected)
        self.failed_import("--author-id", "98", "--resume")
        self.assertEqual(self.output.read_bytes(), expected)

    def test_failed_resume_preserves_existing_output(self):
        self.write("account/user.json", {"id": "99"})
        row = {"ID": "100", "Timestamp": "2024-01-01 11:00:00", "Contents": "Bonjour"}
        self.write("messages/c42/messages.json", [row])
        self.run_import()
        original = self.output.read_bytes()
        self.write("messages/c43/messages.json", [row])
        self.failed_import("--resume")
        self.assertEqual(self.output.read_bytes(), original)
        self.write("messages/c43/messages.json", [dict(row, ID="101"), {"ID": "102"}])
        self.failed_import("--resume")
        self.assertEqual(self.output.read_bytes(), original)
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])

    def test_fresh_import_is_atomic_and_invalid_resume_is_not_repaired(self):
        messages = "messages/c42/messages.csv"
        header = "ID,Timestamp,Contents\n"
        valid_row = "100,2024-01-01 11:00:00,Bonjour\n"
        self.write(messages, header + valid_row + '101,2024-01-01 11:01:00,"unfinished')
        self.failed_import("--author-id", "99")
        self.assertEqual(list(self.output.parent.iterdir()), [])
        self.assertIn("messages.csv", self.stderr.getvalue())
        self.write(messages, header + valid_row)
        self.run_import("--author-id", "99")
        damaged = self.output.read_bytes() + b'{"id":'
        self.output.write_bytes(damaged)
        self.failed_import("--author-id", "99", "--resume")
        self.assertEqual(self.output.read_bytes(), damaged)

    def test_rejects_unsafe_zip_and_ambiguous_author(self):
        archive = self.root / "unsafe.zip"
        with ZipFile(archive, "w") as z:
            z.writestr("../outside", "surprise")
        self.failed_import(source=archive)
        self.assertIn("chemin", self.stderr.getvalue())
        self.assertFalse((self.root / "outside").exists())
        self.write("messages/c42/messages.csv", "ID,Timestamp,Contents\n100,2024-01-01 11:00:00,Bonjour\n")
        self.failed_import()
        self.assertIn("--author-id", self.stderr.getvalue())
        self.write("account/user.json", {"id": "99"})
        self.failed_import("--author-id", "98")
        self.assertFalse(self.output.exists())
