"""Offline CLI coverage with synthetic full-history exports."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from xinyu.cli import main
from xinyu.dataset import stats_path, validate_path
from xinyu.jsonl import load_jsonl, write_jsonl


def message(id_, minute, author, content, channel="10", **extra):
    date = f"2025-01-01T00:{minute:02d}:00Z" if isinstance(minute, int) else minute
    return dict(id=str(id_), guild_id="1", channel_id=channel, author_id=author,
                created_at=date, content=content, **extra)


class OfflinePairsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "history.jsonl"

    def run_pairs(self, rows, *flags, name="pairs"):
        write_jsonl(self.source, rows)
        original = self.source.read_bytes()
        output = self.root / name
        with (patch("xinyu.cli.load_dotenv", side_effect=AssertionError("dotenv")),
              patch("xinyu.contexts.DiscordAPI", side_effect=AssertionError("Discord API")),
              patch("socket.socket", side_effect=AssertionError("network")),
              redirect_stdout(StringIO())):
            main(["pairs", "--messages", str(self.source), "--output", str(output), *flags])
        self.assertEqual(self.source.read_bytes(), original)
        return output, load_jsonl(output / "pairs.jsonl", repair=False)

    def test_unsorted_history_groups_and_masks_without_network(self):
        rows = [
            message(1, 0, "2", "Trop ancien"),
            message(3, "2025-01-01T01:19:00+01:00", "2", "Écris à alice@example.invalid"),
            message(4, "2025-01-01T00:19:00", "2", "Voici le lien https://example.invalid"),
            message(5, 20, "1", "Salut <@999>"),
            message(6, 21, "1", "Mon numéro est 06 12 34 56 78"),
            message(7, 22, "4", "Message d'un autre auteur"),
            message(8, 20, "3", "Dans un autre salon", channel="20"),
            message(9, 21, "1", "Réponse ailleurs", channel="20"),
            message(10, 22, "1", "Monologue", channel="30"),
            message(11, 23, "1", "Un autre monologue", channel="30"),
            message(12, "date invalide", "3", "Mauvaise date"),
            message(14, 21, None, "Identité inconnue", channel="30"),
            message(15, 21, "4", "Message automatique", channel="30", author_bot=True),
        ]
        flags = ("--author-id", "1", "--window-minutes", "2", "--max-context", "2")
        output, pairs = self.run_pairs(list(reversed(rows)) + [rows[3]], *flags)
        self.assertEqual([row["id"] for row in pairs], ["5", "9"])
        self.assertEqual(pairs[0]["context"], "Ami : Écris à [email] Voici le lien [lien]")
        self.assertEqual(pairs[0]["reply"], "Salut [mention]\nMon numéro est [téléphone]")
        self.assertEqual(pairs[0]["created_at"], "2025-01-01T00:20:00+00:00")
        self.assertEqual(set(pairs[0]), {"id", "channel_id", "conversation", "created_at", "context", "reply"})
        self.assertFalse(validate_path(output, kind="pairs", strict=True)["failed"])
        self.assertEqual(stats_path(output)["kind"], "pairs")
        manifest = json.loads((output / "manifest.json").read_text())
        self.assertEqual(manifest["options"]["author_id"], "1")
        other, reordered = self.run_pairs(rows, *flags, name="reordered")
        self.assertEqual(pairs, reordered)
        for split in ("train", "validation"):
            self.assertEqual((output / f"{split}.jsonl").read_bytes(), (other / f"{split}.jsonl").read_bytes())

    def test_references_respect_channel_causality_and_window(self):
        rows = [
            message(1, 0, "2", "Référence trop ancienne"),
            message(2, 10, "2", "Référence locale"),
            message(3, 11, "2", "Autre question à écarter"),
            message(4, 12, "1", "Réponse référencée", message_reference={"message_id": 2}),
            message(5, 13, "2", "Question récente"),
            message(6, 14, "1", "Réponse à un ancien message", message_reference={"message_id": "1"}),
            message(7, 15, "2", "Question avant le futur"),
            message(8, 16, "1", "Réponse au futur", message_reference={"message_id": "9"}),
            message(9, 17, "2", "Question du futur"),
            message(10, 18, "1", "Réponse vers un autre salon", message_reference={"message_id": "11", "channel_id": "20"}),
            message(11, 10, "2", "Question hors salon", channel="20"),
        ]
        _, pairs = self.run_pairs(rows, "--user-id", "1", "--window-minutes", "3",
                                  "--max-context", "1", "--split-by", "hash")
        self.assertEqual([row["context"] for row in pairs], [
            "Ami : Référence locale", "Ami : Question récente",
            "Ami : Question avant le futur", "Ami : Question du futur",
        ])

    def test_target_only_or_unknown_author_cannot_supply_context(self):
        rows = [message(1, 1, "1", "Bonjour"), message(2, 2, "1", "Suite du monologue"),
                message(3, 3, None, "Auteur inconnu"), message(4, 4, "1", "Et ensuite")]
        write_jsonl(self.source, rows)
        output = self.root / "pairs"
        error = StringIO()
        with redirect_stderr(error), self.assertRaisesRegex(SystemExit, "1"):
            main(["pairs", "--author-id", "1", "--messages", str(self.source), "--output", str(output)])
        self.assertIn("Pas assez de paires", error.getvalue())
        self.assertFalse(output.exists())

    def test_session_across_midnight_keeps_overlapping_pairs_together(self):
        rows = [
            message(1, "2025-01-01T23:58:00Z", "2", "Avant minuit"),
            message(2, "2025-01-01T23:59:00Z", "1", "Réponse avant minuit"),
            message(3, "2025-01-02T00:00:00Z", "2", "Après minuit"),
            message(4, "2025-01-02T00:01:00Z", "1", "Réponse après minuit"),
            message(5, "2025-01-02T00:20:00Z", "2", "Autre conversation"),
            message(6, "2025-01-02T00:21:00Z", "1", "Bienvenue ailleurs"),
        ]
        output, pairs = self.run_pairs(rows, "--author-id", "1")
        self.assertEqual(pairs[0]["conversation"], pairs[1]["conversation"])
        self.assertNotEqual(pairs[1]["conversation"], pairs[2]["conversation"])
        for split in ("train", "validation"):
            ids = {row["id"] for row in load_jsonl(output / f"{split}.jsonl", repair=False)}
            self.assertEqual("2" in ids, "4" in ids)

    def test_existing_dataset_is_not_overwritten(self):
        output = self.root / "pairs"
        output.mkdir()
        split = output / "train.jsonl"
        split.write_bytes(b"existing dataset\n")
        error = StringIO()
        with redirect_stderr(error), self.assertRaisesRegex(SystemExit, "1"):
            main(["pairs", "--author-id", "1", "--output", str(output)])
        self.assertIn("existe déjà", error.getvalue())
        self.assertEqual(split.read_bytes(), b"existing dataset\n")

    def test_single_session_does_not_silently_fall_back_to_hash(self):
        write_jsonl(self.source, [
            message(1, 1, "2", "Une question"), message(2, 2, "1", "Une réponse"),
            message(3, 3, "2", "Autre question"), message(4, 4, "1", "Autre réponse"),
        ])
        output = self.root / "pairs"
        error = StringIO()
        with redirect_stderr(error), self.assertRaisesRegex(SystemExit, "1"):
            main(["pairs", "--author-id", "1", "--messages", str(self.source), "--output", str(output)])
        self.assertIn("--split-by hash", error.getvalue())
        self.assertFalse(output.exists())

    def test_pairs_never_loads_the_whole_export_into_memory(self):
        rows = [
            message(1, 0, "2", "Première question", channel="10"),
            message(2, 1, "1", "Première réponse", channel="10"),
            message(3, 2, "2", "Deuxième question", channel="20"),
            message(4, 3, "1", "Deuxième réponse", channel="20"),
        ]
        write_jsonl(self.source, rows)
        output = self.root / "pairs"
        with (patch("xinyu.jsonl.load_jsonl", side_effect=AssertionError("load_jsonl")),
              patch("xinyu.pairs.load_jsonl", create=True, side_effect=AssertionError("load_jsonl")),
              patch("xinyu.cli.load_dotenv", side_effect=AssertionError("dotenv")),
              redirect_stdout(StringIO())):
            main(["pairs", "--author-id", "1", "--messages", str(self.source),
                  "--output", str(output), "--split-by", "hash"])
        pairs = load_jsonl(output / "pairs.jsonl", repair=False)
        self.assertEqual([row["id"] for row in pairs], ["2", "4"])
