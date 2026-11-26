"""Prepare the style dataset from an export."""

from pathlib import Path

from .dataset import build_manifest, dedupe_rows, split_rows, write_manifest
from .jsonl import load_jsonl, write_jsonl
from .text import clean_text, is_placeholder_only


def prepare(args):
    rows = []
    for message in load_jsonl(
        args.input,
        required=("id", "created_at", "content"),
        repair=False,
    ):
        content = clean_text(message["content"])
        if content and not is_placeholder_only(content):
            rows.append(
                {
                    "id": str(message["id"]),
                    "created_at": message["created_at"],
                    "text": content,
                }
            )
    if len(rows) < 2:
        raise ValueError("Il faut au moins deux messages textuels distincts pour entraîner et évaluer.")

    dedupe = getattr(args, "dedupe", "exact")
    rows, dropped = dedupe_rows(rows, "style", dedupe)
    if len(rows) < 2:
        raise ValueError("Il faut au moins deux messages textuels distincts après déduplication.")

    split_by = getattr(args, "split_by", "time")
    seed = getattr(args, "seed", 42)
    train, validation = split_rows(
        rows, "style", split_by, args.validation_fraction, seed
    )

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
            "split_by": split_by,
            "validation_fraction": args.validation_fraction,
            "seed": seed,
        },
    )
    write_manifest(output, manifest)

    print(f"Dataset : {len(train)} entraînement, {len(validation)} validation -> {output}")
    if dropped:
        print(f"Doublons supprimés : {dropped}")
    print("Relis les fichiers : le masquage automatique ne détecte pas toutes les données privées.")
