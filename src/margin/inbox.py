"""Comments in: the webhook receiver, the catch-up poll, and handing ready batches to a notifier.

The webhook is the fast path. The poll is the guarantee: every `poll_seconds` it asks Outline for
comments newer than the newest one it has seen, so a comment made while this process was down or
while the Mac slept is still delivered. Both paths write to the same table, keyed by comment id,
so a comment that arrives both ways is recorded once.

The agent's own comments are recorded as already delivered and with no route, so an app can show
a whole thread while the agent never wakes itself.
"""
from __future__ import annotations

import errno
import hashlib
import hmac
import json
import shutil
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import batch
from .config import Config
from .outline import Outline, OutlineError, comment_text, doc_url, mentions
from .store import Store

# ⛔ NOT documents.update. Outline keeps a row for every delivery for about a week, and every patch margin
# sends is a documents.update of its own, so publishing a long document often made thousands of rows a
# day, most of them about margin's own writes. An edit made in Outline is found when margin next
# publishes the document instead, from its updatedAt and editors (sync.Syncer.edited_since).
EVENTS = ["comments.create", "comments.update"]
#: how many characters before a passage are kept to find it again
BEFORE = 40


def log(msg: str, err: bool = False) -> None:
    """One line of the serve log, opening with the local time, so when something began and how long a pass
    took can be read from the log itself."""
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", file=sys.stderr if err else sys.stdout, flush=True)


def anchor_before(doc: dict | None, comment_id: str) -> str | None:
    """The text before a comment's passage in its paragraph (at most BEFORE characters, "" when the
    passage opens the paragraph), or None when the document has no mark for the comment. A passage's
    words alone can appear many times in a document ("search", "Network"); with the words before it
    a reader finds the place the comment is on."""
    found: list[str] = []

    def text_of(n: dict) -> str:
        if n.get("type") == "text":
            return n.get("text") or ""
        if n.get("type") == "mention":
            return "@" + ((n.get("attrs") or {}).get("label") or "")
        return "".join(text_of(c) for c in n.get("content") or [] if isinstance(c, dict))

    def walk(n) -> None:
        if not isinstance(n, dict) or found:
            return
        kids = [c for c in n.get("content") or [] if isinstance(c, dict)]
        if any(c.get("type") == "text" for c in kids):
            # a block of running text: its marked child opens the passage
            seen = ""
            for c in kids:
                if any(m.get("type") == "comment" and (m.get("attrs") or {}).get("id") == comment_id
                       for m in c.get("marks") or []):
                    found.append(seen[-BEFORE:])
                    return
                seen += text_of(c)
            return
        for c in kids:
            walk(c)

    walk(doc or {})
    return found[0] if found else None


def verify(secret: str | None, header: str | None, body: bytes, tolerance: float = 300) -> bool:
    """Outline-Signature is `t=<ms>,s=<hex>`, the hex being HMAC-SHA256 of `t + "." + body`."""
    if not secret:
        return True
    if not header:
        return False
    parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
    t, s = parts.get("t"), parts.get("s")
    if not t or not s:
        return False
    want = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    try:
        fresh = abs(time.time() - int(t) / 1000) <= tolerance
    except ValueError:
        return False
    return fresh and hmac.compare_digest(want, s)


def route_for(repos: dict, store: Store, document_id: str) -> str | None:
    """Where a document's comments go under the settings as they are now: the route `routes` names for its path,
    else whoever last linked it (recorded by `margin link`), else the repo's route. None when no configured repo
    holds the document."""
    row = store.doc_by_id(document_id)
    repo = repos.get(row["repo"]) if row else None
    if repo is None:
        return None
    return repo.named_route(row["path"]) or store.get(f"author:{document_id}") or repo.route


