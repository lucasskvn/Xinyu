"""Export Discord messages by search or history, with resume support."""

import json
import os
from pathlib import Path
import sys
import time

from .api import DiscordAPI, accessible_channels, iter_guilds
from .env import load_dotenv
from .jsonl import load_jsonl, write_json


def _load_resume_records(path, full_history=False):
    records = load_jsonl(path, required=("id", "channel_id"))
    if any((row.get("full_history") is True) != full_history for row in records):
        raise ValueError(
            "--resume : ne mélange pas un export --full-history avec un export filtré par auteur ; "
            "utilise le même mode ou un nouveau fichier."
        )
    return records


def _record(guild_id, message, channel_id, full_history=False):
    record = {
        "id": message["id"],
        "guild_id": str(guild_id),
        "channel_id": str(channel_id),
        "author_id": str(message["author"]["id"]),
        "created_at": message["timestamp"],
        "content": message["content"],
    }
    if full_history:
        record["full_history"] = True
        if message.get("message_reference") is not None:
            record["message_reference"] = message["message_reference"]
    return record


def _export_target(args, api):
    if api is None:
        load_dotenv()
        token = os.environ.get("DISCORD_USER_TOKEN")
        if not token:
            raise ValueError(
                "Définis DISCORD_USER_TOKEN dans xinyu/.env "
                "ou dans l'environnement ; ne le mets jamais en argument ni dans le code."
            )
        api = DiscordAPI(token)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    resume = getattr(args, "resume", False)
    if resume:
        if not output.is_file():
            raise ValueError(f"--resume : {output} n'existe pas ; lance d'abord un export sans --resume.")
    elif output.exists():
        raise FileExistsError(
            f"{output} existe déjà ; utilise --resume pour le compléter ou --output pour un nouveau fichier."
        )
    return api, output


def _history_channels(args, api):
    if getattr(args, "dm", False):
        for channel in api.get("/users/@me/channels"):
            if channel["type"] in (1, 3):
                yield "dm", str(channel["id"])
        return
    if getattr(args, "all_guilds", False):
        guild_ids = (str(guild["id"]) for guild in iter_guilds(api))
    else:
        guild_ids = (str(args.guild_id),)
    for guild_id in guild_ids:
        for channel_id in accessible_channels(api, guild_id):
            yield guild_id, str(channel_id)


def _history_state(output, guild_id, identity, resume, author):
    if guild_id != "dm" and not (guild_id.isascii() and guild_id.isdigit()):
        raise ValueError("Identifiant de serveur Discord invalide")
    path = output.with_name(f"{output.name}.history-{guild_id}.json")
    state = {"output": identity, "authors": {}}
    if resume:
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass  # A missing or damaged cache must not limit the scan.
        else:
            if (isinstance(saved, dict) and saved.get("output") == identity
                    and isinstance(saved.get("authors"), dict)):
                state = saved
    floors = state["authors"].get(author)
    if not isinstance(floors, dict):
        floors = state["authors"][author] = {}
    return path, state, floors


