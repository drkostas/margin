"""The address of a picture or a link is one unit, one refused piece does not stop the others, and what margin says
about a document it could not publish is what is on that document.

A page with one replaced picture and two new ones failed on every pass. Its picture's address was patched letter by
letter, and Outline takes no part of an address inside a picture: depending on where the part starts it answers 500,
or it keeps the old picture, writes the new part as words after it and reports the patch as saved. The stand-ins here
do both.
"""
import random
import re
from pathlib import Path

import pytest

from margin import cli
from margin.config import Repo
from margin.outline import OutlineError
from margin.patches import ADDRESS, PICTURE, CannotPatch, apply, plan, standing, through_empty
from margin.store import Store
from margin.sync import Syncer, same_text
from test_images import PNG
from test_sync import FakeOutlineWithPeople
from test_unreachable import _config

INTERNAL = OutlineError("documents.update", 500, "internal_error", "Internal error")


class Outline(FakeOutlineWithPeople):
    """Takes no part of an address. `silent` picks which of Outline's two answers it gives. A document with a comment
    is never replaced whole."""

    def __init__(self, silent=False, fault=INTERNAL):
        super().__init__()
        self.silent, self.fault = silent, fault
        self.refused, self.sent, self.pictures = 0, [], 0

    def upload(self, name, content_type, data, document_id):
        self.pictures += 1
        return f"/api/attachments.redirect?id={self.pictures:08x}-92c4-4{self.pictures:03x}-8aaa-{self.pictures * 7919:012x}"

    def patch(self, doc_id, find, text):
        self.sent.append((find, text))
        d = self.docs[doc_id]
        at = d["text"].index(find)
        for m in PICTURE.finditer(d["text"]):
            if m.start() < at < m.end() or m.start() < at + len(find) < m.end():
                self.refused += 1
                if not self.silent:
                    raise self.fault
                d["text"] = d["text"][:m.end()] + text + d["text"][m.end():]
                return dict(d)
        return super().patch(doc_id, find, text)

    def replace(self, doc_id, text):
        assert not self.notes.get(doc_id), "a document with a comment was replaced whole"
        return super().replace(doc_id, text)


def world(tmp_path: Path, text: str, o: Outline, comment=True):
    root = tmp_path / "repo"
    (root / "shots").mkdir(parents=True)
    for n in "abcd":
        (root / "shots" / f"{n}.png").write_bytes(PNG + n.encode())
    (root / "page.md").write_text(text)
    s = Syncer(o, Store(tmp_path / "m.db"), Repo(name="repo", path=root))
    [(_, doc, status, _)] = s.publish_status(["page.md"])
    assert status == "ok"
    if comment:
        o.notes[doc["id"]] = [{"id": "c1"}]
    o.sent.clear()
    return root, s, doc["id"]


PAGE = "# Page\n\nIntro.\n\n![The first screen](shots/a.png)\n\nMiddle.\n\nThe end.\n"


@pytest.mark.parametrize("silent", [False, True])
def test_one_picture_replaced_and_two_added(tmp_path, silent):
    o = Outline(silent)
    root, s, doc_id = world(tmp_path, PAGE, o)
    (root / "page.md").write_text("# Page\n\nIntro.\n\n![The first screen](shots/b.png)\n\nMiddle.\n\n"
                                  "![The second](shots/c.png)\n\n![The third](shots/d.png)\n\nThe end.\n")
    [(_, _, status, detail)] = s.publish_status(["page.md"])
    assert (status, o.refused) == ("ok", 0), detail
    text = o.docs[doc_id]["text"]
    assert [m.group(0).split("]")[0] for m in PICTURE.finditer(text)] == ["![The first screen", "![The second", "![The third"]
    assert "00000001-92c4" not in text and all(f"0000000{n}-92c4" in text for n in (2, 3, 4))


def test_a_line_with_a_changed_picture_is_patched_whole():
    # with two pictures on a line, Outline adds a patched second picture after the old one
    old, new = "One.\n\n![a](/f?id=1) ![b](/f?id=2)\n\nTwo.", "One.\n\n![a](/f?id=1) ![b](/f?id=3)\n\nTwo."
    assert plan(old, new) == [("![a](/f?id=1) ![b](/f?id=2)", "![a](/f?id=1) ![b](/f?id=3)")]


