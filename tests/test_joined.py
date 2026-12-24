"""A joined folder: many small files that are one page (config `joined`)."""
import pytest

from margin.config import Repo, load
from margin.sync import MAX_TEXT, Syncer, files
from test_check import World


class Log(World):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.repo = Repo("repo", self.root, joined=["log/entries"])
        (self.root / "log" / "entries").mkdir(parents=True)

    def entry(self, name: str, text: str) -> None:
        self.file(text, f"log/entries/{name}.md")

    @property
    def page(self) -> str:
        return self.o.docs[self.store.doc_id("repo", "log/entries")]["text"]

    def titles(self) -> list[str]:
        return sorted(d["title"] for d in self.o.docs.values() if "scratch" not in d["title"])


@pytest.fixture
def w(tmp_path):
    w = Log(tmp_path)
    w.entry("5ab", "**5ab. The first.** It began.\n")
    w.entry("5aa", "**5aa. The one before.** It was there.\n")
    return w


def test_the_files_are_one_page_in_the_order_of_their_names(w):
    got = w.run()
    assert got["log/entries"].action == "created" and w.titles() == ["entries", "log"]
    assert w.page == "**5aa. The one before.** It was there.\n\n**5ab. The first.** It began."
    assert {r.action for r in w.run().values()} == {"unchanged"}


def test_the_readme_gives_the_title_and_comes_first(w):
    w.entry("README", "# The log\n\nWhat changed.\n")
    w.run()
    assert "The log" in w.titles() and w.page.startswith("What changed.\n\n**5aa.")


def test_a_first_file_with_a_heading_is_not_the_title_of_them_all(w):
    w.entry("5a", "# One entry\n\nWords.\n")
    w.run()
    assert w.titles() == ["entries", "log"] and "# One entry" in w.page


def test_a_new_file_is_a_patch_and_no_new_page(w):
    w.run()
    before = w.store.doc_id("repo", "log/entries")
    w.entry("5ac", "**5ac. The third.** More.\n")
    assert w.run()["log/entries"].action == "patched"
    assert w.store.doc_id("repo", "log/entries") == before and w.page.endswith("**5ac. The third.** More.")
    # and a pass that does not walk finds it too, because the folder is known
    w.entry("5ad", "**5ad. The fourth.** More.\n")
    got = {r.path: r.action for r in Syncer(w.o, w.store, w.repo, walk=False).run()}
    assert got["log/entries"] == "patched" and "missing-file" not in got.values()


def test_a_file_in_a_folder_below_is_a_page_of_its_own(w):
    (w.root / "log" / "entries" / "old").mkdir()
    w.file("Old words.\n", "log/entries/old/5a.md")
    assert files(w.repo) == ["log/entries/README.md", "log/entries/old/5a.md"]
    w.run()
    assert "Old words." not in w.page and w.store.doc_id("repo", "log/entries/old/5a.md")


def test_a_file_kept_back_is_left_out_and_said_once_and_the_page_goes_out(w):
    w.entry("5ac", "**5ac. A bad one.** LEAK here.\n")
    w.entry("5ad", "**5ad. A good one.** Fine.\n")
    got = w.run()
    assert got["log/entries/5ac.md"].action == "held"
    assert got["log/entries/5ac.md"].detail == "line 1: a leak The page of its folder is published without it."
    assert "LEAK" not in w.page and "**5ad. A good one.**" in w.page
    read = len(w.starts)
    assert "log/entries/5ac.md" not in w.run() and len(w.starts) == read, "said once, and no file is read twice"
    _rel, doc, status, detail = w.link("log/entries/5ac.md")
    assert doc and status == "held" and detail.startswith("line 1: a leak")
    w.entry("5ac", "**5ac. A bad one.** Repaired.\n")
    w.run()
    assert "Repaired." in w.page and w.link("log/entries/5ac.md")[2] == "ok"


def test_a_file_of_a_worktree_waits_for_the_main_folder(w, tmp_path):
    w.run()
    other = tmp_path / "worktree"
    (other / "log" / "entries").mkdir(parents=True)
    (other / "log" / "entries" / "5ae.md").write_text("**5ae. Not merged.** Yet.\n")
    _rel, doc, status, detail = w.syncer().publish_status(["log/entries/5ae.md"], other)[0]
    assert status == "waiting" and doc["id"] == w.store.doc_id("repo", "log/entries") and "main folder" in detail
    assert "Not merged." not in w.page and "**5aa." in w.page and not w.syncer().pins()
    w.entry("5ae", "**5ae. Not merged.** Yet.\n")
    assert w.syncer().publish_status(["log/entries/5ae.md"], other)[0][2] == "ok" and "Not merged." in w.page


def test_a_link_to_one_of_the_files_leads_to_the_page(w):
    w.file("See [the first](entries/5ab.md).\n", "log/why.md")
    w.run()
    w.run()
    doc = w.o.docs[w.store.doc_id("repo", "log/why.md")]["text"]
    assert f"/doc/{w.store.doc_id('repo', 'log/entries')}" in doc


def test_a_page_too_long_says_what_to_move(w):
    w.run()
    w.entry("5ac", "x" * MAX_TEXT)
    got = w.run()["log/entries"]
    assert got.action == "too-big" and got.detail.endswith("Move the oldest ones out of the folder")


def test_the_setting_is_read(tmp_path):
    conf = tmp_path / "margin.toml"
    conf.write_text('[outline]\nurl = "u"\napi_key_command = ["k"]\n[[repo]]\nname = "r"\npath = "/r"\njoined = ["a/b/"]\n')
    repo = load(conf).repos[0]
    assert repo.joined == ["a/b"] and repo.key("a/b/c.md") == "a/b" and repo.key("a/c.md") == "a/c.md"
    assert repo.join("a/b/c/d.md") is None
