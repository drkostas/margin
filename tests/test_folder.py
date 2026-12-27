"""Published files in a folder of a notes app, and the comments a person writes there (margin.folder)."""
import hashlib
import json
import os
import uuid

import pytest

from margin import folder as F
from margin.config import Config, FolderConf, Repo, load
from margin.inbox import Inbox
from margin.outline import OutlineError
from margin.store import Store

AGENT, PERSON = "agent-1", "person-1"
PLAN = """# The garden

The first bed holds **tomatoes** and basil, and the second bed holds beans.

- Water the beds in the evening.
- Pull the weeds on Sunday.

Water the beds in the evening.

![The two beds](shots/beds.png)
"""


class FakeOutline:
    """Outline's comments. `refuse` is what the next creates answer, first come first."""

    def __init__(self, who, name, shared=None):
        self.who, self.name = who, name
        self.all = shared.all if shared else {}
        self.docs = shared.docs if shared else {}
        self.asked, self.refuse, self.down = [], [], False

    def me(self):
        return {"id": self.who, "name": self.name}

    def _up(self):
        import urllib.error
        if self.down:
            raise urllib.error.URLError("refused")

    def comment_with_id(self, cid, doc, text, parent_id=None, anchor=None):
        self._up()
        self.asked.append((cid, anchor))
        if self.refuse:
            status = self.refuse.pop(0)
            if status:
                raise OutlineError("comments.create", status, "validation_error", "anchorText was not found")
        if cid in self.all:
            raise OutlineError("comments.create", 400, "", "id must be unique")
        self.all[cid] = {"id": cid, "documentId": doc, "parentCommentId": parent_id, "createdById": self.who,
                         "createdBy": {"name": self.name}, "createdAt": f"2026-12-01T10:00:{len(self.all):02d}.000Z",
                         "text": text, "resolvedAt": None, "anchorText": (anchor or {}).get("anchorText"),
                         "data": {"type": "doc", "content": [{"type": "text", "text": text}]}}
        return self.all[cid]

    def document(self, doc_id):
        return {"id": doc_id, "title": "The garden", "url": f"/doc/{doc_id}"}

    def comment(self, cid):
        self._up()
        if cid not in self.all:
            raise OutlineError("comments.info", 404, "not_found", "no such comment")
        return self.all[cid]

    def resolve(self, cid):
        self._up()
        self.all[cid]["resolvedAt"] = "2026-12-01T12:00:00.000Z"

    def unresolve(self, cid):
        if self.who == PERSON:
            raise OutlineError("comments.unresolve", 403, "authorization_error", "not in the key's scope")
        self.all[cid]["resolvedAt"] = None

    def comments(self, **_):
        return sorted(self.all.values(), key=lambda c: c["createdAt"], reverse=True)

    def structure(self, doc_id):
        return self.docs.get(doc_id, {})


