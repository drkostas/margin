"""An Outline that cannot be reached, and a port that is still held.

A request that was not sent is sent again a few times. One that was sent and not answered is sent again only when it
is a read, since Outline may have carried it out. When it stays out of reach, `margin link` prints the links of the
files it did publish and names each one it did not, and no command ends in a traceback.
"""
import http.server
import os
import shutil
import socket
import urllib.error

import pytest

from margin import cli, outline
from margin.config import Config, Repo
from margin.inbox import listener
from margin.outline import NoAnswer, Outline
from margin.sync import Syncer
from test_images import FakeOutlineWithFiles, PAGE, _world
from test_outline_wait import ME, serve

def _config(tmp_path, repos):
    return Config(url="https://outline.example.org", api_key_command=["true"], admin_key_command=None, pin_ip_command=None,
                  listen="127.0.0.1:0", webhook_url="", secret_command=None, poll_seconds=600, quiet_seconds=180,
                  cap_seconds=900, notify_command=None, notify_cwd=None, mcp_url=None, author_command=None, repos=repos,
                  state=tmp_path / "m.db")


HANDSHAKE = urllib.error.URLError(TimeoutError("_ssl.c:1109: The handshake operation timed out"))


# ---- what is sent again
def test_a_read_with_no_answer_is_sent_again(monkeypatch):
    calls = serve(monkeypatch, [NoAnswer(TimeoutError("timed out")), ME])
    assert Outline("http://outline.example.org", "k").me() == {"id": "u1"}
    assert len(calls) == 2


def test_a_write_with_no_answer_is_never_sent_again(monkeypatch):
    calls = serve(monkeypatch, [NoAnswer(TimeoutError("timed out")), b'{"data": {}}'])
    with pytest.raises(NoAnswer):
        Outline("http://outline.example.org", "k").call("documents.update")
    assert len(calls) == 1


def test_a_write_that_was_not_sent_is_sent_again(monkeypatch):
    calls = serve(monkeypatch, [HANDSHAKE, HANDSHAKE, b'{"data": {"id": "d1"}}'])
    assert Outline("http://outline.example.org", "k").data("documents.update") == {"id": "d1"}
    assert len(calls) == 3


def test_wait_ready_waits_out_a_server_that_does_not_answer(monkeypatch):
    serve(monkeypatch, [NoAnswer(TimeoutError("timed out"))] * 4 + [ME])
    said = []
    assert Outline("http://outline.example.org", "k").wait_ready(log=said.append) == {"id": "u1"}
    assert said == ["waiting for Outline: timed out"]


def test_a_request_the_server_took_and_left_is_no_answer():
    """The real connection: the server accepts, reads nothing and says nothing."""
    with socket.create_server(("127.0.0.1", 0)) as s:
        o = Outline(f"http://127.0.0.1:{s.getsockname()[1]}", "k", timeout=0.1)
        with pytest.raises(NoAnswer) as e:
            o.call("documents.update", retries=0)
    assert "timed out" in str(e.value)


def _uploads(monkeypatch, answers):
    monkeypatch.setattr(outline.Outline, "data", lambda self, method, body=None: {
        "uploadUrl": "/api/files.create", "attachment": {"url": "/api/attachments.redirect?id=a1"}})
    monkeypatch.setattr(outline.time, "sleep", lambda s: None)
    sent = []

    def urlopen(req, timeout=None):
        sent.append(req.full_url)
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a
    monkeypatch.setattr(outline.urllib.request, "urlopen", urlopen)
    return sent


class Ok:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return b""


def test_a_picture_that_was_not_sent_is_sent_again(monkeypatch):
    sent = _uploads(monkeypatch, [HANDSHAKE, Ok()])
    assert Outline("http://outline.example.org", "k").upload("a.png", "image/png", b"1", "d1").endswith("id=a1")
    assert len(sent) == 2


def test_a_picture_with_no_answer_is_not_sent_again(monkeypatch):
    sent = _uploads(monkeypatch, [TimeoutError("timed out"), Ok()])
    with pytest.raises(NoAnswer):
        Outline("http://outline.example.org", "k").upload("a.png", "image/png", b"1", "d1")
    assert len(sent) == 1


# ---- margin link
class Lost(FakeOutlineWithFiles):
    """Reachable until it is asked for a document of this title, and never after that."""
    title, fault, gone = "Two", HANDSHAKE, False

    def create_document(self, collection_id, title, text, parent_id=None):
        if self.gone or title == self.title:
            self.gone = True
            raise self.fault
        return super().create_document(collection_id, title, text, parent_id)


