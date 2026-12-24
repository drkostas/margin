"""Published files in a folder of their own, for a notes app, and the comments a person writes there.

margin publishes to Outline, and a person can also read the same files in a notes app on their computer or phone.
A folder (config `[[folder]]`) holds a copy of each chosen file. margin writes the copies and the conversations on
them, and a small addition in the notes app writes each new comment into a file of its own:

    <repo>/<path>.md                      a copy, with the pictures it shows beside it
    Comments/new/<id>.json                one comment, written by the notes app and never changed by it again
    Comments/pages/<repo>/<path>.md.json  every conversation on that file, written by margin
    Comments/not-taken.json               the files in `new` that margin could not take, and why

⭐ NO TWO PROGRAMS WRITE THE SAME FILE. So a folder that a phone and a computer keep in step never holds two
versions of one file, and nothing a person writes can be written over.

⭐ A COMMENT HAS ONE ID EVERYWHERE. The notes app makes it, margin's list keeps it, and Outline accepts it. So a
comment that comes back from Outline is known, and one that a slow phone hands in twice is taken once.

⭐ A PLACE IS NEVER GUESSED. margin.places carries each comment through every change of its file. One that is not
sure of its place says so, and the reader shows it above the text.

A new comment is a JSON object:

    id        a new uuid, also the name of its file
    page      the copy it is on, as `<repo>/<path>.md`
    text      what the person wrote
    written   when, as an ISO time
    words     the exact piece of the copy it is about, with `before` and `after`, the text around it.
              Without them it is about the whole page.
    start     optional, where `words` begin in the copy, as JavaScript counts
    of        optional, the sha256 of the copy the person read
    seen      what the person marked, when the notes app could not find it in the copy
    in        the id of a comment it answers
    finish    the id of a conversation that is finished, in place of a text
    reopen    the id of a conversation that is open again, in place of a text
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import stat
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import images, places
from .config import Config, FolderConf, Repo
from .inbox import Inbox, log
from .outline import Outline, OutlineError, UNREACHABLE
from .places import Passage
from .store import Store
from .sync import Syncer, split_title

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
#: a file that cannot be taken is tried again without a word for this long, because it may be half written, or
#: answer a comment whose own file is still on its way
PATIENCE = 300.0
#: after that it is tried again this often
AGAIN = 60.0
#: a comment is a few sentences; a larger file is something else
LARGEST = 100_000
#: how many texts of a page are kept, so a comment written on an older copy finds its place
TEXTS = 40
#: how long a comment Outline did not take waits before it is sent again, twice as long each time
SEND_FIRST, SEND_MOST = 30.0, 3600.0


class NotTaken(Exception):
    """Why a file in `new` cannot be taken now."""


@dataclass(frozen=True)
class Page:
    name: str                   # <repo>/<path of the file>
    doc_id: str
    repo: Repo
    key: str                    # the document's path in margin's list: the file, or the folder of a README
    rel: str                    # the file's path in its repo


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write(path: Path, data: bytes) -> bool:
    """Write a file whole or not at all, and only when it says something else. The name a reader sees never holds
    half a file."""
    try:
        if path.read_bytes() == data:
            return False
    except OSError:
        path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.margin")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return True


def shown(words: str) -> str:
    """Words of a markdown file as a page shows them, for a person to read."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)\s]*\)", r"\1", words)
    text = re.sub(r"(?m)^\s*(?:#{1,6}|>|[-+*]|\d+[.)])\s+", "", text)
    return " ".join(re.sub(r"\*\*|__|`|(?<!\w)\*|\*(?!\w)", "", text).split())


def stamp(written: object, now: float) -> str:
    """A time as Outline writes it. One that cannot be read, or that is ahead of the clock, counts as now."""
    at = now
    if isinstance(written, str):
        try:
            at = min(now, datetime.fromisoformat(written).timestamp())
        except (ValueError, OverflowError):
            pass
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(at * 1000) % 1000:03d}Z"


