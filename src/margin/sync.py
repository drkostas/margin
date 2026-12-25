"""Publish a repo's markdown into an Outline collection, keeping comments alive.

Each repo is one collection. Folders become parent documents, and a folder's README.md is that
folder document's text. A file's first `# Heading` becomes the document title.

The rule this module exists to keep: a document that may carry comments is only ever PATCHED,
never replaced, because a replace removes every comment anchor. To patch, margin needs the new
file in Outline's own markdown style (Outline rewrites `-` lists as `*`, escapes, and so on), so it
writes the file into a private draft first and reads back what Outline made of it.

Direction (phase 1): repo to Outline. Both sides' text at the last sync is kept, so:
  only the repo changed     -> patch Outline
  only Outline changed      -> leave both alone and report it   (phase 2 brings it back to the repo)
  both changed              -> conflict: leave both alone and report it
Nothing is ever settled by "the newest wins".
"""
from __future__ import annotations

import difflib
import fnmatch
import hashlib
import os
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import images, links
from .check import TextCheck
from .config import ALWAYS_EXCLUDE, Repo
from .outline import UNREACHABLE, Outline, OutlineError, unreachable
from .patches import CannotPatch, adopt, apply, plan, spelled_alike, standing, through_empty
from .store import Store, repo_lock


@dataclass
class Result:
    path: str
    action: str          # created | patched | unchanged | outline-edited | conflict | ...
    detail: str = ""


TITLE_MAX = 100     # Outline refuses a longer title with a 400


def unpublished_words(refs: list[str], shown: int = 5) -> str:
    """The links that lead to a file margin does not publish, in words."""
    if not refs:
        return ""
    more = f" and {len(refs) - shown} more" if len(refs) > shown else ""
    return (f"{len(refs)} {'link leads' if len(refs) == 1 else 'links lead'} to a file that is not published and "
            f"{'stays' if len(refs) == 1 else 'stay'} as written: {', '.join(refs[:shown])}{more}")


def loose(text: str) -> str:
    """Text with only its spacing removed: blank lines between blocks and spaces at the end of a
    line. Outline keeps an empty paragraph a patch tries to remove (a third newline), and one
    between two list items splits the list in two, so the words match while the newlines do not."""
    import re
    return re.sub(r"\n+", "\n", re.sub(r"[ \t]+\n", "\n", text)).strip()


def same_text(a: str, b: str) -> bool:
    """Whether two texts differ only in spacing (`loose`) and in Outline's own spellings (`spelled_alike`), either or
    both: items added to a list leave a blank line in it, on a page where a patch also wrote a space before a picture."""
    return spelled_alike(loose(a), loose(b))


def _epoch(stamp: str | None) -> float:
    """Seconds since 1970 for an Outline timestamp ("2026-10-09T12:12:30.547Z"); 0 when absent."""
    import datetime as dt
    if not stamp:
        return 0.0
    return dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def clamp_title(title: str, limit: int = TITLE_MAX) -> str:
    """A title Outline accepts: cut at a word boundary, with an ellipsis when it was cut."""
    title = " ".join(title.split())
    if len(title) <= limit:
        return title
    cut = title[: limit - 1].rsplit(" ", 1)[0] or title[: limit - 1]
    return cut.rstrip(" ,.;:-") + "…"


def split_title(text: str, fallback: str) -> tuple[str, str]:
    lines = text.lstrip("﻿").split("\n")
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i < len(lines) and lines[i].startswith("# "):
        body = "\n".join(lines[i + 1:]).strip("\n")
        return lines[i][2:].strip() or fallback, body
    return fallback, text.strip("\n")


def _match(rel: str, patterns: list[str]) -> bool:
    p = PurePosixPath(rel)
    return any(p.match(pat) or fnmatch.fnmatch(rel, pat) or
               (pat.startswith("**/") and fnmatch.fnmatch(rel, pat[3:])) for pat in patterns)


def files(repo: Repo, counts: dict[str, int] | None = None) -> list[str]:
    """Repo-relative paths of every markdown file margin publishes. Working tree, not git, so
    untracked and git-ignored docs are included on purpose.

    Excluded folders are skipped during the walk, not filtered afterwards, so a root that holds
    tens of thousands of other files (a home config folder full of transcripts) costs nothing.

    A linked folder is walked like a real one (a skills folder whose skills are links to where
    each package keeps it): unwalked, its documents read as gone from the repo. A folder already
    walked under another name is not walked again, so a link to an ancestor cannot loop.

    A repository inside another repository is skipped: it is someone else's code cloned into a
    project (a library's documentation, a vendored model zoo), not the project's own writing. A
    folder of projects that is not a repository keeps each project, even though each has its own
    `.git`.

    The files of a joined folder are one page, so they are given once, as that folder's README.md, whether it has one
    or not (Syncer.text reads what stands behind it).

    `counts`, when given, receives how many files each walked folder holds (its own, not below it), so a
    slow walk can say where its time went (heaviest)."""
    import os
    excludes = ALWAYS_EXCLUDE + repo.exclude
    md_only = all(p.lower().endswith(".md") for p in repo.include)
    out = []
    seen: set[str] = set()
    in_repo = {os.path.realpath(repo.path): (Path(repo.path) / ".git").exists()}
    for dirpath, dirnames, filenames in os.walk(repo.path, followlinks=True):
        real = os.path.realpath(dirpath)
        if real in seen:
            dirnames[:] = []
            continue
        seen.add(real)
        inside = in_repo.get(real, False)
        base = Path(dirpath).relative_to(repo.path).as_posix()
        base = "" if base == "." else base + "/"
        # a folder is skipped when anything inside it would be excluded, or when it is a
        # repository of its own inside a repository
        keep = []
        for d in sorted(dirnames):
            if _match(f"{base}{d}/x", excludes):
                continue
            own = os.path.exists(os.path.join(dirpath, d, ".git"))
            if own and inside:
                continue
            in_repo[os.path.realpath(os.path.join(dirpath, d))] = inside or own
            keep.append(d)
        dirnames[:] = keep
        if counts is not None:
            counts[base.rstrip("/")] = len(filenames)
        for name in sorted(filenames):
            if md_only and not name.lower().endswith(".md"):
                continue          # cheap: most of a big folder is not markdown at all
            rel = base + name
            if _match(rel, repo.include) and not _match(rel, excludes):
                out.append(rel)
    return sorted({f"{repo.key(rel)}/README.md" if repo.join(rel) else rel for rel in out})


def heaviest(counts: dict[str, int], n: int = 3) -> list[tuple[str, int]]:
    """The folders that hold most of a walk's files: for each of the `n` largest top-level folders, the folder
    reached by going down while one child holds at least four fifths of its parent's files. So a dataset deep
    inside a project is named by its own path, which is what an exclude pattern needs."""
    total: dict[str, int] = {}
    for folder, k in counts.items():
        parts = folder.split("/") if folder else []
        for d in range(len(parts) + 1):
            key = "/".join(parts[:d])
            total[key] = total.get(key, 0) + k
    children: dict[str, list[str]] = {}
    for f in total:
        if f:
            children.setdefault(f.rpartition("/")[0], []).append(f)
    out = []
    for top in sorted(children.get("", []), key=lambda f: (-total[f], f))[:n]:
        f = top
        while True:
            big = max(children.get(f, []), key=lambda k: (total[k], k), default=None)
            if big is None or total[big] < 0.8 * total[f]:
                break
            f = big
        out.append((f, total[f]))
    return out


