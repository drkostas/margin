"""What one pass of `margin serve` costs, and what it does with a batch nobody takes.

A pass re-reads only the files margin already publishes, and walks every repo for new files every
walk_seconds. The poll reads comments and document changes once for the whole workspace, on a connection
kept open across its requests. A document refused as a conflict is read again only when one side moves.
A batch the notifier refuses goes to the fallback route, or waits longer before each new try, and the
refusal is printed once with both of the notifier's streams.
"""
import http.server
import json
import re
import threading
from pathlib import Path

import pytest

from margin import sync
from margin.config import Config, Repo, load
from margin.inbox import Inbox, log, routed_now
from margin.outline import Outline, OutlineError
from margin.store import Store
from margin.sync import Syncer, heaviest

AGENT, PERSON = "agent-1", "person-1"


# ---- a pass that does not walk
class Docs:
    """Just enough of Outline to publish, read and patch documents, counting every call."""

    def __init__(self):
        self.docs, self.calls, self.n = {}, [], 0

    def me(self):
        return {"id": AGENT}

    def create_document(self, collection, title, text, parent=None):
        self.n += 1
        d = {"id": f"d{self.n}", "title": title, "text": text, "collectionId": collection,
             "updatedAt": f"2026-01-01T00:00:{self.n:02d}.000Z"}
        self.docs[d["id"]] = d
        return dict(d)

    def document(self, doc_id):
        self.calls.append(f"documents.info {doc_id}")
        if doc_id not in self.docs:
            raise OutlineError("documents.info", 404, "not_found", "no such document")
        return dict(self.docs[doc_id])

    def data(self, method, body=None):
        self.calls.append(method)
        if method == "documents.create":          # margin's scratch draft, which renders a text as Outline would
            return self.create_document(body["collectionId"], body["title"], body["text"])
        return {"id": "col-1"}

    def patch(self, doc_id, find, text):
        d = self.docs[doc_id]
        d["text"] = d["text"].replace(find, text, 1)
        return dict(d)

    def replace(self, doc_id, text):
        self.docs[doc_id]["text"] = text
        return dict(self.docs[doc_id])

    def set_title(self, doc_id, title):
        self.docs[doc_id]["title"] = title
        return dict(self.docs[doc_id])

    def ensure_collection(self, name, description=""):
        return {"id": "col-1"}

    def paged(self, method, body=None, limit=100):
        self.calls.append(method)
        return iter([])

    def revisions(self, doc_id):
        return []


def published(tmp_path: Path, names=("a.md", "b.md")) -> tuple[Path, Docs, Store, Repo]:
    root = tmp_path / "repo"
    root.mkdir()
    for n in names:
        (root / n).parent.mkdir(parents=True, exist_ok=True)
        (root / n).write_text(f"# {n}\n\nSome text.\n")
    o, s, repo = Docs(), Store(tmp_path / "m.db"), Repo(name="repo", path=root)
    Syncer(o, s, repo).run()
    return root, o, s, repo


def test_a_pass_without_a_walk_reads_the_known_files_and_does_not_walk(tmp_path, monkeypatch):
    root, o, s, repo = published(tmp_path)
    (root / "new.md").write_text("# New\n\nWritten without margin link.\n")

    def no_walk(*a, **k):
        raise AssertionError("walked")
    monkeypatch.setattr(sync, "files", no_walk)
    actions = {r.path: r.action for r in Syncer(o, s, repo, walk=False).run()}
    assert actions == {"a.md": "unchanged", "b.md": "unchanged"}
    assert s.doc("repo", "new.md") is None
    monkeypatch.undo()
    assert {r.path: r.action for r in Syncer(o, s, repo).run()}["new.md"] == "created"


def test_a_pass_without_a_walk_still_publishes_a_changed_known_file(tmp_path):
    root, o, s, repo = published(tmp_path)
    (root / "a.md").write_text("# a.md\n\nSome text, changed.\n")
    r = {r.path: r for r in Syncer(o, s, repo, walk=False).run()}["a.md"]
    assert r.action == "patched", r
    assert "changed" in o.docs[s.doc("repo", "a.md")["doc_id"]]["text"]