def test_words_beside_a_picture_and_a_link_are_still_patched_alone():
    old = "See [the page](https://example.org/a/old-1) for the ten rules."
    assert plan(old, old.replace("ten", "nine")) == [("ten", "nine")]
    assert plan(old, old.replace("old-1", "new-2")) == [("](https://example.org/a/old-1)", "](https://example.org/a/new-2)")]
    bare = "See https://example.org/a/old-1 for the rules."
    assert plan(bare, bare.replace("old-1", "new-2")) == [("https://example.org/a/old-1", "https://example.org/a/new-2")]
    assert plan("![a](/f?id=1) then words", "![a](/f?id=1) now words") == [("then", "now")]


def test_no_patch_ever_begins_or_ends_inside_an_address():
    rnd = random.Random(23)

    def address():
        return rnd.choice(["/api/attachments.redirect?id=", "https://example.org/a_(b)/", "shots/"]) + "-".join(
            rnd.choice(["92c4", "4139", "r3", "r4", "aaaa"]) for _ in range(rnd.randint(1, 4)))

    def piece():
        return rnd.choice([lambda: f"![{rnd.choice(['', 'a page', 'r3'])}]({address()})",
                           lambda: f'![sized]({address()} " =300x200")',
                           lambda: f"[{rnd.choice(['the page', 'r3'])}]({address()})",
                           lambda: "https://example.org/" + address().replace("(", "").replace(")", "").split("/")[-1],
                           lambda: rnd.choice(["r3", "92c4", "words", "and", "same"])])()

    cuts = checked = 0
    for _ in range(1500):
        lines = [[piece() for _ in range(rnd.randint(1, 4))] for _ in range(rnd.randint(1, 5))]
        new = [row[:] for row in lines]
        for _ in range(rnd.randint(1, 3)):
            row = rnd.choice(new)
            row[rnd.randrange(len(row))] = piece()
        cur, tgt = ("\n\n".join(" ".join(r) for r in x) for x in (lines, new))
        try:
            patches = plan(cur, tgt)
        except CannotPatch:
            continue
        assert apply(cur, patches) == tgt
        for find, repl in patches:
            at = cur.index(find)
            for m in ADDRESS.finditer(cur):
                checked += 1
                cuts += m.start() < at < m.end() or m.start() < at + len(find) < m.end()
            cur = cur.replace(find, repl, 1)
    assert checked > 5000 and cuts == 0


THREE = "# Page\n\nAlpha one.\n\nBeta one.\n\nGamma one.\n"


NOT_FOUND = OutlineError("documents.update", 404, "not_found", "Resource not found")


@pytest.mark.parametrize("fault, words", [(INTERNAL, "500 internal_error"), (NOT_FOUND, "404 not_found")])
def test_one_refused_piece_does_not_stop_the_others(tmp_path, fault, words):
    o = Outline(fault=fault)
    root, s, doc_id = world(tmp_path, THREE, o)
    o.patch = refuse_near(o, "Beta")
    (root / "page.md").write_text(THREE.replace("one", "two"))
    [(_, _, status, detail)] = s.publish_status(["page.md"])
    assert o.docs[doc_id]["text"] == "Alpha two.\n\nBeta one.\n\nGamma two."
    assert status == "cannot-patch" and words in detail
    assert "part of this change" in detail and "1 line still differs" in detail and "'Beta two.'" in detail
    tried = o.refused
    s.publish_status(["page.md"])
    assert o.refused == tried, "a version Outline would not take was sent again"


def refuse_near(o, word):
    """Refuse each patch that would change the line holding `word`."""
    real = Outline.patch

    def patch(doc_id, find, text):
        line = lambda t: [x for x in t.split("\n") if word in x]
        before = o.docs[doc_id]["text"]
        if line(before) != line(before.replace(find, text, 1)):
            o.refused += 1
            raise o.fault
        return real(o, doc_id, find, text)
    return patch