def routed_now(rows, route_of) -> list[dict]:
    """The waiting comments as dicts, each sent where the settings say NOW. `route_of(document_id)` gives that
    route, once for each document. The route a comment was given when it arrived is kept as `route_at_arrival`,
    for history only.

    A comment waits until its batch is ready or its route stops refusing, and the settings can change in that
    time (a path given its own route, a repo's route renamed, a document linked by someone else). Sending by the
    arrival route sent such a comment to wherever the document USED to go, either a route the notifier now refuses,
    so it reached the fallback route if any, or a route that still exists but no longer owns the document, with
    nothing to show it went to the wrong place. A document no configured repo holds any more keeps the route it
    arrived with, so its comments are still sent somewhere rather than dropped."""
    out, now = [], {}
    for r in rows:
        d = dict(r)
        doc = d["document_id"]
        if doc not in now:
            now[doc] = route_of(doc)
        d["route_at_arrival"] = d["route"]
        d["route"] = now[doc] or d["route"]
        out.append(d)
    return out


#: what nobody heard is kept under this, and tried again this often
UNHEARD, SAY_AGAIN = "unheard:", 60.0


class Inbox:
    def __init__(self, cfg: Config, outline: Outline, store: Store):
        self.cfg, self.o, self.s = cfg, outline, store
        self.agent_id = outline.me()["id"]
        self.repos = {r.name: r for r in cfg.repos}
        self.lock = threading.Lock()
        self.held: dict[str, tuple[float, float]] = {}   # route: (when to try again, the wait that was set)
        self.said: dict[str, str] = {}                     # route: the refusal last printed for it
        # what nobody heard yet: {key: route, text and repository}. Kept, so a new start says it too
        self.unheard = {r["k"][len(UNHEARD):]: json.loads(r["v"]) for r in store.with_prefix(UNHEARD)}
        self.asked = float("-inf")                         # when that was last tried

    # ---- recording
    def route_of(self, document_id: str) -> str | None:
        """Where a document's comments go now (route_for)."""
        return route_for(self.repos, self.s, document_id)

    def pending_now(self) -> list[dict]:
        """The waiting comments, each with the route the settings give it now (routed_now)."""
        return routed_now(self.s.pending(), self.route_of)

    def picture_of(self, document_id: str, comment_id: str) -> str | None:
        """The picture a comment is attached to, by its caption, or None. A comment on a picture has
        no anchor text (Outline gives an empty one), so without this it read as a comment on the
        whole document and nobody could tell which picture it meant (2026-10-13)."""
        try:
            doc = self.o.structure(document_id)
        except Exception:                        # noqa: BLE001 - the comment is kept either way
            return None
        found: list[str] = []

        def walk(n, heading):
            if not isinstance(n, dict):
                return heading
            if n.get("type") == "heading":
                heading = "".join(c.get("text", "") for c in n.get("content") or [] if isinstance(c, dict))
            if n.get("type") == "image" and any(
                    m.get("type") == "comment" and (m.get("attrs") or {}).get("id") == comment_id
                    for m in (n.get("attrs") or {}).get("marks") or []):
                found.append((n.get("attrs") or {}).get("alt") or heading or "a picture")
            for c in n.get("content") or []:
                heading = walk(c, heading)
            return heading

        walk(doc or {}, None)
        return f"the picture {found[0]}" if found else None

    def before_of(self, document_id: str, comment_id: str) -> str | None:
        """Where a comment's passage sits (anchor_before), read from the document's marks."""
        try:
            return anchor_before(self.o.structure(document_id), comment_id)
        except Exception:                        # noqa: BLE001 - the comment is kept either way
            return None

    def place(self, document_id: str) -> tuple[int, int]:
        """Record again where each thread's passage sits in a document, after its text changed
        (margin patched it, or a person edited it in Outline): (placed, lost). A passage whose text
        was rewritten loses its mark in Outline, and a reader must not guess a place for it."""
        try:
            doc = self.o.structure(document_id)
        except Exception:                        # noqa: BLE001 - try again at the next change
            return 0, 0
        placed = lost = 0
        for cid in self.s.anchored(document_id):
            before = anchor_before(doc, cid)
            self.s.set_place(cid, before)
            placed, lost = placed + (before is not None), lost + (before is None)
        return placed, lost

    def record(self, c: dict, via: str, old: bool = False) -> bool:
        """Keep a comment in the list. True when it is new work for its route. An `old` one, from before margin
        looked at the workspace for the first time, is kept as already delivered."""
        if self.s.has_comment(c["id"]):
            return False                         # it came another way before, or was written in a folder
        own = c.get("createdById") == self.agent_id
        rec = {
            "id": c["id"], "document_id": c["documentId"], "parent_id": c.get("parentCommentId"),
            "author_id": c.get("createdById"), "author": (c.get("createdBy") or {}).get("name"),
            "text": comment_text(c.get("data")),
            "anchor": c.get("anchorText") or (None if c.get("parentCommentId")
                                              else self.picture_of(c["documentId"], c["id"])),
            "created_at": c["createdAt"], "mentions_agent": self.agent_id in mentions(c.get("data")),
            "route": None if own else self.route_of(c["documentId"]), "via": via,
            "resolved_at": c.get("resolvedAt"),
            "anchor_before": (self.before_of(c["documentId"], c["id"])
                              if c.get("anchorText") and not c.get("parentCommentId") else None),
            # the agent's own comment is kept for reading a thread, and is never work for it
            "delivered_at": time.time() if own or old else None,
        }
        with self.lock:
            return self.s.add_comment(rec) and not (own or old)

    def on_webhook(self, event: dict) -> str:
        kind = event.get("event")
        payload = event.get("payload") or {}
        if kind not in ("comments.create", "comments.update"):
            return "ignored"
        model = payload.get("model")
        if not model or model.get("anchorText") is None:
            try:          # the webhook body has no anchor text; ask for it
                model = self.o.comment(payload.get("id") or model["id"])
            except (OutlineError, KeyError, TypeError):
                pass
        if not model:
            return "no model"
        if kind == "comments.update":
            with self.lock:
                self.s.db.execute("UPDATE comment SET text=? WHERE id=? AND delivered_at IS NULL",
                                  (comment_text(model.get("data")), model["id"]))
                # a resolve or a reopen arrives as an update of the thread's first comment
                if not self.s.waits_to_say(model["id"]):
                    self.s.set_resolved(model["id"], model.get("resolvedAt"))
            return "updated"
        return "recorded" if self.record(model, "webhook") else "known"

    # ---- the catch-up poll
    #: the statuses whose document an edit in Outline flags for the next sync pass. A document refused as a
    #: conflict or as edited in Outline is looked at again only when one side changes (Syncer.one), and
    #: this flag is how the Outline side says it changed.
    FLAGGED = ("ok", "conflict", "outline-edited")

    def collections(self) -> dict[str, str]:
        """{collection id: repo name} for every configured repo margin has made a collection for."""
        out = {}
        for r in self.cfg.repos:
            cid = self.s.get(f"collection:{r.name}")
            if cid:
                out[cid] = r.name
        return out

    def _mark(self, key: str, old_prefix: str, ids: dict[str, str], oldest: bool) -> str | None:
        """Where a workspace read starts: its own mark, else one of the per-collection marks an older margin
        kept, else None, for a first read. `oldest` takes the oldest of them, so nothing between them is
        skipped; otherwise the newest, which is right when every collection was read up to the last poll."""
        mark = self.s.get(key)
        if mark is not None:
            return mark
        olds = [m for m in (self.s.get(f"{old_prefix}{name}") for name in ids.values()) if m]
        return (min(olds) if oldest else max(olds)) if olds else None

    def poll(self) -> int:
        """Read comments and document changes once for the whole workspace, newest first, down to what the
        previous poll saw. One read for every collection, where reading collection by collection cost two
        requests for each, most of them answering that nothing had changed."""
        ids = self.collections()
        if not ids:
            return 0
        where: dict[str, bool] = {}              # whether a document is margin's, asked once for each poll
        n = self.poll_comments(ids, where)
        self.poll_resolved(where=where)
        self.moved_all(ids)
        return n

    def poll_comments(self, ids: dict[str, str], where: dict[str, bool]) -> int:
        key = "poll:*"
        # ⭐ the oldest: a comment skipped here is never delivered, and the few comments since cost a page or so
        mark = self._mark(key, "poll:", ids, oldest=True)
        newest, n = mark, 0
        for c in self.o.comments():
            if mark and c["createdAt"] <= mark:
                break
            newest = max(newest or "", c["createdAt"])
            if mark is None:
                continue          # first run: learn where we are, deliver nothing old
            if self.s.has_comment(c["id"]) or not self._ours(c["documentId"], ids, where):
                continue
            n += self.record(c, "poll")
        if mark is None and newest is None:
            # first run in a workspace with no comments yet: start from now, or the next pass would think it
            # is the first run again and skip the first comments
            newest = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        if newest:
            self.s.put(key, newest)
        return n

    #: how often every thread margin holds is asked again whether it is resolved
    RESOLVED_EVERY = 3600.0

    def poll_resolved(self, now: float | None = None, where: dict[str, bool] | None = None) -> int:
        """Whether each thread margin holds is resolved, read again once an hour. The webhook alone told it, so a
        thread resolved before margin kept that, or while this process was down, stayed open for ever. Every
        comment is read, one request for each hundred: Outline leaves updatedAt alone when a thread is
        resolved, so a list of the newest changes would miss it. The same reading finds the comments that were
        there before margin's first look, which no poll goes back to.

        A thread somebody deleted in Outline is in no answer at all, so nothing would ever finish it and it would
        wait for a person for ever. `_gone` finds those. Their words stay in margin's list."""
        now = time.time() if now is None else now
        if now - float(self.s.get("resolved-read:*") or 0) < self.RESOLVED_EVERY:
            return 0
        held, n, old, seen = self.s.resolved_marks(), 0, 0, set()
        ids, mark = self.collections(), self.s.get("poll:*")
        where = {} if where is None else where
        try:
            for c in self.o.comments() if held or mark else ():
                if c["id"] in held:
                    seen.add(c["id"])
                    if c.get("resolvedAt") != held[c["id"]] and not self.s.waits_to_say(c["id"]):
                        self.s.set_resolved(c["id"], c.get("resolvedAt"))
                        n += 1
                elif mark and c["createdAt"] <= mark and not self.s.has_comment(c["id"]) \
                        and self._ours(c["documentId"], ids, where):
                    self.record(c, "poll", old=True)
                    old += 1
        except OutlineError as e:
            log(f"margin: which threads are resolved was not read: {e}", err=True)
            return n                      # no mark, so the next poll tries again
        gone = self._gone([i for i, at in held.items() if at is None and i not in seen])
        for i in gone:
            self.s.set_resolved(i, time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now)))
        self.s.put("resolved-read:*", str(now))
        if gone:
            log(f"margin: {len(gone)} thread(s) were deleted in Outline, so they count as finished")
        if old:
            log(f"margin: {old} comment(s) from before margin's first look are in its list now, as already delivered")
        if n:
            log(f"margin: {n} thread(s) had been resolved or opened again, and margin's list did not say so")
        return n

    def _gone(self, ids: list[str]) -> list[str]:
        """The threads among `ids` that Outline does not have any more. Each is asked for by itself, and its document
        has to answer. A document margin may not read at the moment hides its threads the same way, and those are
        not gone. A thread that Outline was never told of is not asked for."""
        out: list[str] = []
        docs: dict[str, bool] = {}
        for i in ids:
            if self.s.unsaid(i):
                continue
            try:
                self.o.comment(i)
            except OutlineError as e:
                if e.status != 404:
                    continue
                d = self.s.document_of(i)
                if d not in docs:
                    try:
                        docs[d] = bool(self.o.document(d))
                    except OutlineError:
                        docs[d] = False
                if docs[d]:
                    out.append(i)
        return out

    def _ours(self, document_id: str, ids: dict[str, str], where: dict[str, bool]) -> bool:
        """Whether a document is in one of margin's collections: a document margin published is, and any
        other is asked of Outline once per poll."""
        if document_id not in where:
            if self.s.doc_by_id(document_id) is not None:
                where[document_id] = True
            else:
                try:
                    where[document_id] = self.o.document(document_id).get("collectionId") in ids
                except OutlineError:
                    where[document_id] = False
        return where[document_id]

    def moved_all(self, ids: dict[str, str]) -> int:
        """Flag each synced document whose updatedAt is not the one margin recorded at its own last write, so
        the next sync pass looks at it (Syncer.one). That is how an edit made in Outline to a file that has not
        changed is found, now that margin does not subscribe to documents.update. The documents come newest
        first, and reading stops at the newest one the previous poll saw. The first poll only learns where it is."""
        key = "docs-poll:*"
        # ⭐ the newest: each collection was read down to its own mark at the last poll, so every document
        # updated before the newest mark was seen. The oldest mark of a quiet collection can be months old, and
        # reading the workspace back to it pages through every document updated since, each with its text. A
        # flag missed here (a poll that failed for one collection) is found when the file next changes.
        mark = self._mark(key, "docs-poll:", ids, oldest=False)
        newest, n = mark, 0
        try:
            for d in self.o.documents():
                at = d.get("updatedAt") or ""
                if mark and at <= mark:
                    break
                newest = max(newest or "", at)
                if mark is None:
                    break                 # the first page tells where the workspace is
                if d.get("collectionId") not in ids:
                    continue
                row = self.s.doc_by_id(d["id"])
                if row is not None and row["status"] in self.FLAGGED and at != row["outline_updated_at"]:
                    self.s.put(f"moved:{d['id']}", at)
                    n += 1
        except OutlineError as e:
            log(f"margin: documents not read: {e}", err=True)
            return n
        if newest:
            self.s.put(key, newest)
        return n

    # ---- delivery
    def render(self, route: str, rows) -> dict:
        items, lines = [], []
        by_doc: dict[str, list] = {}
        for r in rows:
            by_doc.setdefault(r["document_id"], []).append(r)
        for doc_id, rs in by_doc.items():
            row = self.s.doc_by_id(doc_id)
            try:
                d = self.o.document(doc_id)
                title, url = d["title"], doc_url(self.cfg.url, d)
            except OutlineError:
                title, url = doc_id, ""
            path = f"{row['repo']}/{row['path']}" if row else ""
            lines.append(f"### {title}\n{path}  {url}".rstrip())
            for r in rs:
                where = f'on "{r["anchor"]}"' if r["anchor"] else (
                    f"reply in thread {r['parent_id']}" if r["parent_id"] else "on the document")
                came = ", written in the folder" if r["via"] == "folder" else ""
                lines.append(f"- [{r['id']}] {r['author']} {where}{came}:\n  {r['text']}")
                items.append({**dict(r), "doc_title": title, "doc_url": url, "path": path})
            lines.append("")
        text = (f"{len(rows)} new comment(s) in Outline.\n\n" + "\n".join(lines) +
                "\nAnswer each one in its thread: `margin reply <comment-id> \"...\"`. "
                "Change the repo file when the comment asks for a change, then `margin sync`. "
                "`margin resolve <comment-id>` once it is settled.")
        first = self.s.doc_by_id(rows[0]["document_id"]) if rows else None
        repo = self.repos.get(first["repo"]) if first else None
        return {"route": route, "comments": items, "text": text,
                "repo": repo.name if repo else "", "repo_path": str(repo.path) if repo else ""}

    #: a refused batch waits this long before it is tried again, twice as long after each refusal, up to HOLD_MAX
    HOLD_FIRST, HOLD_MAX = 60.0, 3600.0

    def deliver(self, now: float | None = None) -> list[str]:
        now = time.time() if now is None else now
        sent = []
        with self.lock:
            due = batch.ready(self.pending_now(), now, self.cfg.quiet_seconds, self.cfg.cap_seconds)
        for route, rows in due.items():
            held = self.held.get(route)
            if held and now < held[0]:
                continue                     # refused before: waits out its hold, not tried on every pass
            msg = self.render(route, rows)
            bid = uuid.uuid4().hex[:12]
            msg["batch_id"] = bid
            to = route
            ok = self.notify(route, msg)
            fallback = self.cfg.notify_fallback
            if not ok and fallback and fallback != route:
                # ⭐ A REFUSED ROUTE DOES NOT LOSE THE COMMENTS. They go to the fallback route with the refusal and
                # the route they were meant for, so somebody answers them and can fix the route.
                ok = self.notify(fallback, self.redirected(msg, route, self.said.get(route, "")))
                to = fallback
            if ok:
                with self.lock:
                    self.s.delivered([r["id"] for r in rows], bid)
                self.held.pop(route, None)
                sent.append(route if to == route else f"{fallback} (meant for {route})")
            else:
                wait = min(held[1] * 2, self.HOLD_MAX) if held else self.HOLD_FIRST
                self.held[route] = (now + wait, wait)
        return sent

    @staticmethod
    def redirected(msg: dict, route: str, refusal: str) -> dict:
        lead = (f"These comments were meant for the route {route}, and the notifier refused it"
                + (f" ({refusal})" if refusal else "") + ". They came to the fallback route instead.\n\n")
        return {**msg, "route_meant": route, "refusal": refusal, "text": lead + msg["text"]}

    def tell(self, route: str | None, text: str, repo=None) -> bool:
        """Say something that is no comment to a route, through the same notifier, and to the fallback route when that
        refuses it. False when nobody took it (the log has the words either way)."""
        msg = {"route": route, "comments": [], "text": text, "repo": repo.name if repo else "",
               "repo_path": str(repo.path) if repo else ""}
        if route and self.notify(route, msg):
            return True
        fallback = self.cfg.notify_fallback
        if not fallback or fallback == route:
            return False
        lead = f"This was meant for the route {route}, and the notifier refused it.\n\n" if route else ""
        return self.notify(fallback, {**msg, "text": lead + text})

    def say(self, key: str, route: str | None, text: str, repo=None) -> bool:
        """Tell a route something it must hear. ⭐ Said is what somebody heard. What the notifier refuses, while it is
        started anew for example, is kept under its key and tried again every minute until somebody took it, or
        until `unsay` says that it is true no more. False while nobody heard it."""
        try:
            if self.tell(route, text, repo):
                self.unsay(key)
                return True
        except OSError as e:                     # there is no such program
            log(f"nobody could be told: {e}", err=True)
        self.unheard[key] = {"route": route, "text": text, "repo": repo.name if repo else None}
        self.s.put(UNHEARD + key, json.dumps(self.unheard[key]))
        return False

    def unsay(self, key: str) -> None:
        if self.unheard.pop(key, None):
            self.s.db.execute("DELETE FROM kv WHERE k=?", (UNHEARD + key,))

    def say_again(self, now: float) -> None:
        if self.unheard and now - self.asked >= SAY_AGAIN:
            self.asked = now
            for key, m in list(self.unheard.items()):
                self.say(key, m["route"], m["text"], self.repos.get(m["repo"]))

    def tell_held(self, repo, path: str, detail: str) -> bool:
        """Tell whoever writes a file that the check keeps it back. The route is the one its comments go to."""
        row = self.s.doc(repo.name, path)
        route = (route_for(self.repos, self.s, row["doc_id"]) if row else None) or repo.route_for(path)
        return self.say(f"held:{repo.name}/{path}", route, f"margin did not publish {repo.name}/{path}, because the "
                        f"check keeps it back. {detail} All other files went out as always.", repo)

    def notify(self, route: str, msg: dict) -> bool:
        if not self.cfg.notify_command:
            print(msg["text"], flush=True)
            return True
        subs = {"{route}": route, "{text}": msg["text"], "{repo}": msg.get("repo", ""),
                "{repo_path}": msg.get("repo_path", "")}
        argv = []
        for a in self.cfg.notify_command:
            for k, v in subs.items():
                a = a.replace(k, v)
            argv.append(a)
        p = subprocess.run(argv, input=json.dumps(msg), text=True, capture_output=True,
                           cwd=self.cfg.notify_cwd)
        if p.returncode != 0:
            # ⭐ BOTH STREAMS, AND ONCE. A notifier may give its reason on standard output, and printing only the
            # error stream showed nothing but its banner on every pass, so the same unexplained line filled the log.
            why = " ".join(f"{name}: {' '.join(text.split())[:300]}" for name, text in
                           (("stdout", p.stdout), ("stderr", p.stderr)) if text.strip())
            refusal = f"exit {p.returncode}" + (f", {why}" if why else "")
            said = vars(self).setdefault("said", {})      # set in __init__; a caller may skip it
            if said.get(route) != refusal:
                said[route] = refusal
                log(f"notifier refused the batch for {route}: {refusal}", err=True)
        else:
            vars(self).setdefault("said", {}).pop(route, None)
        return p.returncode == 0


