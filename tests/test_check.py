"""The check: a program reads a file's text before it is published (config `[check]`).

The program here keeps back every line with the word LEAK, and counts how often it is started, since each start is a
process on a machine that may be busy.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from margin import cli
from margin.check import TextCheck
from margin.config import Repo, load
from margin.inbox import Inbox
from margin.store import Store
from margin.sync import Syncer
from test_sync import FakeOutline, FakeOutlineWithPeople
from test_too_big import CountingOutline

READER = """import pathlib, sys
starts = pathlib.Path(sys.argv[1])
starts.write_text(starts.read_text() + sys.argv[2] + "\\n" if starts.exists() else sys.argv[2] + "\\n")
bad = [n for n, line in enumerate(sys.stdin.read().splitlines(), 1) if "LEAK" in line]
print("\\n".join(f"line {n}: a leak" for n in bad))
sys.exit(3 if bad else 0)
"""
CLEAN = "# Notes\n\nFirst line.\n\nSecond line.\n"
LEAK = "# Notes\n\nFirst line.\n\nLEAK here.\n"


class World:
    def __init__(self, tmp_path: Path, outline=None):
        self.tmp, self.root = tmp_path, tmp_path / "repo"
        self.root.mkdir()
        self.reader = tmp_path / "reader.py"
        self.reader.write_text(READER)
        self.o, self.store, self.repo = outline or CountingOutline(), Store(tmp_path / "margin.db"), Repo("repo", self.root)
        self.check = None

    def file(self, text: str, name: str = "notes.md") -> None:
        (self.root / name).write_text(text)

    def syncer(self) -> Syncer:
        self.check = TextCheck([sys.executable, str(self.reader), str(self.tmp / "starts"), "{path}"])
        return Syncer(self.o, self.store, self.repo, check=self.check)

    def run(self) -> dict:
        return {r.path: r for r in self.syncer().run()}

    def link(self, name: str = "notes.md"):
        return self.syncer().publish_status([name])[0]

    @property
    def starts(self) -> list[str]:
        p = self.tmp / "starts"
        return p.read_text().split() if p.exists() else []


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def test_a_new_file_kept_back_is_never_sent_and_the_others_go_out(w):
    w.file(LEAK)
    w.file("# Plan\n\nA plan.\n", "plan.md")
    got = w.run()
    assert got["notes.md"].action == "held" and got["notes.md"].detail == "line 5: a leak No document was made."
    assert got["plan.md"].action == "created"
    assert [d["title"] for d in w.o.docs.values()] == ["Plan"]
    assert sorted(w.starts) == ["notes.md", "plan.md"]          # {path}
    # said once, and the program is not started again for the same text
    assert {r.action for r in w.run().values()} == {"unchanged"}
    assert len(w.starts) == 2


def test_a_published_file_that_gets_a_leak_keeps_its_older_text(w):
    w.file(CLEAN)
    assert w.run()["notes.md"].action == "created"
    before = dict(w.o.docs["d1"])
    w.o.writes.clear()
    w.file(LEAK)
    r = w.run()["notes.md"]
    assert (r.action, r.detail) == ("held", "line 5: a leak The document is as it was before.")
    assert w.o.writes == [] and w.o.docs["d1"] == before
    assert w.store.doc("repo", "notes.md")["status"] == "held"
    # the leak goes: published as always, and the status with it
    w.file("# Notes\n\nFirst line.\n\nKept in the vault.\n")
    assert w.run()["notes.md"].action == "patched"
    assert "Kept in the vault." in w.o.docs["d1"]["text"] and w.store.doc("repo", "notes.md")["status"] == "ok"
    assert w.syncer().held("notes.md") is None


def test_a_file_put_back_to_what_is_published_is_ok_again(w):
    w.file(CLEAN)
    w.run()
    w.file(LEAK)
    w.run()
    n = len(w.starts)
    w.file(CLEAN)
    w.run()
    assert w.store.doc("repo", "notes.md")["status"] == "ok" and len(w.starts) == n + 1
    w.run()
    assert len(w.starts) == n + 1


def test_accept_file_refuses_a_file_kept_back_and_changes_nothing(tmp_path):
    w = World(tmp_path, FakeOutlineWithPeople())
    w.file(CLEAN)
    w.run()
    w.file(LEAK)
    w.run()
    row, before = dict(w.store.doc("repo", "notes.md")), dict(w.o.docs["d1"])
    r = w.syncer().accept_file("notes.md")
    assert r.action == "refused" and "line 5: a leak" in r.detail and "Take the line out of the file" in r.detail
    assert dict(w.store.doc("repo", "notes.md")) == row and w.o.docs["d1"] == before and row["status"] == "held"
    w.run()
    assert w.store.doc("repo", "notes.md")["status"] == "held"
    # and a file in a conflict that no pass has read yet
    w.file(CLEAN)
    w.run()
    w.store.mark("repo", "notes.md", "conflict", "both sides")
    base = w.store.doc("repo", "notes.md")["base_repo"]
    w.file(LEAK)
    assert w.syncer().accept_file("notes.md").action == "refused"
    assert w.store.doc("repo", "notes.md")["base_repo"] == base and w.o.docs["d1"] == before


def test_accept_merged_refuses_a_file_kept_back_and_changes_nothing(tmp_path):
    w = World(tmp_path, FakeOutlineWithPeople())
    w.file(CLEAN)
    w.run()
    w.o.docs["d1"]["text"] = w.o.docs["d1"]["text"].replace("Second line.", "Second line, by a person.")
    w.file("# Notes\n\nFirst line.\n\nSecond line, by a person.\n\nLEAK here.\n")
    w.run()
    row, before = dict(w.store.doc("repo", "notes.md")), dict(w.o.docs["d1"])
    r = w.syncer().accept_merged("notes.md")
    assert r.action == "refused" and "line 7: a leak" in r.detail
    assert dict(w.store.doc("repo", "notes.md")) == row and w.o.docs["d1"] == before
    # without the leak it is accepted as always
    w.file("# Notes\n\nFirst line.\n\nSecond line, by a person.\n\nThe end.\n")
    assert w.syncer().accept_merged("notes.md").action == "patched" and "The end." in w.o.docs["d1"]["text"]


@pytest.mark.parametrize("walk", [True, False])
def test_a_new_file_kept_back_is_forgotten_once_it_is_gone(w, walk):
    w.file(LEAK)
    w.file(LEAK, "other.md")
    w.run()
    (w.root / "notes.md").rename(w.root / "renamed.md")
    s = w.syncer()
    s.walk = walk
    s.run()
    left = {r["k"] for r in w.store.with_prefix("read:")}
    assert left == {"read:repo:other.md"} | ({"read:repo:renamed.md"} if walk else set())


def test_the_program_starts_once_for_each_version_of_a_file(w):
    w.file(CLEAN)
    w.run()
    for _ in range(3):
        w.run()
    assert len(w.starts) == 1                  # nothing changed, nothing read
    w.file("# Notes\n\nFirst line.\n")
    w.run()
    assert len(w.starts) == 1                  # a text that only lost its end holds nothing new
    w.file("# Notes\n\nFirst line, longer.\n")
    w.run()
    assert len(w.starts) == 2


def test_a_file_that_stays_in_a_conflict_is_read_once(w):
    w.file(CLEAN)
    w.run()
    w.store.mark("repo", "notes.md", "conflict", "both sides")
    w.file("# Notes\n\nFirst line, changed.\n")
    s = w.syncer()
    row = w.store.doc("repo", "notes.md")
    text = (w.root / "notes.md").read_text()
    for _ in range(3):
        assert s._keep_back("notes.md", row, "notes.md", text) is None
    assert len(w.starts) == 2


def test_link_reads_a_file_kept_back_again_and_says_why(w):
    w.file(LEAK)
    w.run()
    rel, doc, status, detail = w.link()
    assert (doc, status) == (None, "held") and "line 5: a leak" in detail
    assert len(w.starts) == 2                  # asked for by name, so read again (the program may know better now)
    w.reader.write_text(READER.replace('"LEAK"', '"OTHER"'))
    assert w.link()[2] == "ok"


@pytest.mark.parametrize("broken", ["import sys; sys.exit(1)", "raise SystemExit('no list of shapes')", None])
def test_a_program_that_cannot_run_keeps_nothing_back_and_is_said(w, broken):
    if broken:
        w.reader.write_text(broken)
    else:
        w.reader.unlink()
    w.file(LEAK)
    w.file("# Plan\n\nA plan.\n", "plan.md")
    got = w.run()
    assert {r.action for r in got.values()} == {"created"}
    assert w.check.unread == ["repo/notes.md", "repo/plan.md"] and w.check.down.startswith("exit ")
    # it runs again: both are read, and the one with a leak says that the page has it
    w.reader.write_text(READER)
    got = w.run()
    assert got["notes.md"].action == "held" and "on the page already" in got["notes.md"].detail
    assert got["plan.md"].action == "unchanged"
    n = len(w.starts)
    w.run()
    assert len(w.starts) == n == 2
    # the leak is still on the page, so its status stays, until the file loses it
    assert w.store.doc("repo", "notes.md")["status"] == "held"
    r = w.syncer().accept_file("notes.md")
    assert r.action == "refused" and w.store.doc("repo", "notes.md")["status"] == "held"
    w.file(CLEAN)
    assert w.run()["notes.md"].action == "patched" and w.store.doc("repo", "notes.md")["status"] == "ok"


def test_a_program_that_is_not_there_or_does_not_answer(tmp_path, monkeypatch):
    assert TextCheck([str(tmp_path / "none")]).read("a.md", "x")[0] == "unread"
    asked = []

    def ran(argv, **kw):                       # no waiting here, because one CI job runs with a clock that stands still
        asked.append(kw["timeout"])
        raise subprocess.TimeoutExpired(argv, kw["timeout"])
    monkeypatch.setattr("margin.check.subprocess.run", ran)
    slow = TextCheck(["reads-for-ever"], timeout=7)
    assert slow.read("a.md", "x") == ("unread", "it gave no answer in 7 s")
    assert slow.read("b.md", "x")[0] == "unread" and asked == [7]      # not started again in this pass


def test_without_the_setting_nothing_is_read(tmp_path):
    w = World(tmp_path, FakeOutline())
    w.file(LEAK)
    assert [r.action for r in Syncer(w.o, w.store, w.repo).run()] == ["created"] and w.starts == []


def config(tmp_path: Path, check: str) -> Path:
    p = tmp_path / "config.toml"
    p.write_text(f'state = "{tmp_path / "margin.db"}"\n[outline]\nurl = "http://127.0.0.1:1"\napi_key_command = ["echo", "k"]\n'
                 f'{check}[notify]\ncommand = ["notify", "{{route}}", "{{text}}"]\nfallback_route = "triage"\n'
                 f'[[repo]]\nname = "repo"\npath = "{tmp_path / "repo"}"\nroute = "writer"\n')
    return p


def test_the_setting(tmp_path):
    (tmp_path / "repo").mkdir()
    assert load(config(tmp_path, "")).check_command is None
    got = load(config(tmp_path, '[check]\ncommand = ["read-it"]\n'))
    assert (got.check_command, got.check_route) == (["read-it"], "triage")          # the fallback route
    assert load(config(tmp_path, '[check]\ncommand = ["read-it"]\nroute = "keeper"\n')).check_route == "keeper"


def test_the_chat_that_writes_a_file_kept_back_is_told(w, tmp_path, monkeypatch):
    cfg = load(config(tmp_path, ""))
    told, refused = [], set()

    def ran(argv, **kw):
        told.append((argv[1], argv[2]))
        return subprocess.CompletedProcess(argv, 2 if argv[1] in refused else 0, "", "no such chat")
    w.o.me = lambda: {"id": "u-margin", "name": "Claude"}
    inbox = Inbox(cfg, w.o, w.store)
    monkeypatch.setattr("margin.inbox.subprocess.run", ran)
    assert inbox.tell_held(cfg.repos[0], "notes.md", "line 5: a leak No document was made.")
    assert told == [("writer", "margin did not publish repo/notes.md, because the check keeps it back. line 5: a leak No "
                               "document was made. All other files went out as always.")]
    told.clear()
    refused.add("writer")
    assert inbox.tell_held(cfg.repos[0], "notes.md", "x") and [r for r, _ in told] == ["writer", "triage"]
    assert told[1][1].startswith("This was meant for the route writer, and the notifier refused it.")


def test_what_nobody_heard_is_said_again_every_minute_and_after_a_new_start(w, tmp_path, monkeypatch):
    cfg = load(config(tmp_path, ""))
    told, answer = [], [1]

    def ran(argv, **kw):
        told.append(argv[2])
        if not answer:
            raise FileNotFoundError(2, "No such file or directory", argv[0])
        return subprocess.CompletedProcess(argv, answer[0], "", "")
    w.o.me = lambda: {"id": "u-margin", "name": "Claude"}
    monkeypatch.setattr("margin.inbox.subprocess.run", ran)
    inbox = Inbox(cfg, w.o, w.store)
    assert not inbox.tell_held(cfg.repos[0], "notes.md", "line 5: a leak.") and len(told) == 2     # writer, then triage
    inbox.say_again(1000.0)
    inbox.say_again(1030.0)                                      # not at every pass
    assert len(told) == 4
    answer.clear()
    inbox.say_again(1070.0)                                      # nor does a missing program stop the loop
    answer.append(0)
    again = Inbox(cfg, w.o, w.store)                             # a margin that was started anew
    told.clear()
    again.say_again(1100.0)
    again.say_again(1200.0)
    assert len(told) == 1 and "margin did not publish repo/notes.md" in told[0]
    assert Inbox(cfg, w.o, w.store).unheard == {}


def test_what_is_true_no_more_is_not_said_later(w, tmp_path, monkeypatch):
    cfg = load(config(tmp_path, ""))
    told = []
    w.o.me = lambda: {"id": "u-margin", "name": "Claude"}
    monkeypatch.setattr("margin.inbox.subprocess.run",
                        lambda argv, **kw: told.append(argv[2]) or subprocess.CompletedProcess(argv, 1, "", ""))
    inbox = Inbox(cfg, w.o, w.store)
    inbox.tell_held(cfg.repos[0], "notes.md", "line 5: a leak.")
    told.clear()
    inbox.unsay("held:repo/notes.md")                            # the line was taken out, and the file went out
    inbox.say_again(1000.0)
    assert told == [] and Inbox(cfg, w.o, w.store).unheard == {}


def test_a_check_that_works_again_is_not_said_to_be_broken_later(w, tmp_path, monkeypatch):
    check = f'[check]\ncommand = {json.dumps([sys.executable, str(w.reader), str(tmp_path / "starts"), "{path}"])}\nroute = "keeper"\n'
    path, told, given = config(tmp_path, check), [], []
    w.o.me = lambda: {"id": "u-margin", "name": "Claude"}
    w.o.wait_ready = lambda log=None: None
    monkeypatch.setattr(cli, "connect", lambda cfg: w.o)
    monkeypatch.setattr(cli, "ensure_webhook", lambda cfg, o: "webhook")
    monkeypatch.setattr(cli, "serve", lambda inbox, sync_pass, **_: given.extend([inbox, sync_pass]))
    monkeypatch.setattr(Inbox, "notify", lambda self, route, msg: told.append(msg["text"]) and False)      # it refuses
    monkeypatch.setattr(Inbox, "place", lambda self, doc_id: None)
    w.reader.write_text("import sys; sys.exit(1)")
    w.file("# Plan\n\nA plan.\n", "plan.md")
    assert cli.main(["--config", str(path), "serve"]) == 0
    inbox, one_pass = given
    one_pass()
    assert list(inbox.unheard) == ["check"] and "could not run" in told[0]
    one_pass()
    inbox.say_again(1000.0)
    assert list(inbox.unheard) == ["check"]                      # still broken, so it stays to be said
    w.reader.write_text(READER)
    one_pass()
    told.clear()
    inbox.say_again(2000.0)
    assert told == [] and inbox.unheard == {}


def test_sync_and_status_and_link_on_the_command_line(w, tmp_path, monkeypatch, capsys):
    check = f'[check]\ncommand = {json.dumps([sys.executable, str(w.reader), str(tmp_path / "starts"), "{path}"])}\n'
    path = config(tmp_path, check)
    monkeypatch.setattr(cli, "connect", lambda cfg: w.o)
    w.file(LEAK)
    w.file("# Plan\n\nA plan.\n", "plan.md")
    assert cli.main(["--config", str(path), "sync"]) == 1
    out = capsys.readouterr().out
    assert "held" in out and "line 5: a leak" in out and "created" in out
    assert cli.main(["--config", str(path), "status"]) == 0
    assert "held               repo/notes.md  line 5: a leak No document was made." in capsys.readouterr().out
    assert cli.main(["--config", str(path), "link", str(w.root / "notes.md"), str(w.root / "plan.md")]) == 1
    got = capsys.readouterr()
    assert "[Plan]" in got.out and "not published: repo/notes.md is held (line 5: a leak No document was made.)" in got.err
    w.reader.unlink()
    w.file("# Plan\n\nAnother plan.\n", "plan.md")
    assert cli.main(["--config", str(path), "link", str(w.root / "plan.md")]) == 0
    assert "could not run" in capsys.readouterr().err
    w.store.mark("repo", "plan.md", "conflict", "both sides")
    monkeypatch.setattr(Syncer, "accept_file", lambda self, rel, root=None: self.one(rel, rel))
    w.file("# Plan\n\nA third plan.\n", "plan.md")
    cli.main(["--config", str(path), "accept-file", str(w.root / "plan.md")])
    assert "could not run" in capsys.readouterr().err


def test_a_pass_of_serve_tells_each_thing_once(w, tmp_path, monkeypatch):
    check = f'[check]\ncommand = {json.dumps([sys.executable, str(w.reader), str(tmp_path / "starts"), "{path}"])}\nroute = "keeper"\n'
    path, told, passes = config(tmp_path, check), [], []
    w.o.me = lambda: {"id": "u-margin", "name": "Claude"}
    w.o.wait_ready = lambda log=None: None
    monkeypatch.setattr(cli, "connect", lambda cfg: w.o)
    monkeypatch.setattr(cli, "ensure_webhook", lambda cfg, o: "webhook")
    monkeypatch.setattr(cli, "serve", lambda inbox, sync_pass, **_: passes.append(sync_pass))
    monkeypatch.setattr(Inbox, "notify", lambda self, route, msg: told.append((route, msg["text"])) or True)
    monkeypatch.setattr(Inbox, "place", lambda self, doc_id: None)
    w.file(LEAK)
    w.file("# Plan\n\nA plan.\n", "plan.md")
    assert cli.main(["--config", str(path), "serve"]) == 0
    one_pass = passes[0]
    one_pass()
    assert [r for r, _ in told] == ["writer"] and "repo/notes.md" in told[0][1] and "line 5: a leak" in told[0][1]
    one_pass()
    assert len(told) == 1
    # the program breaks: its keeper hears it once, not once for each file or each pass
    w.reader.write_text("import sys; sys.exit(1)")
    for n in range(3):
        w.file(f"# Plan\n\nA plan, version {n}.\n", "plan.md")
        one_pass()
    assert [r for r, _ in told] == ["writer", "keeper"] and "could not run" in told[1][1] and "repo/plan.md" in told[1][1]
    # the same end with other words (a process number, a time) is not news
    w.reader.write_text("import os, sys; sys.exit(f'process {os.getpid()} failed')")
    for n in range(3):
        w.file(f"# Plan\n\nA plan, turn {n}.\n", "plan.md")
        one_pass()
    assert [r for r, _ in told] == ["writer", "keeper"]
    # it runs again and breaks again: that is news
    w.reader.write_text(READER)
    one_pass()
    w.reader.write_text("import sys; sys.exit(1)")
    w.file("# Plan\n\nThe last plan.\n", "plan.md")
    one_pass()
    assert [r for r, _ in told] == ["writer", "keeper", "keeper"]
