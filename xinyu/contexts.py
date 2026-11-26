"""Build context -> reply pairs from a Discord message export."""

from datetime import datetime
import json
from pathlib import Path
import random
import re
import sys

from .api import DiscordAPI
from .dataset import build_manifest, dedupe_rows, split_rows, write_manifest
from .env import token_from_env
from .jsonl import load_jsonl, write_jsonl
from .text import clean_text


LETTER = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]")
URL = re.compile(r"https?://\S+", re.IGNORECASE)
MENTION = re.compile(r"<[@#][!&]?\d+>|@(everyone|here)\b", re.IGNORECASE)


def usable(text):
    stripped = MENTION.sub("", URL.sub("", text)).strip()
    return len(stripped) >= 2 and bool(LETTER.search(stripped))


def timestamp(value):
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def context_line(message, target_id, max_chars=200):
    if message.get("type", 0) not in (0, 19):
        return None
    if message.get("author", {}).get("bot"):
        return None
    content = clean_text(message.get("content", "")).replace("\n", " ")
    if not content:
        if message.get("attachments"):
            content = "[pièce jointe]"
        else:
            return None
    label = "Moi" if str(message["author"]["id"]) == str(target_id) else "Ami"
    return f"{label} : {content[:max_chars]}"


def build_context(
    api,
    target,
    target_id,
    window_minutes,
    max_context,
    require_reference=False,
    max_line_chars=200,
    max_context_chars=0,
    min_context_messages=1,
):
    page = api.get(
        f"/channels/{target['channel_id']}/messages",
        {"around": target["id"], "limit": 20},
        forbidden_ok=True,
    )
    if not page:
        return None
    index = next((i for i, message in enumerate(page) if str(message["id"]) == str(target["id"])), None)
    if index is None:
        return None
    target_message = page[index]
    if target_message.get("type", 0) not in (0, 19):
        return None
    author = target_message.get("author") or {}
    if author.get("bot") or str(author.get("id")) != str(target_id):
        return None
    target_time = timestamp(target["created_at"])
    if target_time is None:
        return None

    entries = []
    seen = set()

    def add(message, is_reference=False):
        line = context_line(message, target_id, max_line_chars)
        if line is None:
            return
        message_time = timestamp(message.get("timestamp")) or target_time
        entries.append(
            {
                "time": message_time,
                "line": line,
                "other": str((message.get("author") or {}).get("id")) != str(target_id),
                "reference": is_reference,
            }
        )
        seen.add(str(message.get("id")))

    referenced = target_message.get("referenced_message")
    if referenced:
        add(referenced, is_reference=True)

    for message in page[index + 1:index + 1 + max_context]:
        if str(message["id"]) in seen:
            continue
        message_time = timestamp(message.get("timestamp"))
        if message_time is None or (target_time - message_time).total_seconds() > window_minutes * 60:
            break
        add(message)

    entries.sort(key=lambda item: item["time"])
    if max_context_chars > 0:
        def total_chars():
            return sum(len(item["line"]) for item in entries) + max(0, len(entries) - 1)

        while len(entries) > 1 and total_chars() > max_context_chars:
            entries.pop(0)
        if entries and total_chars() > max_context_chars:
            entries[0]["line"] = entries[0]["line"][:max_context_chars].rstrip()

    if len(entries) < min_context_messages:
        return None
    if not any(item["other"] for item in entries):
        return None
    if require_reference and not any(item["reference"] for item in entries):
        return None
    return "\n".join(item["line"] for item in entries)


def write_pairs(
    rows,
    output,
    seed,
    split_by="conversation",
    validation_fraction=0.1,
    dedupe="exact",
    source=None,
    options=None,
    skipped=0,
):
    rows, dropped = dedupe_rows(rows, "pairs", dedupe)
    train, validation = split_rows(
        rows, "pairs", split_by, validation_fraction, seed
    )
    output.mkdir(parents=True, exist_ok=True)
    for name, subset in (("train", train), ("validation", validation)):
        write_jsonl(output / f"{name}.jsonl", subset)

    manifest_options = {
        "split_by": split_by,
        "validation_fraction": validation_fraction,
        "seed": seed,
        "dedupe": dedupe,
        "duplicates_dropped": dropped,
        "skipped_this_run": skipped,
    }
    manifest_options.update(options or {})
    manifest = build_manifest(
        "pairs",
        source,
        {"train": train, "validation": validation},
        manifest_options,
    )
    write_manifest(output, manifest)

    print(f"Paires : {len(train)} entraînement, {len(validation)} validation -> {output}")
    if dropped:
        print(f"Doublons supprimés : {dropped}")
    return len(train), len(validation), dropped


