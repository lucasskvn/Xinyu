"""Xinyu CLI: Discord import/export, contexts, preparation, and guild listing."""

import argparse
import json
import sys

from . import __version__
from .api import list_guilds
from .contexts import build_contexts
from .dataset import format_stats, format_validation, stats_path, validate_path
from .env import load_dotenv, token_from_env
from .export import run_export
from .import_package import run_import
from .pairs import build_offline_pairs
from .prepare import prepare


def _list_guilds(_args):
    for guild in list_guilds(token_from_env()):
        print(f"{guild['id']}  {guild.get('name', '')}")


def _show_stats(args):
    report = stats_path(args.input)
    print(
        json.dumps(report, ensure_ascii=False, indent=2)
        if args.as_json
        else format_stats(report)
    )


def _validate(args):
    report = validate_path(args.input, args.kind, args.strict)
    print(
        json.dumps(report, ensure_ascii=False, indent=2)
        if args.as_json
        else format_validation(report)
    )
    return not report["failed"]


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="xinyu",
        description="Xinyu — export messages from a Discord account and build datasets.",
    )
    parser.add_argument("--version", action="version", version=f"Xinyu {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    importer = sub.add_parser("import", help="Importer un package de données Discord hors ligne")
    importer.add_argument("--input", required=True, help="Archive ZIP Discord ou dossier extrait")
    importer.add_argument("--output", default="data/messages.jsonl", help="Fichier JSONL de sortie")
    importer.add_argument("--author-id", help="ID du compte si account/user.json ne le fournit pas")
    importer.add_argument("--resume", action="store_true", help="Ajouter les nouveaux messages sans doublons")
    importer.set_defaults(action=run_import)

    exporter = sub.add_parser("export", help="Export messages from an account")
    scope = exporter.add_mutually_exclusive_group(required=True)
    scope.add_argument("--guild-id", help="exporter un seul serveur")
    scope.add_argument("--dm", action="store_true", help="exporter les messages privés et de groupe")
    scope.add_argument("--all-guilds", action="store_true", help="exporter tous les serveurs du compte")
    exporter.add_argument("--user-id", required=True)
    exporter.add_argument("--output", default="data/messages.jsonl")
    exporter.add_argument(
        "--method", choices=("search", "history"),
        help="search: filter by author via Discord search (fast); history: scan the full history (exhaustive but slow)",
    )
    exporter.add_argument("--resume", action="store_true", help="extend an existing export")
    exporter.add_argument(
        "--full-history", action="store_true",
        help="conserver le texte de tous les auteurs et les références de messages (mode history)",
    )
    exporter.add_argument(
        "--from-oldest", action="store_true",
        help="with --resume in search mode: complete history older than the oldest known message in this guild",
    )
    exporter.set_defaults(action=run_export)

    preparation = sub.add_parser("prepare", help="Clean and split an export into a style dataset")
    preparation.add_argument("--input", default="data/messages.jsonl")
    preparation.add_argument("--output", default="data/dataset")
    preparation.add_argument("--validation-fraction", type=float, default=0.1)
    preparation.add_argument("--dedupe", choices=("exact", "none"), default="exact")
    preparation.add_argument("--split-by", choices=("time", "hash"), default="time")
    preparation.add_argument("--seed", type=int, default=42)
    preparation.add_argument("--profile", choices=("strict", "loose"), default="strict",
                             help="Filtrage du texte après masquage")
    preparation.add_argument("--max-repeats", type=int,
                             help="Plafond d’occurrences par texte normalisé (remplace la déduplication)")
    preparation.set_defaults(action=prepare)

    contexts = sub.add_parser("contexts", help="Build context -> reply pairs")
    contexts.add_argument("--messages", default="data/messages.jsonl")
    contexts.add_argument("--output", default="data/replies")
    contexts.add_argument("--user-id", required=True)
    contexts.add_argument("--limit", type=int, default=1500)
    contexts.add_argument("--seed", type=int, default=42)
    contexts.add_argument("--window-minutes", type=int, default=10)
    contexts.add_argument("--max-context", type=int, default=4)
    contexts.add_argument("--min-reply-chars", type=int, default=0)
    contexts.add_argument("--max-reply-chars", type=int, default=0)
    contexts.add_argument("--max-line-chars", type=int, default=200)
    contexts.add_argument("--max-context-chars", type=int, default=0)
    contexts.add_argument("--min-context-messages", type=int, default=1)
    contexts.add_argument("--dedupe", choices=("exact", "none"), default="exact")
    contexts.add_argument(
        "--split-by",
        choices=("conversation", "channel", "time", "hash"),
        default="conversation",
    )
    contexts.add_argument("--validation-fraction", type=float, default=0.1)
    contexts.add_argument("--references-only", action="store_true")
    contexts.add_argument("--resume", action="store_true")
    contexts.set_defaults(action=build_contexts)

    pairs = sub.add_parser("pairs", help="Construire des paires contexte → réponse sans réseau")
    pairs.add_argument("--messages", default="data/messages.jsonl", help="Historique JSONL multi-auteur")
    pairs.add_argument("--output", default="data/replies", help="Dossier des paires et des splits")
    pairs.add_argument("--author-id", "--user-id", required=True, help="Identifiant de l'auteur cible")
    pairs.add_argument("--window-minutes", type=int, default=10, help="Fenêtre de contexte avant la réponse")
    pairs.add_argument("--max-context", type=int, default=4, help="Nombre maximum de messages avant groupement")
    pairs.add_argument("--seed", type=int, default=42)
    pairs.add_argument("--dedupe", choices=("exact", "none"), default="exact")
    pairs.add_argument(
        "--split-by", choices=("conversation", "channel", "time", "hash"), default="conversation",
        help="Unité de séparation (par défaut, conversation : nouvelle après une pause hors fenêtre)",
    )
    pairs.add_argument("--validation-fraction", type=float, default=0.1)
    pairs.set_defaults(action=build_offline_pairs)

    stats = sub.add_parser("stats", help="Show statistics for an export or dataset")
    stats.add_argument("--input", default="data/messages.jsonl")
    stats.add_argument("--json", action="store_true", dest="as_json")
    stats.set_defaults(action=_show_stats)

    validate = sub.add_parser("validate", help="Validate an export or dataset split")
    validate.add_argument("--input", default="data/replies")
    validate.add_argument(
        "--kind", choices=("auto", "messages", "style", "pairs"), default="auto"
    )
    validate.add_argument("--strict", action="store_true")
    validate.add_argument("--json", action="store_true", dest="as_json")
    validate.set_defaults(action=_validate)

    guilds = sub.add_parser("guilds", help="List the account's guilds")
    guilds.set_defaults(action=_list_guilds)

    args = parser.parse_args(argv)
    if args.command == "prepare" and args.max_repeats is not None and args.max_repeats < 1:
        parser.error("--max-repeats doit être supérieur à zéro")
    if args.command == "export":
        history_only = args.dm or args.all_guilds
        args.method = args.method or ("history" if history_only or args.full_history else "search")
        if args.full_history and args.method != "history":
            parser.error("--full-history nécessite --method history")
        if history_only and args.method != "history":
            parser.error("--dm et --all-guilds nécessitent --method history")
        if args.from_oldest and (not args.resume or args.method != "search"):
            parser.error("--from-oldest nécessite --resume et --method search")
        if not args.user_id.isdigit() or (args.guild_id is not None and not args.guild_id.isdigit()):
            parser.error("--guild-id et --user-id doivent être des identifiants numériques Discord")
    if args.command == "contexts" and not args.user_id.isdigit():
        parser.error("--user-id doit être un identifiant numérique Discord")
    if args.command == "pairs":
        if not (args.author_id.isascii() and args.author_id.isdecimal()):
            parser.error("--author-id doit être un identifiant numérique Discord")
        if args.window_minutes < 0 or args.max_context < 1:
            parser.error("--window-minutes doit être positif ou nul et --max-context doit être supérieur à zéro")
    if args.command in ("prepare", "contexts", "pairs") and not 0 < args.validation_fraction < 1:
        parser.error("--validation-fraction doit être compris entre 0 et 1")
    if args.command == "contexts" and (
        args.limit < 1
        or args.window_minutes < 0
        or args.max_context < 1
        or args.min_reply_chars < 0
        or args.max_reply_chars < 0
        or args.max_line_chars < 1
        or args.max_context_chars < 0
        or args.min_context_messages < 1
    ):
        parser.error("Paramètres de contextes invalides")
    try:
        if args.command not in ("import", "pairs"):
            load_dotenv()
        result = args.action(args)
        if result is False:
            sys.exit(1)
    except (ValueError, FileExistsError, RuntimeError, OSError) as error:
        print(f"Erreur : {error}", file=sys.stderr)
        sys.exit(1)
