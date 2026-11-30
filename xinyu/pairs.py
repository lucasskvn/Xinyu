"""Build context/reply pairs from a local, multi-author JSONL export."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile

from .contexts import usable, write_pairs
from .jsonl import stream_jsonl, write_jsonl
from .text import clean_text, is_placeholder_only


@dataclass(slots=True)
class Message:
    id: str
    author: str
    time: datetime
    text: str
    reference: str | None


def _identifier(value):
    if isinstance(value, str) and value.strip():
        return value.strip()
    if type(value) is int:
        return str(value)
    return None


def _timestamp(value):
    if not isinstance(value, str):
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        time = datetime.fromisoformat(value)
        if time.tzinfo is None:
            return time.replace(tzinfo=timezone.utc)
        return time.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _sort_key(message):
    # Discord snowflakes encode order even when timestamp precision ties.
    id_ = message.id
    if id_.isascii() and id_.isdecimal():
        numeric = id_.lstrip("0") or "0"
        return message.time, len(numeric), numeric, id_
    return message.time, 0, id_, id_


def _spill_messages(path, directory):
    """Stream the export and spill compact messages into per-channel files.

    Only the current line lives in memory, whatever the export size. Channels may
    interleave freely in the export: each channel gets its own spill file, so a
    later block of the same channel is simply appended. Duplicate message ids are
    left in the spill and dropped again when the channel is loaded.
    """
    channels = {}
    handles = {}

    def handle_for(channel):
        file = handles.get(channel)
        if file is None:
            if len(handles) >= 128:
                for open_file in handles.values():
                    open_file.close()
                handles.clear()
            name = channels.get(channel)
            if name is None:
                name = f"{len(channels)}.jsonl"
                channels[channel] = name
            file = (directory / name).open("a", encoding="utf-8")
            handles[channel] = file
        return file

    try:
        for row in stream_jsonl(
            path, required=("id", "channel_id", "created_at", "content")
        ):
            id_ = _identifier(row["id"])
            author = _identifier(row.get("author_id"))
            channel = _identifier(row["channel_id"])
            time = _timestamp(row["created_at"])
            content = row["content"]
            if id_ is None or author is None or channel is None or time is None:
                continue
            if not isinstance(content, str):
                continue
            if row.get("author_bot") or row.get("type", 0) not in (0, 19):
                continue
            text = clean_text(content)
            if not text:
                continue
            reference = None
            metadata = row.get("message_reference")
            if isinstance(metadata, dict):
                reference_channel = metadata.get("channel_id")
                if reference_channel is None or _identifier(reference_channel) == channel:
                    reference = _identifier(metadata.get("message_id"))
            handle_for(channel).write(
                json.dumps(
                    [id_, author, time.isoformat(), text, reference],
                    ensure_ascii=False,
                )
                + "\n"
            )
    finally:
        for open_file in handles.values():
            open_file.close()
    return channels


def _load_channel(directory, name):
    """Load one channel's spilled messages, dropping duplicate ids in file order."""
    messages = []
    seen = set()
    with (directory / name).open(encoding="utf-8") as file:
        for line in file:
            if not line.strip():
                continue
            id_, author, time, text, reference = json.loads(line)
            if id_ in seen:
                continue
            seen.add(id_)
            messages.append(
                Message(id_, author, datetime.fromisoformat(time), text, reference)
            )
    return messages


def _context(messages, indices, target):
    authors, turns = [], []
    previous = -2
    for index in indices:
        message = messages[index]
        text = " ".join(message.text.splitlines())
        if authors and index == previous + 1 and authors[-1] == message.author:
            turns[-1].append(text)
        else:
            authors.append(message.author)
            turns.append([text])
        previous = index
    if not any(author != target for author in authors):
        return None
    return "\n".join(
        f"{'Moi' if author == target else 'Ami'} : {' '.join(turn)}"
        for author, turn in zip(authors, turns)
    )


def _channel_pairs(channel, messages, target, window, max_context):
    messages.sort(key=_sort_key)
    positions = {message.id: index for index, message in enumerate(messages)}
    oldest = session = start = 0
    while start < len(messages):
        first = messages[start]
        if start and first.time - messages[start - 1].time > window:
            oldest = session = start
        end = start + 1
        while (end < len(messages) and messages[end].author == first.author
               and messages[end].time - messages[end - 1].time <= window):
            end += 1
        if first.author == target:
            while oldest < start and first.time - messages[oldest].time > window:
                oldest += 1
            recent = max(oldest, start - max_context)
            indices = list(range(recent, start))
            # A local reply reference can take one slot, but cannot cross the window.
            for index in range(start, end):
                reference = positions.get(messages[index].reference, -1)
                if oldest <= reference < start and messages[reference].author != target:
                    if reference < recent:
                        indices = [reference] + indices[1:]
                    break
            reply = "\n".join(message.text for message in messages[start:end])
            if usable(reply) and not is_placeholder_only(reply):
                context = _context(messages, indices, target)
                if context:
                    yield {
                        "id": first.id,
                        "channel_id": channel,
                        "conversation": f"{channel}:{messages[session].id}",
                        "created_at": first.time.isoformat(),
                        "context": context,
                        "reply": reply,
                    }
        start = end


def build_offline_pairs(args):
    output = Path(args.output)
    for name in ("pairs.jsonl", "train.jsonl", "validation.jsonl", "manifest.json"):
        path = output / name
        if path.exists() or path.is_symlink():
            raise FileExistsError(f"{path} existe déjà ; utilise un autre --output.")
    try:
        window = timedelta(minutes=args.window_minutes)
    except OverflowError as error:
        raise ValueError("--window-minutes est trop grand.") from error
    rows = []
    with tempfile.TemporaryDirectory(prefix="xinyu-pairs-") as spill:
        spill_path = Path(spill)
        channels = _spill_messages(args.messages, spill_path)
        for channel in sorted(channels):
            messages = _load_channel(spill_path, channels[channel])
            rows.extend(
                _channel_pairs(channel, messages, args.author_id, window, args.max_context)
            )
    if len(rows) < 2:
        raise ValueError("Pas assez de paires : il faut au moins deux réponses avec un contexte d’un autre auteur.")
    try:
        write_pairs(
            rows, output, args.seed, split_by=args.split_by,
            validation_fraction=args.validation_fraction, dedupe=args.dedupe,
            source=args.messages,
            options={"mode": "offline", "author_id": args.author_id,
                     "window_minutes": args.window_minutes, "max_context": args.max_context},
        )
    except UnicodeError:
        raise
    except ValueError as error:
        raise ValueError(
            "Impossible de séparer les paires : il faut au moins deux paires après déduplication "
            "et deux groupes pour --split-by conversation ou channel. "
            "Avec un seul groupe, utilise --split-by hash si le chevauchement des contextes est acceptable."
        ) from error
    write_jsonl(output / "pairs.jsonl", rows)
    print("Relis les fichiers : le masquage automatique ne détecte pas toutes les données privées.")