class Folder:
    def __init__(self, conf: FolderConf, cfg: Config, store: Store, inbox: Inbox):
        self.conf, self.cfg, self.s, self.inbox = conf, cfg, store, inbox
        self.root = conf.path
        self.name = str(conf.path)
        self._outline: Outline | None = None
        self.on_page: set[str] = set()            # comments that stand in a page's file
        self.tried: dict[str, float] = {}         # files in `new` that were not taken: when they were last tried
        # what goes wrong: since when, why, and whether somebody was told. Kept, so a new start does not say it again
        self.kept = f"trouble:{self.name}:"
        self.troubles = {r["k"][len(self.kept):]: json.loads(r["v"]) for r in store.with_prefix(self.kept)}
        self.asked = float("-inf")                # when the fallback route was last told of them
        self.away: dict[str, str] = {}            # pages that wait for an answer of Outline, and what it said
        self.mark: tuple | None = None
        self.read: dict[str, tuple] = {}          # each page's source as it was when its copy was written
        self.failed: str | None = None
        # one expression for every pattern, so a name is compared once and not once for each of them
        self.wanted = re.compile("|".join(fnmatch.translate(p) for p in conf.pages) or r"(?!)").match

    # ---- the person who writes here
    def outline(self) -> Outline:
        """Outline with the key of the person who writes in this folder."""
        if self._outline is None:
            self._outline = Outline(self.cfg.api_url or self.cfg.url, self.cfg.run(self.conf.key_command),
                                    public_url=self.cfg.url)
        return self._outline

    def person(self) -> dict:
        """Who writes here, as Outline knows the key. A comment's file does not say it, so no text can pretend to
        be somebody else."""
        k = f"folder-person:{self.name}:{sha(json.dumps(self.conf.key_command).encode())[:12]}"
        kept = self.s.get(k)
        if kept:
            return json.loads(kept)
        me = self.outline().me()
        who = {"id": me["id"], "name": me["name"]}
        self.s.put(k, json.dumps(who))
        return who

    # ---- which pages stand here
    def pages(self) -> dict[str, Page]:
        out: dict[str, Page] = {}
        talked = self.s.commented() if self.conf.conversations else set()
        for row in self.s.pages():
            repo = self.inbox.repos.get(row["repo"])
            if repo is None or row["path"] in repo.joined:      # many files on one page: there is no one file to copy
                continue
            has = row["doc_id"] in talked
            for rel in ((row["path"],) if row["path"].lower().endswith(".md")
                        else self._readme(repo, row["path"], has)):
                name = f"{repo.name}/{rel}"
                if has or self.wanted(name):
                    out[name] = Page(name, row["doc_id"], repo, row["path"], rel)
        return out

    def _readme(self, repo: Repo, key: str, has: bool) -> tuple[str, ...]:
        """The README that is a folder's page. The folder is read only when a page below it could be wanted."""
        if not has and not any(self.wanted(f"{repo.name}/{key}/{n}") for n in ("README.md", "readme.md")):
            return ()
        try:
            return tuple(f"{key}/{n}" for n in sorted(os.listdir(repo.path / key)) if n.lower() == "readme.md")[:1]
        except OSError:
            return ()

    # ---- one look
    def look(self, now: float, synced: bool = False) -> None:
        """Take what was written, bring the pages up to date, and send Outline what it does not have. It never
        raises, so one folder that cannot be read stops nothing else."""
        try:
            self._look(now, synced)
            self.failed = None
            self._fine("look")
        except Exception as e:                   # noqa: BLE001 - tried again at the next look
            self.failed = str(e)
            try:
                self._trouble("look", _why(e), now, f"margin cannot look into the folder {self.root}, so a comment "
                              "written there reaches nobody. It tries again every few seconds.")
            except Exception as also:            # noqa: BLE001 - margin's own list does not answer
                log(f"folder {self.root}: {_why(e)}, and then {_why(also)}", err=True)
        try:
            self._tell(now)
        except Exception as e:                   # noqa: BLE001 - not said, so it is tried again after AGAIN
            log(f"folder {self.root}: nobody could be told: {_why(e)}", err=True)

    def _trouble(self, what: str, why: str, now: float, say: str, since: float | None = None) -> None:
        """Keep that something goes wrong, since when and why, until `_fine` says that it is over."""
        kept = self.troubles.get(what)
        t = {**(kept or {"since": since or now, "said": False}), "why": why, "say": say}
        if t != kept:
            if not kept or kept["why"] != why:
                log(f"folder {self.root}: {what}: {why}", err=True)
            self.troubles[what] = t
            self.s.put(self.kept + what, json.dumps(t))

    def _lasts(self, what: str, now: float) -> bool:
        """Whether something has gone wrong for longer than PATIENCE, so that a person has to hear of it."""
        t = self.troubles.get(what)
        return t is not None and now - t["since"] >= PATIENCE

    def _tell(self, now: float) -> None:
        """Tell the fallback route what goes wrong for longer than PATIENCE, everything in one message. ⭐ Said is
        what somebody heard. A notifier that refuses, while it is started anew for example, is asked again."""
        due = {k: t for k, t in self.troubles.items() if not t["said"] and self._lasts(k, now)}
        if not due or now - self.asked < AGAIN:
            return
        self.asked = now
        if self.inbox.tell(self.cfg.notify_fallback, "\n\n".join(f"{t['say']} The reason is that {t['why']}."
                                                                 for t in due.values())):
            for k, t in due.items():
                self.troubles[k] = {**t, "said": True}
                self.s.put(self.kept + k, json.dumps(self.troubles[k]))

    def _fine(self, what: str) -> None:
        if self.troubles.pop(what, None):
            self.s.db.execute("DELETE FROM kv WHERE k=?", (self.kept + what,))

    def _look(self, now: float, synced: bool) -> None:
        new = self._new()
        mark = self.s.comments_mark()
        if not new and not synced and mark == self.mark:
            return
        pages = self.pages()
        if new or any(k.startswith("file:") for k in self.troubles):
            self.take(new, pages, now)
        if synced or self.mark is None or self.s.comments_mark() != self.mark:
            self.write_pages(pages, now)
        self.mark = self.s.comments_mark()
        self._sweep(new, now)
        # ⭐ after the pages, so a person sees at once that margin has the comment, also while Outline is slow
        if self.send(now):
            self.write_pages(pages, now)
            self.mark = self.s.comments_mark()

    # ---- in
    def _new(self) -> list[str]:
        try:
            names = os.listdir(self.root / "Comments" / "new")
        except FileNotFoundError:
            return []
        return sorted(n for n in names if n.endswith(".json") and not n.startswith("."))

    def take(self, names: list[str], pages: dict[str, Page], now: float) -> None:
        """Take each file of `new` into the list. An answer can be read before the comment it answers, so what did
        not go in is tried once more after the others."""
        left = [n for n in names if not (_id(n) and self.s.taken(_id(n)))
                and (now - self.tried.get(n, 0.0) >= AGAIN or not self._lasts(f"file:{_whole(n)}", now))]
        for last in (False, True):
            again = []
            for n in left:
                try:
                    self._one(n, pages, now)
                    self._fine(f"file:{_whole(n)}")
                    self.tried.pop(n, None)
                except Exception as e:           # noqa: BLE001 - one odd file never keeps the others waiting
                    again.append(n)
                    if last:
                        self._wait(n, str(e) if isinstance(e, NotTaken) else f"margin met an error ({_why(e)})", now)
            left = again
        here = {f"file:{_whole(n)}" for n in names}
        for k in [k for k in self.troubles if k.startswith("file:") and k not in here]:
            self._fine(k)                        # somebody took the file away
        whys = {k[len("file:"):]: t["why"] for k, t in self.troubles.items()
                if k.startswith("file:") and self._lasts(k, now)}
        report = self.root / "Comments" / "not-taken.json"
        if whys or report.exists():
            write(report, _json([{"file": n, "why": w} for n, w in sorted(whys.items())]))

    def _wait(self, name: str, why: str, now: float) -> None:
        try:
            written = os.lstat(self.root / "Comments" / "new" / name).st_mtime
        except OSError:
            return
        self.tried[name] = now
        self._trouble(f"file:{_whole(name)}", why, now, f"A comment written in the folder {self.root} is not in "
                      f"margin's list. Its file is Comments/new/{_whole(name)}, it stays there, and margin tries it "
                      "again every minute.", since=min(written, now))

    def _one(self, name: str, pages: dict[str, Page], now: float) -> None:
        file, file_id = self.root / "Comments" / "new" / name, _id(name)
        if file_id is None:
            raise NotTaken("its name is not an id")
        try:
            st = os.lstat(file)
            if not stat.S_ISREG(st.st_mode) or st.st_size > LARGEST:
                raise NotTaken("it is not a small file")
            raw = file.read_bytes().decode()
            d = _whole(json.loads(raw))
        except (OSError, ValueError) as e:       # a half written file, mostly
            raise NotTaken(f"it cannot be read ({type(e).__name__})") from None
        if not isinstance(d, dict) or str(d.get("id", "")).lower() != file_id:
            raise NotTaken("the id in it is not its name")
        page = pages.get(str(d.get("page")))
        if page is None:
            raise NotTaken(f"margin keeps no page {str(d.get('page'))[:200]!r} in this folder")
        if not self.s.get(f"placed:{page.doc_id}"):
            raise NotTaken("margin has not copied its page yet")
        for kind in ("finish", "reopen"):
            if d.get(kind):
                root = self._thread(str(d[kind]), page)
                self.s.set_resolved(root, stamp(None, now) if kind == "finish" else None)
                self.s.add_outgoing(file_id, kind, root, page.doc_id, self.name, raw)
                return
        text = d.get("text")
        if not isinstance(text, str) or not text.strip():
            raise NotTaken("it has no text")
        self._comment(file_id, d, text.strip(), page, raw, now)

    def _thread(self, comment_id: str, page: Page) -> str:
        """The first comment of the conversation a comment is in."""
        r = self.s.db.execute("SELECT id, parent_id FROM comment WHERE id=? AND document_id=?",
                              (comment_id.lower(), page.doc_id)).fetchone()
        if r is None:
            raise NotTaken("the conversation it belongs to is not in margin's list")
        return r["parent_id"] or r["id"]

    def _comment(self, file_id: str, d: dict, text: str, page: Page, raw: str, now: float) -> None:
        who = self.person()
        parent = self._thread(str(d["in"]), page) if d.get("in") else None
        p = _passage(d) if parent is None else None
        if p is None and parent is None and str(d.get("seen") or "").strip():
            text = "> " + " ".join(str(d["seen"]).split()) + "\n\n" + text
        own = who["id"] == self.inbox.agent_id
        with self.inbox.lock:
            if p is not None:
                place = self._place_new(page, p, d)
                now_there = places.around(self._current(page), place) if place else p
                self.s.put_place(file_id, place, p.words, now_there.before, now_there.after)
            self.s.add_comment({
                "id": file_id, "document_id": page.doc_id, "parent_id": parent, "author_id": who["id"],
                "author": who["name"], "text": text, "anchor": shown(p.words) if p else None,
                "anchor_before": shown(p.before or "")[-40:] if p else None,
                "created_at": stamp(d.get("written"), now), "via": "folder",
                "route": None if own else self.inbox.route_of(page.doc_id), "delivered_at": now if own else None})
            # last, because it is what says that the file was taken
            self.s.add_outgoing(file_id, "new", file_id, page.doc_id, self.name, raw)

    # ---- places
    def _current(self, page: Page) -> str:
        """The text the page's places are counted in, which is the last one margin wrote into the folder."""
        return self.s.text_of(page.doc_id, self.s.get(f"placed:{page.doc_id}") or "") or ""

    def _place_new(self, page: Page, p: Passage, d: dict) -> tuple[int, int] | None:
        """Where a new comment sits in the current text. It is found in the text the person read, and carried from
        there, so a file that changed in the meantime does not confuse it."""
        current, of = self._current(page), str(d.get("of") or "")
        read = self.s.text_of(page.doc_id, of) if of else None
        if read is None and of:
            try:                                 # a copy that somebody changed is read as it stands
                data = (self.root / page.name).read_bytes()
                read = data.decode() if sha(data) == of else None
            except (OSError, ValueError):
                read = None
        if read is None:
            return places.find(current, p)
        start = d.get("start")
        there = places.find(read, p, places.from_utf16(read, start) if isinstance(start, int) else None)
        return places.carry(read, current, {"c": there})["c"] if there else None

    def _place_known(self, page: Page, text: str, rows: list, known: dict) -> None:
        """Find the place of each comment that came from Outline and has none yet, from its mark there."""
        missing = [c for c in rows if not c["parent_id"] and c["anchor"] and c["id"] not in known]
        if not missing:
            return
        base = self.s.base_repo(page.doc_id) or text
        doc = None
        for c in missing:
            if c["anchor"].startswith("the picture "):
                got = _picture(base, c["anchor"][len("the picture "):])
                p = Passage(c["anchor"])
            else:
                doc = doc or self.inbox.o.structure(page.doc_id) or {}
                p = places.marked(doc, c["id"])
                if p is None:                    # its words were rewritten: only what stood before them can tell
                    p = Passage(c["anchor"], c["anchor_before"] or None)
                    got = places.find(base, p) if p.before and len(p.before.split()) >= places.KEPT_WORDS else None
                else:
                    got = places.find(base, p)
            got = places.carry(base, text, {"c": got})["c"] if got else None
            if got:
                p = places.around(text, got)
            self.s.put_place(c["id"], got, p.words, p.before, p.after)

    def _move_places(self, page: Page, old: str, new: str) -> None:
        rows = self.s.places(page.doc_id)
        sure = {k: (r["start"], r["stop"]) for k, r in rows.items() if r["start"] is not None}
        moved = places.carry(old, new, sure) if sure else {}
        for k, r in rows.items():
            p = Passage(r["words"], r["before"], r["after"])
            got = moved.get(k) or places.again(new, p)
            if got:
                p = places.around(new, got)
            if got != sure.get(k):
                self.s.put_place(k, got, p.words, p.before, p.after)

    # ---- out: the pages
    def write_pages(self, pages: dict[str, Page], now: float) -> None:
        commented = self.s.commented()
        syncers: dict[str, tuple[Syncer, dict]] = {}
        for page in pages.values():
            if page.repo.name not in syncers:
                syncer = Syncer(self.inbox.o, self.s, page.repo)
                syncers[page.repo.name] = syncer, syncer.pins()
            syncer, pins = syncers[page.repo.name]
            try:
                file = page.repo.path / (syncer.source(page.key, page.rel) if page.key in pins else page.rel)
                self._page(page, file, syncer, page.doc_id in commented)
                self._fine(f"page:{page.name}")
                self.away.pop(page.name, None)
            except (OutlineError, *UNREACHABLE) as e:
                # only where an old comment stands is asked there, so the page waits and nobody has to act
                if self.away.get(page.name) != str(e):
                    self.away[page.name] = str(e)
                    log(f"folder {self.root}: {page.name} waits for Outline: {e}", err=True)
            except Exception as e:               # noqa: BLE001 - one odd page never keeps the others waiting
                self._trouble(f"page:{page.name}", _why(e), now, f"margin cannot bring {page.name} up to date in the "
                              f"folder {self.root}. What stands there is older than the file or its comments.")

    def _page(self, page: Page, file: Path, syncer: Syncer, commented: bool) -> None:
        copy = self.root / page.name
        if not self._copy(page, file, copy, syncer) or not commented:
            return
        text = self._current(page)
        rows = self.s.comments_of(page.doc_id)
        self._place_known(page, text, rows, self.s.places(page.doc_id))
        there = copy.read_bytes()
        reads = there.decode(errors="replace")
        at = {k: (r["start"], r["stop"]) for k, r in self.s.places(page.doc_id).items() if r["start"] is not None}
        write(self.root / "Comments" / "pages" / f"{page.name}.json", _json(
            {"page": page.name, "of": sha(there), "edited": reads != text,
             "threads": self._threads(rows, reads, places.carry(text, reads, at) if at else {})}))
        self.on_page.update(c["id"] for c in rows)

    def _copy(self, page: Page, file: Path, copy: Path, syncer: Syncer) -> bool:
        """Bring a page's copy up to its file. False when there is no copy margin wrote. A copy that somebody
        changed is left as it is, and one whose file the check keeps back stays as it was."""
        st = file.stat()
        seen = (str(file), st.st_mtime_ns, st.st_size)
        there, wrote = _mark(copy), f"copied:{self.name}:{page.doc_id}"
        if there and self.read.get(page.name) == (seen, there):
            return True
        text = file.read_bytes().decode(errors="replace")
        now = sha(text.encode())
        if there:
            has = sha(copy.read_bytes())
            if has not in (self.s.get(wrote), now):
                self._changed(page, has)
                self.read[page.name] = (seen, there)
                return self.s.get(wrote) is not None
        placed = self.s.get(f"placed:{page.doc_id}")
        if syncer.held(page.key) is not None:
            return there is not None and placed is not None
        if now != placed:
            self.s.add_text(page.doc_id, now, text, TEXTS)
            if placed:
                self._move_places(page, self._current(page), text)
            self.s.put(f"placed:{page.doc_id}", now)
        write(copy, text.encode())
        self.s.put(wrote, now)
        self._pictures(page, text, file.parent if file.is_relative_to(page.repo.path) else (page.repo.path / page.rel).parent)
        self.read[page.name] = (seen, _mark(copy))
        return True

    def _changed(self, page: Page, has: str) -> None:
        """Say once that somebody changed the text of a copy, to the route its comments go to."""
        k = f"edited:{self.name}:{page.doc_id}"
        if self.s.get(k) == has:
            return
        self.s.put(k, has)
        log(f"folder {self.root}: the copy of {page.name} was changed, so margin leaves it alone", err=True)
        self.inbox.say(k, self.inbox.route_of(page.doc_id), f"Somebody changed the copy of {page.name} in the folder "
                       f"{self.root}, and not only a comment on it. margin does not write over it. Put what is right "
                       "into the file itself, and then delete the copy. margin writes a new one.", page.repo)

    def _pictures(self, page: Page, text: str, base: Path) -> None:
        top = page.repo.path.resolve()
        for _ref, pic in images.local(text, base):
            if pic.is_relative_to(top):
                write(self.root / page.repo.name / pic.relative_to(top), pic.read_bytes())

    def _threads(self, rows: list, text: str, at: dict) -> list[dict]:
        who = self.person()["id"]
        answers: dict[str, list] = {}
        for c in rows:
            if c["parent_id"]:
                answers.setdefault(c["parent_id"], []).append(c)
        out = []
        for c in rows:
            if c["parent_id"]:
                continue
            place = at.get(c["id"])
            out.append({
                "id": c["id"], "words": c["anchor"] or None,
                "place": [places.utf16(text, i) for i in place] if place else None,
                "sure": bool(place) or not c["anchor"], "finished": c["resolved_at"] is not None,
                "comments": [{"id": m["id"], "by": m["author"], "you": m["author_id"] == who, "text": m["text"],
                              "at": m["created_at"], "in_outline": m["written_here"] is None or m["sent"] is not None}
                             for m in (c, *answers.get(c["id"], ()))]})
        return out

    def _sweep(self, names: list[str], now: float) -> None:
        """Take a file out of `new` once margin has what is in it and the page shows it. What it said is kept in
        margin's list (outgoing.raw)."""
        for i, n in ((_id(n), n) for n in names):
            row = i and self.s.db.execute("SELECT kind FROM outgoing WHERE id=?", (i,)).fetchone()
            if row and (row["kind"] != "new" or i in self.on_page):
                try:
                    (self.root / "Comments" / "new" / n).unlink(missing_ok=True)
                    self._fine(f"left:{n}")
                except OSError as e:
                    self._trouble(f"left:{n}", _why(e), now, f"margin has taken the comment in Comments/new/{n} in the "
                                  f"folder {self.root}, and it cannot take its file away.")

    # ---- out: to Outline
    def send(self, now: float) -> int:
        """Give Outline what was written here, in the order it was written. What it does not take waits, and is sent
        again."""
        rows = [r for r in self.s.unsent() if r["folder"] == self.name]
        waiting = {r["comment_id"] for r in rows if r["kind"] == "new"}
        if any(r["next_at"] <= now for r in rows):
            self.outline()                       # without the key nothing can go, and that is no one comment's fault
        n = 0
        for r in rows:
            c = self.s.db.execute("SELECT * FROM comment WHERE id=?", (r["comment_id"],)).fetchone()
            first = c["parent_id"] if r["kind"] == "new" else r["comment_id"]
            if r["next_at"] > now or first in waiting:
                continue
            try:
                self._send(r, c)
            except Exception as e:               # noqa: BLE001 - one odd comment never keeps the others waiting
                if isinstance(e, OutlineError) and e.status == 401:
                    self._outline = None         # a new key may be there the next time
                self.s.sent(r["id"], error=_why(e)[:300], wait=min(SEND_FIRST * 2 ** min(r["tries"], 10), SEND_MOST))
                if isinstance(e, UNREACHABLE) and not isinstance(e, OutlineError):
                    if r["tries"] == 0:
                        log(f"folder {self.root}: Outline did not take {r['kind']} {r['comment_id']}: {e}", err=True)
                    break                        # Outline does not answer: the others wait too
                self._trouble(f"send:{r['id']}", _why(e), now, f"A comment written in the folder {self.root} stands in "
                              f"margin's list and on its page, and Outline does not have it. It is {r['kind']} "
                              f"{r['comment_id']}, and margin sends it again, at the latest once an hour.")
                continue
            self.s.sent(r["id"])
            self._fine(f"send:{r['id']}")
            waiting.discard(r["comment_id"])
            n += 1
        return n

    def _send(self, r, c) -> None:
        o = self.outline()
        if r["kind"] != "new":
            try:
                (o.resolve if r["kind"] == "finish" else o.unresolve)(r["comment_id"])
            except OutlineError as e:
                if e.status != 403:
                    raise
                # a person's key may be allowed only to write comments. Outline also refuses to finish what is
                # finished, so its own state decides
                is_done = self.inbox.o.comment(r["comment_id"]).get("resolvedAt") is not None
                if is_done != (r["kind"] == "finish"):
                    (self.inbox.o.resolve if r["kind"] == "finish" else self.inbox.o.unresolve)(r["comment_id"])
            return
        if r["tries"]:                           # an earlier try may have arrived although its answer did not
            try:
                o.comment(r["comment_id"])
                return
            except OutlineError as e:
                if e.status != 404:
                    raise
        if c["parent_id"]:
            o.comment_with_id(c["id"], c["document_id"], c["text"], c["parent_id"])
            return
        for anchor in self._anchors(c):
            try:
                o.comment_with_id(c["id"], c["document_id"], c["text"], anchor=anchor)
                return
            except OutlineError as e:
                if e.status not in (400, 404):   # 404 is also its answer when it does not find the words
                    raise
        quote = f"> {c['anchor']}\n\n" if c["anchor"] else ""
        o.comment_with_id(c["id"], c["document_id"], quote + c["text"])

    def _anchors(self, c) -> list[dict]:
        """How to tell Outline which words a comment is on."""
        r = self.s.places(c["document_id"]).get(c["id"])
        text = self.s.text_of(c["document_id"], self.s.get(f"placed:{c['document_id']}") or "")
        if r is None or r["start"] is None or text is None:
            return []
        body = split_title(text, "")[1]
        head = text.index(body)                  # the file's first heading is the page's title, outside its text
        if r["start"] < head:
            return []
        return places.anchors(places.as_outline(body), (r["start"] - head, r["stop"] - head))


