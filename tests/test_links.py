"""Links between published files: a path becomes the address of the document it names, in Outline only."""
from pathlib import Path

import pytest

from margin import links
from margin.config import Repo
from margin.store import Store
from margin.sync import Syncer

from test_sync import FakeOutline


def _world(tmp_path: Path, files: dict[str, str], **kw):
    root = tmp_path / "repo"
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    o = FakeOutline()
    store = Store(tmp_path / "margin.db")
    repo = Repo(name="repo", path=root, **kw)
    return root, o, store, lambda: Syncer(o, store, repo)


def _text(o, store, key: str, repo: str = "repo") -> str:
    return o.docs[store.doc_id(repo, key)]["text"]


def test_a_link_leads_to_the_document_and_the_file_keeps_its_path(tmp_path):
    page = "# Page\n\nRead [the plan](plans/next.md) first.\n"
    root, o, store, syncer = _world(tmp_path, {"page.md": page, "plans/next.md": "# Next\n\nThe plan.\n"})
    syncer().run()
    syncer().run()
    assert f"Read [the plan](/doc/{store.doc_id('repo', 'plans/next.md')}) first." in _text(o, store, "page.md")
    assert (root / "page.md").read_text() == page


def test_a_page_that_names_a_file_published_later_is_published_again(tmp_path):
    """The page is not touched. The other file gets its document afterwards, and the next pass repairs the link."""
    root, o, store, syncer = _world(tmp_path, {"page.md": "# Page\n\n[Later](later.md)\n"})
    syncer().publish_status(["page.md"])
    assert "[Later](later.md)" in _text(o, store, "page.md")
    (root / "later.md").write_text("# Later\n\nHere now.\n")
    syncer().publish_status(["later.md"])
    actions = {r.path: r.action for r in syncer().run()}
    assert actions["page.md"] == "patched"
    assert f"[Later](/doc/{store.doc_id('repo', 'later.md')})" in _text(o, store, "page.md")
    # and then it is at rest: nothing is sent for a page whose links lead where they led
    assert {r.action for r in syncer().run()} == {"unchanged"}


def test_a_page_with_a_repaired_link_does_not_read_as_edited_in_outline(tmp_path):
    root, o, store, syncer = _world(tmp_path, {"page.md": "# Page\n\n[B](b.md)\n", "b.md": "# B\n\nText.\n"})
    syncer().run()
    syncer().run()
    s = Syncer(o, store, Repo(name="repo", path=root), full=True)
    assert {r.action for r in s.run()} == {"unchanged"}


class Counting(FakeOutline):
    """A FakeOutline that knows who wrote a page and who commented on it, and counts the calls that write."""

    def __init__(self, comments=()):
        super().__init__()
        self.sent, self.notes = [], list(comments)

    def _new(self, title, text):
        doc = super()._new(title, text)
        self.docs[doc["id"]]["updatedBy"] = {"id": "margin"}
        return dict(self.docs[doc["id"]])

    def me(self):
        return {"id": "margin", "name": "margin"}

    def revisions(self, doc_id):
        return [{"createdBy": {"id": "margin"}}]

    def comments(self, document_id=None):
        return self.notes

    def replace(self, doc_id, text):
        self.sent.append(("replace", self.docs[doc_id]["title"]))
        return super().replace(doc_id, text)

    def patch(self, doc_id, find, text):
        self.sent.append(("patch", self.docs[doc_id]["title"]))
        return super().patch(doc_id, find, text)


@pytest.mark.parametrize("comments, how", [((), "replace"), (({"id": "c1"},), "patch")])
def test_a_page_with_many_changed_links_is_sent_whole_unless_someone_commented_on_it(tmp_path, comments, how):
    """An index names a hundred pages, and all of them get their documents at once. That is one call, not a hundred,
    except where a comment is anchored in the page, because a replace would remove its anchor."""
    root = tmp_path / "repo"
    root.mkdir()
    n = 60
    (root / "index.md").write_text("# Index\n\n" + "".join(f"- [Page {i}](p{i}.md) says {i}.\n" for i in range(n)))
    o, store, repo = Counting(comments), Store(tmp_path / "margin.db"), Repo(name="repo", path=root)
    Syncer(o, store, repo).run()
    for i in range(n):
        (root / f"p{i}.md").write_text(f"# Page {i}\n\nText.\n")
    Syncer(o, store, repo).run()
    o.sent.clear()
    Syncer(o, store, repo).run()
    calls = [kind for kind, title in o.sent if title == "Index"]
    assert calls == ["replace"] if how == "replace" else set(calls) == {"patch"} and len(calls) == n
    assert f"[Page 59](/doc/{store.doc_id('repo', 'p59.md')})" in _text(o, store, "index.md")