def test_a_refused_append_goes_on_as_a_patch(tmp_path):
    o = Outline()
    root, s, doc_id = world(tmp_path, THREE, o)

    def append(doc_id, text):
        raise INTERNAL
    o.append = append
    (root / "page.md").write_text(THREE + "\nDelta.\n")
    assert s.publish_status(["page.md"])[0][2] == "ok"
    assert o.docs[doc_id]["text"].endswith("Gamma one.\n\nDelta.")


@pytest.mark.parametrize("status", [401, 403, 429, 502])
def test_an_answer_that_is_not_about_the_piece_ends_the_pass(tmp_path, status):
    o = Outline(fault=OutlineError("documents.update", status, "no", "no"))
    root, s, doc_id = world(tmp_path, THREE, o)
    o.patch = refuse_near(o, "Beta")
    (root / "page.md").write_text(THREE.replace("one", "two"))
    [(_, _, got, detail)] = s.publish_status(["page.md"])
    assert got == "error" and o.refused == 1
    assert o.docs[doc_id]["text"] == "Alpha one.\n\nBeta one.\n\nGamma two."
    assert "part of this change" in detail and "2 lines still differ" in detail


class WithEmptyParagraph(Outline):
    """Keeps an empty paragraph as Outline does: a backslash on its own line in the text it searches, and a third
    newline in the text it gives."""

    def __init__(self, before):
        super().__init__(fault=NOT_FOUND)
        self.before, self.raw = before, {}

    def patch(self, doc_id, find, text):
        d = self.docs[doc_id]
        raw = self.raw.get(doc_id, d["text"])
        self.sent.append((find, text))
        if find not in raw:
            self.refused += 1
            raise self.fault
        self.raw[doc_id] = raw = raw.replace(find, text, 1)
        d["text"] = re.sub(r"(^|\n)\\(\n|$)", "\n\n", raw).strip()
        return dict(d)

    def leave_empty(self, doc_id):
        d = self.docs[doc_id]
        self.raw[doc_id] = d["text"].replace(self.before, "\\\n" + self.before, 1)
        d["text"] = d["text"].replace(self.before, "\n" + self.before, 1)


@pytest.mark.parametrize("new", [
    THREE.replace("\n\nBeta", "\n\nNew words.\n\nBeta"),        # a part that belongs where the empty paragraph is
    THREE.replace("Beta one.\n\n", ""),                         # the part after it goes away
    THREE.replace("one", "two"),                               # words on both sides of it
    THREE.replace("\n\nBeta", "\n\n## New\n\nWords.\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\nBeta"),   # a part with a table
])
def test_a_change_next_to_an_empty_paragraph_reaches_the_page(tmp_path, new):
    o = WithEmptyParagraph("Beta one.")
    root, s, doc_id = world(tmp_path, THREE, o)
    o.leave_empty(doc_id)
    s.s.db.execute("update doc set base_outline=?", (o.docs[doc_id]["text"],))
    (root / "page.md").write_text(new)
    [(_, _, status, detail)] = s.publish_status(["page.md"])
    assert status == "ok", detail
    assert same_text(o.docs[doc_id]["text"], new.partition("\n\n")[2].strip())
    assert o.refused == 0 and "\\" not in o.raw[doc_id], "a piece was not found, or the empty paragraph's mark stayed"
    assert not [f for f, _ in o.sent if "Alpha one." in f and "Beta" in f], "the paragraph above was sent with it"


def test_a_piece_through_an_empty_paragraph_is_asked_for_in_outlines_own_words():
    page = "One.\n\n\n## Two\n\nThree.\n\n\n\\\nFour."                 # of two in a row Outline shows the second one
    assert through_empty(page, "\n\n## Two", "\nNew.\n\n## Two") == ("\\\n## Two", "New.\n\n## Two")
    assert through_empty(page, "\n\nThree.", "\n\nThird.") is None        # no empty paragraph there
    assert through_empty(page, "Three.\n\n\n\\\nFour.", "Three.") == ("Three.\n\n\\\n\\\nFour.", "Three.")
    assert through_empty(page, "not there", "x") is None
    ends = "a\\\n## Two\n\n\n## Two"
    assert through_empty(ends, "\n\n\n## Two", "") == ("\n\n\\\n## Two", "")