def tree(paths: list[str]) -> list[tuple[str, str | None]]:
    """(key, source file) for every document, parents first. A folder's key is its path and its
    source is its README.md, when it has one. A README at the repo root is an ordinary page."""
    keys: dict[str, str | None] = {}
    for rel in paths:
        parts = rel.split("/")
        for depth in range(1, len(parts)):
            keys.setdefault("/".join(parts[:depth]), None)
    for rel in paths:
        parent, name = rel.rpartition("/")[0], rel.rpartition("/")[2]
        if parent and name.lower() == "readme.md":
            keys[parent] = rel
        else:
            keys[rel] = rel
    return sorted(keys.items(), key=lambda kv: (kv[0].count("/"), kv[0]))



def outline_hunks(base: str, current: str) -> list[tuple[list[str], list[str]]]:
    """An edit in Outline as hunks, each (lines it removed, lines it added), blank lines left out."""
    a, b = base.splitlines(), current.splitlines()
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op != "equal":
            out.append(([x for x in a[i1:i2] if x.strip()], [x for x in b[j1:j2] if x.strip()]))
    return out


def outline_edit(base: str, current: str) -> tuple[list[str], list[str]]:
    """The non-blank lines an edit in Outline added (or changed to) and the ones it removed, from
    the text at the last sync to the text now. A removed line that is still somewhere in the
    document is not counted as removed."""
    a, b = base.splitlines(), current.splitlines()
    added, removed = [], []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op in ("replace", "insert"):
            added += [line for line in b[j1:j2] if line.strip()]
        if op in ("replace", "delete"):
            removed += [line for line in a[i1:i2] if line.strip()]
    still = {line.strip() for line in b}
    return added, [line for line in removed if line.strip() not in still]


#: what a document's detail says when its whole text was replaced instead of patched
REPLACED = "replaced: no person had edited it and it had no comments"


#: ⭐ A PAGE WITH MORE CHANGED LINES THAN THIS IS SENT WHOLE, WHEN A REPLACE CAN LOSE NOTHING (Syncer.replaceable). Each
#: patch is one call, one revision and one event in Outline, so a page whose 300 links all lead somewhere else would
#: take 300 of each, where one replace does the same. A page with a comment or a person's edit is always patched.
MANY_LINES = 20


def lines_changed(current: str, target: str) -> int:
    """How many lines of the target the document does not have yet."""
    have = set(current.split("\n"))
    return sum(line not in have for line in target.split("\n"))


#: how many canonical texts are kept. One is stored per version of a file and is read again only
#: while that version is current, so older ones were only filling the store.
CANON_KEEP = 300


#: the most characters Outline takes in one document's text (its own limit, 1,536,000). A file over it
#: cannot be published at all, so margin says so in plain words instead of sending it to be refused.
MAX_TEXT = 1_536_000


def under_limit(hunks: list[tuple[str, str]], size: int, limit: int | None = None) -> list[tuple[str, str]]:
    """The hunks in an order that never takes the text past Outline's limit on the way. Outline refuses a patch whose
    result is over the limit, so a document near it that must lose a large part and gain a smaller one fails when the
    gain comes first, though the end result fits. When the planned order would pass the limit, the hunks that shrink
    the text go first, each group in its planned order; otherwise the planned order stands."""
    limit = MAX_TEXT if limit is None else limit
    running = size
    for find, repl in hunks:
        running += len(repl) - len(find)
        if running > limit:
            return ([h for h in hunks if len(h[1]) < len(h[0])] +
                    [h for h in hunks if len(h[1]) >= len(h[0])])
    return hunks


#: the answers that are about the piece sent and not about Outline or the key: it is not valid (400), or
#: Outline failed on it (500). One is set aside and the other pieces go on (Syncer.converge).
#: ⚠️ 404 is one of them too. Outline answers 404 to every error of its own whose words hold "not found", also to "The
#: specified text was not found in the document". A document that is gone answers 404 again when it is read back.
PIECE_REFUSED = (400, 404, 500)