def test_a_pass_without_a_walk_marks_a_deleted_file_but_not_a_standing_folder(tmp_path):
    root, o, s, repo = published(tmp_path, ("a.md", "guide/one.md"))
    (root / "a.md").unlink()
    (root / "guide" / "one.md").rename(root / "guide" / "two.md")    # the folder stands, its one file moved
    actions = {r.path: r.action for r in Syncer(o, s, repo, walk=False).run()}
    assert actions["a.md"] == "missing-file" and actions["guide/one.md"] == "missing-file"
    assert s.doc("repo", "guide")["status"] != "missing-file"          # left to the walk
    assert {r.path: r.action for r in Syncer(o, s, repo).run()}["guide/two.md"] == "created"


def test_a_file_the_walk_left_out_is_not_brought_back_between_walks(tmp_path):
    root, o, s, repo = published(tmp_path, ("a.md", "vendor/lib.md"))
    (root / ".git").mkdir()
    (root / "vendor" / ".git").mkdir()          # vendor is now a repository cloned inside this one
    assert {r.path: r.action for r in Syncer(o, s, repo).run()}["vendor/lib.md"] == "missing-file"
    assert "vendor/lib.md" not in Syncer(o, s, repo, walk=False).known()
    assert "vendor/lib.md" not in {r.path for r in Syncer(o, s, repo, walk=False).run()}
    assert s.doc("repo", "vendor/lib.md")["status"] == "missing-file"


def test_a_known_folder_page_is_read_from_its_readme(tmp_path):
    _root, o, s, repo = published(tmp_path, ("guide/README.md", "guide/one.md"))
    assert "guide/README.md" in Syncer(o, s, repo, walk=False).known()


def test_a_slow_walk_names_its_largest_folder_once_a_day(tmp_path):
    root, o, s, repo = published(tmp_path)
    data = root / "project" / "data" / "raw"
    data.mkdir(parents=True)
    for i in range(30):
        (data / f"{i}.csv").write_text("x")
    first = [r for r in Syncer(o, s, repo, slow_walk_seconds=0).run() if r.action == "slow-walk"]
    assert len(first) == 1 and "project/data/raw (30 files)" in first[0].detail, first
    again = [r for r in Syncer(o, s, repo, slow_walk_seconds=0).run() if r.action == "slow-walk"]
    assert again == []
    quick = tmp_path / "other.db"
    assert [r for r in Syncer(o, Store(quick), repo, slow_walk_seconds=3600).run()
            if r.action == "slow-walk"] == []


def test_heaviest_goes_down_to_the_folder_that_holds_the_files():
    counts = {"": 2, "old": 1, "old/data": 0, "old/data/a": 500, "old/data/b": 480, "old/src": 3,
              "docs": 40, "docs/x": 1}
    # under old/data neither child holds four fifths, so old/data is named; docs keeps its own files
    assert heaviest(counts) == [("old/data", 980), ("docs", 41)]
    assert heaviest({"": 3}) == []


# ---- a conflict is not read again until one side moves
def test_a_conflict_is_read_again_only_when_the_file_or_the_document_moves(tmp_path):
    root, o, s, repo = published(tmp_path, ("a.md",))
    row = s.doc("repo", "a.md")
    o.docs[row["doc_id"]]["text"] += "\n\nTyped in Outline."
    o.docs[row["doc_id"]]["updatedAt"] = "2026-01-02T00:00:00.000Z"
    (root / "a.md").write_text("# a.md\n\nSome text, and the file changed.\n")
    syncer = Syncer(o, s, repo)
    syncer.edited_since = lambda row, doc: True
    assert syncer.one("a.md", "a.md").action == "conflict"
    o.calls.clear()
    assert syncer.one("a.md", "a.md").action == "conflict"
    assert o.calls == []                                                  # nothing asked of Outline
    s.put(f"moved:{row['doc_id']}", "2026-01-03T00:00:00.000Z")           # the poll saw an Outline edit
    assert syncer.one("a.md", "a.md").action == "conflict"
    assert o.calls == [f"documents.info {row['doc_id']}"]
    o.calls.clear()
    (root / "a.md").write_text("# a.md\n\nThe file changed again.\n")
    syncer.one("a.md", "a.md")
    assert o.calls == [f"documents.info {row['doc_id']}"]


