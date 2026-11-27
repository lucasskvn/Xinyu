"""Prepare the style dataset from an export."""

from collections import Counter
from pathlib import Path

from .dataset import build_manifest, dedupe_rows, row_key, split_rows, write_manifest
from .jsonl import load_jsonl, write_jsonl
from .text import clean_text, is_placeholder_only


def prepare(args):
    profile = getattr(args, "profile", "strict")
    cap = getattr(args, "max_repeats", None)
    if cap is not None and cap < 1:
        raise ValueError("--max-repeats doit être supérieur à zéro")
    rows = []
    counts = Counter()
    repeats_dropped = 0
    for message in load_jsonl(
        args.input,
        required=("id", "created_at", "content"),
        repair=False,
    ):
        content = clean_text(message["content"])
        if not content or (profile == "strict" and is_placeholder_only(content)):
            continue
        row = {"id": str(message["id"]), "created_at": message["created_at"], "text": content}
        if cap is not None:
            key = row_key(row, "style")
            if counts[key] >= cap:
                repeats_dropped += 1
                continue
            counts[key] += 1
        rows.append(row)
    if len(rows) < 2:
        raise ValueError("Il faut au moins deux messages textuels distincts pour entraîner et évaluer.")

    dedupe = getattr(args, "dedupe", "exact") if cap is None else "none"
    rows, dropped = dedupe_rows(rows, "style", dedupe)
    if len(rows) < 2:
        raise ValueError("Il faut au moins deux messages textuels distincts après déduplication.")

    split_by = getattr(args, "split_by", "time")
    seed = getattr(args, "seed", 42)
    if cap is None:
        train, validation = split_rows(rows, "style", split_by, args.validation_fraction, seed)
    else:
        # Split on distinct keys first so intentional repetitions never cross splits.
        if split_by == "time":
            rows.sort(key=lambda row: (str(row["created_at"]), row["id"]))
        representatives, _ = dedupe_rows(rows, "style")
        if len(representatives) < 2:
            raise ValueError("Il faut au moins deux textes distincts pour séparer entraînement et validation.")
        _, validation_keys = split_rows(representatives, "style", split_by, args.validation_fraction, seed)
        keys = {row_key(row, "style") for row in validation_keys}
        train, validation = [], []
        for row in rows:
            (validation if row_key(row, "style") in keys else train).append(row)

    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=False)
    for name, subset in (("train", train), ("validation", validation)):
        write_jsonl(output / f"{name}.jsonl", ({"text": row["text"]} for row in subset))

    manifest = build_manifest(
        "style",
        args.input,
        {"train": train, "validation": validation},
        {
            "dedupe": dedupe,
            "duplicates_dropped": dropped,
            "profile": profile,
            "max_repeats": cap,
            "repeats_dropped": repeats_dropped,
            "split_by": split_by,
            "validation_fraction": args.validation_fraction,
            "seed": seed,
        },
    )
    write_manifest(output, manifest)

    print(f"Dataset : {len(train)} entraînement, {len(validation)} validation -> {output}")
    if dropped:
        print(f"Doublons supprimés : {dropped}")
    if repeats_dropped:
        print(f"Répétitions au-delà du plafond : {repeats_dropped}")
    print("Relis les fichiers : le masquage automatique ne détecte pas toutes les données privées.")