class Desk:
    """One repo with a page, a folder beside it, and an Outline for the agent and one for the person."""

    def __init__(self, tmp_path):
        self.repo = tmp_path / "repo"
        (self.repo / "docs" / "shots").mkdir(parents=True)
        self.file = self.repo / "docs" / "plan.md"
        self.file.write_text(PLAN)
        (self.repo / "docs" / "shots" / "beds.png").write_bytes(b"a picture")
        self.root = tmp_path / "copies"
        repo = Repo(name="home", path=self.repo, route="chat")
        conf = FolderConf(self.root, ["home/docs/*"], ["true"])
        self.cfg = Config(url="https://outline.example.org", api_key_command=["true"], admin_key_command=None,
                          pin_ip_command=None, listen="127.0.0.1:0", webhook_url="", secret_command=None,
                          poll_seconds=60, quiet_seconds=1, cap_seconds=1, notify_command=None, notify_cwd=None,
                          mcp_url=None, author_command=None, repos=[repo], state=tmp_path / "m.db", folders=[conf])
        self.store = Store(self.cfg.state)
        self.store.save_doc("home", "docs/plan.md", "doc-1", "col-1", PLAN, PLAN)
        self.agent = FakeOutline(AGENT, "Agent")
        self.person = FakeOutline(PERSON, "Person", self.agent)
        self.inbox = Inbox(self.cfg, self.agent, self.store)
        self.told = []
        self.inbox.tell = lambda route, text, repo=None: self.told.append((route, text)) or True
        self.again()
        self.now = 1_800_000_000.0

    def again(self):
        """A margin that was started anew."""
        self.folder = F.Folder(self.cfg.folders[0], self.cfg, self.store, self.inbox)
        self.folder._outline = self.person

    def look(self, synced=False, later=5.0):
        self.now += later
        self.folder.look(self.now, synced)
        assert self.folder.failed is None, self.folder.failed

    @property
    def copy(self):
        return self.root / "home" / "docs" / "plan.md"

    def write(self, **d):
        d.setdefault("id", str(uuid.uuid4()))
        d.setdefault("page", "home/docs/plan.md")
        d.setdefault("written", "2026-12-01T11:00:00+02:00")
        f = self.root / "Comments" / "new" / f"{d['id']}.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(d))
        os.utime(f, (self.now, self.now))
        return d["id"]

    def on(self, words, n=0, **d):
        """A comment on the n-th copy of some words, as the notes app writes it."""
        text = self.copy.read_text()
        i = -1
        for _ in range(n + 1):
            i = text.index(words, i + 1)
        return self.write(words=words, before=text[max(0, i - 60):i], after=text[i + len(words):][:60], start=i,
                          of=hashlib.sha256(text.encode()).hexdigest(), **{"text": "A comment.", **d})

    def page(self):
        return json.loads((self.root / "Comments" / "pages" / "home" / "docs" / "plan.md.json").read_text())

    def new(self):
        return sorted(p.name for p in (self.root / "Comments" / "new").iterdir())


@pytest.fixture
def desk(tmp_path):
    d = Desk(tmp_path)
    d.look(synced=True)
    return d


def test_a_page_is_copied_with_its_pictures_and_without_comments_there_is_no_other_file(desk):
    assert desk.copy.read_text() == PLAN
    assert (desk.root / "home" / "docs" / "shots" / "beds.png").read_bytes() == b"a picture"
    assert not (desk.root / "Comments").exists()


def test_a_comment_is_in_the_list_on_the_page_and_in_outline_under_one_id(desk):
    cid = desk.on("**tomatoes** and basil", text="Which kind?")
    desk.look()
    t, = desk.page()["threads"]
    assert (t["id"], t["sure"], t["finished"]) == (cid, True, False)
    assert PLAN[slice(*t["place"])] == "**tomatoes** and basil" and t["words"] == "tomatoes and basil"
    c, = t["comments"]
    assert (c["by"], c["you"], c["text"], c["in_outline"]) == ("Person", True, "Which kind?", True)
    assert c["at"] == "2026-12-01T09:00:00.000Z"
    assert desk.new() == []
    assert desk.agent.all[cid]["createdById"] == PERSON and desk.agent.all[cid]["text"] == "Which kind?"
    # it is work for the chat that owns the page, and its way back from Outline makes no second one
    assert [(r["id"], r["route"]) for r in desk.store.pending()] == [(cid, "chat")]
    rows = [dict(r) for r in desk.store.pending()]
    assert ", written in the folder:" in desk.inbox.render("chat", rows)["text"]
    assert "in the folder" not in desk.inbox.render("chat", [{**r, "via": "webhook"} for r in rows])["text"]
    assert desk.inbox.record(desk.agent.all[cid], "webhook") is False
    assert len(desk.store.pending()) == 1


