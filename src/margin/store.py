"""margin's state: one SQLite file. What was synced, which comments arrived, which were delivered.

Nothing here is a second copy of the documents. `doc` keeps, per file, the text both sides had at the
last sync, which is exactly what is needed to tell "only the repo changed" from "both changed".
"""
from __future__ import annotations

import contextlib
import fcntl
import sqlite3
import threading
import time
import zlib
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS doc (
  repo TEXT NOT NULL, path TEXT NOT NULL,          -- path relative to the repo, '' for the repo root
  doc_id TEXT NOT NULL, collection_id TEXT NOT NULL,
  base_repo TEXT,                                  -- the repo file's text at the last sync
  base_outline TEXT,                               -- Outline's text right after the last sync
  status TEXT NOT NULL DEFAULT 'ok',               -- ok | conflict | cannot-patch | missing-file
  detail TEXT, synced_at REAL,
  outline_updated_at TEXT,                         -- the document's updatedAt right after margin wrote it
  text_len INTEGER,                                -- characters margin would publish, as of its last pass
  PRIMARY KEY (repo, path)
);
CREATE UNIQUE INDEX IF NOT EXISTS doc_by_id ON doc(doc_id);
-- which documents there are, without their texts: SQLite walks through a row's long texts to reach a column behind
-- them, so a list of names read the whole file
CREATE INDEX IF NOT EXISTS doc_names ON doc(repo, path, status, doc_id);
CREATE TABLE IF NOT EXISTS comment (
  id TEXT PRIMARY KEY, document_id TEXT NOT NULL, parent_id TEXT,
  author_id TEXT, author TEXT, text TEXT, anchor TEXT,
  created_at TEXT NOT NULL, received_at REAL NOT NULL,
  mentions_agent INTEGER NOT NULL DEFAULT 0,
  route TEXT,                                      -- NULL when the document is not one margin syncs
  via TEXT NOT NULL,                               -- webhook | poll | folder
  delivered_at REAL, batch_id TEXT,
  resolved_at TEXT,                                -- when the thread was resolved, if it was
  anchor_before TEXT,                              -- the words before the passage in its paragraph
  anchor_lost INTEGER NOT NULL DEFAULT 0           -- 1 when its passage has no mark left in the text
);
CREATE INDEX IF NOT EXISTS comment_pending ON comment(route) WHERE delivered_at IS NULL;
CREATE TABLE IF NOT EXISTS place (                 -- where a comment sits in its file (margin.places)
  comment_id TEXT PRIMARY KEY,
  start INTEGER, stop INTEGER,                     -- offsets in the text kv `placed:<document>` names, NULL: not sure
  words TEXT NOT NULL, before TEXT, after TEXT     -- the passage and its neighbours when it was last sure
);
CREATE TABLE IF NOT EXISTS page_text (             -- the last texts of a page that stands in a folder
  document_id TEXT NOT NULL, sha TEXT NOT NULL, text BLOB NOT NULL, at REAL NOT NULL,
  PRIMARY KEY (document_id, sha)
);
CREATE TABLE IF NOT EXISTS outgoing (              -- what a person wrote in a folder, and whether Outline has it
  id TEXT PRIMARY KEY, kind TEXT NOT NULL,         -- new | finish | reopen
  comment_id TEXT NOT NULL, document_id TEXT NOT NULL, folder TEXT NOT NULL,
  raw TEXT NOT NULL, at REAL NOT NULL,             -- the file as it was written
  tries INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0, error TEXT, done_at REAL
);
CREATE INDEX IF NOT EXISTS outgoing_unsent ON outgoing(at) WHERE done_at IS NULL;
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
"""


class _Locked:
    """The connection's execute family, each call under the store's lock."""

    def __init__(self, db, lock):
        self._d, self._l = db, lock

    def execute(self, *a):
        with self._l:
            return _Rows(self._d.execute(*a))

    def executemany(self, *a):
        with self._l:
            return self._d.executemany(*a)

    def executescript(self, *a):
        with self._l:
            return self._d.executescript(*a)


class _Rows:
    """A finished cursor: rows fetched while the lock was held."""

    def __init__(self, cur):
        self.rowcount = cur.rowcount
        self._rows = cur.fetchall() if cur.description else []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        # One connection shared by the webhook thread and the main loop, so every statement
        # goes through one lock.
        self._db = sqlite3.connect(str(path), isolation_level=None, timeout=30,
                                   check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.db = _Locked(self._db, self.lock)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        # a store made before a column existed gains it
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(comment)").fetchall()}
        for col, kind in (("resolved_at", "TEXT"), ("anchor_before", "TEXT"),
                          ("anchor_lost", "INTEGER NOT NULL DEFAULT 0")):
            if col not in cols:
                self.db.execute(f"ALTER TABLE comment ADD COLUMN {col} {kind}")
        doc_cols = {r["name"] for r in self.db.execute("PRAGMA table_info(doc)").fetchall()}
        for col, kind in (("outline_updated_at", "TEXT"), ("text_len", "INTEGER")):
            if col not in doc_cols:
                self.db.execute(f"ALTER TABLE doc ADD COLUMN {col} {kind}")
        # margin no longer subscribes to documents.update, so the marks that event left are read by nothing
        self.db.execute("DELETE FROM kv WHERE k >= 'dirty:' AND k < 'dirty;'")

    # ---- docs
    def doc(self, repo: str, path: str):
        return self.db.execute("SELECT * FROM doc WHERE repo=? AND path=?", (repo, path)).fetchone()

    def doc_id(self, repo: str, path: str) -> str | None:
        """The id of the document a path has in Outline now, or None. It reads no text, because a pass asks this for
        every link of every page."""
        r = self.db.execute("SELECT doc_id FROM doc WHERE repo=? AND path=? "
                            "AND status NOT IN ('missing-file', 'deleted-in-outline')", (repo, path)).fetchone()
        return r["doc_id"] if r else None

    def doc_by_id(self, doc_id: str):
        return self.db.execute("SELECT * FROM doc WHERE doc_id=?", (doc_id,)).fetchone()

    def docs(self, repo: str | None = None):
        if repo:
            return self.db.execute("SELECT * FROM doc WHERE repo=? ORDER BY path", (repo,)).fetchall()
        return self.db.execute("SELECT * FROM doc ORDER BY repo, path").fetchall()

    def save_doc(self, repo, path, doc_id, collection_id, base_repo, base_outline,
                 status="ok", detail=None, updated_at=None):
        """The baselines after a sync. `updated_at` is the document's updatedAt as Outline gave it
        right after margin's own write, so a later write by anyone shows as a different value."""
        self.db.execute(
            "INSERT INTO doc(repo,path,doc_id,collection_id,base_repo,base_outline,status,detail,"
            "synced_at,outline_updated_at) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(repo,path) DO UPDATE SET "
            "doc_id=excluded.doc_id, collection_id=excluded.collection_id, "
            "base_repo=excluded.base_repo, base_outline=excluded.base_outline, "
            "status=excluded.status, detail=excluded.detail, synced_at=excluded.synced_at, "
            "outline_updated_at=excluded.outline_updated_at",
            (repo, path, doc_id, collection_id, base_repo, base_outline, status, detail, time.time(),
             updated_at))

    def set_text_len(self, repo, path, n):
        """How many characters margin would publish for this file, so a reader can see one near the limit."""
        self.db.execute("UPDATE doc SET text_len=? WHERE repo=? AND path=?", (n, repo, path))

    def seen_updated_at(self, repo, path, updated_at):
        """The document's updatedAt as margin last checked it, when a check found nothing to do."""
        self.db.execute("UPDATE doc SET outline_updated_at=? WHERE repo=? AND path=?", (updated_at, repo, path))

    def mark(self, repo, path, status, detail=None):
        self.db.execute("UPDATE doc SET status=?, detail=? WHERE repo=? AND path=?",
                        (status, detail, repo, path))

    # ---- comments
    def add_comment(self, c: dict) -> bool:
        """Record a comment once. Returns True when it is new. A comment stored with
        `delivered_at` set is kept for reading and never handed on as work."""
        cur = self.db.execute(
            "INSERT OR IGNORE INTO comment(id,document_id,parent_id,author_id,author,text,anchor,"
            "created_at,received_at,mentions_agent,route,via,delivered_at,resolved_at,anchor_before) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (c["id"], c["document_id"], c.get("parent_id"), c.get("author_id"), c.get("author"),
             c.get("text"), c.get("anchor"), c["created_at"], time.time(),
             int(bool(c.get("mentions_agent"))), c.get("route"), c["via"], c.get("delivered_at"),
             c.get("resolved_at"), c.get("anchor_before")))
        return cur.rowcount == 1

    def has_comment(self, comment_id: str) -> bool:
        return self.db.execute("SELECT 1 FROM comment WHERE id=?", (comment_id,)).fetchone() is not None

    def document_of(self, comment_id: str) -> str:
        return self.db.execute("SELECT document_id FROM comment WHERE id=?", (comment_id,)).fetchone()["document_id"]

    def set_place(self, comment_id: str, before: str | None) -> None:
        """Where a comment's passage sits: the words before it in its paragraph ("" when it opens
        it), or None when the text has no mark for it any more (anchor_lost)."""
        self.db.execute("UPDATE comment SET anchor_before=?, anchor_lost=? WHERE id=?",
                        (before, int(before is None), comment_id))

    def anchored(self, document_id: str) -> list[str]:
        """The comments that open a thread on a passage of the document."""
        return [r["id"] for r in self.db.execute(
            "SELECT id FROM comment WHERE document_id=? AND parent_id IS NULL AND anchor IS NOT NULL "
            "AND anchor <> ''", (document_id,)).fetchall()]

    def without_anchor_before(self):
        """Comments on a passage whose place in the document is not recorded yet."""
        return self.db.execute("SELECT id, document_id FROM comment WHERE parent_id IS NULL AND "
                               "anchor IS NOT NULL AND anchor <> '' AND anchor_before IS NULL "
                               "AND anchor_lost = 0 ORDER BY document_id").fetchall()

    def set_resolved(self, comment_id: str, at: str | None) -> None:
        """When a thread was resolved, or None when it was opened again."""
        self.db.execute("UPDATE comment SET resolved_at=? WHERE id=?", (at, comment_id))

    def resolved_marks(self) -> dict[str, str | None]:
        """{the first comment of each thread: when the thread was resolved, or None}."""
        return {r["id"]: r["resolved_at"] for r in self.db.execute(
            "SELECT id, resolved_at FROM comment WHERE parent_id IS NULL").fetchall()}

    def pending(self):
        return self.db.execute("SELECT * FROM comment WHERE delivered_at IS NULL AND route IS NOT "
                               "NULL ORDER BY received_at").fetchall()

    def delivered_since(self, since: float):
        """Per route, how many comments were handed over since `since` and when the newest was.

        `pending` answers a different question, and the two were read as if they were the same one.
        It counts what is still queued, for anyone, so it is 0 both when nothing arrived and when
        everything already went out. A reader asking whether a chat was told something needs the
        second case named, which is what this gives. A comment that margin only put on its list as already
        delivered was in no batch, so it reached nobody and is left out.
        """
        return self.db.execute("SELECT route, COUNT(*) AS n, MAX(delivered_at) AS newest "
                               "FROM comment WHERE delivered_at IS NOT NULL AND delivered_at >= ? "
                               "AND batch_id IS NOT NULL "
                               "AND route IS NOT NULL GROUP BY route ORDER BY newest DESC",
                               (since,)).fetchall()

    def delivered(self, ids: list[str], batch_id: str):
        self.db.executemany("UPDATE comment SET delivered_at=?, batch_id=? WHERE id=?",
                            [(time.time(), batch_id, i) for i in ids])

    # ---- folders (margin.folder)
    def pages(self):
        """Every document that has a file, without its texts."""
        return self.db.execute("SELECT repo, path, doc_id FROM doc WHERE status NOT IN "
                               "('missing-file', 'deleted-in-outline') ORDER BY repo, path").fetchall()

    def names(self, repo: str):
        """Every document of a repo with its status, without its texts."""
        return self.db.execute("SELECT path, status FROM doc WHERE repo=? ORDER BY path", (repo,)).fetchall()

    def base_repo(self, doc_id: str) -> str:
        r = self.db.execute("SELECT base_repo FROM doc WHERE doc_id=?", (doc_id,)).fetchone()
        return (r["base_repo"] if r else None) or ""

    def comments_of(self, doc_id: str):
        return self.db.execute("SELECT c.*, o.done_at AS sent, o.id AS written_here FROM comment c LEFT JOIN outgoing o "
                               "ON o.comment_id = c.id AND o.kind = 'new' WHERE c.document_id=? "
                               "ORDER BY c.created_at, c.id", (doc_id,)).fetchall()

    def commented(self) -> set[str]:
        return {r["document_id"] for r in self.db.execute("SELECT DISTINCT document_id FROM comment").fetchall()}

    def comments_mark(self) -> tuple:
        """A value that changes whenever a comment arrives, is changed, is finished or is sent."""
        return tuple(self.db.execute(
            "SELECT count(*), max(received_at), count(resolved_at), max(resolved_at), total(length(text)), "
            "(SELECT count(*) FROM outgoing WHERE done_at IS NULL) FROM comment").fetchone())

    def places(self, doc_id: str) -> dict:
        return {r["comment_id"]: r for r in self.db.execute(
            "SELECT p.* FROM place p JOIN comment c ON c.id = p.comment_id WHERE c.document_id=?", (doc_id,)).fetchall()}

    def put_place(self, comment_id: str, place, words: str, before: str | None, after: str | None) -> None:
        self.db.execute("INSERT OR REPLACE INTO place(comment_id,start,stop,words,before,after) VALUES(?,?,?,?,?,?)",
                        (comment_id, *(place or (None, None)), words, before, after))

    def add_text(self, doc_id: str, sha: str, text: str, keep: int) -> None:
        self.db.execute("INSERT OR REPLACE INTO page_text VALUES(?,?,?,?)",
                        (doc_id, sha, zlib.compress(text.encode()), time.time()))
        self.db.execute("DELETE FROM page_text WHERE document_id=? AND sha NOT IN (SELECT sha FROM page_text WHERE "
                        "document_id=? ORDER BY at DESC LIMIT ?)", (doc_id, doc_id, keep))

    def text_of(self, doc_id: str, sha: str) -> str | None:
        r = self.db.execute("SELECT text FROM page_text WHERE document_id=? AND sha=?", (doc_id, sha)).fetchone()
        return zlib.decompress(r["text"]).decode() if r else None

    def taken(self, file_id: str) -> bool:
        return self.db.execute("SELECT 1 FROM outgoing WHERE id=?", (file_id,)).fetchone() is not None

    def add_outgoing(self, file_id, kind, comment_id, doc_id, folder, raw) -> None:
        self.db.execute("INSERT OR IGNORE INTO outgoing(id,kind,comment_id,document_id,folder,raw,at) VALUES(?,?,?,?,?,?,?)",
                        (file_id, kind, comment_id, doc_id, folder, raw, time.time()))

    def unsent(self):
        return self.db.execute("SELECT * FROM outgoing WHERE done_at IS NULL ORDER BY at, rowid").fetchall()

    def unsaid(self, comment_id: str) -> bool:
        """Whether anything a person wrote about this comment in a folder, the comment itself included, has not
        reached Outline yet."""
        return self.db.execute("SELECT 1 FROM outgoing WHERE comment_id=? AND done_at IS NULL",
                               (comment_id,)).fetchone() is not None

    def waits_to_say(self, comment_id: str) -> bool:
        """Whether a person finished or reopened a thread in a folder, and Outline does not know it yet. Until then
        Outline's own state is the older one."""
        return self.db.execute("SELECT 1 FROM outgoing WHERE comment_id=? AND kind<>'new' AND done_at IS NULL",
                               (comment_id,)).fetchone() is not None

    def sent(self, file_id: str, error: str | None = None, wait: float = 0.0) -> None:
        if error is None:
            self.db.execute("UPDATE outgoing SET done_at=?, error=NULL WHERE id=?", (time.time(), file_id))
        else:
            self.db.execute("UPDATE outgoing SET tries=tries+1, error=?, next_at=? WHERE id=?",
                            (error, time.time() + wait, file_id))

    # ---- small values (watermarks)
    def get(self, k: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return row["v"] if row else default

    def with_prefix(self, prefix: str):
        """The rows whose key starts with `prefix`, as a range on the key's index. (`LIKE` ignores
        case, so SQLite cannot use the index for it and reads every row of the table.)"""
        return self.db.execute("SELECT k, v FROM kv WHERE k >= ? AND k < ? ORDER BY k",
                               (prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1))).fetchall()

    def trim(self, prefix: str, keep: int) -> int:
        """Keep the `keep` newest rows whose key starts with `prefix` and delete the rest. A row
        counts as newer when it was first written later. Returns how many were deleted."""
        hi = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        return self.db.execute(
            "DELETE FROM kv WHERE k >= ? AND k < ? AND rowid NOT IN "
            "(SELECT rowid FROM kv WHERE k >= ? AND k < ? ORDER BY rowid DESC LIMIT ?)",
            (prefix, hi, prefix, hi, keep)).rowcount

    def put(self, k: str, v: str):
        self.db.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                        (k, v))


@contextlib.contextmanager
def repo_lock(store: "Store", repo: str):
    """One writer per repo across processes: the serve loop and a chat's `margin link` both sync,
    and two passes that both see "no document yet" would each create one."""
    lock = store.path.parent / f"{store.path.stem}.{repo}.lock"
    with open(lock, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