class Syncer:
    def __init__(self, outline: Outline, store: Store, repo: Repo, full: bool = False, walk: bool = True,
                 slow_walk_seconds: float = 5.0, repos: list[Repo] | None = None, check: TextCheck | None = None):
        self.o, self.s, self.repo = outline, store, repo
        self.repos = repos or [repo]        # every repo margin publishes, so a link can lead into another one
        self.check = check      # the program that reads a text before it is sent, or None
        self.asked = False      # True while a person or a chat asks for these files: a file kept back is read again
        self._unread: set[str] | None = None      # the documents that went out while the check could not run
        self.full = full        # also fetch documents whose file did not change
        # False: re-read only the files margin already publishes (known), no walk for new ones
        self.walk = walk
        self.slow_walk_seconds = slow_walk_seconds
        self._collection: str | None = None
        #: each document this syncer began to change: its text before, and the text it should have
        self._sent: dict[str, tuple[str, str]] = {}
        #: the links of each page this syncer read that lead to no document, as written
        self.unpublished: dict[str, list[str]] = {}
        #: the files of joined folders that the check keeps off their page, each said once
        self.left_out: list[Result] = []

    # ---- the collection and the scratch draft
    @property
    def collection(self) -> str:
        if self._collection is None:
            key = f"collection:{self.repo.name}"
            cid = self.s.get(key)
            if cid:
                try:
                    self.o.data("collections.info", {"id": cid})
                except OutlineError as e:
                    if e.status != 404:
                        raise
                    cid = None
            if not cid:
                cid = self.o.ensure_collection(
                    self.repo.name, f"Markdown from {self.repo.name}, published by margin.")["id"]
                self.s.put(key, cid)
            self._collection = cid
        return self._collection

    def canonical(self, body: str) -> str:
        """`body` as Outline itself writes it back, via a private draft only margin uses."""
        if not body.strip():
            return ""
        h = hashlib.sha256(body.encode()).hexdigest()
        cached = self.s.get(f"canon:{h}")
        if cached is not None:
            return cached
        key = "scratch:" + self.repo.name
        sid = self.s.get(key)
        doc = None
        if sid:
            try:
                doc = self.o.replace(sid, body)
            except OutlineError as e:
                if e.status != 404:
                    raise
        if doc is None:
            doc = self.o.data("documents.create", {"collectionId": self.collection,
                                                   "title": "margin scratch (private draft)",
                                                   "text": body, "publish": False})
            self.s.put(key, doc["id"])
        text = doc["text"]
        self.s.put(f"canon:{h}", text)
        self.s.trim("canon:", CANON_KEEP)
        return text

    def resolve(self, body: str, base: Path, doc_id: str) -> str:
        """`body` with each local picture it shows uploaded as an attachment of `doc_id` and
        pointed at. A picture already uploaded for this document with the same content is reused."""
        pics = images.local(body, base)
        if not pics:
            return body
        urls = {}
        for ref, path in pics:
            data = path.read_bytes()
            key = f"image:{doc_id}:{hashlib.sha256(data).hexdigest()}"
            url = self.s.get(key)
            if url is None:
                url = self.o.upload(path.name, images.TYPES[path.suffix.lower()], data, doc_id)
                self.s.put(key, url)
            urls[ref] = url
        return images.point(body, urls)

    # ---- links to other published files
    def _document(self, rel: str) -> tuple[str, str] | None:
        """(repo, key) of the document a path leads to, the path relative to this repo. A file outside this repo, or
        one it does not publish, is looked for in the other repos."""
        ways = [(self.repo.name, rel)]
        full = os.path.normpath(os.path.join(self.repo.path, rel))
        for other in self.repos:
            if other.name != self.repo.name:
                inside = os.path.relpath(full, other.path).replace(os.sep, "/")
                ways.append((other.name, inside))
        for name, path in ways:
            if path == "." or path.startswith(".."):
                continue
            key = next((r.key(path) for r in (self.repo, *self.repos) if r.name == name), path)
            if self.s.doc_id(name, key):
                return name, key
        return None

    def leads(self, key: str, src: str | None, body: str) -> dict[str, str]:
        """{link as written: its address in Outline} for each link of a page that leads to a document. The other
        links to files stay as they are and are kept in `unpublished`."""
        if not src:
            return {}
        folder = PurePosixPath(src).name.lower() == "readme.md" and PurePosixPath(key).name.lower() != "readme.md"
        here = key if folder else key.rpartition("/")[0]
        where, nowhere = {}, []
        for ref in links.refs(body):
            path, section = links.parts(ref)
            if not path:                                  # a section of the page itself
                at = links.section(body, section) if section else None
                if at:
                    where[ref] = f"#{at}"
                continue
            hit = self._document(links.target(here, path))
            if hit is None:
                nowhere.append(ref)
                continue
            address = f"/doc/{self.s.doc_id(*hit)}"
            if section:
                # the other page as it was last published, which is what the reader finds behind the link
                there = split_title(links.without_digest(self.s.doc(*hit)["base_repo"] or ""), "")[1]
                at = links.section(there, section)
                address += f"#{at}" if at else ""
            where[ref] = address
        self.unpublished[key] = nowhere
        return where

    def links_to_nothing(self, rel: str) -> str:
        """The links of a file just published that lead to no document, in words."""
        return unpublished_words(self.unpublished.get(self.repo.key(rel)) or [])

    def _unsaid(self, key: str) -> str:
        """The page's links that lead to no document, in words, once for each set of them; "" when that was said."""
        refs = self.unpublished.get(key) or []
        said = f"unpublished:{self.repo.name}:{key}"
        now = "\n".join(refs)
        if (self.s.get(said) or "") == now:
            return ""
        self.s.put(said, now)
        return unpublished_words(refs)

    # ---- one pass
    def run(self) -> list[Result]:
        with repo_lock(self.s, self.repo.name):
            return self._run()

    def publish(self, rels: list[str]) -> list[tuple[str, dict]]:
        """Publish just these repo-relative files (and the folders above them) now, and return
        (path, document) for each, so a caller can hand out links without waiting for a pass."""
        return [(rel, doc) for rel, doc, _status, _detail in self.publish_status(rels)]

    def publish_status(self, rels: list[str], root: Path | None = None
                       ) -> list[tuple[str, dict, str, str]]:
        """`publish`, with each file's sync status after it ("ok", "conflict", "cannot-patch",
        "drift", "outline-edited", ...) and its detail. Only "ok" means the document now says
        what the file says; anything else means the link points at an older or different text.
        When Outline cannot be reached, the file at hand is "unreachable" and so is each file after it, which is
        not tried: every try waits for its own timeout, and the files before it still get their links."""
        out, waits = [], set()
        with repo_lock(self.s, self.repo.name):
            if root is not None and Path(root).resolve() != self.repo.path.resolve():
                for rel in rels:                          # linked from a worktree: pin them
                    if self._waits(rel, Path(root)):
                        waits.add(rel)                    # one file of a joined page is no page of its own
                    elif not self.repo.join(rel):
                        self.pin(self.repo.key(rel), Path(root) / rel)
            wanted = set()
            for rel in rels:
                parts = rel.split("/")
                wanted.update("/".join(parts[:d]) for d in range(1, len(parts)))
                wanted.add(self.repo.key(rel))
            errors, down = {}, {}
            todo = [(key, src) for key, src in tree(files(self.repo)) if key in wanted]
            done = {key for key, _ in todo}
            todo += [(key, None) for key in sorted((wanted - done) & set(self.pins()))   # only in a worktree so far
                     if self.source(key, None) is not None]
            self.asked = True
            for key, src in todo:
                if down:
                    down[key] = "not tried after that, so its document is as it was"
                    continue
                try:
                    errors.update(self._one_or_error(key, src))
                except UNREACHABLE as e:
                    down[key] = unreachable(e)
            for rel in rels:
                key = self.repo.key(rel)
                row = self.s.doc(self.repo.name, key)
                if key in down:
                    out.append((rel, None, "unreachable", down[key]))
                elif row:
                    try:
                        d = self.o.document(row["doc_id"])
                    except UNREACHABLE as e:
                        out.append((rel, None, "unreachable", unreachable(e)))
                        continue
                    # an error can come after some pieces are on the page, so what it has now is read, not assumed
                    before, target = self._sent.get(key, (d["text"], None))
                    page = ("The document is as it was before: nothing was sent" if target is None else
                            standing(before, d["text"], target))
                    out.append((rel, d, "error", f"{errors[key]}. {page}") if key in errors else
                               (rel, d, "held", self.held(rel)) if self.repo.join(rel) and self.held(rel) else
                               (rel, d, "waiting", f"it is one part of the page of {key}, and it stands there as soon "
                                                   "as it is in the main folder") if rel in waits else
                               (rel, d, row["status"] or "ok", row["detail"] or ""))
                elif key in errors:
                    out.append((rel, None, "error", errors[key]))
                elif self.s.get(f"too-big:{self.repo.name}:{key}") is not None:
                    out.append((rel, None, "too-big", "the file is over Outline's limit of "
                                f"{MAX_TEXT:,} characters, so no document was made. Split it into smaller files"))
                elif self.held(key) is not None:
                    out.append((rel, None, "held", self.held(key)))
        return out

    def _waits(self, rel: str, root: Path) -> bool:
        """Whether a file of a joined folder is in the worktree `root` and not, or not yet so, in the main folder."""
        if not self.repo.join(rel):
            return False
        here, there = root / rel, self.repo.path / rel
        return here.exists() and not (there.exists() and there.read_bytes() == here.read_bytes())

    def text(self, src: str | None) -> str:
        """What a page says: its file, or for a joined folder its README and then each other file, in the order of
        their names. A file that the check keeps back is left out, and the others still go out (left_out)."""
        if not src:
            return ""
        folder = self.repo.join(src)
        if not folder:
            return (self.repo.path / src).read_text(errors="replace")
        parts = []
        for rel in self.joined_files(folder):
            text = (self.repo.path / rel).read_text(errors="replace")
            kept = self._keep_back(rel, None, rel, text)
            if kept is None:
                parts.append(text.strip("\n"))
            elif kept.action == "held":
                self.left_out.append(kept)
        text = "\n\n".join(parts) + "\n"
        # the first line of a file is not the title of them all
        return text if parts and self._has_readme(folder) and text.lstrip().startswith("# ") else \
            f"# {PurePosixPath(folder).name}\n\n{text}"

    def joined_files(self, folder: str) -> list[str]:
        """The files that are the page of a joined folder, its README first."""
        try:
            names = [e.name for e in os.scandir(self.repo.path / folder) if e.is_file()]
        except OSError:
            return []
        excludes = ALWAYS_EXCLUDE + self.repo.exclude
        rels = (f"{folder}/{n}" for n in sorted(names, key=lambda n: (n.lower() != "readme.md", n)))
        return [r for r in rels if _match(r, self.repo.include) and not _match(r, excludes)]

    def _has_readme(self, folder: str) -> bool:
        first = next(iter(self.joined_files(folder)), "")
        return first.lower().endswith("/readme.md") and self.held(first) is None

    def _one_or_error(self, key: str, src) -> dict[str, str]:
        """Publish one document; {key: what Outline said} when Outline refuses it, so the files linked with it still
        publish and get their links, as a pass already does."""
        try:
            self.one(key, src)
        except OutlineError as e:
            return {key: str(e)}
        return {}

    def accept_file(self, rel: str, root: Path | None = None) -> Result:
        """Let the file's side win a conflict that no person made: the document's text since the
        last sync was written only by margin's own user, and nobody has commented on it. Outline's
        current text becomes the base, so the next pass sees only the file's change and patches it
        in. Anything a person did refuses it, because their edit or their comment's anchor would be
        lost; then ask them."""
        key = self.repo.key(rel)
        with repo_lock(self.s, self.repo.name):
            row = self.s.doc(self.repo.name, key)
            if row is None:
                return Result(key, "refused", "it was never published; margin link publishes it")
            if (root is not None and Path(root).resolve() != self.repo.path.resolve()
                    and not self.repo.join(rel)):
                self.pin(key, Path(root) / rel)          # the worktree's version is the file
            if row["status"] in ("ok", None):
                return Result(key, "refused", "there is no conflict: the document matches the file")
            src = dict(tree(files(self.repo))).get(key)
            kept = self._refused_by_check(key, row, self.source(key, src))
            if kept:
                return kept
            me = self.o.me()["id"]
            notes = list(self.o.comments(document_id=row["doc_id"]))
            if notes:
                return Result(key, "refused", f"{len(notes)} comment(s) on the document; answer them "
                                              "first, because the file's text would move their anchors")
            doc = self.o.document(row["doc_id"])
            people = self.people_since(row, doc, me)
            if people:
                return Result(key, "refused", f"edited in Outline by {', '.join(sorted(people))} "
                                              "since the last sync; ask them which text is right")
            # Outline's text becomes the base, and the file's baseline is cleared so the next step
            # patches the file in even when only Outline had moved (outline-edited)
            self.s.save_doc(self.repo.name, key, row["doc_id"], row["collection_id"],
                            "", doc["text"], "ok", None, updated_at=doc.get("updatedAt"))
            r = self.one(key, src)
            if r.action not in ("cannot-patch", "drift"):
                return r
            # Nobody but margin wrote it and nothing is anchored in it, so the whole text may be
            # replaced, the same reason an empty document is replaced (a replace drops comment
            # anchors, and here there are none).
            file = self.repo.path / self.source(key, src)
            text = self.text(self.source(key, src))
            title, body = split_title(text, PurePosixPath(key).name)
            where = self.leads(key, self.source(key, src), body)
            ident = text + images.digest(body, file.parent) + links.digest(where)
            after = self.o.replace(row["doc_id"], links.swap(self.resolve(body, file.parent, row["doc_id"]), where.get))
            self.s.save_doc(self.repo.name, key, row["doc_id"], row["collection_id"],
                            ident, after["text"], "ok",
                            "the file replaced the document (no person had edited it, no comments)",
                            updated_at=after.get("updatedAt"))
            return Result(key, "patched", "replaced: no person had edited it and it had no comments")

    # ---- files linked from a worktree
    # ⚠️ EVERY CHAT WORKS IN ITS OWN GIT WORKTREE (2026-10-12), and margin read only the main
    # folder, so a new document was published by copying it there by hand. A file linked from a
    # worktree is PINNED: until the main folder has the same text (or the worktree file is gone),
    # the sync pass publishes the worktree's version instead of the main folder's older one, and
    # does not mark a file that exists only in the worktree as missing.
    def _pin_key(self, key: str) -> str:
        return f"pin:{self.repo.name}:{key}"

    def pin(self, key: str, file: Path) -> None:
        self.s.put(self._pin_key(key), str(Path(file).resolve()))

    def pins(self) -> dict[str, Path]:
        prefix = self._pin_key("")
        rows = self.s.with_prefix(prefix)
        return {r["k"][len(prefix):]: Path(r["v"]) for r in rows if r["v"]}

    def unpin(self, key: str) -> None:
        self.s.db.execute("DELETE FROM kv WHERE k=?", (self._pin_key(key),))

    def accept_merged(self, rel: str, root: Path | None = None, undo: tuple[str, ...] = ()) -> Result:
        """Settle a conflict a person made, once their Outline edit has been copied into the file.
        Every line they added or changed since the last sync must be in the file as Outline writes
        it, and no line they removed may be in it; otherwise it refuses and names the line, so
        their edit is never lost. Then Outline's text becomes the base and the file is patched in,
        which leaves every comment anchored on text the file did not change.

        `undo` names parts of their edit the person agreed to undo (2026-10-13: a heading marker and
        a deleted phrase that were slips while reviewing on a phone). A line of their edit that
        contains one of them is not required in the file, so the file's version wins there."""
        key = self.repo.key(rel)
        with repo_lock(self.s, self.repo.name):
            row = self.s.doc(self.repo.name, key)
            if row is None:
                return Result(key, "refused", "it was never published; margin link publishes it")
            if (root is not None and Path(root).resolve() != self.repo.path.resolve()
                    and not self.repo.join(rel)):
                self.pin(key, Path(root) / rel)          # the worktree's version is the file
            src = self.source(key, dict(tree(files(self.repo))).get(key))
            if src is None:
                return Result(key, "refused", "the file is gone")
            now = self.o.document(row["doc_id"])
            current = now["text"]
            if current == row["base_outline"]:
                return Result(key, "refused", "nobody edited the document in Outline since the "
                                              "last sync; margin link publishes the file")
            file = self.repo.path / src
            title, body = split_title(self.text(src), PurePosixPath(key).name)
            plain = self.resolve(body, file.parent, row["doc_id"])
            target = self.canonical(links.swap(plain, self.leads(key, src, body).get))
            agreed = [u for u in undo if u.strip()]
            if agreed:
                # a hunk the person agreed to undo is left out whole: its new lines and the lines
                # they replaced, so the file's version of that place wins
                kept = [(r, a) for r, a in outline_hunks(row["base_outline"], current)
                        if not any(u in ln for u in agreed for ln in r + a)]
                still = {ln.strip() for ln in current.splitlines()}
                added = [ln for _, a in kept for ln in a]
                removed = [ln for r, _ in kept for ln in r if ln.strip() not in still]
            else:
                added, removed = outline_edit(row["base_outline"], current)
            have = {line.strip() for line in target.splitlines()}
            missing = [line for line in added if line.strip() not in have]
            if missing:
                # a line they changed while its link still was the file's path: the same line, spelled as it was then
                have |= {line.strip() for line in self.canonical(plain).splitlines()}
                missing = [line for line in missing if line.strip() not in have]
            kept = [line for line in removed if line.strip() in have]
            if missing or kept:
                said = [f"lacks {m.strip()[:80]!r}" for m in missing[:3]]
                said += [f"still has {k.strip()[:80]!r}, which was removed in Outline" for k in kept[:3]]
                return Result(key, "refused", "the file does not carry the Outline edit: "
                                              + ", ".join(said))
            held = self._refused_by_check(key, row, src)
            if held:
                return held
            # Outline's text is the base now, and the file's baseline is cleared so the next step
            # patches the file in even when the file had not moved since the last sync
            self.s.save_doc(self.repo.name, key, row["doc_id"], row["collection_id"],
                            "", current, "ok", None, updated_at=now.get("updatedAt"))
            return self.one(key, src)

    def source(self, key: str, src: str | None) -> str | None:
        """Where `key`'s text comes from: its pinned worktree file while that differs from the main
        folder's, else the main folder's file. A pin lifts itself once the main folder caught up or
        the worktree file is gone."""
        pinned = self.pins().get(key)
        if pinned is None:
            return src
        if not pinned.exists():
            self.unpin(key)
            return src
        main = self.repo.path / src if src else None
        if main is not None and main.exists() and main.read_bytes() == pinned.read_bytes():
            self.unpin(key)
            return src
        return str(pinned)

    def known(self) -> list[str]:
        """The source files of the documents margin already has for this repo, found without walking: a file's
        own path, and a folder's README. A new file is found by the next walk; until then only these are read,
        which on a large tree costs a stat each instead of the walk."""
        import os
        excludes = ALWAYS_EXCLUDE + self.repo.exclude
        out = set()
        for row in self.s.names(self.repo.name):
            if row["status"] == "missing-file":
                # the walk decided it is not one of the repo's files (gone, or now inside a repository of its own,
                # or excluded); reading it here would mark it found and the next walk would mark it gone again
                continue
            p = row["path"]
            f = self.repo.path / p
            if f.is_file():
                rel = p
            elif p in self.repo.joined:
                rel = f"{p}/README.md" if self.joined_files(p) else None
            elif f.is_dir():
                rel = next((f"{p}/{n}" for n in sorted(os.listdir(f)) if n.lower() == "readme.md"), None)
            else:
                rel = None
            if rel and (p in self.repo.joined
                        or _match(rel, self.repo.include) and not _match(rel, excludes)):
                out.add(rel)
        return sorted(out)

    def walked(self) -> tuple[list[str], list[Result]]:
        """files(), and when it took longer than slow_walk_seconds, a result naming its largest folders, once a
        day for each repo, so the folder to exclude is found by name rather than paid for every pass."""
        counts: dict[str, int] = {}
        began = time.monotonic()
        paths = files(self.repo, counts)
        took = time.monotonic() - began
        said = f"slow-walk:{self.repo.name}"
        today = time.strftime("%Y-%m-%d")
        if took < self.slow_walk_seconds or self.s.get(said) == today:
            return paths, []
        self.s.put(said, today)
        big = ", ".join(f"{f} ({k:,} files)" for f, k in heaviest(counts))
        return paths, [Result("", "slow-walk", f"the walk took {took:.1f} s over {len(counts):,} folders and "
                                               f"{sum(counts.values()):,} files; largest: {big}")]

    def _run(self) -> list[Result]:
        if self.walk:
            paths, results = self.walked()
        else:
            paths, results = self.known(), []
        seen = set()
        for key, src in tree(paths):
            seen.add(key)
            try:
                results.append(self.one(key, src))
            except OutlineError as e:
                results.append(Result(key, "error", str(e)))
        for key in sorted(set(self.pins()) - seen):        # files so far only in a worktree
            if self.source(key, None) is None:
                continue          # the pin lifted and the main folder has no file: missing, below
            seen.add(key)
            try:
                results.append(self.one(key, None))
            except OutlineError as e:
                results.append(Result(key, "error", str(e)))
        results += self.left_out
        for row in self.s.names(self.repo.name):
            # a pass that did not walk knows only that a path is gone from the disk, not that a folder still
            # standing has no file margin publishes, so it leaves that to the walk
            if (row["path"] not in seen and row["status"] != "missing-file"
                    and (self.walk or not (self.repo.path / row["path"]).exists())):
                self.s.mark(self.repo.name, row["path"], "missing-file",
                            "the file is gone from the repo; the document is kept")
                results.append(Result(row["path"], "missing-file"))
        prefix = self._read_key("")
        for k in self.s.with_prefix(prefix):               # the check's answer about a file ends with the file
            path = k["k"][len(prefix):]
            if self.repo.join(path) and (self.repo.path / path).exists():
                continue                                   # one part of a joined page
            if path not in seen and (self.walk or not (self.repo.path / path).exists()):
                self.s.db.execute("DELETE FROM kv WHERE k=?", (k["k"],))
        return results

    def _send(self, send, doc_id: str, *piece: str) -> tuple[str, OutlineError | None]:
        """Send one piece of a change. The document's text after it, and Outline's refusal when it refused this
        piece, read back because a 500 does not say whether the piece was saved. An answer about anything else (the
        key, the rate, an Outline that is not up) is raised, since the next piece would only get it again."""
        try:
            return send(doc_id, *piece)["text"], None
        except OutlineError as e:
            if e.status not in PIECE_REFUSED:
                raise
            return self.o.document(doc_id)["text"], e

    def converge(self, doc_id: str, current: str, target: str, tries: int = 4) -> None:
        """Patch until Outline's text is the target. Every patch's result is checked against what
        it should have produced; on a difference, re-plan from what Outline really has, with
        patches that cross one more block boundary."""
        refusal: OutlineError | None = None
        if target.startswith(current) and target[len(current):].startswith("\n\n"):
            # only new blocks at the end: append them, which leaves every existing block alone
            current, refusal = self._send(self.o.append, doc_id, target[len(current):])
            if spelled_alike(current, target):
                return
        # ⚠️ ONE HUNK OUTLINE WILL NOT TAKE MUST NOT STOP THE OTHERS (2026-10-12). Outline keeps an
        # empty paragraph a patch tries to remove (it reads as a third newline between blocks), and
        # the hunks go bottom-up, so that one hunk used to end the pass and every change above it
        # (a report's intro, its title) never landed. A hunk whose result differs from what it
        # should have produced is set aside, and the rest are re-planned from what Outline has;
        # only when nothing else is left do the hunks widen across more block boundaries.
        # ⛔ AND A HUNK OUTLINE ANSWERS WITH AN ERROR IS SET ASIDE THE SAME WAY. The rule above read only the text
        # that came back, so an exception (a 500 on a part of a picture's address) still ended the pass, with the
        # hunks below it on the page and the ones above it not, on every pass.
        failed: set = set()
        stuck = "Outline's text still differs from the file after widening"
        widen = 0
        budget = 2 * len(plan(current, target, 0)) + 4 * tries
        # ⭐ OUTLINE SPELLS SOME TEXT TWO WAYS (2026-10-16). Saved whole, two literal asterisks are `\**`
        # and a paragraph's lines end in plain newlines; saved through a patch, the same text comes
        # back as `\*\*` and with hard breaks (a backslash at each line's end). The target is the
        # whole-body spelling, so those hunks never matched and fifteen documents stayed at
        # cannot-patch, retried on every pass. Lines spelled alike keep Outline's own spelling
        # (patches.adopt), and a result spelled alike counts as the one expected.
        while budget > 0 and not spelled_alike(current, target):
            try:
                planned = plan(current, adopt(current, target), widen)
            except CannotPatch as e:
                stuck = str(e)       # it cannot be planned any wider; what was refused is still the reason
                break
            hunks = under_limit([h for h in planned if h not in failed], len(current))
            if not hunks:
                if widen + 1 >= tries:
                    break
                widen += 1
                continue
            for find, repl in hunks:
                budget -= 1
                if find not in current:
                    # ⛔ planned to follow a hunk that was set aside or spelled differently: plan
                    # again from what Outline has. It used to end the pass with "find text not present"
                    break
                expected = apply(current, [(find, repl)])
                before, refused = current, None
                for piece in filter(None, (through_empty(before, find, repl), (find, repl))):
                    current, refused = self._send(self.o.patch, doc_id, *piece)
                    if current != before:
                        break
                refusal = refused or refusal
                if current != expected:
                    if not spelled_alike(current, expected):
                        failed.add((find, repl))
                    break
        if not same_text(current, target):
            raise CannotPatch(f"Outline refused a piece of it: {refusal}" if refusal else stuck) from refusal

    def people_since(self, row, doc: dict, me: str | None = None) -> set[str]:
        """Who other than margin's own account has written the document since margin last did. When
        margin recorded the document's updatedAt at that write and it has not moved, nobody has, and
        Outline is not asked again. Otherwise the last editor and every revision saved since the write
        are read."""
        seen = row["outline_updated_at"]
        if seen and doc.get("updatedAt") == seen:
            return set()
        me = me or self.o.me()["id"]
        since = (row["synced_at"] or 0) - 60
        people = set()
        for r in self.o.paged("revisions.list", {"documentId": row["doc_id"]}):
            who = r.get("createdBy") or {}
            if who.get("id") != me and _epoch(r.get("createdAt")) > since:
                people.add(who.get("name") or who.get("id") or "someone")
        last = doc.get("updatedBy") or {}
        if last.get("id") not in (None, me):
            people.add(last.get("name") or "someone")
        return people

    def edited_since(self, row, doc: dict) -> bool:
        """Whether a person has edited the document in Outline since margin last wrote it, read when
        margin is about to write it again. A document whose updatedAt is the one margin recorded has
        had no write since, so a text that differs is Outline's own rendering. A moved updatedAt is a
        person's edit when the last editor or a revision since margin's write is someone else. A
        document synced before margin recorded the time keeps the older rule (only_margin_edited).
        An answer Outline withholds counts as an edit, so a person's text is never written over."""
        if not row["outline_updated_at"]:
            return not self.only_margin_edited(doc)
        try:
            return bool(self.people_since(row, doc))
        except OutlineError:
            return True

    def only_margin_edited(self, doc: dict) -> bool:
        """Whether nobody but margin's own account has edited this document: its last editor is
        margin and every saved revision was made by margin. Then a difference from the baseline
        is margin's own (an earlier pass stopped part way), not a person's edit. Any other editor,
        or no answer, keeps the person's edit safe."""
        last = (doc.get("updatedBy") or {}).get("id")
        if not last:
            return False
        try:
            me = (self.o.me() or {}).get("id")
            if last != me:
                return False
            revs = self.o.revisions(doc["id"])
        except OutlineError:
            return False
        return bool(revs) and all((r.get("createdBy") or {}).get("id") == me for r in revs)

    def replaceable(self, doc_id: str, doc: dict) -> bool:
        """Whether the whole text of this document may be replaced without losing anything a person
        made: nobody but margin has edited it (only_margin_edited) and no comment is anchored in
        it. Any comment, or any answer Outline withholds, keeps it patch-only."""
        if not self.only_margin_edited(doc):
            return False
        try:
            return not list(self.o.comments(document_id=doc_id))
        except OutlineError:
            return False

    def _parent_id(self, key: str) -> str | None:
        parent = key.rpartition("/")[0]
        if not parent:
            return None
        row = self.s.doc(self.repo.name, parent)
        return row["doc_id"] if row else None

    def one(self, key: str, src: str | None) -> Result:
        self._sent.pop(key, None)
        src = self.source(key, src)
        name = PurePosixPath(key).name
        fallback = name[:-3] if name.lower().endswith(".md") else name
        joined = key in self.repo.joined
        text = self.text(src)
        title, body = split_title(text, fallback)
        title = clamp_title(title)
        base = (self.repo.path / src).parent if src else self.repo.path
        # what margin compares: the file, plus each picture's content (a changed picture is a change) and the
        # document each link leads to (a page that names a file published later than itself is published again)
        where = self.leads(key, src, body)
        ident = text + images.digest(body, base) + links.digest(where)
        row = self.s.doc(self.repo.name, key)
        size = len(body)
        if row is not None and row["text_len"] != size:
            self.s.set_text_len(self.repo.name, key, size)
        if size > MAX_TEXT:
            return self._too_big(key, row, ident, size, joined)
        if row is None or row["status"] == "too-big":     # under the limit again: published as usual
            self.s.db.execute("DELETE FROM kv WHERE k=?", (f"too-big:{self.repo.name}:{key}",))

        kept = None if joined else self._keep_back(key, row, src, text)      # a joined page asked for each file
        if kept:
            return kept

        if row is None:
            # a picture is attached to its document, so a document with pictures is made first
            # and filled once it has an id (it is new: no comment can be anchored in it yet)
            pics = images.local(body, base)
            linked = links.swap(body, where.get)
            doc = self.o.create_document(self.collection, title, "" if pics else linked,
                                         self._parent_id(key))
            if pics:
                doc = self.o.replace(doc["id"], self.resolve(linked, base, doc["id"]))
            self.s.save_doc(self.repo.name, key, doc["id"], self.collection, ident, doc["text"],
                            updated_at=doc.get("updatedAt"))
            return Result(key, "created", self._unsaid(key))

        repo_changed = ident != row["base_repo"]
        failed_key = f"failed:{row['doc_id']}"
        # ⭐ THE VERSION TRIED DECIDES, NOT WHETHER THE FILE MOVED: a file put back to its baseline while its
        # document is in cannot-patch or drift is converged back once (below), and that version is then
        # held to the same rule, or it would be patched on every pass again
        if (row["status"] == "cannot-patch" and not self.full
                and self.s.get(failed_key) == ident):
            # ⛔ NOT AGAIN FOR THE SAME FILE (2026-10-14). Every patch is an update to the document
            # (a revision, a webhook delivery), and a version Outline would not take was sent again
            # on every pass: 81,566 updates in a day on 17 documents. It is tried again when the file
            # changes, or with --full; until then it stays reported as cannot-patch.
            # ⭐ Unless nothing would be lost by replacing it whole (replaceable, 2026-10-26): then it
            # is replaced, once per version of the file, so a chat's `margin link` publishes it
            tried_key = f"replace-tried:{row['doc_id']}"
            if self.s.get(tried_key) != ident:
                self.s.put(tried_key, ident)
                doc = self.o.document(row["doc_id"])
                if self.replaceable(row["doc_id"], doc):
                    body = self.resolve(links.swap(body, where.get), base, row["doc_id"])
                    self.o.replace(row["doc_id"], body)
                    return self._finish(key, row, ident, title, doc["title"], self.canonical(body), REPLACED)
            return Result(key, "cannot-patch", row["detail"] if "detail" in row.keys() else None)
        if (row["status"] == "drift" and not self.full
                and self.s.get(f"drift:{row['doc_id']}") == ident):
            # ⛔ NOR A DRIFT. A document that Outline keeps in a rendering of its own, one that no
            # comparison here forgives, reads as drift after every patch, and the file's baseline
            # does not move, so every pass patched it again: one README took about 5,000 updates an
            # hour, each a revision, an event and a webhook delivery. The patches are sent once for
            # each version of the file, and again with --full; until then it stays reported as drift.
            return Result(key, "drift", row["detail"] if "detail" in row.keys() else None)
        moved_key = f"moved:{row['doc_id']}"
        moved = self.s.get(moved_key)
        refused_key = f"refused:{row['doc_id']}"
        if (row["status"] in ("conflict", "outline-edited") and not (self.full or moved)
                and self.s.get(refused_key) == ident):
            # ⛔ NOR A CONFLICT OR AN OUTLINE EDIT, UNTIL ONE SIDE MOVES. Nothing here can settle it (a person or
            # accept-file does), and reading the document again on every pass only repeated the same answer. The
            # file's side is this version; the Outline side is the poll's flag (Inbox.moved_all).
            return Result(key, row["status"], row["detail"])
        if not (repo_changed or self.full or moved or row["status"] != "ok"):
            # no API call. An edit made in Outline is flagged by the catch-up poll (Inbox.moved), and
            # otherwise found when the file next changes (edited_since below).
            return Result(key, "unchanged")
        try:
            doc = self.o.document(row["doc_id"])
        except OutlineError as e:
            if e.status == 404:
                self.s.db.execute("DELETE FROM kv WHERE k=?", (moved_key,))
                self.s.mark(self.repo.name, key, "deleted-in-outline",
                            "the document was deleted in Outline; margin will not recreate it")
                return Result(key, "deleted-in-outline")
            raise                       # the flag stays, so the next pass reads the document again
        if moved:
            self.s.db.execute("DELETE FROM kv WHERE k=?", (moved_key,))
        current = doc["text"]
        outline_changed = current != row["base_outline"] and self.edited_since(row, doc)

        # a link that leads somewhere else now is no change anybody made in the file
        if outline_changed and links.without_digest(ident) != links.without_digest(row["base_repo"] or ""):
            self.s.mark(self.repo.name, key, "conflict",
                        "both the file and the Outline document changed since the last sync")
            self.s.put(refused_key, ident)
            return Result(key, "conflict")
        if outline_changed:
            self.s.mark(self.repo.name, key, "outline-edited",
                        "the Outline document was edited; the repo file is unchanged")
            self.s.put(refused_key, ident)
            return Result(key, "outline-edited")
        # ⛔ A FILE PUT BACK TO ITS BASELINE IS NOT DONE WHILE MARGIN'S OWN PATCHES MOVED THE DOCUMENT. A pass
        # that ended in cannot-patch or drift had patched the document toward a newer version, so with the
        # file back at the baseline the row was marked ok while Outline still held that newer text. Such a
        # row is converged to the file again, once (the guards above hold the version it was tried at).
        if not repo_changed and row["status"] not in ("cannot-patch", "drift"):
            if row["status"] != "ok":
                self.s.mark(self.repo.name, key, "ok")
            if doc.get("updatedAt") and doc["updatedAt"] != row["outline_updated_at"]:
                # nobody edited it (margin's own write it did not record, or no change to the text), so the
                # poll need not flag it again
                self.s.seen_updated_at(self.repo.name, key, doc["updatedAt"])
            return Result(key, "unchanged")

        body = self.resolve(links.swap(body, where.get), base, row["doc_id"])
        target = self.canonical(body)
        self._sent[key] = (current, target)
        replaced = None
        try:
            if not current.strip():
                self.o.replace(row["doc_id"], body)      # an empty document cannot hold a comment
            elif lines_changed(current, target) > MANY_LINES and self.replaceable(row["doc_id"], doc):
                self.o.replace(row["doc_id"], body)
                replaced = REPLACED
            else:
                self.converge(row["doc_id"], current, target)
        except CannotPatch as e:
            if self.replaceable(row["doc_id"], doc):
                # ⭐ A DOCUMENT NOBODY EDITED AND NOBODY COMMENTED ON IS REPLACED WHOLE (2026-10-26).
                # A chat's plan was published by the serve pass, the chat went on rewriting it, and
                # the patches from the first rendering to the new text failed on its tables ("still
                # differs after widening"), so the chat's own `margin link` met a document it could
                # not change and had to run accept-file by hand. A replace drops comment anchors and
                # a person's edits, so it is only for a document with no comments that no person
                # has edited, the same rule accept_file applies.
                self.o.replace(row["doc_id"], body)
                replaced = REPLACED
            else:
                # ⛔ the patches that did apply changed Outline's text: keep that text as the baseline,
                # or the next pass reads margin's own edits as someone else's and calls it a conflict
                # (2026-10-13, a long plan with tables). The file's baseline stays, so it is retried.
                now = self.o.document(row["doc_id"])
                if isinstance(e.__cause__, OutlineError) and now["text"] == current:
                    raise e.__cause__      # it took nothing at all: an error, and the next pass tries again
                detail = f"{e}. {standing(current, now['text'], target)}"
                self.s.save_doc(self.repo.name, key, row["doc_id"], row["collection_id"],
                                row["base_repo"], now["text"], "cannot-patch", detail,
                                updated_at=now.get("updatedAt"))
                self.s.put(failed_key, ident)          # this version is not sent again (above)
                return Result(key, "cannot-patch", detail)
        return self._finish(key, row, ident, title, doc["title"], target, replaced)

    # ---- the check: a program that reads a text before it is sent
    def _read_key(self, key: str) -> str:
        """Where the check's last answer about a document's file is kept: "<version> clean" or "<version> held <what it
        said>"."""
        return f"read:{self.repo.name}:{key}"

    def _unread_key(self, key: str) -> str:
        return f"unread:{self.repo.name}:{key}"

    def held(self, key: str) -> str | None:
        """What the check said about a file it keeps back, or None."""
        _version, answer, said = ((self.s.get(self._read_key(key)) or "").split(" ", 2) + ["", ""])[:3]
        return said if answer == "held" else None

    def _refused_by_check(self, key: str, row, src: str | None) -> Result | None:
        """The refusal of a file the check keeps back, asked before accept-file or accept-merged writes anything.
        ⛔ They set the document to ok and clear its baseline first, and a file kept back is not sent after that, so its
        document read as ok while it had an older text, and no pass said so again. The whole text counts as new here,
        because with a cleared baseline every line of it is sent."""
        self.asked = True
        if src is None or key in self.repo.joined:      # a joined page is sent without the files kept back
            return None
        kept = self._keep_back(key, row, src, self.text(src), whole=True)
        return kept and Result(key, "refused", f"the check keeps the file back. {kept.detail} Take the line out of the "
                                               "file, and margin link publishes it")

    def _keep_back(self, key: str, row, src: str | None, text: str, whole: bool = False) -> Result | None:
        """The check's answer about a text that would be sent for the first time: the result of a file it keeps back,
        or None when margin goes on as always. Nothing is sent for a file kept back. Its document (if there is one)
        keeps its older text and the status held, and the result says it once for each version of the file, then
        reads as unchanged.

        The program is started once for each version of a file. A text that only lost its end holds nothing new, so
        it is not started for that, nor for the files of a pass in which nothing changed. A document that is held is
        always asked about, because what the program named can be on the page already. `whole` asks about a text that
        is on the page too."""
        if self.check is None or src is None:
            return None
        if self._unread is None:
            prefix = self._unread_key("")
            self._unread = {r["k"][len(prefix):] for r in self.s.with_prefix(prefix)}
        late = key in self._unread                  # it went out while the program could not run
        shown = row is not None and (row["base_repo"] or "").startswith(text)
        if shown and not late and not whole and row["status"] != "held":
            return None
        version = hashlib.sha256(text.encode()).hexdigest()
        kept = (self.s.get(self._read_key(key)) or "").split(" ", 2)
        if kept[0] == version and not late:
            if kept[1] == "clean":
                return None
            if not self.asked:
                return Result(key, "unchanged")
        answer, said = self.check.read(src, text)
        if answer == "unread":
            if f"{self.repo.name}/{src}" not in self.check.unread:
                self.check.unread.append(f"{self.repo.name}/{src}")
            if not late:
                self.s.put(self._unread_key(key), version)
                self._unread.add(key)
            return None
        if late:
            self.s.db.execute("DELETE FROM kv WHERE k=?", (self._unread_key(key),))
            self._unread.discard(key)
        if answer == "clean":
            self.s.put(self._read_key(key), f"{version} clean")
            return None
        detail = f"{said} " + (
            "It is on the page already, because the file went out before the check read it." if shown else
            "The document is as it was before." if row is not None else
            "The page of its folder is published without it." if self.repo.join(src) else "No document was made.")
        self.s.put(self._read_key(key), f"{version} held {detail}")
        if row is not None:
            self.s.mark(self.repo.name, key, "held", detail)
        return Result(key, "held", detail)

    def _too_big(self, key: str, row, ident: str, size: int, joined: bool = False) -> Result:
        """A file Outline would refuse for its length. Nothing is sent. The document (if there is one) keeps
        its older text and the status too-big, and the result says it once for each version of the file,
        then reads as unchanged, so a long-running sync does not repeat it every pass."""
        detail = (f"the files of the folder are {size:,} characters together, over Outline's limit of {MAX_TEXT:,}. "
                  "Move the oldest ones out of the folder" if joined else
                  f"the file is {size:,} characters, over Outline's limit of {MAX_TEXT:,}. Split it into "
                  "smaller files, each under the limit")
        said = f"too-big:{self.repo.name}:{key}"
        first = self.s.get(said) != ident
        self.s.put(said, ident)
        if row is not None and (row["status"] != "too-big" or first):
            self.s.mark(self.repo.name, key, "too-big", detail)
        return Result(key, "too-big", detail) if first else Result(key, "unchanged")

    def _finish(self, key: str, row, ident: str, title: str, doc_title: str, target: str,
                replaced: str | None) -> Result:
        """After the document was patched or replaced: its title, then Outline's text against the
        file's, and the baselines moved only when they match."""
        if title != doc_title:
            self.o.set_title(row["doc_id"], title)
        after_doc = self.o.document(row["doc_id"])
        after = after_doc["text"]
        if after == target:
            status, detail = "ok", replaced
        elif loose(after) == loose(target):
            status, detail = "ok", "only blank lines differ from the file"
        elif spelled_alike(after, target):
            status, detail = "ok", "only Outline's spelling of escapes and line breaks differs from the file"
        elif same_text(after, target):
            status, detail = "ok", "only blank lines and Outline's spelling differ from the file"
        else:
            status, detail = ("drift", "after patching, Outline's text differs from the file as Outline renders it. "
                              + standing(self._sent.get(key, ("", ""))[0], after, target))
            self.s.put(f"drift:{row['doc_id']}", ident)   # this version is not patched again (above)
        # The file's baseline only moves when Outline really matches it, so a failed pass is
        # retried next time instead of being remembered as done.
        self.s.save_doc(self.repo.name, key, row["doc_id"], row["collection_id"],
                        ident if status == "ok" else row["base_repo"], after, status, detail,
                        updated_at=after_doc.get("updatedAt"))
        said = ". ".join(x for x in (detail, self._unsaid(key)) if x)
        return Result(key, "patched" if status == "ok" else "drift", said)