def export_messages(args, api=None):
    api, output = _export_target(args, api)
    resume = getattr(args, "resume", False)
    full_history = getattr(args, "full_history", False)
    records = _load_resume_records(output, full_history) if resume else []
    authors = "tous auteurs confondus" if full_history else "du compte"
    if full_history:
        print(
            "--full-history : n'exporte les messages d'autres personnes qu'avec leur consentement.",
            file=sys.stderr, flush=True,
        )
    seen = {str(record["id"]) for record in records}
    cursors = {}
    for record in records:
        if not full_history and str(record.get("author_id", args.user_id)) != str(args.user_id):
            continue
        guild_id = str(record.get("guild_id", getattr(args, "guild_id", None)))
        key = (guild_id, str(record["channel_id"]))
        message_id = str(record["id"])
        if key not in cursors or int(message_id) < int(cursors[key]):
            cursors[key] = message_id
    count = len(seen)
    added = 0
    channels = 0
    scanned = 0
    pages = 0
    empty_text = 0
    attachment_only = 0
    if resume:
        print(
            f"Reprise : {count} messages déjà présents dans {len(cursors)} salons/fils.",
            file=sys.stderr, flush=True,
        )
    print("Export démarré : recherche des salons et fils accessibles...", file=sys.stderr, flush=True)
    file = output.open("a" if resume else "x", encoding="utf-8")
    try:
        with file:
            stat = os.fstat(file.fileno())
            identity = [stat.st_dev, stat.st_ino]
            states = {}
            for guild_id, channel_id in _history_channels(args, api):
                channels += 1
                print(f"Salon/fil {channels} ({channel_id}) : lecture de l'historique...", file=sys.stderr, flush=True)
                before = cursors.get((guild_id, channel_id))
                oldest = before
                floor = None
                if not full_history:
                    if guild_id not in states:
                        states[guild_id] = _history_state(output, guild_id, identity, resume, str(args.user_id))
                    _, _, floors = states[guild_id]
                    bound = floors.get(channel_id)
                    if before is not None and isinstance(bound, str) and bound.isascii() and bound.isdigit():
                        floor = int(bound)
                complete = False
                read_page = False
                while True:
                    # 'before' is exclusive: reaching the verified floor is enough.
                    if floor is not None and before is not None and int(before) <= floor:
                        break
                    params: dict[str, int | str] = {"limit": 100}
                    if before:
                        params["before"] = before
                    page = api.get(f"/channels/{channel_id}/messages", params, forbidden_ok=True)
                    if page is None:
                        break
                    if not isinstance(page, list):
                        raise RuntimeError(f"Historique Discord illisible dans le salon {channel_id}")
                    if not page:
                        complete = True
                        break
                    read_page = True
                    page = sorted(page, key=lambda message: int(message["id"]), reverse=True)
                    if before is not None and int(page[0]["id"]) >= int(before):
                        raise RuntimeError(f"Pagination de l'historique bloquée dans le salon {channel_id}")
                    for message in page:
                        if not full_history and str(message["author"]["id"]) != str(args.user_id):
                            continue
                        oldest = str(message["id"])
                        if str(message["id"]) in seen:
                            continue
                        seen.add(str(message["id"]))
                        if not message.get("content", "").strip():
                            empty_text += 1
                            if message.get("attachments"):
                                attachment_only += 1
                            continue
                        record = _record(guild_id, message, channel_id, full_history)
                        file.write(json.dumps(record, ensure_ascii=False) + "\n")
                        count += 1
                        added += 1
                    scanned += len(page)
                    pages += 1
                    if pages == 1 or pages % 10 == 0:
                        file.flush()
                        print(
                            f"Progression : examinés={scanned}, conservés={count}, salons/fils={channels}.",
                            file=sys.stderr, flush=True,
                        )
                    before = str(page[-1]["id"])
                file.flush()
                if guild_id in states and complete and read_page and oldest is not None:
                    # A denial/crash is not EOF, and a lone empty page can mean no history access.
                    state_path, state, floors = states[guild_id]
                    if floors.get(channel_id) != oldest:
                        floors[channel_id] = oldest
                        write_json(state_path, state)
                print(
                    f"Salon/fil {channels} terminé : {scanned} messages examinés, {count} conservés, "
                    f"{empty_text} sans texte ignorés {authors} (dont {attachment_only} avec pièce jointe) au total.",
                    file=sys.stderr, flush=True,
                )
    except BaseException:
        print(
            f"Export interrompu ; relance avec --resume pour reprendre {output}.",
            file=sys.stderr, flush=True,
        )
        raise
    print(f"Export : {count} messages textuels dans {channels} salons/fils -> {output}")
    if resume:
        print(f"Reprise : ajouts={added}.", file=sys.stderr, flush=True)
    print(
        f"Messages ignorés {authors} : {empty_text} sans texte, dont {attachment_only} avec pièce jointe.",
        file=sys.stderr, flush=True,
    )


def _search_page(api, guild_id, params):
    for _ in range(30):
        data = api.get(f"/guilds/{guild_id}/messages/search", params)
        if "messages" in data:
            return data
        if data.get("code") != 110000:
            raise RuntimeError(f"Recherche Discord : {data.get('message', data)}")
        retry_after = float(data.get("retry_after") or 0)
        delay = max(retry_after, 0.5)
        print(f"Index de recherche en cours : nouvelle tentative dans {delay:.1f} s...", file=sys.stderr, flush=True)
        time.sleep(delay)
    raise RuntimeError("Recherche Discord indisponible (indexation en cours). Réessaie plus tard ou utilise --method history.")


