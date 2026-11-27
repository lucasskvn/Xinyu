"""Import the account's own messages from an official Discord data package."""

from contextlib import contextmanager
import csv
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
from zipfile import BadZipFile, ZipFile
import zlib

from .jsonl import load_jsonl, write_jsonl

FIELDS = ("id", "guild_id", "channel_id", "author_id", "created_at", "content")
MESSAGE_FILES = {"messages.csv", "messages.json"}
CHANNEL_FILES = MESSAGE_FILES | {"channel.json"}
UNKNOWN = "import"


def _id(value):
    if isinstance(value, (str, int)) and re.fullmatch(r"[0-9]+", str(value)):
        return str(value)
    return None


def _directory_files(source):
    def fail(error):
        raise error

    for directory, _, files in os.walk(source, onerror=fail, followlinks=False):
        for name in files:
            path = Path(directory) / name
            if not path.is_symlink() and path.is_file():
                yield path.relative_to(source).parts, path


def _zip_files(archive):
    for entry in archive.infolist():
        parts = tuple(entry.filename.rstrip("/").split("/"))
        if any(part in ("", ".", "..") or "\\" in part or ":" in part for part in parts):
            raise ValueError("L'archive ZIP contient un chemin non sûr.")
        if not entry.is_dir():
            yield parts, entry


@contextmanager
def _package(source):
    if source.is_dir():
        yield _directory_files(source), lambda path: path.open("rb")
    else:
        try:
            with ZipFile(source) as archive:
                yield _zip_files(archive), archive.open
        except (BadZipFile, NotImplementedError, RuntimeError, zlib.error) as error:
            raise ValueError("Archive ZIP illisible ou non prise en charge.") from error


def _find_layout(files):
    relevant = {}
    messages = []
    for parts, member in files:
        key = tuple(part.casefold() for part in parts)
        is_message = False
        if len(key) >= 3 and key[-3] == "messages" and key[-1] in CHANNEL_FILES:
            is_message = key[-1] in MESSAGE_FILES
        elif key[-2:] not in (("messages", "index.json"), ("account", "user.json")):
            continue
        if key in relevant:
            raise ValueError(f"Fichier ambigu dans le package : {'/'.join(key)}")
        relevant[key] = member
        if is_message:
            messages.append(key)
    if not messages:
        raise ValueError("Aucun fichier messages.csv ou messages.json trouvé dans le dossier Messages.")
    roots = {key[:-3] for key in messages}
    if len(roots) != 1:
        raise ValueError("Plusieurs dossiers Messages trouvés ; indique un seul package Discord.")
    return relevant, sorted(messages), roots.pop()


def _metadata(files, key, open_member):
    member = files.get(key)
    if member is None:
        return {}
    try:
        with open_member(member) as raw, io.TextIOWrapper(raw, encoding="utf-8-sig") as stream:
            data = json.load(stream)
        if isinstance(data, dict):
            return data
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Métadonnées JSON invalides : {'/'.join(key)}") from error
    raise ValueError(f"Objet JSON attendu : {'/'.join(key)}")


def _guild_id(metadata):
    if not isinstance(metadata, dict):
        return None
    guild = metadata.get("guild")
    return _id(metadata.get("guild_id")) or _id(guild.get("id") if isinstance(guild, dict) else guild)


def _channel_ids(metadata, index, folder):
    match = re.fullmatch(r"c?([0-9]+)", folder)
    channel_id = (
        _id(metadata.get("id")) or _id(metadata.get("channel_id"))
        or (match.group(1) if match else UNKNOWN)
    )
    # In official packages the index usually maps IDs to display labels, not guild IDs.
    guild_id = _guild_id(metadata) or _guild_id(index.get(channel_id)) or UNKNOWN
    return guild_id, channel_id


def _message_rows(stream, filename):
    if filename == "messages.csv":
        rows = csv.DictReader(stream, strict=True)
        fields = [field.strip().casefold() for field in rows.fieldnames or ()]
        if not {"id", "timestamp", "contents"} <= set(fields) or len(fields) != len(set(fields)):
            raise ValueError("En-tête CSV invalide : ID, Timestamp et Contents attendus.")
        yield from rows
    else:
        rows = json.load(stream)
        if not isinstance(rows, list):
            raise ValueError("Liste JSON de messages attendue.")
        yield from rows


