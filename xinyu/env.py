"""Load the scraper's .env file."""

import os
from pathlib import Path
import re

ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
ENV_CANDIDATES = (
    Path(__file__).resolve().parent / ".env",
    Path.cwd() / ".env",
    Path(__file__).resolve().parent.parent / ".env",
)


def load_dotenv(path=None):
    if path is None:
        path = next((candidate for candidate in ENV_CANDIDATES if candidate.is_file()), None)
        if path is None:
            return
    path = Path(path)
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not ENV_KEY.fullmatch(key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(key, value)


def token_from_env():
    load_dotenv()
    token = os.environ.get("DISCORD_USER_TOKEN")
    if not token:
        raise ValueError(
            "Définis DISCORD_USER_TOKEN dans xinyu/.env (ou dans l'environnement). "
            "Ne le mets jamais en argument ni dans le code."
        )
    return token