def _flatten_results(groups):
    for group in groups:
        if isinstance(group, list):
            yield from group
        else:
            yield group


def _oldest_guild_message(api, guild_id, records, user_id):
    """Oldest exported message for the same guild and author, including threads."""
    records = [row for row in records if str(row.get("author_id", user_id)) == str(user_id)]
    if not records:
        return None
    tagged = [record for record in records if "guild_id" in record]
    if tagged:
        message_ids = [
            str(record["id"]) for record in tagged
            if str(record["guild_id"]) == str(guild_id)
        ]
    else:
        guild_channels = {
            str(channel["id"]) for channel in api.get(f"/guilds/{guild_id}/channels")
        }
        message_ids = [
            str(record["id"]) for record in records
            if str(record["channel_id"]) in guild_channels
        ]
    return min(message_ids, key=int) if message_ids else None


def export_search(args, api=None):
    api, output = _export_target(args, api)
    resume = getattr(args, "resume", False)
    records = _load_resume_records(output) if resume else []
    seen = {str(record["id"]) for record in records}
    count = len(seen)
    added = 0
    empty_text = 0
    attachment_only = 0
    pages = 0
    before = None
    from_oldest = resume and getattr(args, "from_oldest", False)
    if resume:
        if from_oldest and seen:
            before = _oldest_guild_message(api, args.guild_id, records, args.user_id)
            if before:
                print(
                    f"Reprise : {count} messages déjà exportés ; recherche avant {before} "
                    f"(plus ancien message de ce serveur).",
                    file=sys.stderr, flush=True,
                )
            else:
                print(
                    f"Reprise : aucun message de ce serveur dans le fichier ; recherche depuis le plus récent.",
                    file=sys.stderr, flush=True,
                )
        else:
            print(
                f"Reprise : {count} messages déjà exportés ; recherche depuis le plus récent.",
                file=sys.stderr, flush=True,
            )
    print("Export par recherche : seuls les messages du compte sont demandés...", file=sys.stderr, flush=True)
    file = output.open("a" if resume else "x", encoding="utf-8")
    try:
        with file:
            while True:
                params = {
                    "author_id": str(args.user_id),
                    "limit": 25,
                    "sort_by": "timestamp",
                    "sort_order": "desc",
                    "include_nsfw": "true",
                }
                if before:
                    params["max_id"] = before
                data = _search_page(api, args.guild_id, params)
                pages += 1
                hits = [
                    message
                    for message in _flatten_results(data.get("messages") or [])
                    if str(message["author"]["id"]) == str(args.user_id)
                ]
                for message in hits:
                    if str(message["id"]) in seen:
                        continue
                    seen.add(str(message["id"]))
                    if not message.get("content", "").strip():
                        empty_text += 1
                        if message.get("attachments"):
                            attachment_only += 1
                        continue
                    record = _record(args.guild_id, message, message["channel_id"])
                    file.write(json.dumps(record, ensure_ascii=False) + "\n")
                    count += 1
                    added += 1
                file.flush()
                print(
                    f"Recherche page {pages} : conservés={count} (ajoutés={added}), "
                    f"sans texte={empty_text}.",
                    file=sys.stderr, flush=True,
                )
                if not hits:
                    break
                next_before = min((message["id"] for message in hits), key=int)
                if before is not None and int(next_before) >= int(before):
                    raise RuntimeError("Pagination de recherche bloquée")
                before = next_before
    except BaseException:
        print(
            f"Export interrompu ; relance avec --resume pour reprendre {output}.",
            file=sys.stderr, flush=True,
        )
        raise
    print(f"Export : {count} messages textuels via recherche -> {output}")
    if resume:
        print(f"Reprise : ajouts={added}.", file=sys.stderr, flush=True)
    print(
        f"Messages du compte ignorés : {empty_text} sans texte, dont {attachment_only} avec pièce jointe.",
        file=sys.stderr, flush=True,
    )



def run_export(args):
    if args.method == "search":
        export_search(args)
    else:
        export_messages(args)