def test_an_answer_from_the_chat_comes_back_to_the_page(desk):
    cid = desk.on("Pull the weeds")
    desk.look()
    reply = desk.agent.comment_with_id("r-1", "doc-1", "Done.", cid)
    desk.inbox.record(reply, "webhook")
    desk.look()
    t, = desk.page()["threads"]
    assert [(c["text"], c["you"]) for c in t["comments"]] == [("A comment.", True), ("Done.", False)]


def test_a_comment_and_its_answer_written_while_the_computer_slept_both_arrive(desk):
    first = desk.on("Pull the weeds", id="ffffffff-0000-4000-8000-000000000001")
    second = desk.write(id="00000000-0000-4000-8000-000000000002", text="And the roots.", **{"in": first})
    desk.look()
    t, = desk.page()["threads"]
    assert [c["id"] for c in t["comments"]] == [first, second] and desk.new() == []
    assert desk.agent.all[second]["parentCommentId"] == first


def test_words_that_stand_twice_keep_the_copy_that_was_marked(desk):
    a, b = desk.on("Water the beds in the evening.", 0), desk.on("Water the beds in the evening.", 1)
    desk.look()
    desk.file.write_text("A new first line.\n\n" + PLAN)
    desk.look(synced=True)
    text = desk.copy.read_text()
    at = {t["id"]: t["place"][0] for t in desk.page()["threads"]}
    assert text.startswith("A new first line.")
    assert at == {a: text.index("Water the beds"), b: text.rindex("Water the beds")}


def test_rewritten_words_leave_the_comment_without_a_place_and_never_on_the_other_copy(desk):
    a, b = desk.on("Water the beds in the evening.", 0), desk.on("Water the beds in the evening.", 1)
    desk.look()
    desk.file.write_text(PLAN.replace("- Water the beds in the evening.", "- Water everything at noon."))
    desk.look(synced=True)
    got = {t["id"]: (t["sure"], t["place"] is None) for t in desk.page()["threads"]}
    assert got == {a: (False, True), b: (True, False)}
    desk.file.write_text(PLAN)                                   # and the change is taken back
    desk.look(synced=True)
    assert all(t["sure"] for t in desk.page()["threads"])


def test_a_comment_on_an_older_copy_finds_its_place_in_the_new_one(desk):
    cid = desk.on("Water the beds in the evening.", 1)           # written on a phone, which was away
    f = desk.root / "Comments" / "new" / f"{cid}.json"
    kept = f.read_text()
    f.unlink()
    desk.file.write_text(PLAN.replace("# The garden", "# The garden\n\nWater the beds in the evening."))
    desk.look(synced=True)
    f.write_text(kept)
    desk.look()
    t, = desk.page()["threads"]
    assert t["sure"] and t["place"][0] == desk.copy.read_text().rindex("Water the beds")


def test_a_file_that_comes_twice_or_late_makes_no_second_comment(desk):
    cid = desk.on("Pull the weeds")
    kept = (desk.root / "Comments" / "new" / f"{cid}.json").read_text()
    desk.look()
    (desk.root / "Comments" / "new" / f"{cid}.json").write_text(kept)
    desk.look()
    assert desk.new() == [] and len(desk.page()["threads"]) == 1 and len(desk.agent.all) == 1
    desk.again()                                                 # also when margin was started anew
    (desk.root / "Comments" / "new" / f"{cid}.json").write_text(kept)
    desk.look()
    assert desk.new() == [] and len(desk.page()["threads"]) == 1


def test_a_half_written_file_waits_and_then_says_so_and_stays(desk):
    f = desk.root / "Comments" / "new" / f"{uuid.uuid4()}.json"
    f.parent.mkdir(parents=True)
    f.write_text('{"id": "' + f.stem)
    os.utime(f, (desk.now, desk.now))
    desk.look()
    assert not (desk.root / "Comments" / "not-taken.json").exists() and not desk.told
    desk.look(later=400)
    left = json.loads((desk.root / "Comments" / "not-taken.json").read_text())
    assert [x["file"] for x in left] == [f.name] and "cannot be read" in left[0]["why"]
    assert len(desk.told) == 1 and f.exists()
    desk.look(later=100)
    assert len(desk.told) == 1                                   # said once
    f.write_text(json.dumps({"id": f.stem, "page": "home/docs/plan.md", "text": "Whole now."}))
    desk.look(later=100)
    assert json.loads((desk.root / "Comments" / "not-taken.json").read_text()) == []
    assert desk.page()["threads"][0]["comments"][0]["text"] == "Whole now." and desk.new() == []


