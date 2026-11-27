"""Dataset statistics, validation, deduplication, splitting, and manifests."""

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import random
import re
import unicodedata

from . import __version__
from .jsonl import load_jsonl, write_json
from .text import is_placeholder_only


REQUIRED = {
    "messages": ("id", "channel_id", "created_at", "content"),
    "style": ("text",),
    "pairs": ("id", "channel_id", "conversation", "created_at", "context", "reply"),
}
CONTENT_FIELDS = {
    "messages": "content",
    "style": "text",
    "pairs": "reply",
}
SPLITS = ("train", "validation")


def normalize_text(value):
    """Normalize text for exact deduplication and overlap checks."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"\s+", " ", text).strip()


def detect_kind(rows):
    if not rows:
        raise ValueError("dataset is empty")
    keys = set(rows[0])
    if {"context", "reply"} <= keys:
        return "pairs"
    if "text" in keys:
        return "style"
    if "content" in keys:
        return "messages"
    raise ValueError("cannot detect dataset kind from the first record")


def content_of(row, kind):
    return row.get(CONTENT_FIELDS[kind], "")


def row_key(row, kind):
    if kind == "pairs":
        return normalize_text(row.get("context", "")) + "\x1f" + normalize_text(row.get("reply", ""))
    return normalize_text(content_of(row, kind))


def dedupe_rows(rows, kind, mode="exact"):
    if mode not in ("exact", "none"):
        raise ValueError(f"unknown dedupe mode: {mode}")
    if mode == "none":
        return list(rows), 0
    kept = []
    seen = set()
    for row in rows:
        key = row_key(row, kind)
        if key in seen:
            continue
        seen.add(key)
        kept.append(row)
    return kept, len(rows) - len(kept)


def _validation_count(total, fraction):
    return min(max(1, int(round(total * fraction))), total - 1)


def _group_key(row, split_by):
    if split_by == "channel":
        return str(row.get("channel_id", "?"))
    conversation = row.get("conversation")
    if conversation:
        return str(conversation)
    return f"{row.get('channel_id', '?')}:{str(row.get('created_at', ''))[:10]}"


def split_rows(rows, kind, split_by="time", fraction=0.1, seed=42):
    if not 0 < fraction < 1:
        raise ValueError("validation fraction must be between 0 and 1")
    if len(rows) < 2:
        raise ValueError("need at least two records to build train and validation splits")
    if split_by in ("conversation", "channel"):
        if kind != "pairs":
            raise ValueError(f"split-by {split_by} is only available for pairs")
        groups = {}
        for row in rows:
            groups.setdefault(_group_key(row, split_by), []).append(row)
        keys = list(groups)
        if len(keys) < 2:
            raise ValueError(
                f"split-by {split_by} needs at least two groups; "
                "use --split-by hash for small datasets"
            )
        random.Random(seed).shuffle(keys)
        count = _validation_count(len(keys), fraction)
        validation_keys = set(keys[:count])
        train = [row for row in rows if _group_key(row, split_by) not in validation_keys]
        validation = [row for row in rows if _group_key(row, split_by) in validation_keys]
        return train, validation
    if split_by == "time":
        ordered = sorted(
            rows,
            key=lambda row: (str(row.get("created_at", "")), str(row.get("id", ""))),
        )
    elif split_by == "hash":
        ordered = sorted(
            rows,
            key=lambda row: hashlib.sha256(
                f"{seed}\x1f{row_key(row, kind)}".encode("utf-8")
            ).hexdigest(),
        )
    else:
        raise ValueError(f"unknown split mode: {split_by}")
    count = _validation_count(len(ordered), fraction)
    return ordered[:-count], ordered[-count:]


def overlap(train, validation, kind):
    train_ids = {str(row["id"]) for row in train if "id" in row}
    validation_ids = {str(row["id"]) for row in validation if "id" in row}
    train_keys = {row_key(row, kind) for row in train}
    validation_keys = {row_key(row, kind) for row in validation}
    return {
        "ids": sorted(train_ids & validation_ids),
        "contents": len(train_keys & validation_keys),
    }


def _percentile(values, fraction):
    if not values:
        return 0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * fraction))))
    return ordered[index]


def length_stats(values):
    return {
        "min": min(values) if values else 0,
        "p50": _percentile(values, 0.50),
        "p90": _percentile(values, 0.90),
        "p99": _percentile(values, 0.99),
        "max": max(values) if values else 0,
    }


def summarize_rows(rows, kind):
    contents = [content_of(row, kind) for row in rows]
    keys = [row_key(row, kind) for row in rows]
    ids = [str(row["id"]) for row in rows if "id" in row]
    dates = [str(row["created_at"]) for row in rows if row.get("created_at")]
    channels = Counter(str(row["channel_id"]) for row in rows if row.get("channel_id"))
    authors = Counter(str(row["author_id"]) for row in rows if row.get("author_id"))
    summary = {
        "records": len(rows),
        "unique_ids": len(set(ids)),
        "duplicate_ids": len(ids) - len(set(ids)),
        "duplicate_contents": len(rows) - len(set(keys)),
        "empty_contents": sum(1 for value in contents if not str(value).strip()),
        "placeholder_only": sum(1 for value in contents if is_placeholder_only(str(value))),
        "length": length_stats([len(str(value)) for value in contents]),
        "date_range": {"min": min(dates), "max": max(dates)} if dates else None,
        "channels": len(channels),
        "authors": len(authors),
        "top_channels": [
            {"channel_id": channel_id, "count": count}
            for channel_id, count in channels.most_common(5)
        ],
    }
    if kind == "pairs":
        contexts = [str(row.get("context", "")) for row in rows]
        summary["context_length"] = length_stats([len(value) for value in contexts])
        summary["empty_contexts"] = sum(1 for value in contexts if not value.strip())
    return summary


def load_splits(path):
    path = Path(path)
    if path.is_dir():
        splits = {}
        for name in SPLITS:
            file = path / f"{name}.jsonl"
            if not file.is_file():
                raise ValueError(f"missing split: {file}")
            splits[name] = load_jsonl(file, repair=False)
        return splits, True
    if not path.is_file():
        raise ValueError(f"dataset not found: {path}")
    return {"input": load_jsonl(path, repair=False)}, False


def _resolve_kind(splits, requested):
    if requested != "auto":
        if requested not in REQUIRED:
            raise ValueError(f"unknown dataset kind: {requested}")
        return requested
    for rows in splits.values():
        if rows:
            return detect_kind(rows)
    raise ValueError("dataset is empty")


def stats_path(path):
    splits, is_dir = load_splits(path)
    kind = _resolve_kind(splits, "auto")
    report = {
        "path": str(path),
        "kind": kind,
        "splits": {name: summarize_rows(rows, kind) for name, rows in splits.items()},
    }
    if is_dir and "train" in splits and "validation" in splits:
        report["overlap"] = overlap(splits["train"], splits["validation"], kind)
    return report


def format_stats(report):
    lines = [f"Xinyu stats — {report['path']} ({report['kind']})"]
    for name, summary in report["splits"].items():
        lines.append(f"[{name}]")
        lines.append(f"  records: {summary['records']}")
        lines.append(f"  unique ids: {summary['unique_ids']} (duplicates: {summary['duplicate_ids']})")
        lines.append(f"  duplicate contents: {summary['duplicate_contents']}")
        lines.append(f"  empty contents: {summary['empty_contents']}")
        lines.append(f"  placeholder-only: {summary['placeholder_only']}")
        length = summary["length"]
        lines.append(
            f"  length: min={length['min']} p50={length['p50']} "
            f"p90={length['p90']} p99={length['p99']} max={length['max']}"
        )
        if summary.get("date_range"):
            lines.append(f"  dates: {summary['date_range']['min']} -> {summary['date_range']['max']}")
        lines.append(f"  channels: {summary['channels']}; authors: {summary['authors']}")
        if summary.get("top_channels"):
            top = ", ".join(
                f"{item['channel_id']}={item['count']}" for item in summary["top_channels"]
            )
            lines.append(f"  top channels: {top}")
        if "context_length" in summary:
            context = summary["context_length"]
            lines.append(
                f"  context length: min={context['min']} p50={context['p50']} "
                f"p90={context['p90']} max={context['max']}"
            )
    if report.get("overlap"):
        lines.append(
            f"[overlap] ids={len(report['overlap']['ids'])} "
            f"contents={report['overlap']['contents']}"
        )
    return "\n".join(lines)


def _validate_rows(rows, kind, split, max_repeats=1):
    errors = []
    warnings = []
    missing = Counter()
    wrong_type = 0
    empty = 0
    placeholders = 0
    ids = Counter()
    keys = Counter()
    empty_contexts = 0
    content_field = CONTENT_FIELDS[kind]

    for row in rows:
        for field in REQUIRED[kind]:
            if field not in row:
                missing[field] += 1
        value = row.get(content_field, "")
        if not isinstance(value, str):
            wrong_type += 1
            continue
        if not value.strip():
            empty += 1
        elif is_placeholder_only(value):
            placeholders += 1
        if kind == "pairs":
            context = row.get("context", "")
            if not isinstance(context, str):
                wrong_type += 1
            elif not context.strip():
                empty_contexts += 1
        if "id" in row:
            ids[str(row["id"])] += 1
        keys[row_key(row, kind)] += 1

    for field, count in sorted(missing.items()):
        errors.append(f"{split}: {count} record(s) missing '{field}'")
    if wrong_type:
        errors.append(f"{split}: {wrong_type} record(s) have a non-string text field")
    if empty:
        errors.append(f"{split}: {empty} record(s) have empty {content_field}")
    if empty_contexts:
        errors.append(f"{split}: {empty_contexts} pair(s) have an empty context")
    duplicate_ids = sum(count - 1 for count in ids.values() if count > 1)
    if duplicate_ids:
        errors.append(f"{split}: {duplicate_ids} duplicate id(s)")
    duplicate_keys = sum(count - max_repeats for count in keys.values() if count > max_repeats)
    if duplicate_keys:
        message = f"{split}: {duplicate_keys} duplicate content key(s)"
        if kind == "messages":
            warnings.append(message)
        else:
            errors.append(message)
    if placeholders:
        warnings.append(f"{split}: {placeholders} placeholder-only {content_field} value(s)")
    return errors, warnings


def validate_path(path, kind="auto", strict=False):
    splits, is_dir = load_splits(path)
    kind = _resolve_kind(splits, kind)
    errors = []
    warnings = []
    max_repeats = 1
    manifest = Path(path) / "manifest.json"
    if is_dir and kind == "style" and manifest.is_file():
        with manifest.open(encoding="utf-8") as handle:
            metadata = json.load(handle)
        if isinstance(metadata, dict) and metadata.get("kind") == "style":
            options = metadata.get("options")
            cap = options.get("max_repeats") if isinstance(options, dict) else None
            if type(cap) is int and cap > 0:
                max_repeats = cap
    for name, rows in splits.items():
        if not rows:
            errors.append(f"{name}: split is empty")
        split_errors, split_warnings = _validate_rows(rows, kind, name, max_repeats)
        errors.extend(split_errors)
        warnings.extend(split_warnings)
    if is_dir and "train" in splits and "validation" in splits:
        shared = overlap(splits["train"], splits["validation"], kind)
        if shared["ids"]:
            errors.append(
                f"train/validation: {len(shared['ids'])} shared id(s)"
            )
        if shared["contents"]:
            message = f"train/validation: {shared['contents']} shared content key(s)"
            if kind == "messages":
                warnings.append(message)
            else:
                errors.append(message)
    failed = bool(errors) or (strict and bool(warnings))
    return {
        "path": str(path),
        "kind": kind,
        "splits": {name: len(rows) for name, rows in splits.items()},
        "errors": errors,
        "warnings": warnings,
        "failed": failed,
    }


def format_validation(report):
    lines = [f"Xinyu validate — {report['path']} ({report['kind']})"]
    for name, count in report["splits"].items():
        lines.append(f"  {name}: {count} record(s)")
    if report["errors"]:
        lines.append("Errors:")
        lines.extend(f"  - {message}" for message in report["errors"])
    if report["warnings"]:
        lines.append("Warnings:")
        lines.extend(f"  - {message}" for message in report["warnings"])
    lines.append("Result: FAILED" if report["failed"] else "Result: OK")
    return "\n".join(lines)


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_manifest(kind, source, splits, options):
    source_info = None
    if source:
        source_path = Path(source)
        source_info = {
            "name": source_path.name,
            "sha256": sha256_file(source_path),
            "bytes": source_path.stat().st_size,
        }
    manifest = {
        "schema": 1,
        "tool": {"name": "Xinyu", "version": __version__},
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "kind": kind,
        "source": source_info,
        "splits": {name: len(rows) for name, rows in splits.items()},
        "records": sum(len(rows) for rows in splits.values()),
        "options": options,
        "stats": {name: summarize_rows(rows, kind) for name, rows in splits.items()},
    }
    return manifest


def write_manifest(output, manifest):
    write_json(Path(output) / "manifest.json", manifest)