def _id(name: str) -> str | None:
    """The id a file in `new` is named after."""
    i = name[:-5].lower()
    return i if UUID.fullmatch(i) else None


def _whole(v):
    """A value from a comment's file without halves of a character. An app that counts as JavaScript does can cut an
    emoji in two, JSON carries the half without a complaint, and neither SQLite nor Outline takes it."""
    if isinstance(v, str):
        return v if v.isascii() else v.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "ignore")
    if isinstance(v, list):
        return [_whole(x) for x in v]
    return {_whole(k): _whole(x) for k, x in v.items()} if isinstance(v, dict) else v


def _why(e: Exception) -> str:
    return _whole(str(e) if isinstance(e, OutlineError) else f"{type(e).__name__}: {e}")


def _passage(d: dict) -> Passage | None:
    words = d.get("words")
    if not isinstance(words, str) or not words.strip():
        return None
    before, after = d.get("before"), d.get("after")
    return Passage(words, before if isinstance(before, str) else None, after if isinstance(after, str) else None)


def _picture(text: str, caption: str) -> tuple[int, int] | None:
    hits = [m.span() for m in images.IMAGE.finditer(text) if m.group("alt") == caption]
    return hits[0] if len(hits) == 1 else None


def _mark(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _json(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=1) + "\n").encode()


def compare(outline: Outline, store: Store) -> tuple[list[str], list[str], list[str]]:
    """margin's list beside Outline's: the comments only Outline has, those only margin has although Outline took
    them, and the conversations one of them calls finished and the other does not."""
    here = {r["id"]: r for r in store.db.execute(
        "SELECT c.id, c.parent_id, c.resolved_at, o.id AS mine, o.done_at FROM comment c LEFT JOIN outgoing o ON "
        "o.comment_id = c.id AND o.kind = 'new'").fetchall()}
    there = {c["id"]: c for c in outline.comments()}
    return (sorted(set(there) - set(here)),
            sorted(i for i, r in here.items() if i not in there and not (r["mine"] and r["done_at"] is None)),
            sorted(i for i, r in here.items() if i in there and r["parent_id"] is None
                   and bool(r["resolved_at"]) != bool(there[i].get("resolvedAt")) and not store.waits_to_say(i)))