@pytest.mark.parametrize("change, why", [
    ({"page": "home/../../etc/passwd"}, "keeps no page"), ({"page": "other/plan.md"}, "keeps no page"),
    ({"text": "  "}, "no text"), ({"in": "11111111-2222-4333-8444-555555555555"}, "not in margin's list")])
def test_a_file_margin_cannot_place_is_kept_and_named(desk, change, why):
    cid = desk.write(**{"text": "Hello.", **change})
    desk.look(later=1000)
    left, = json.loads((desk.root / "Comments" / "not-taken.json").read_text())
    assert left["file"] == f"{cid}.json" and why in left["why"] and desk.new() == [f"{cid}.json"]
    assert not desk.agent.all and not desk.store.pending()


def test_words_the_notes_app_did_not_find_stand_above_the_text(desk):
    desk.write(text="What is this?", seen="tomatoes and  basil")
    desk.look()
    t, = desk.page()["threads"]
    assert t["words"] is None and t["sure"] and t["place"] is None
    assert t["comments"][0]["text"] == "> tomatoes and basil\n\nWhat is this?"


def test_a_conversation_is_finished_and_opened_again(desk):
    cid = desk.on("Pull the weeds")
    desk.look()
    desk.write(finish=cid)
    desk.look()
    assert desk.page()["threads"][0]["finished"] is True and desk.agent.all[cid]["resolvedAt"] and desk.new() == []
    desk.write(reopen=cid)                                       # the person's key may not do it, so margin's own does
    desk.look()
    assert desk.page()["threads"][0]["finished"] is False and desk.agent.all[cid]["resolvedAt"] is None


def test_while_outline_is_away_the_comment_is_on_the_page_and_goes_out_later(desk):
    desk.person.down = True
    cid = desk.on("Pull the weeds")
    desk.look()
    assert desk.page()["threads"][0]["comments"][0]["in_outline"] is False and desk.new() == []
    desk.write(finish=cid)
    desk.look()
    # an hourly reading of Outline does not open again what Outline has not heard of
    desk.agent.all["x"] = {"id": "x", "documentId": "doc-9", "createdAt": "2026-01-01T00:00:00.000Z"}
    desk.inbox._ours = lambda *a: False
    desk.inbox.poll_resolved(desk.now)
    assert desk.page()["threads"][0]["finished"] is True
    desk.person.down = False
    desk.store.db.execute("UPDATE outgoing SET next_at=0")
    desk.look(synced=True, later=60)
    assert desk.page()["threads"][0]["comments"][0]["in_outline"] is True
    assert desk.agent.all[cid]["resolvedAt"] and not desk.store.unsent()


def test_a_try_whose_answer_was_lost_is_not_sent_twice(desk):
    desk.person.down = True
    cid = desk.on("Pull the weeds")
    desk.look()
    desk.person.down = False
    desk.agent.comment_with_id(cid, "doc-1", "A comment.")       # it had arrived after all
    desk.store.db.execute("UPDATE outgoing SET next_at=0")
    desk.look(synced=True)
    assert not desk.store.unsent() and desk.person.asked == []


