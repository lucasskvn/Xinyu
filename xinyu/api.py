"""Minimal Discord HTTP client for message export."""

import json
import math
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from . import __version__

API_ROOT = "https://discord.com/api/v10"
MAX_TRANSIENT_RETRIES = 3


def _error_payload(error):
    """Read an HTTP error's JSON body without hiding the original error."""
    try:
        body = error.read()
    except OSError:
        return {}
    if not body:
        return {}
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


class DiscordAPI:
    def __init__(self, token):
        self.token = token
        self._reset_at: dict[str, float] = {}

    def _observe_rate_limit(self, path, headers):
        try:
            remaining = int(headers.get("X-RateLimit-Remaining", ""))
            delay = float(headers.get("X-RateLimit-Reset-After", ""))
        except (TypeError, ValueError):
            return
        if remaining == 0 and math.isfinite(delay) and delay > 0:
            self._reset_at[path] = time.monotonic() + delay

    def get(self, path, params=None, forbidden_ok=False):
        url = API_ROOT + path + ("?" + urlencode(params) if params else "")
        transient_retries = 0
        while True:
            # Keep the major route ID, but not pagination query parameters.
            deadline = self._reset_at.pop(path, None)
            if deadline is not None:
                delay = deadline - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
            request = Request(
                url,
                headers={
                    "Authorization": self.token,
                    "Accept": "application/json",
                    "User-Agent": f"Xinyu/{__version__} (+https://github.com/lucasskvn/Xinyu)",
                },
            )
            try:
                with urlopen(request, timeout=30) as response:
                    self._observe_rate_limit(path, response.headers)
                    try:
                        return json.load(response)
                    except (UnicodeDecodeError, json.JSONDecodeError) as error:
                        raise RuntimeError(f"Réponse Discord illisible sur {path}") from error
            except HTTPError as error:
                payload = _error_payload(error)
                if error.code == 429:
                    retry_after = payload.get("retry_after")
                    if retry_after is None:
                        retry_after = error.headers.get("Retry-After", 1)
                    try:
                        delay = float(retry_after)
                    except (TypeError, ValueError):
                        delay = 1.0
                    if not math.isfinite(delay):
                        delay = 1.0
                    scope = " (limite globale)" if error.headers.get("X-RateLimit-Global") == "true" else ""
                    print(
                        f"Discord limite les requêtes{scope} : attente de {max(delay, 0.1):.1f} s...",
                        file=sys.stderr, flush=True,
                    )
                    time.sleep(max(delay, 0.1))
                    continue
                if error.code in (403, 404) and forbidden_ok:
                    return None
                if error.code == 401:
                    raise RuntimeError("Jeton Discord invalide ou expiré (HTTP 401).") from error
                if 500 <= error.code < 600 and transient_retries < MAX_TRANSIENT_RETRIES:
                    transient_retries += 1
                    delay = 2 ** transient_retries
                    print(
                        f"Discord indisponible (HTTP {error.code}) : nouvelle tentative dans {delay} s...",
                        file=sys.stderr, flush=True,
                    )
                    time.sleep(delay)
                    continue
                detail = payload.get("message")
                suffix = f" : {detail}" if isinstance(detail, str) and detail else ""
                raise RuntimeError(f"Discord HTTP {error.code} sur {path}{suffix}") from error
            except (URLError, TimeoutError, OSError) as error:
                if transient_retries < MAX_TRANSIENT_RETRIES:
                    transient_retries += 1
                    delay = 2 ** transient_retries
                    print(
                        f"Discord injoignable : nouvelle tentative dans {delay} s...",
                        file=sys.stderr, flush=True,
                    )
                    time.sleep(delay)
                    continue
                reason = getattr(error, "reason", error)
                raise RuntimeError(f"Discord injoignable sur {path} : {reason}") from error


def accessible_channels(api, guild_id):
    channels = api.get(f"/guilds/{guild_id}/channels")
    seen = set()
    for channel in channels:
        if channel["type"] in (0, 5):
            seen.add(channel["id"])
            yield channel["id"]

    print("Recherche des fils actifs...", file=sys.stderr, flush=True)
    active = api.get(f"/guilds/{guild_id}/threads/active", forbidden_ok=True)
    if active:
        for thread in active["threads"]:
            if thread["id"] not in seen:
                seen.add(thread["id"])
                yield thread["id"]

    print("Recherche des fils archivés accessibles...", file=sys.stderr, flush=True)
    for channel in channels:
        if channel["type"] not in (0, 5, 15, 16):
            continue
        print(
            f"Fils archivés : recherche dans le salon {channel['id']}...",
            file=sys.stderr, flush=True,
        )
        for route in (
            "threads/archived/public",
            "threads/archived/private",
            "users/@me/threads/archived/private",
        ):
            before = None
            while True:
                params = {"limit": 100}
                if before is not None:
                    params["before"] = before
                page = api.get(f"/channels/{channel['id']}/{route}", params, forbidden_ok=True)
                if page is None:
                    break
                for thread in page["threads"]:
                    if thread["id"] not in seen:
                        seen.add(thread["id"])
                        yield thread["id"]
                if not page.get("has_more") or not page["threads"]:
                    break
                last = page["threads"][-1]
                next_before = (
                    last["id"]
                    if route.startswith("users/")
                    else last["thread_metadata"]["archive_timestamp"]
                )
                if next_before == before:
                    raise RuntimeError(
                        f"Pagination des fils bloquée sur {channel['id']}/{route}"
                    )
                before = next_before


def iter_guilds(api):
    after = None
    limit = 200
    while True:
        params: dict[str, int | str] = {"limit": limit}
        if after is not None:
            params["after"] = after
        page = api.get("/users/@me/guilds", params)
        for guild in page:
            if after is None or int(guild["id"]) > int(after):
                yield guild
        if len(page) < limit:
            break
        next_after = max((str(guild["id"]) for guild in page), key=int)
        if after is not None and int(next_after) <= int(after):
            raise RuntimeError("Pagination des serveurs bloquée")
        after = next_after


def list_guilds(token):
    return list(iter_guilds(DiscordAPI(token)))
