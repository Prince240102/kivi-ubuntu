"""History in SQLite and settings in JSON, both readable by the user only."""

import json
import os
import sqlite3
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path


def _private_dir(variable, fallback):
    base = os.environ.get(variable) or Path.home() / fallback
    folder = Path(base) / "kivi"
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    return folder


def _fold(text):
    # NFKC gives a Devanagari letter with a nukta the same form however it was typed.
    return unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", text).casefold())


@dataclass(frozen=True)
class Row:
    id: int
    created: float
    text: str
    raw: str
    status: str
    error: str | None
    seconds: float
    audio: str | None


class Store:
    """Used from the main thread only."""

    def __init__(self):
        path = _private_dir("XDG_DATA_HOME", ".local/share") / "history.db"
        # SQLite gives its journal the permissions of the database.
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        path.chmod(0o600)
        self._db = sqlite3.connect(path, isolation_level=None)
        self._db.create_function("matches", 2, lambda needle, text: needle in _fold(text), deterministic=True)
        self._db.execute("PRAGMA secure_delete = ON")
        self._db.execute("""
            CREATE TABLE IF NOT EXISTS takes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created REAL NOT NULL,
                text TEXT NOT NULL,
                raw TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('inserted', 'copied', 'failed')),
                error TEXT,
                seconds REAL NOT NULL,
                audio TEXT)""")

    def add(self, text, raw="", status="inserted", error=None, seconds=0.0, audio=None):
        return self._db.execute(
            "INSERT INTO takes (created, text, raw, status, error, seconds, audio) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (time.time(), text, raw, status, error, seconds, audio)).lastrowid

    def update(self, id, **fields):
        unknown = fields.keys() - Row.__dataclass_fields__.keys()
        if unknown:
            raise TypeError(f"unknown fields: {', '.join(sorted(unknown))}")
        columns = ", ".join(f"{name} = ?" for name in fields)
        self._db.execute(f"UPDATE takes SET {columns} WHERE id = ?", (*fields.values(), id))

    def get(self, id):
        found = self._db.execute("SELECT * FROM takes WHERE id = ?", (id,)).fetchone()
        return Row(*found) if found else None

    def delete(self, id):
        self._delete("WHERE id = ?", (id,))

    def clear(self):
        self._delete("", ())

    def list(self, query="", limit=200, before=None):
        """Newest first; `before` is the id of the oldest row already shown."""
        where, values = [], []
        if before is not None:
            where.append("id < ?")
            values.append(before)
        if needle := _fold(query.strip()):
            where.append("matches(?, text)")
            values.append(needle)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        found = self._db.execute(f"SELECT * FROM takes {clause} ORDER BY id DESC LIMIT ?", (*values, limit))
        return [Row(*values) for values in found]

    def close(self):
        self._db.close()

    def _delete(self, where, values):
        removed = self._db.execute(f"DELETE FROM takes {where} RETURNING audio", values).fetchall()
        for (audio,) in removed:
            if audio:
                Path(audio).unlink(missing_ok=True)


class Settings:
    """Attributes with defaults; call `save` after changing them."""

    _DEFAULTS = {
        "zdr": True,
        "chord": "ctrl+super",
        "microphone": None,
        "autostart": False,
        "sounds": True,
    }

    def __init__(self):
        self._path = _private_dir("XDG_CONFIG_HOME", ".config") / "settings.json"
        try:
            saved = json.loads(self._path.read_bytes())
        except (FileNotFoundError, ValueError):
            saved = {}
        if not isinstance(saved, dict):
            saved = {}
        for name, default in self._DEFAULTS.items():
            value = saved.get(name, default)
            kind = str if default is None else type(default)
            setattr(self, name, value if isinstance(value, kind) else default)

    def save(self):
        values = {name: getattr(self, name) for name in self._DEFAULTS}
        # mkstemp creates the file with mode 0600.
        handle, temporary = tempfile.mkstemp(dir=self._path.parent, prefix=".settings-")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                json.dump(values, file, indent=2)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self._path)
        except BaseException:
            os.unlink(temporary)
            raise