# ---- the poll reads the workspace once
class Workspace:
    """Comments and documents of several collections, listed for the whole workspace."""

    def __init__(self):
        self.comment_rows, self.doc_rows, self.calls = [], [], []

    def me(self):
        return {"id": AGENT}

    def comments(self, collection_id=None, document_id=None):
        self.calls.append(("comments", collection_id))
        yield from sorted(self.comment_rows, key=lambda c: c["createdAt"], reverse=True)

    def documents(self, collection_id=None, limit=10):
        self.calls.append(("documents", collection_id))
        yield from sorted(self.doc_rows, key=lambda d: d["updatedAt"], reverse=True)

    def document(self, doc_id):
        self.calls.append(("documents.info", doc_id))
        for d in self.doc_rows:
            if d["id"] == doc_id:
                return dict(d)
        raise OutlineError("documents.info", 404, "not_found", "no such document")

    def structure(self, doc_id):
        return {}


def note(cid, doc, at):
    return {"id": cid, "documentId": doc, "parentCommentId": None, "createdById": PERSON,
            "createdBy": {"name": "Person"}, "anchorText": "", "resolvedAt": None,
            "data": {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": cid}]}]},
            "createdAt": at}


def config(tmp_path: Path, repos, **kw) -> Config:
    return Config(url="https://outline.example.org", api_key_command=["true"], admin_key_command=None,
                  pin_ip_command=None, listen="127.0.0.1:0", webhook_url="", secret_command=None,
                  poll_seconds=60, quiet_seconds=0, cap_seconds=0, notify_command=None, notify_cwd=None,
                  mcp_url=None, author_command=None, repos=repos, state=tmp_path / "m.db", **kw)


def two_collections(tmp_path: Path) -> tuple[Inbox, Store, Workspace]:
    repos = [Repo(name="one", path=tmp_path, route="first"), Repo(name="two", path=tmp_path, route="second")]
    s, o = Store(tmp_path / "m.db"), Workspace()
    s.put("collection:one", "col-1")
    s.put("collection:two", "col-2")
    s.save_doc("one", "a.md", "doc-a", "col-1", "t", "t", updated_at="2026-01-01T00:00:00.000Z")
    s.save_doc("two", "b.md", "doc-b", "col-2", "t", "t", updated_at="2026-01-01T00:00:00.000Z")
    o.doc_rows = [{"id": "doc-a", "collectionId": "col-1", "updatedAt": "2026-01-01T00:00:00.000Z"},
                  {"id": "doc-b", "collectionId": "col-2", "updatedAt": "2026-01-01T00:00:00.000Z"},
                  {"id": "doc-new", "collectionId": "col-2", "updatedAt": "2026-01-01T00:00:00.000Z"},
                  {"id": "doc-else", "collectionId": "col-other", "updatedAt": "2026-01-01T00:00:00.000Z"}]
    return Inbox(config(tmp_path, repos), o, s), s, o


def test_the_poll_reads_comments_and_documents_once_for_every_collection(tmp_path):
    inbox, _s, o = two_collections(tmp_path)
    inbox.poll()
    # once for what is new, once an hour for every thread's state, and once for the documents
    assert o.calls == [("comments", None), ("comments", None), ("documents", None)]
    o.calls.clear()
    inbox.poll()
    assert o.calls == [("comments", None), ("documents", None)]


def test_the_first_workspace_poll_starts_from_the_oldest_mark_an_older_margin_kept(tmp_path):
    inbox, s, o = two_collections(tmp_path)
    s.put("poll:one", "2026-01-05T00:00:00.000Z")
    s.put("poll:two", "2026-01-02T00:00:00.000Z")
    o.comment_rows = [note("c-old", "doc-a", "2026-01-01T00:00:00.000Z"),
                      note("c-between", "doc-a", "2026-01-03T00:00:00.000Z"),   # after two's mark, before one's
                      note("c-new", "doc-b", "2026-01-06T00:00:00.000Z")]
    assert inbox.poll() == 2
    assert {r["id"] for r in s.pending()} == {"c-between", "c-new"}
    assert s.get("poll:*") == "2026-01-06T00:00:00.000Z"


def test_the_first_workspace_read_of_documents_starts_from_the_newest_old_mark(tmp_path):
    inbox, s, o = two_collections(tmp_path)
    s.put("docs-poll:one", "2026-01-01T00:00:00.000Z")                     # a quiet collection
    s.put("docs-poll:two", "2026-01-05T00:00:00.000Z")
    o.doc_rows[0]["updatedAt"] = "2026-01-03T00:00:00.000Z"                 # seen by the poll that set two's mark
    o.doc_rows[1]["updatedAt"] = "2026-01-06T00:00:00.000Z"
    inbox.poll()
    assert s.get("moved:doc-a") is None and s.get("moved:doc-b") == "2026-01-06T00:00:00.000Z"


def test_the_poll_keeps_only_comments_on_margins_collections(tmp_path):
    inbox, s, o = two_collections(tmp_path)
    s.put("poll:*", "2026-01-01T00:00:00.000Z")
    o.comment_rows = [note("c-1", "doc-new", "2026-01-02T00:00:00.000Z"),     # in col-2, not yet in the store
                      note("c-2", "doc-else", "2026-01-03T00:00:00.000Z"),    # another collection
                      note("c-3", "doc-else", "2026-01-04T00:00:00.000Z")]
    inbox.poll()
    kept = {r[0] for r in s.db.execute("SELECT id FROM comment").fetchall()}
    assert kept == {"c-1"}
    assert o.calls.count(("documents.info", "doc-else")) == 1                # asked once per poll


def test_a_resolve_whose_webhook_was_lost_is_known_within_the_hour(tmp_path):
    inbox, s, o = two_collections(tmp_path)
    s.put("poll:*", "2026-01-09T00:00:00.000Z")                              # nothing newer than this
    o.comment_rows = [note("c-1", "doc-a", "2026-01-02T00:00:00.000Z"), note("c-2", "doc-b", "2026-01-02T00:00:00.000Z"),
                      note("c-old", "doc-a", "2026-01-01T00:00:00.000Z")]    # from before margin's first look
    for c in o.comment_rows[:2]:
        inbox.record(dict(c), "webhook")
    s.set_resolved("c-2", "2026-01-03T00:00:00.000Z")                        # and it was opened again since
    o.comment_rows[0]["resolvedAt"] = "2026-01-04T00:00:00.000Z"
    waiting = [r["id"] for r in s.pending()]
    assert inbox.poll_resolved(now=10_000) == 2
    assert s.resolved_marks() == {"c-1": "2026-01-04T00:00:00.000Z", "c-2": None, "c-old": None}
    assert [r["id"] for r in s.pending()] == waiting                         # nobody is woken for it
    o.calls.clear()
    assert inbox.poll_resolved(now=10_000 + 3_599) == 0 and o.calls == []    # not on every poll
    assert inbox.poll_resolved(now=10_000 + 3_600) == 0 and o.calls == [("comments", None)]


def test_a_thread_deleted_in_outline_is_finished_and_its_words_stay(tmp_path):
    inbox, s, o = two_collections(tmp_path)
    rows = {i: note(i, d, "2026-01-02T00:00:00.000Z") for i, d in
            (("c-there", "doc-a"), ("c-deleted", "doc-a"), ("c-hidden", "doc-b"), ("c-unsent", "doc-a"), ("c-late", "doc-a"))}
    for c in rows.values():
        inbox.record(dict(c), "webhook")
    s.db.execute("INSERT INTO outgoing (id, kind, comment_id, document_id, folder, raw, at) "
                 "VALUES ('f', 'new', 'c-unsent', 'doc-a', 'home', '{}', 0)")            # Outline was never told of it
    o.comment_rows, was = [rows["c-there"]], o.document
    asked = []

    def comment(i):
        asked.append(i)
        if i == "c-late":                                                                # it is there, the list missed it
            return rows[i]
        raise OutlineError("comments.info", 404, "not_found", "Resource not found")

    def document(d):
        if d == "doc-b":                                                                 # margin may not read this page now
            raise OutlineError("documents.info", 403, "authorization_error", "no")
        return was(d)
    o.comment, o.document = comment, document
    assert inbox.poll_resolved(now=10_000) == 0
    assert {i for i, at in s.resolved_marks().items() if at} == {"c-deleted"}
    assert sorted(asked) == ["c-deleted", "c-hidden", "c-late"]
    assert s.db.execute("SELECT text FROM comment WHERE id='c-deleted'").fetchone()[0] == "c-deleted"
    asked.clear()
    inbox.poll_resolved(now=20_000)
    assert "c-deleted" not in asked                                                      # it is asked for once
    o.comment_rows.append(rows["c-deleted"])                                             # somebody brought it back
    inbox.poll_resolved(now=30_000)
    assert s.resolved_marks()["c-deleted"] is None


def test_a_look_at_resolved_threads_that_outline_refuses_is_tried_on_the_next_poll(tmp_path):
    inbox, s, o = two_collections(tmp_path)
    inbox.record(note("c-1", "doc-a", "2026-01-02T00:00:00.000Z"), "webhook")

    def refused(*a, **k):
        raise OutlineError("comments.list", 429, "rate_limit_exceeded", "later")
    o.comments, was = refused, o.comments
    assert inbox.poll_resolved(now=10_000) == 0 and s.get("resolved-read:*") is None
    o.comments, o.comment_rows = was, [{**note("c-1", "doc-a", "2026-01-02T00:00:00.000Z"), "resolvedAt": "2026-01-03T00:00:00.000Z"}]
    assert inbox.poll_resolved(now=10_060) == 1


def test_a_known_comment_is_not_recorded_again(tmp_path):
    inbox, s, o = two_collections(tmp_path)
    s.put("poll:*", "2026-01-01T00:00:00.000Z")
    o.comment_rows = [note("c-1", "doc-a", "2026-01-02T00:00:00.000Z")]
    inbox.record(o.comment_rows[0], "webhook")
    s.put("poll:*", "2026-01-01T00:00:00.000Z")
    inbox.record = lambda c, via: pytest.fail("recorded twice")
    inbox.poll()


def test_an_outline_edit_flags_a_conflicted_document_too(tmp_path):
    inbox, s, o = two_collections(tmp_path)
    s.put("docs-poll:*", "2026-01-01T00:00:00.000Z")
    s.mark("one", "a.md", "conflict", "both changed")
    o.doc_rows[0]["updatedAt"] = "2026-01-02T00:00:00.000Z"
    inbox.poll()
    assert s.get("moved:doc-a") == "2026-01-02T00:00:00.000Z"
    assert s.get("docs-poll:*") == "2026-01-02T00:00:00.000Z"


# ---- a batch the notifier refuses
def notifier(tmp_path: Path, refuse: set[str], **kw) -> tuple[Inbox, Store, Path]:
    out = tmp_path / "sent.jsonl"
    script = tmp_path / "notify.py"
    script.write_text(
        "import json, sys\n"
        f"route = sys.argv[1]\n"
        f"if route in {sorted(refuse)!r}:\n"
        "    print(json.dumps({'reason': 'no such route: ' + route}))\n"
        "    print('notifier 1.0', file=sys.stderr)\n"
        "    sys.exit(2)\n"
        f"open({str(out)!r}, 'a').write(json.dumps({{'route': route, 'msg': json.load(sys.stdin)}}) + '\\n')\n")
    repo = Repo(name="notes", path=tmp_path, route="gone")
    cfg = config(tmp_path, [repo], **kw)
    cfg.notify_command = ["python3", str(script), "{route}"]
    s = Store(cfg.state)
    s.save_doc("notes", "plan.md", "doc-1", "col-1", "text", "text")
    o = Workspace()
    o.doc_rows = [{"id": "doc-1", "title": "Plan", "url": "/doc/plan", "collectionId": "col-1",
                   "updatedAt": "2026-01-01T00:00:00.000Z"}]
    inbox = Inbox(cfg, o, s)
    inbox.record(note("c1", "doc-1", "2026-01-01T00:00:01.000Z"), "webhook")
    return inbox, s, out


def test_a_refused_batch_goes_to_the_fallback_with_the_refusal(tmp_path, capsys):
    inbox, s, out = notifier(tmp_path, {"gone"}, notify_fallback="triage")
    assert inbox.deliver(now=10**10) == ["triage (meant for gone)"]
    [sent] = [json.loads(line) for line in out.read_text().splitlines()]
    assert sent["route"] == "triage" and sent["msg"]["route_meant"] == "gone"
    assert "no such route: gone" in sent["msg"]["refusal"]
    assert sent["msg"]["text"].startswith("These comments were meant for the route gone")
    assert s.pending() == []
    err = capsys.readouterr().err
    assert "stdout:" in err and "no such route: gone" in err and "stderr: notifier 1.0" in err


def test_a_refused_batch_with_no_fallback_waits_longer_each_time_and_says_why_once(tmp_path, capsys):
    inbox, s, _out = notifier(tmp_path, {"gone"})
    calls = []
    real = inbox.notify
    inbox.notify = lambda route, msg: calls.append(route) or real(route, msg)
    t = 10**10
    assert inbox.deliver(now=t) == []
    assert inbox.deliver(now=t + 30) == []                                 # held: not tried
    assert inbox.deliver(now=t + 61) == []                                 # tried again, refused again
    assert inbox.deliver(now=t + 61 + 100) == []                           # now held for 120 s
    assert calls == ["gone", "gone"]
    assert capsys.readouterr().err.count("notifier refused the batch for gone") == 1
    assert [r["id"] for r in s.pending()] == ["c1"]                          # kept, never dropped



# ---- a comment is sent where the settings say when it is sent
def again(inbox: Inbox, s: Store, repos) -> Inbox:
    """The same store and notifier under changed settings, as `margin serve` reads them after a restart."""
    cfg = config(inbox.cfg.state.parent, repos)
    cfg.notify_command = inbox.cfg.notify_command
    return Inbox(cfg, inbox.o, s)


def sent_to(out: Path) -> list[tuple[str, list]]:
    return [(x["route"], [(c["id"], c["route_at_arrival"]) for c in x["msg"]["comments"]])
            for x in map(json.loads, out.read_text().splitlines())] if out.exists() else []


def test_a_waiting_comment_goes_where_the_settings_say_when_it_is_sent(tmp_path):
    """A comment can wait for a long time (its batch, or a route that refuses), and the settings can change while it
    waits. It used to go where its document went when it ARRIVED, so a document moved to another route still sent
    its waiting comments to the old one, which then read them as its own work."""
    inbox, s, out = notifier(tmp_path, set())
    moved = again(inbox, s, [Repo(name="notes", path=tmp_path, route="plans")])
    assert moved.deliver(now=10**10) == ["plans"]
    assert sent_to(out) == [("plans", [("c1", "gone")])]          # the arrival route is kept beside it
    row = s.db.execute("SELECT route, delivered_at FROM comment WHERE id='c1'").fetchone()
    assert row["route"] == "gone" and row["delivered_at"] is not None   # as history, and never rewritten
    assert s.pending() == []


def test_a_route_named_for_the_path_after_arrival_wins_too(tmp_path):
    inbox, s, out = notifier(tmp_path, set())
    named = again(inbox, s, [Repo(name="notes", path=tmp_path, route="gone", routes={"plan.md": "planner"})])
    assert named.deliver(now=10**10) == ["planner"]
    assert sent_to(out) == [("planner", [("c1", "gone")])]


def test_the_same_settings_send_it_where_it_arrived(tmp_path):
    """The near miss: with no change, the route worked out at the send is the arrival route."""
    inbox, _s, out = notifier(tmp_path, set())
    assert inbox.deliver(now=10**10) == ["gone"]
    assert sent_to(out) == [("gone", [("c1", "gone")])]


def test_a_document_no_repo_holds_any_more_keeps_its_arrival_route(tmp_path):
    """Settings that no longer name the document's repo give no route at all, and a comment with none would never be
    sent. It keeps the one it arrived with."""
    inbox, s, out = notifier(tmp_path, set())
    dropped = again(inbox, s, [Repo(name="elsewhere", path=tmp_path, route="other")])
    assert dropped.deliver(now=10**10) == ["gone"]
    assert sent_to(out) == [("gone", [("c1", "gone")])]


def test_a_refused_new_route_still_reaches_the_fallback_naming_the_new_route(tmp_path):
    inbox, s, out = notifier(tmp_path, {"plans"}, notify_fallback="triage")
    cfg = config(tmp_path, [Repo(name="notes", path=tmp_path, route="plans")], notify_fallback="triage")
    cfg.notify_command = inbox.cfg.notify_command
    assert Inbox(cfg, inbox.o, s).deliver(now=10**10) == ["triage (meant for plans)"]
    assert sent_to(out) == [("triage", [("c1", "gone")])]


def test_routed_now_asks_once_for_each_document_and_keeps_both_routes():
    asked = []
    rows = [{"id": "a", "document_id": "d1", "route": "old"}, {"id": "b", "document_id": "d1", "route": "old"},
            {"id": "c", "document_id": "d2", "route": "kept"}]
    got = routed_now(rows, lambda doc: asked.append(doc) or {"d1": "new"}.get(doc))
    assert asked == ["d1", "d2"]
    assert [(r["id"], r["route"], r["route_at_arrival"]) for r in got] == [
        ("a", "new", "old"), ("b", "new", "old"), ("c", "kept", "kept")]
    assert rows[0]["route"] == "old"                                   # the rows read are not changed

def test_every_log_line_opens_with_the_time(capsys):
    log("hello")
    log("trouble", err=True)
    got = capsys.readouterr()
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d hello\n", got.out)
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d trouble\n", got.err)


def test_the_settings_are_read_from_the_file(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[outline]\nurl = "https://o.example.org"\napi_key_command = ["true"]\n'
                 '[notify]\ncommand = ["n"]\nfallback_route = "triage"\n'
                 '[sync]\nwalk_seconds = 300\nslow_walk_seconds = 2\n')
    c = load(p)
    assert (c.notify_fallback, c.walk_seconds, c.slow_walk_seconds) == ("triage", 300.0, 2.0)
    p.write_text('[outline]\nurl = "https://o.example.org"\napi_key_command = ["true"]\n')
    c = load(p)
    assert (c.notify_fallback, c.walk_seconds, c.slow_walk_seconds) == (None, 900.0, 5.0)


# ---- one connection for the requests of a pass
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    drop_after_answer = False

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.dumps({"data": {"user": {"id": "u1"}}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        if self.drop_after_answer:
            self.close_connection = True          # closes it without saying so, as an idle timeout does

    def setup(self):
        super().setup()
        self.server.opened.append(1)              # one handler for each connection the server accepts

    def log_message(self, *a):
        pass


@pytest.fixture
def server():
    def start(drop=False):
        handler = type("H", (Handler,), {"drop_after_answer": drop})
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        httpd.opened = []
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        started.append(httpd)
        return httpd
    started = []
    yield start
    for h in started:
        h.shutdown()
        h.server_close()


def test_the_requests_of_a_pass_share_one_connection(server):
    httpd = server()
    o = Outline(f"http://127.0.0.1:{httpd.server_port}", "k")
    for _ in range(3):
        assert o.data("auth.info")["user"]["id"] == "u1"
    assert (o.requests, o.connections, len(httpd.opened)) == (3, 1, 1)


def test_a_connection_idle_too_long_is_opened_again(server):
    httpd = server()
    o = Outline(f"http://127.0.0.1:{httpd.server_port}", "k")
    o.REUSE_SECONDS = -1
    for _ in range(3):
        o.data("auth.info")
    assert (o.requests, o.connections, len(httpd.opened)) == (3, 3, 3)


def test_a_kept_connection_the_server_closed_is_tried_once_on_a_new_one(server):
    httpd = server(drop=True)
    o = Outline(f"http://127.0.0.1:{httpd.server_port}", "k")
    for _ in range(3):
        assert o.data("auth.info")["user"]["id"] == "u1"
    assert o.requests == 3 and len(httpd.opened) == 3