def _link(tmp_path, monkeypatch, o, names=("one", "three", "two")):
    root = tmp_path / "repo"
    root.mkdir()
    for n in names:
        (root / f"{n}.md").write_text(f"# {n.capitalize()}\n\nText.\n")
    cfg = _config(tmp_path, [Repo(name="repo", path=root)])
    monkeypatch.setattr(cli, "load", lambda path: cfg)
    monkeypatch.setattr(cli, "connect", lambda cfg: o)
    return cli.main(["link", *(str(root / f"{n}.md") for n in names)])


def test_link_names_what_it_did_not_publish_and_links_the_rest(tmp_path, monkeypatch, capsys):
    o = Lost()
    o.title = "Three"                                   # the files are published by name: one, three, two
    assert _link(tmp_path, monkeypatch, o) == 1
    said = capsys.readouterr()
    assert said.out == "[One](https://outline.example.org/doc/d1)\n"
    assert said.err.splitlines() == [
        "not published: repo/three.md. Outline could not be reached (_ssl.c:1109: The handshake operation timed out), "
        "so the last request was not sent. Link it again.",
        "not published: repo/two.md. Not tried after that, so its document is as it was. Link it again."]


def test_link_says_when_a_request_was_sent_and_not_answered(tmp_path, monkeypatch, capsys):
    o = Lost()
    o.title, o.fault = "Two", NoAnswer(TimeoutError("timed out"))
    assert _link(tmp_path, monkeypatch, o) == 1
    assert capsys.readouterr().err == ("not published: repo/two.md. Outline did not answer (timed out), so whether it "
                                       "carried out the last request is not known. Link it again.\n")


def test_a_published_file_whose_link_cannot_be_read_is_named_too(tmp_path, monkeypatch, capsys):
    o = FakeOutlineWithFiles()
    real = o.document

    def document(doc_id):
        if doc_id == "d2":
            raise HANDSHAKE
        return real(doc_id)
    o.document = document
    assert _link(tmp_path, monkeypatch, o) == 1
    said = capsys.readouterr()
    assert said.out.count("](") == 2 and said.err.startswith("not published: repo/three.md. Outline could not")


def test_a_local_file_that_cannot_be_read_is_never_blamed_on_outline(tmp_path, monkeypatch):
    """The near miss: reading a file raises an OSError too."""
    _, _, s = _world(tmp_path, PAGE)
    monkeypatch.setattr(Syncer, "one", lambda self, key, src: open(tmp_path / "gone.png"))
    with pytest.raises(FileNotFoundError):
        s.publish_status(["page.md"])


@pytest.mark.parametrize("fault, words", [
    (HANDSHAKE, "Outline could not be reached (_ssl.c:1109: The handshake operation timed out), so the last request was "
                "not sent"),
    (NoAnswer(ConnectionResetError()), "Outline did not answer (ConnectionResetError), so whether it carried out the last "
                                       "request is not known")])
def test_any_command_ends_with_one_line(tmp_path, monkeypatch, capsys, fault, words):
    class Down:
        def comment(self, comment_id):
            raise fault
    monkeypatch.setattr(cli, "load", lambda path: _config(tmp_path, []))
    monkeypatch.setattr(cli, "connect", lambda cfg: Down())
    assert cli.main(["resolve", "c1"]) == 1
    assert capsys.readouterr().err == f"margin stopped: {words}.\n"


# ---- the port of margin serve
def test_serve_waits_for_a_port_the_process_before_it_still_holds(monkeypatch):
    held = socket.create_server(("127.0.0.1", 0))
    port = held.getsockname()[1]
    slept = []

    def sleep(s):                       # the process before it closes the port during the second pause
        slept.append(s)
        if len(slept) == 2:
            held.close()
    monkeypatch.setattr("margin.inbox.time.sleep", sleep)
    got = listener("127.0.0.1", port, http.server.BaseHTTPRequestHandler, wait_s=20)
    got.server_close()
    assert got.server_port == port and slept == [1.0, 1.0]


def test_a_port_held_past_the_wait_names_who_holds_it():
    with socket.create_server(("127.0.0.1", 0)) as held:
        port = held.getsockname()[1]
        with pytest.raises(SystemExit) as e:
            listener("127.0.0.1", port, http.server.BaseHTTPRequestHandler, wait_s=0.1)
    said = str(e.value)
    assert said.startswith(f"margin did not start: 127.0.0.1:{port} was still held after 0.1 s, by ")
    assert f"(pid {os.getpid()})" in said if shutil.which("lsof") else said.endswith("a program lsof did not name")


def test_an_address_that_is_not_this_machines_is_not_waited_for(monkeypatch):
    slept = []
    monkeypatch.setattr("margin.inbox.time.sleep", slept.append)
    with pytest.raises(OSError):
        listener("192.0.2.1", 0, http.server.BaseHTTPRequestHandler, wait_s=20)
    assert slept == []