def test_a_folder_and_its_readme_are_one_document(tmp_path):
    root, o, store, syncer = _world(tmp_path, {
        "guide/README.md": "# Guide\n\n[One](one.md) and [the notes](../notes.md)\n", "guide/one.md": "# One\n\n[up](README.md)\n",
        "notes.md": "# Notes\n\n[a](guide) [b](guide/) [c](guide/README.md) [d](./guide/one.md)\n"})
    syncer().run()
    syncer().run()
    guide, one, notes = (store.doc_id("repo", k) for k in ("guide", "guide/one.md", "notes.md"))
    assert _text(o, store, "notes.md") == f"[a](/doc/{guide}) [b](/doc/{guide}) [c](/doc/{guide}) [d](/doc/{one})"
    assert _text(o, store, "guide") == f"[One](/doc/{one}) and [the notes](/doc/{notes})"
    assert _text(o, store, "guide/one.md") == f"[up](/doc/{guide})"


def test_a_link_into_another_published_repo(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    (a / "page.md").write_text("# Page\n\n[there](../b/there.md)\n")
    (b / "there.md").write_text("# There\n\nText.\n")
    o, store = FakeOutline(), Store(tmp_path / "margin.db")
    repos = [Repo(name="a", path=a), Repo(name="b", path=b)]
    for r in reversed(repos):
        Syncer(o, store, r, repos=repos).run()
    assert _text(o, store, "page.md", "a") == f"[there](/doc/{store.doc_id('b', 'there.md')})"


def test_a_link_to_a_file_that_is_not_published_stays_and_is_said_once(tmp_path):
    page = "# Page\n\n[code](run.py) and [gone](gone.md) and [web](https://example.org/a.md)\n"
    root, o, store, syncer = _world(tmp_path, {"page.md": page, "run.py": "x = 1\n"})
    [r] = syncer().run()
    assert r.action == "created"
    assert r.detail == "2 links lead to a file that is not published and stay as written: run.py, gone.md"
    assert "[code](run.py) and [gone](gone.md) and [web](https://example.org/a.md)" in _text(o, store, "page.md")
    (root / "page.md").write_text(page + "\nOne more line.\n")
    [r] = syncer().run()
    assert (r.action, r.detail) == ("patched", "")
    s = syncer()                          # whoever links the file by hand is told each time
    s.publish_status(["page.md"])
    assert s.links_to_nothing("page.md").startswith("2 links lead to")


def test_a_document_that_is_gone_is_no_address(tmp_path):
    """The file was deleted, so its document is only kept. The page says the path again, as the file does."""
    root, o, store, syncer = _world(tmp_path, {"page.md": "# Page\n\n[B](b.md)\n", "b.md": "# B\n\nText.\n"})
    syncer().run()
    syncer().run()
    (root / "b.md").unlink()
    syncer().run()
    syncer().run()
    assert _text(o, store, "page.md") == "[B](b.md)"


def test_a_worktree_page_links_from_where_it_stands(tmp_path):
    """A page linked from a git worktree is read there, and its links mean the repository's files."""
    root, o, store, syncer = _world(tmp_path, {"docs/b.md": "# B\n\nText.\n"})
    syncer().run()
    wt = tmp_path / "elsewhere" / "wt"
    (wt / "docs").mkdir(parents=True)
    (wt / "docs" / "a.md").write_text("# A\n\n[B](b.md)\n")
    syncer().publish_status(["docs/a.md"], wt)
    assert _text(o, store, "docs/a.md") == f"[B](/doc/{store.doc_id('repo', 'docs/b.md')})"


def test_a_link_that_moves_is_no_change_of_the_file(tmp_path):
    """Someone edited the page in Outline, then the file it names got its document. Only Outline's side changed."""
    from test_sync import FakeOutlineWithPeople
    root = tmp_path / "repo"
    root.mkdir()
    (root / "page.md").write_text("# Page\n\n[B](b.md)\n\nText.\n")
    o, store = FakeOutlineWithPeople(), Store(tmp_path / "margin.db")
    repo = Repo(name="repo", path=root)
    Syncer(o, store, repo).run()
    doc = store.doc_id("repo", "page.md")
    o.docs[doc]["text"] += "\n\nA line a person wrote."
    o.docs[doc]["updatedBy"] = {"id": "someone", "name": "Someone"}
    (root / "b.md").write_text("# B\n\nText.\n")
    Syncer(o, store, repo).publish_status(["b.md"])
    got = {r.path: r.action for r in Syncer(o, store, repo).run()}
    assert got["page.md"] == "outline-edited"
    assert "A line a person wrote." in o.docs[doc]["text"]


@pytest.mark.parametrize("body", [
    "```\n[a](b.md)\n```\n", "~~~md\n[a](b.md)\n~~~\n", "Write `[a](b.md)` here.\n", "``[a](b.md) ` ``\n", "![a](b.md)\n",
    "[a](https://example.org/b.md)\n", "[a](mailto:b@example.org)\n", "[a](/doc/abc)\n", "\\](b.md)\n",
    "> ```\n> [a](b.md)\n> ```\n"])
def test_what_is_no_link_to_a_file_is_left_alone(body):
    assert links.refs(body) == []
    assert links.swap(body, lambda ref: "/doc/x") == body


@pytest.mark.parametrize("body, want", [
    ("[a](b.md)", "[a](/doc/x)"), ("[a](<b c.md>)", "[a](/doc/x)"), ('[a](b.md "T")', '[a](/doc/x "T")'),
    ("[a [b]](b.md)", "[a [b]](/doc/x)"), ("[a](b(1).md)", "[a](/doc/x)"), ("[![p](p.png)](b.md)", "[![p](p.png)](/doc/x)"),
    ("[b.md](b.md)", "[b.md](/doc/x)"), ("`x` [a](b.md) `y`", "`x` [a](/doc/x) `y`"),
    ("[a]: b.md\n\n[a]", "[a]: /doc/x\n\n[a]"), ("```\ncode\n```\n[a](b.md)", "```\ncode\n```\n[a](/doc/x)")])
def test_each_way_to_write_a_link(body, want):
    assert links.swap(body, lambda ref: "/doc/x") == want


def test_a_path_with_escapes_and_a_section(tmp_path):
    assert links.parts("a%20b.md#the-end") == ("a b.md", "the-end")
    assert links.parts("<a b.md>") == ("a b.md", "")
    assert links.target("docs/in", "../../x.md") == "x.md"
    assert links.target("", "../x.md") == "../x.md"


def test_a_section_becomes_outlines_name_for_it(tmp_path):
    b = "# B\n\n## What's new, and why?\n\n## Twice\n\nx\n\n## Twice\n\n## Ελληνικά\n"
    a = ("# A\n\n[n](b.md#whats-new-and-why) [t](b.md#twice-1) [g](b.md#ελληνικά) [no](b.md#nowhere)\n\n"
         "[here](#the-end) [no](#nowhere)\n\n## The end\n")
    root, o, store, syncer = _world(tmp_path, {"a.md": a, "b.md": b})
    syncer().run()
    syncer().run()
    d = f"/doc/{store.doc_id('repo', 'b.md')}"
    text = _text(o, store, "a.md")
    assert f"[n]({d}#h-whats-new-and-why) [t]({d}#h-twice-1) [g]({d}) [no]({d})" in text
    assert "[here](#h-the-end) [no](#nowhere)" in text


# what Outline's own code (its slugify, read from version 1.12) gives these headings
@pytest.mark.parametrize("heading, want", [
    ("Deploy the app", "h-deploy-the-app"), ("What's new, and why?", "h-whats-new-and-why"),
    ("Step 1: do it (twice)", "h-step-1-do-it-twice"), ("`code` in a heading", "h-code-in-a-heading"),
    ("A/B & C", "h-ab-and-c"), ("3.2 The plan", "h-32-the-plan"), ("snake_case name", "h-snakecase-name"),
    ("a -- b", "h-a-b"), ("50% off", "h-50percent-off"), ("Dots... here", "h-dots-here"), ("café", None)])
def test_the_name_outline_gives_a_heading(heading, want):
    assert links.outline_anchor(heading) == want
