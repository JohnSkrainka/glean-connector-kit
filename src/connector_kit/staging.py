"""A SQLite staging table between the source and Glean.

A bulk upload replaces the whole index, so nothing is uploaded until the crawl has finished and
passed these checks. Using a file rather than a list also keeps memory flat on large crawls.
"""

from __future__ import annotations

import pickle
import sqlite3
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType

from connector_kit.models import Document, Identities

SCHEMA = """
CREATE TABLE documents (
    object_type TEXT NOT NULL,
    id          TEXT NOT NULL COLLATE NOCASE,  -- Glean document IDs are case insensitive
    title       TEXT NOT NULL,
    url         TEXT NOT NULL,
    is_public   INTEGER NOT NULL,
    payload     BLOB NOT NULL,
    PRIMARY KEY (object_type, id)
);
CREATE TABLE grants (
    object_type TEXT NOT NULL, id TEXT NOT NULL COLLATE NOCASE,
    kind TEXT NOT NULL, principal TEXT NOT NULL
);
CREATE TABLE principals (kind TEXT NOT NULL, principal TEXT NOT NULL, PRIMARY KEY (kind, principal));
CREATE TABLE members (group_name TEXT NOT NULL, user_id TEXT NOT NULL);
"""  # noqa: E501


@dataclass(frozen=True)
class Check:
    name: str
    blocking: bool
    sql: str  # returns one row per offending value


CHECKS = (
    Check("missing_title", False, "SELECT id FROM documents WHERE trim(title) = ''"),
    Check("missing_url", True, "SELECT id FROM documents WHERE trim(url) = ''"),
    Check("id_too_long", True, "SELECT id FROM documents WHERE length(id) > 200"),
    Check(
        "visible_to_nobody",
        False,
        """SELECT d.id FROM documents d
           LEFT JOIN grants g ON g.object_type = d.object_type AND g.id = d.id
           WHERE d.is_public = 0 AND g.id IS NULL""",
    ),
    Check(
        # A grant to a principal Glean has never heard of silently matches no one.
        "unknown_principal",
        True,
        """SELECT DISTINCT g.kind || ':' || g.principal FROM grants g
           LEFT JOIN principals p ON p.kind = g.kind AND p.principal = g.principal
           WHERE p.principal IS NULL""",
    ),
    Check(
        "unknown_group_member",
        True,
        """SELECT DISTINCT m.group_name || ':' || m.user_id FROM members m
           LEFT JOIN principals p ON p.kind = 'user' AND p.principal = m.user_id
           WHERE p.principal IS NULL""",
    ),
)


@dataclass(frozen=True)
class CheckResult:
    name: str
    blocking: bool
    count: int
    examples: tuple[str, ...]


class Staging:
    def __init__(self) -> None:
        self._dir = tempfile.TemporaryDirectory(prefix="connector-staging-")
        self._db = sqlite3.connect(Path(self._dir.name) / "staging.db")
        self._db.executescript(SCHEMA)

    def __enter__(self) -> Staging:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._db.close()
        self._dir.cleanup()

    def add_identities(self, identities: Identities) -> None:
        self._db.executemany(
            "INSERT OR IGNORE INTO principals VALUES ('user', ?)",
            [(u.id,) for u in identities.users],
        )
        self._db.executemany(
            "INSERT OR IGNORE INTO principals VALUES ('group', ?)",
            [(g,) for g in identities.groups],
        )
        self._db.executemany(
            "INSERT INTO members VALUES (?, ?)",
            [(group, user) for group, users in identities.groups.items() for user in users],
        )

    def add(self, doc: Document) -> None:
        """Insert or replace. Cursor paging can return a record twice if data shifts mid-crawl."""
        key = (doc.ref.object_type, doc.ref.id)
        self._db.execute("DELETE FROM grants WHERE object_type = ? AND id = ?", key)
        self._db.execute(
            "INSERT OR REPLACE INTO documents VALUES (?, ?, ?, ?, ?, ?)",
            (*key, doc.title, doc.url, int(doc.permissions.public), pickle.dumps(doc)),
        )
        grants = [("user", u) for u in doc.permissions.users]
        grants += [("group", g) for g in doc.permissions.groups]
        self._db.executemany("INSERT INTO grants VALUES (?, ?, ?, ?)", [(*key, *g) for g in grants])

    def count(self) -> int:
        row = self._db.execute("SELECT count(*) FROM documents").fetchone()
        return int(row[0])

    def check(self) -> list[CheckResult]:
        results = []
        for check in CHECKS:
            rows = [str(r[0]) for r in self._db.execute(check.sql)]
            results.append(CheckResult(check.name, check.blocking, len(rows), tuple(rows[:5])))
        return results

    def documents(self) -> Iterator[Document]:
        for (payload,) in self._db.execute(
            "SELECT payload FROM documents ORDER BY object_type, id"
        ):
            # Safe: this process wrote the file, in a private temporary directory.
            yield pickle.loads(payload)  # noqa: S301