#: how long serve waits for its port: at a restart the process before it may still be closing
PORT_WAIT_S = 30.0


def listener(host: str, port: int, handler, wait_s: float = PORT_WAIT_S) -> ThreadingHTTPServer:
    """The server on its port, once the port is free. Past `wait_s` it ends with one line that names the program
    holding the port, as lsof reads it. It counts the seconds it slept, so no clock decides when it ends."""
    pause = min(1.0, max(0.01, wait_s / 10))
    slept = 0.0
    while True:
        try:
            return ThreadingHTTPServer((host, port), handler)
        except OSError as e:
            if e.errno != errno.EADDRINUSE:
                raise
            if slept >= wait_s:
                raise SystemExit(f"margin did not start: {host}:{port} was still held after {wait_s:g} s, by "
                                 f"{port_holder(port)}") from None
        time.sleep(pause)
        slept += pause


def port_holder(port: int) -> str:
    """The program and pid that listen on a port, or that lsof could not say."""
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    try:
        said = subprocess.run([lsof, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpc"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        said = ""
    got = {line[0]: line[1:] for line in said.splitlines() if line}
    return f"{got['c']} (pid {got['p']})" if {"c", "p"} <= set(got) else "a program lsof did not name"


def serve(inbox: Inbox, sync_pass=None, sync_every: float = 60.0, folders=()) -> None:
    """Run the webhook receiver, then loop: deliver ready batches, poll, sync, and look into each folder."""
    host, port = inbox.cfg.listen.rsplit(":", 1)
    secret = inbox.cfg.secret()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path.rstrip("/") != "/outline" or not verify(
                    secret, self.headers.get("Outline-Signature"), body):
                self.send_response(401)
                self.end_headers()
                return
            try:
                result = inbox.on_webhook(json.loads(body))
                code = 200
            except Exception as e:                       # never let one bad event stop the server
                result, code = f"error: {e}", 500
            self.send_response(code)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(result.encode())

        def do_GET(self):
            ok = self.path.rstrip("/") == "/health"
            self.send_response(200 if ok else 404)
            self.end_headers()
            if ok:
                self.wfile.write(json.dumps({"ok": True, "pending": len(inbox.s.pending())}).encode())

        def log_message(self, *a):
            pass

    httpd = listener(host, int(port), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    log(f"margin listening on {inbox.cfg.listen}")
    last_poll = last_sync = 0.0
    while True:
        now = time.time()
        began, did = time.monotonic(), []
        sent0, opened0 = getattr(inbox.o, "requests", 0), getattr(inbox.o, "connections", 0)
        try:
            if now - last_sync >= sync_every and sync_pass:
                did.append(sync_pass() or "sync")
                last_sync = now
            if now - last_poll >= inbox.cfg.poll_seconds:
                inbox.poll()
                did.append("poll")
                last_poll = now
            for route in inbox.deliver(now):
                log(f"delivered a batch to {route}")
            inbox.say_again(now)
        except Exception as e:
            log(f"loop error: {e}", err=True)
        for f in folders:
            f.look(now, "sync" in " ".join(did))
        if did:
            # ⭐ every pass ends with its length and what it cost Outline, so a slow pass is read from the log
            log(f"pass: {', '.join(did)} in {time.monotonic() - began:.1f} s, "
                f"{getattr(inbox.o, 'requests', 0) - sent0} request(s) on "
                f"{getattr(inbox.o, 'connections', 0) - opened0} new connection(s)")
        time.sleep(5)
