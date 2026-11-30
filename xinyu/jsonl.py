"""Read and write JSONL, repairing a truncated final line."""

import json
import os
from pathlib import Path
import tempfile


def repair_tail(path, required=()):
    """Finish a valid final line or remove a truncated one."""
    path = Path(path)
    data = path.read_bytes()
    if not data or data.endswith(b"\n"):
        return
    cut = data.rfind(b"\n")
    tail = data[cut + 1:]
    try:
        record = json.loads(tail.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        record = None
    if isinstance(record, dict) and all(key in record for key in required):
        with path.open("ab") as file:
            file.write(b"\n")
        return
    with path.open("r+b") as file:
        file.truncate(cut + 1 if cut >= 0 else 0)


def stream_jsonl(path, required=()):
    """Yield JSONL records one by one, validating required fields and line numbers."""
    path = Path(path)
    with path.open(encoding="utf-8") as file:
        for number, line in enumerate(file, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ValueError(f"{path}:{number} n'est pas du JSON valide") from error
            if not isinstance(record, dict):
                raise ValueError(f"{path}:{number} doit être un objet JSON")
            missing = [key for key in required if key not in record]
            if missing:
                raise ValueError(
                    f"{path}:{number} champs manquants : {', '.join(missing)}"
                )
            yield record


def load_jsonl(path, required=(), repair=True):
    """Load JSONL, validating required fields and line numbers."""
    path = Path(path)
    if repair:
        repair_tail(path, required)
    return list(stream_jsonl(path, required))


def write_jsonl(path, rows):
    """Write JSONL atomically so a partial file is never left behind."""
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as file:
            for row in rows:
                file.write(json.dumps(row, ensure_ascii=False) + "\n")
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def write_json(path, value):
    """Write a JSON document atomically."""
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as file:
            json.dump(value, file, ensure_ascii=False, indent=2)
            file.write("\n")
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