def test_a_document_that_goes_away_during_a_pass_gets_no_more_pieces(tmp_path):
    o = Outline(fault=NOT_FOUND)
    root, s, doc_id = world(tmp_path, THREE, o)
    refuse, real = refuse_near(o, "Gamma"), o.document

    def patch(doc_id, find, text):
        def gone(doc_id):
            raise OutlineError("documents.info", 404, "not_found", "Resource not found")
        o.document = gone
        return refuse(doc_id, find, text)
    o.patch = patch
    (root / "page.md").write_text(THREE.replace("one", "two"))
    [r] = [r for r in s.run() if r.path == "page.md"]
    assert r.action == "error" and "404" in r.detail and o.refused == 1
    assert s.run()[0].action == "deleted-in-outline"
    o.document = real


# ---- what margin link says
def said(tmp_path, monkeypatch, capsys, root, o):
    monkeypatch.setattr(cli, "load", lambda path: _config(tmp_path, [Repo(name="repo", path=root)]))
    monkeypatch.setattr(cli, "connect", lambda cfg: o)
    assert cli.main(["link", str(root / "page.md")]) == 1
    return capsys.readouterr().err


def test_link_says_that_part_of_the_change_is_on_the_page(tmp_path, monkeypatch, capsys):
    o = Outline()
    root, s, doc_id = world(tmp_path, THREE, o)
    o.patch = refuse_near(o, "Beta")
    (root / "page.md").write_text(THREE.replace("one", "two"))
    for _ in range(2):                                   # the second time nothing is sent, and it still says so
        err = said(tmp_path, monkeypatch, capsys, root, o)
        assert "part of this change" in err and "older text" not in err and "as it was" not in err


def test_link_says_that_nothing_of_the_change_is_on_the_page(tmp_path, monkeypatch, capsys):
    o = Outline()
    root, s, doc_id = world(tmp_path, THREE, o)
    o.patch = refuse_near(o, "one")
    (root / "page.md").write_text(THREE.replace("one", "two"))
    err = said(tmp_path, monkeypatch, capsys, root, o)
    assert "is error" in err and "none of this change is on it" in err and "part of" not in err


def test_link_says_that_the_text_is_there_when_only_the_title_was_refused(tmp_path, monkeypatch, capsys):
    o = Outline()
    root, s, doc_id = world(tmp_path, THREE, o)

    def set_title(doc_id, title):
        raise INTERNAL
    o.set_title = set_title
    (root / "page.md").write_text(THREE.replace("one", "two").replace("# Page", "# Another"))
    err = said(tmp_path, monkeypatch, capsys, root, o)
    assert "is error" in err and "has the file's text" in err and "part of" not in err


def test_link_says_where_the_page_differs_when_outline_wrote_it_differently(tmp_path, monkeypatch, capsys):
    o = Outline()
    root, s, doc_id = world(tmp_path, THREE, o)

    def set_title(doc_id, title):                        # Outline's text moves after the last patch was checked
        o.docs[doc_id]["text"] = o.docs[doc_id]["text"].replace("Beta two", "Beta 2")
    o.set_title = set_title
    (root / "page.md").write_text(THREE.replace("one", "two").replace("# Page", "# Another"))
    err = said(tmp_path, monkeypatch, capsys, root, o)
    assert "is drift" in err and "1 line still differs" in err and "'Beta two.'" in err


def test_standing_counts_the_lines():
    assert standing("a\n\nb", "a\n\nb", "c\n\nd").endswith("none of this change is on it")
    assert "1 line still differs" in standing("a\n\nb", "c\n\nb", "c\n\nd")
    assert "2 lines still differ" in standing("a\n\nb\n\nc", "x\n\nb\n\nc", "a\n\nb\n\nd")
    assert standing("a", "c\n\n\nd", "c\n\nd") == "The document has the file's text"


def test_a_blank_line_and_a_space_before_a_picture_together_are_no_difference():
    page, file = "* a\n\n\n* b\n\nSee   ![z](/f?id=1) here.", "* a\n* b\n\nSee ![z](/f?id=1) here."
    assert same_text(page, file) and standing("old", page, file) == "The document has the file's text"
    assert not same_text(page, file.replace("id=1", "id=2")) and not same_text(page, file.replace("* b", "* c"))