def test_words_outline_does_not_find_stand_above_the_comment_there(desk):
    desk.person.refuse = [404]                                   # what Outline 1.12 says when it does not find them
    cid = desk.on("**tomatoes** and basil", text="Which kind?")
    desk.look()
    assert desk.agent.all[cid]["text"] == "> tomatoes and basil\n\nWhich kind?" and desk.person.asked[-1][1] is None
    first = desk.person.asked[0][1]
    assert first == {"anchorText": "tomatoes and basil"}         # as Outline shows them, and they stand once
    # words that stand twice are never sent without what stands around them
    desk.person.asked.clear()
    desk.person.refuse = [400] * 3
    desk.on("Water the beds in the evening.", 1)
    desk.look()
    assert all(a is None or "anchorPrefix" in a or "anchorSuffix" in a for _, a in desk.person.asked)


def test_a_comment_from_outline_stands_at_its_mark(desk):
    mark = {"type": "comment", "attrs": {"id": "c-1"}}
    desk.agent.docs["doc-1"] = {"type": "doc", "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": "Pull the weeds on Sunday."}]},
        {"type": "paragraph", "content": [{"type": "text", "text": "Water the beds", "marks": [mark]},
                                          {"type": "text", "text": " in the evening."}]}]}
    c = {"id": "c-1", "documentId": "doc-1", "createdById": PERSON, "createdBy": {"name": "Person"},
         "anchorText": "Water the beds", "createdAt": "2026-12-01T10:00:00.000Z", "data": {}}
    assert desk.inbox.record(c, "webhook")
    desk.inbox.record({**c, "id": "c-2", "anchorText": "the picture The two beds"}, "webhook")
    desk.look()
    at = {t["id"]: PLAN[slice(*t["place"])] for t in desk.page()["threads"]}
    assert at == {"c-1": "Water the beds", "c-2": "![The two beds](shots/beds.png)"}
    assert desk.page()["threads"][0]["place"][0] == PLAN.rindex("Water the beds")


def test_a_copy_that_somebody_changed_is_left_alone_and_said_once(desk):
    cid = desk.on("Pull the weeds")
    desk.look()
    changed = PLAN.replace("# The garden", "# The garden\n\nMy own line.")
    desk.copy.write_text(changed)
    desk.file.write_text(PLAN + "\nMore.\n")
    desk.look(synced=True)
    desk.look(synced=True)
    assert desk.copy.read_text() == changed
    assert len(desk.told) == 1 and desk.told[0][0] == "chat"
    page = desk.page()
    assert page["edited"] is True and page["of"] == hashlib.sha256(changed.encode()).hexdigest()
    t, = page["threads"]
    assert t["id"] == cid and changed[slice(*t["place"])] == "Pull the weeds"
    desk.copy.unlink()                                           # the chat put it right
    desk.look(synced=True)
    assert desk.copy.read_text().endswith("More.\n") and desk.page()["edited"] is False


def test_two_folders_may_hold_the_same_page(desk, tmp_path):
    second = F.Folder(FolderConf(tmp_path / "second", ["home/docs/plan.md"], ["true"]), desk.cfg, desk.store, desk.inbox)
    second._outline = desk.person
    for text in (PLAN, PLAN + "\nMore.\n"):
        desk.file.write_text(text)
        desk.look(synced=True)
        second.look(desk.now, True)
        assert second.failed is None and (tmp_path / "second" / "home" / "docs" / "plan.md").read_text() == text
    assert not desk.told


def test_a_file_the_check_keeps_back_is_not_copied(desk):
    desk.store.put("read:home:docs/plan.md", "v1 held a secret on line 3")
    desk.file.write_text(PLAN + "\nthe secret\n")
    desk.look(synced=True)
    assert desk.copy.read_text() == PLAN


def test_a_page_costs_no_reading_while_nothing_changes(desk, monkeypatch):
    desk.on("Pull the weeds")
    desk.look()
    before = {p: p.stat().st_mtime_ns for p in desk.root.rglob("*") if p.is_file()}
    monkeypatch.setattr(F, "write", lambda *a: pytest.fail("a page was written") if a[0].suffix == ".md" else False)
    desk.look(synced=True)
    monkeypatch.setattr(desk.folder, "pages", lambda: pytest.fail("the pages were read"))
    desk.look()                                                  # nothing new, no sync: nothing at all
    assert before == {p: p.stat().st_mtime_ns for p in desk.root.rglob("*") if p.is_file()}