def _record(row, guild_id, channel_id, author_id):
    if not isinstance(row, dict) or None in row:
        raise ValueError("Enregistrement de message invalide.")
    fields = {key.strip().casefold(): value for key, value in row.items()}
    message_id = _id(fields.get("id"))
    timestamp = fields.get("timestamp")
    content = fields.get("contents", fields.get("content"))
    if not message_id or not isinstance(timestamp, str) or not isinstance(content, str):
        raise ValueError("Message sans ID, Timestamp ou Contents valide.")
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    try:
        stamp = datetime.fromisoformat(timestamp.strip().replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        created_at = stamp.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError) as error:
        raise ValueError("Horodatage de message invalide.") from error
    return dict(zip(FIELDS, (message_id, guild_id, channel_id, author_id, created_at, content)))


def _records(files, messages, root, open_member, author_id):
    index = _metadata(files, root + ("messages", "index.json"), open_member)
    for key in messages:
        metadata = _metadata(files, key[:-1] + ("channel.json",), open_member)
        guild_id, channel_id = _channel_ids(metadata, index, key[-2])
        try:
            with open_member(files[key]) as raw, io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as stream:
                for number, row in enumerate(_message_rows(stream, key[-1]), 1):
                    try:
                        yield _record(row, guild_id, channel_id, author_id)
                    except ValueError as error:
                        raise ValueError(f"Enregistrement {number} : {error}") from error
        except (UnicodeError, csv.Error, json.JSONDecodeError) as error:
            raise ValueError(f"Fichier de messages illisible : {'/'.join(key)}") from error
        except ValueError as error:
            raise ValueError(f"{'/'.join(key)} : {error}") from error


def _resume_rows(output, author_id):
    if not output.is_file() or output.is_symlink():
        raise ValueError("--resume exige un fichier d'export existant (pas un lien symbolique).")
    seen = {}
    try:
        rows = load_jsonl(output, required=FIELDS, repair=False)
    except UnicodeError as error:
        raise ValueError("Le fichier de reprise n'est pas encodé en UTF-8.") from error
    for row in rows:
        if _id(row["author_id"]) != author_id:
            raise ValueError("--resume : le fichier contient des messages d'un autre auteur.")
        message_id = _id(row["id"])
        if not message_id or message_id in seen:
            raise ValueError("--resume : identifiants invalides ou en double dans le fichier existant.")
        if any(not isinstance(row[key], str) for key in ("guild_id", "channel_id", "created_at", "content")):
            raise ValueError("--resume : format invalide dans le fichier existant.")
        seen[message_id] = (row["guild_id"], row["channel_id"])
    return rows, seen


def run_import(args):
    """Read the package locally and replace the output only after a successful import."""
    source, output = Path(args.input), Path(args.output)
    if not args.resume and (output.exists() or output.is_symlink()):
        raise FileExistsError(f"{output} existe déjà ; utilise --resume ou choisis un autre fichier.")
    requested_author = _id(args.author_id)
    if args.author_id is not None and not requested_author:
        raise ValueError("--author-id doit être un identifiant numérique Discord.")
    if not (source.is_file() or source.is_dir()):
        raise ValueError(f"Package Discord introuvable : {source}")

    with _package(source) as (members, open_member):
        files, messages, root = _find_layout(members)
        account = _metadata(files, root + ("account", "user.json"), open_member)
        account_id = _id(account.get("id"))
        if account_id and requested_author and account_id != requested_author:
            raise ValueError("--author-id ne correspond pas au compte du package Discord.")
        author_id = account_id or requested_author
        if not author_id:
            raise ValueError("Identifiant du compte absent de account/user.json ; indique --author-id.")
        rows, seen = _resume_rows(output, author_id) if args.resume else ([], {})
        added = 0

        def merged():
            nonlocal added
            yield from rows
            for row in _records(files, messages, root, open_member, author_id):
                if not row["content"].strip():
                    continue
                message_id = row["id"]
                scope = (row["guild_id"], row["channel_id"])
                if message_id in seen:
                    previous = seen[message_id]
                    if any(a != b and UNKNOWN not in (a, b) for a, b in zip(previous, scope)):
                        raise ValueError(f"Message {message_id} : salons ou serveurs incompatibles.")
                    seen[message_id] = tuple(b if a == UNKNOWN else a for a, b in zip(previous, scope))
                    continue
                seen[message_id] = scope
                added += 1
                yield row

        output.parent.mkdir(parents=True, exist_ok=True)
        write_jsonl(output, merged())
    print(f"Import : {added} message(s) textuel(s) ajouté(s) -> {output}")
