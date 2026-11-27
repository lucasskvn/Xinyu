import contextlib
import io
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from xinyu.cli import main
from xinyu.dataset import normalize_text, stats_path, validate_path
from xinyu.jsonl import load_jsonl, write_jsonl


class PrepareProfileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "messages.jsonl"
        messages = ["bonjour", "mdr", "ｍｄｒ", "mdr", "https://example.test", "ok", "gg", ""]
        write_jsonl(self.source, ({"id": str(i), "created_at": f"2024-01-{i+1:02}T00:00:00Z", "content": text}
                                  for i, text in enumerate(messages)))

    def run_prepare(self, name, *flags):
        dest = self.root / name
        with contextlib.redirect_stdout(io.StringIO()):
            main(["prepare", "--input", str(self.source), "--output", str(dest), *flags])
        return dest

    def counts(self, dest):
        return Counter(normalize_text(row["text"]) for split in ("train", "validation")
                       for row in load_jsonl(dest / f"{split}.jsonl"))

    def test_profiles_keep_short_text_and_loose_keeps_masked_only_values(self):
        strict = self.counts(self.run_prepare("strict", "--profile", "strict"))
        loose = self.counts(self.run_prepare("loose", "--profile", "loose"))
        for text in ("mdr", "ok", "gg"):
            self.assertEqual(strict[text], 1)
        self.assertEqual(set(loose) - set(strict), {"[lien]"})

    def test_cap_counts_normalized_text_without_cross_split_leakage(self):
        dest = self.run_prepare("capped", "--max-repeats", "2", "--validation-fraction", "0.8")
        self.assertEqual(self.counts(dest)["mdr"], 2)
        manifest = json.loads((dest / "manifest.json").read_text())
        self.assertEqual(manifest["options"]["repeats_dropped"], 1)
        self.assertEqual(stats_path(dest)["overlap"]["contents"], 0)
        self.assertFalse(validate_path(dest, "style", strict=True)["failed"])
        for split in ("train", "validation"):
            path = dest / f"{split}.jsonl"
            rows = list(load_jsonl(path))
            for row in rows:
                if normalize_text(row["text"]) == "mdr":
                    write_jsonl(path, [*rows, row])
                    self.assertTrue(validate_path(dest, "style")["failed"])
                    return
        self.fail("mdr manquant")

    def test_nonpositive_cap_is_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as failed:
            self.run_prepare("bad", "--max-repeats", "0")
        self.assertEqual(failed.exception.code, 2)
        self.assertFalse((self.root / "bad").exists())