def test_comments_from_before_the_first_look_join_the_list_without_waking_anybody(desk):
    desk.store.put("collection:home", "col-1")
    desk.store.put("poll:*", "2026-11-01T00:00:00.000Z")
    old = {"id": "old-1", "documentId": "doc-1", "createdById": PERSON, "createdBy": {"name": "Person"},
           "createdAt": "2026-10-01T00:00:00.000Z", "data": {}, "anchorText": "", "resolvedAt": "2026-10-02T00:00:00.000Z"}
    desk.agent.all.update({"old-1": old, "new-1": {**old, "id": "new-1", "createdAt": "2026-11-05T00:00:00.000Z"}})
    assert desk.inbox.poll_resolved(desk.now) == 0
    rows = desk.store.db.execute("SELECT id, resolved_at, delivered_at FROM comment").fetchall()
    assert [r["id"] for r in rows] == ["old-1"] and rows[0]["resolved_at"] and rows[0]["delivered_at"]
    assert not desk.store.pending()                              # new-1 is the poll's own work


def test_the_two_lists_are_compared(desk):
    cid = desk.on("Pull the weeds")
    desk.look()
    assert F.compare(desk.agent, desk.store) == ([], [], [])
    desk.agent.resolve(cid)
    desk.agent.comment_with_id("only-there", "doc-1", "x")
    assert F.compare(desk.agent, desk.store) == (["only-there"], [], [cid])
    del desk.agent.all[cid]
    assert F.compare(desk.agent, desk.store) == (["only-there"], [cid], [])