def build_contexts(args):
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    pairs_path = output / "pairs.jsonl"
    if args.resume and pairs_path.exists():
        seen = {
            str(row["id"])
            for row in load_jsonl(pairs_path, required=("id", "context", "reply"))
        }
    elif pairs_path.exists():
        raise FileExistsError(f"{pairs_path} existe déjà ; utilise --resume ou un autre --output.")
    else:
        seen = set()

    rows = load_jsonl(
        args.messages,
        required=("id", "channel_id", "created_at", "content"),
        repair=False,
    )
    max_line_chars = getattr(args, "max_line_chars", 200)
    max_context_chars = getattr(args, "max_context_chars", 0)
    max_reply_chars = getattr(args, "max_reply_chars", 0)
    min_context_messages = getattr(args, "min_context_messages", 1)
    split_by = getattr(args, "split_by", "conversation")
    validation_fraction = getattr(args, "validation_fraction", 0.1)
    dedupe = getattr(args, "dedupe", "exact")

    candidates = []
    for row in rows:
        if not usable(row.get("content", "")):
            continue
        if row.get("author_id") and str(row["author_id"]) != str(args.user_id):
            continue
        reply = clean_text(row.get("content", ""))
        if len(reply) < args.min_reply_chars:
            continue
        if max_reply_chars and len(reply) > max_reply_chars:
            continue
        if str(row["id"]) in seen:
            continue
        candidates.append(row)

    random.Random(args.seed).shuffle(candidates)
    candidates = candidates[: args.limit]
    print(f"{len(candidates)} messages à examiner, {len(seen)} déjà traités.")

    api = DiscordAPI(token_from_env())
    written = skipped = 0
    with pairs_path.open("a" if args.resume else "w", encoding="utf-8") as file:
        for number, target in enumerate(candidates, 1):
            context = build_context(
                api, target, args.user_id, args.window_minutes,
                args.max_context, require_reference=args.references_only,
                max_line_chars=max_line_chars,
                max_context_chars=max_context_chars,
                min_context_messages=min_context_messages,
            )
            if context is None:
                skipped += 1
            else:
                pair = {
                    "id": str(target["id"]),
                    "channel_id": str(target["channel_id"]),
                    "conversation": f"{target['channel_id']}:{target['created_at'][:10]}",
                    "created_at": target["created_at"],
                    "context": context,
                    "reply": clean_text(target["content"]),
                }
                file.write(json.dumps(pair, ensure_ascii=False) + "\n")
                file.flush()
                written += 1
            if number % 50 == 0:
                print(
                    f"Progression : {number}/{len(candidates)}, paires={written}, ignorés={skipped}.",
                    file=sys.stderr, flush=True,
                )

    all_pairs = load_jsonl(pairs_path, required=("id", "context", "reply"))
    if len(all_pairs) < 2:
        raise ValueError("Pas assez de paires construites pour entraîner et valider.")
    write_pairs(
        all_pairs,
        output,
        args.seed,
        split_by=split_by,
        validation_fraction=validation_fraction,
        dedupe=dedupe,
        source=args.messages,
        options={
            "window_minutes": args.window_minutes,
            "max_context": args.max_context,
            "min_reply_chars": args.min_reply_chars,
            "max_reply_chars": max_reply_chars,
            "max_line_chars": max_line_chars,
            "max_context_chars": max_context_chars,
            "min_context_messages": min_context_messages,
            "references_only": args.references_only,
        },
        skipped=skipped,
    )
    print(f"Terminé : {written} paires ajoutées, {skipped} messages sans contexte exploitable.")