def test_the_folder_is_read_from_the_settings(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('[outline]\nurl = "https://o.example.org"\napi_key_command = ["true"]\n'
                 '[[folder]]\npath = "~/copies"\npages = ["home/**"]\nkey_command = ["echo", "k"]\nconversations = true\n')
    got, = load(f).folders
    assert got.conversations and got.path.is_absolute() and got.pages == ["home/**"] and got.key_command == ["echo", "k"]


@pytest.mark.parametrize("key,rel", [("plans/roof.md", "plans/roof.md"), ("plans", "plans/README.md")])
def test_a_page_comes_into_the_folder_with_its_first_comment(desk, key, rel):
    (desk.repo / "plans").mkdir()
    (desk.repo / rel).write_text("# The roof\n\nNew tiles in May.\n")
    desk.store.save_doc("home", key, "doc-2", "col-1", "", "")
    c = {"id": "c-9", "documentId": "doc-2", "createdById": PERSON, "createdBy": {"name": "Person"},
         "createdAt": "2026-12-01T10:00:00.000Z", "data": {}, "anchorText": ""}
    copy = desk.root / "home" / rel
    desk.look(synced=True)
    desk.inbox.record(c, "webhook")
    desk.look()
    assert not copy.exists()                                     # only when the folder asks for it
    desk.cfg.folders[0].conversations = True
    desk.again()
    desk.look()
    assert copy.read_text().startswith("# The roof")
    assert (desk.root / "Comments" / "pages" / "home" / f"{rel}.json").exists() and desk.copy.exists()


HALF = "\ud83d"


@pytest.mark.parametrize("odd", [
    {"words": "first bed", "before": "\ude00 The ", "after": " holds"}, {"words": f"first {HALF} bed", "before": "", "after": ""},
    {"text": f"Nice {HALF}"}, {"seen": f"first {HALF} bed"}])
def test_half_an_emoji_stops_neither_its_comment_nor_the_others(desk, odd):
    desk.look(synced=True)
    cid = desk.write(**{"text": "Nice", **odd})
    good = desk.write(text="A good one about the page.")
    desk.look()
    assert {cid, good} <= set(desk.agent.all) and desk.new() == [] and not desk.told
    assert "Nice" in desk.agent.all[cid]["text"] and HALF not in json.dumps(desk.page(), ensure_ascii=False)


def not_taken(desk):
    f = desk.root / "Comments" / "not-taken.json"
    return json.loads(f.read_text()) if f.exists() else []


def test_an_error_nobody_thought_of_makes_only_its_own_file_wait(desk, monkeypatch):
    desk.look(synced=True)
    odd, good = desk.write(text="The odd one."), desk.write(text="A good one.")
    real, broken = F.Folder._comment, [True]

    def comment(self, file_id, *a):
        if file_id == odd and broken:
            raise RuntimeError("something odd")
        return real(self, file_id, *a)
    monkeypatch.setattr(F.Folder, "_comment", comment)
    desk.look()
    assert good in desk.agent.all and desk.new() == [f"{odd}.json"] and not desk.told and not not_taken(desk)
    desk.look(later=400)
    left, = not_taken(desk)
    assert left["file"] == f"{odd}.json" and "something odd" in left["why"]
    desk.again()                                                 # a new start does not say it a second time
    desk.look(later=400)
    assert len(desk.told) == 1 and "something odd" in desk.told[0][1] and not_taken(desk) == [left]
    broken.clear()
    desk.look(later=100)
    assert odd in desk.agent.all and not_taken(desk) == [] and not desk.folder.troubles


def test_a_file_that_somebody_took_away_leaves_the_list(desk):
    desk.look(synced=True)
    odd = desk.write(text=" ")
    desk.look(later=400)
    assert len(not_taken(desk)) == 1
    (desk.root / "Comments" / "new" / f"{odd}.json").unlink()
    desk.look(synced=True)
    assert not_taken(desk) == [] and not desk.folder.troubles


def test_a_comment_that_cannot_be_sent_waits_alone_and_is_said(desk):
    desk.look(synced=True)
    odd, good = desk.write(text="The odd one."), desk.write(text="A good one.")
    real, broken = desk.person.comment_with_id, [True]

    def send(cid, *a, **k):
        if cid == odd and broken:
            raise KeyError("something odd")
        return real(cid, *a, **k)
    desk.person.comment_with_id = send
    desk.look()
    assert good in desk.agent.all and odd not in desk.agent.all and not desk.told
    assert {c["id"] for t in desk.page()["threads"] for c in t["comments"]} == {odd, good} and desk.new() == []
    for _ in range(2):
        desk.store.db.execute("UPDATE outgoing SET next_at=0 WHERE done_at IS NULL")
        desk.look(synced=True, later=400)
    assert len(desk.told) == 1 and odd in desk.told[0][1] and "something odd" in desk.told[0][1]
    broken.clear()
    desk.store.db.execute("UPDATE outgoing SET next_at=0 WHERE done_at IS NULL")
    desk.look(synced=True)
    assert odd in desk.agent.all and not desk.folder.troubles


def test_a_page_that_cannot_be_written_waits_alone_and_is_said(desk, monkeypatch):
    (desk.repo / "docs" / "a.md").write_text("# Another\n\nText.\n")
    desk.store.save_doc("home", "docs/a.md", "doc-0", "col-1", "", "")
    real = F.Folder._page
    monkeypatch.setattr(F.Folder, "_page", lambda self, page, *a: 1 / 0 if page.key == "docs/a.md" else real(self, page, *a))
    desk.look(synced=True)
    assert desk.copy.exists() and not desk.told
    for _ in range(2):
        desk.look(synced=True, later=400)
    assert len(desk.told) == 1 and "home/docs/a.md" in desk.told[0][1]
    monkeypatch.setattr(F.Folder, "_page", real)
    desk.look(synced=True)
    assert not desk.folder.troubles and (desk.root / "home" / "docs" / "a.md").exists()


def test_a_folder_that_cannot_be_looked_at_is_said_once(desk, monkeypatch):
    desk.look(synced=True)
    desk.write(text="Hello.")

    def refuse(_):
        raise PermissionError(1, "Operation not permitted")
    with monkeypatch.context() as m:
        m.setattr(F.os, "listdir", refuse)
        for later, told in ((5, 0), (200, 0), (200, 1), (400, 1)):
            desk.now += later
            desk.folder.look(desk.now)
            assert desk.folder.failed and len(desk.told) == told
        desk.again()
        desk.now += 400
        desk.folder.look(desk.now)
    assert len(desk.told) == 1 and "Operation not permitted" in desk.told[0][1]
    desk.look()
    assert not desk.folder.troubles and desk.new() == [] and len(desk.agent.all) == 1


@pytest.mark.parametrize("refuse", ["False", "raise"])
def test_what_the_notifier_refused_is_said_again_after_a_minute(desk, refuse):
    desk.look(synced=True)
    odd, second = desk.write(text=" "), desk.write(text="Hello.", page="home/docs/none.md")
    heard, asked, up = desk.inbox.tell, [], []

    def tell(route, text, repo=None):
        asked.append(text)
        if not up and refuse == "raise":
            raise FileNotFoundError(2, "No such file or directory", "notifier")
        return bool(up) and heard(route, text, repo)
    desk.inbox.tell = tell
    desk.look(later=400)
    assert len(asked) == 1 and not desk.told
    assert {x["file"] for x in not_taken(desk)} == {f"{odd}.json", f"{second}.json"}    # the list does not wait for it
    desk.look(later=10)
    assert len(asked) == 1                                       # and it is not asked at every look
    up.append(True)
    desk.look(later=60)
    assert len(asked) == 2 and len(desk.told) == 1 and odd in desk.told[0][1] and second in desk.told[0][1]
    desk.look(later=400)
    assert len(asked) == 2                                       # heard once is enough


def test_a_changed_copy_is_said_until_somebody_heard_it(desk):
    desk.look(synced=True)
    desk.copy.write_text(PLAN + "\nA line of my own.\n")
    heard, up = desk.inbox.tell, []
    desk.inbox.tell = lambda *a, **k: bool(up) and heard(*a, **k)
    desk.look(synced=True, later=60)
    desk.inbox.say_again(desk.now)
    assert not desk.told
    up.append(True)
    for _ in range(3):
        desk.look(synced=True, later=60)
        desk.inbox.say_again(desk.now)
    assert len(desk.told) == 1 and "Somebody changed the copy" in desk.told[0][1]
    assert desk.copy.read_text().endswith("A line of my own.\n")


def test_margin_leaves_every_file_alone_that_it_did_not_write(desk):
    """The folder can hold more than margin's pages: the settings of the notes app, and pages from elsewhere."""
    others = {".obsidian/app.json": "{}", "Notion/A page.md": "# A page\n", "Comments/pages/Notion/A page.md.json": "{}",
              "home/a note of mine.md": "Mine.\n", "Loose.md": "Loose.\n", "Comments/Read me.md": "Hello.\n"}
    for name, text in others.items():
        (desk.root / name).parent.mkdir(parents=True, exist_ok=True)
        (desk.root / name).write_text(text)
    before = {n: (desk.root / n).stat().st_mtime_ns for n in others}
    desk.look(synced=True)
    good = desk.on("tomatoes")
    odd = desk.write(text="On a page from elsewhere.", page="Notion/A page.md")
    desk.look()
    desk.file.write_text(PLAN + "\nMore.\n")
    desk.look(synced=True, later=400)
    assert {n: (desk.root / n).read_text() for n in others} == others
    assert {n: (desk.root / n).stat().st_mtime_ns for n in others} == before
    assert good in desk.agent.all and [x["file"] for x in not_taken(desk)] == [f"{odd}.json"]
    assert "keeps no page 'Notion/A page.md'" in not_taken(desk)[0]["why"]
