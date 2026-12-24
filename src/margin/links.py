"""Links between published files: a relative path becomes the address of the document it names.

A file in the repository points at another one by its path (`[the plan](../plans/next.md)`), which works on GitHub
and in an editor. In Outline that path leads nowhere, because the other file is a document there with an address of
its own. margin knows the document of every file it publishes, so it writes that address when it publishes. The
repository file keeps its path.

⭐ WHERE A LINK LEADS IS PART OF THE FILE. The document each link leads to counts in what margin compares, as a
picture's content does. So a page that names a file which is published later than itself is published again once that
file has a document, and nobody has to touch the page.

⭐ THE ADDRESS IS THE DOCUMENT'S ID (`/doc/<id>`), without Outline's host and without the title. A document keeps its
id when its title changes, and the link holds under every name Outline is reached by.

A `#section` names a heading the way GitHub spells it, and Outline spells it another way (`#h-section`). It is turned
into Outline's spelling when the heading is there. A heading with a letter outside ASCII is left out, because Outline
rewrites such letters by a table of its own.

Code is never touched, and neither is a picture (images.py), a web address, or a link to a file that has no document.
"""
from __future__ import annotations

import functools
import os
import re
from collections.abc import Callable
from urllib.parse import unquote

_INSIDE = r"""\(\s*(?P<{0}><[^<>\n]+>|(?:[^()\s<>]|\([^()\s<>]*\))+)(?P<{0}title>\s+"[^"\n]*")?\s*\)"""

#: what is passed over whole (a fenced block, a code span, a picture), then the end of a link and a link's definition
_SCAN = re.compile(
    r"(?P<fence>^[ \t>]*(?P<mark>`{3,}|~{3,})[^\n]*(?:\n(?![ \t>]*(?P=mark))[^\n]*)*(?:\n[^\n]*)?)"
    r"|(?P<code>(?<!`)(?P<tick>`+)(?!`)(?:(?!\n[ \t]*\n)[\s\S])*?(?<!`)(?P=tick)(?!`))"
    r"|(?P<picture>!\[(?:\\.|[^\]\\\n])*\]" + _INSIDE.format("pic") + r")"
    r"|(?P<link>(?<!\\)\]" + _INSIDE.format("ref") + r")"
    r"|(?P<named>^ {0,3}\[[^\]\n]+\]:[ \t]+(?P<def><[^<>\n]+>|\S+))", re.M)

#: ⭐ asked first, because it is many times faster than the scan: whether the text has any link to a path or a section.
#: A pass reads every page again, and most pages have none
_ANY = re.compile(r"\](?:\(\s*|:[ \t]+)(?!<?(?:[a-zA-Z][a-zA-Z0-9+.-]*:|/))")

_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.I)
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")

#: how many pages' links are kept between two passes
KEPT = 20_000

#: the lines digest() adds, so what the file itself says can be told from where its links lead
MARK = "<!-- margin link "


def _bare(ref: str) -> str:
    return ref[1:-1] if ref.startswith("<") and ref.endswith(">") else ref


def parts(ref: str) -> tuple[str, str] | None:
    """(path, section) of a link to a file by its relative path, or None for any other address."""
    ref = _bare(ref)
    if _SCHEME.match(ref) or ref.startswith("/"):
        return None
    path, _, section = ref.partition("#")
    return unquote(path.split("?", 1)[0]), unquote(section)


def swap(body: str, to: Callable[[str], str | None]) -> str:
    """The body with each link's address replaced by what `to` answers for it; None leaves it as written."""
    if not _ANY.search(body):
        return body

    def one(m: re.Match) -> str:
        ref = m.group("ref") or m.group("def")
        new = to(ref) if ref and parts(ref) else None
        return m.group(0) if new is None else m.group(0).replace(ref, new, 1)
    return _SCAN.sub(one, body)


def _remembered(read: Callable) -> Callable:
    """`read(text)` with its answer kept for that text. A running margin reads the same pages again on every pass, and
    a page is scanned only when its text is new. What is kept is the answer and the text's hash, never the text."""
    kept: dict[tuple[int, int], object] = {}

    @functools.wraps(read)
    def ask(text: str):
        k = (hash(text), len(text))
        if k not in kept:
            if len(kept) >= KEPT:
                kept.clear()
            kept[k] = read(text)
        return kept[k]
    return ask


@_remembered
def _scanned(body: str) -> tuple[str, ...]:
    out: dict[str, None] = {}
    swap(body, lambda ref: out.setdefault(ref))
    return tuple(out)


def refs(body: str) -> list[str]:
    """Every link the body has to a file by its relative path, or to a section, as written, once each, in order."""
    return list(_scanned(body)) if _ANY.search(body) else []


def digest(where: dict[str, str]) -> str:
    """A line for each link with the address it leads to, or "" when there is none. Added to the file's text where
    margin compares it."""
    return "".join(f"\n{MARK}{ref} {address} -->" for ref, address in where.items())


def without_digest(ident: str) -> str:
    """What margin compared, without the lines of digest(): the file and its pictures alone."""
    return ident.split("\n" + MARK, 1)[0]


def target(here: str, path: str) -> str:
    """The path a link leads to, relative to the repository, for a file in the folder `here`. It starts with ".." when
    the link leaves the repository."""
    return os.path.normpath(f"{here}/{path}" if here else path).replace(os.sep, "/")


# --------------------------------------------------------------------------------------------- sections
def _plain(heading: str) -> str:
    """A heading's words: a link as its text, and no marks for bold or code."""
    return re.sub(r"[*`]", "", re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading))


def github_anchor(heading: str) -> str:
    return re.sub(r"[^\w\- ]", "", _plain(heading).strip().lower()).replace(" ", "-")


def outline_anchor(heading: str) -> str | None:
    """The id Outline gives a heading, or None when it has a letter Outline rewrites by its own table."""
    text = _plain(heading)
    if not text.isascii():
        return None
    for sign, word in (("$", "dollar"), ("%", "percent"), ("&", "and"), ("<", "less"), (">", "greater"), ("|", "or")):
        text = text.replace(sign, word)
    text = re.sub(r"[!\"#$%&'.()*+,/:;<=>?@\[\]\\^_`{|}~]", "", text).replace("-", " ")
    return "h-" + re.sub(r"\s+", "-", text.strip()).lower()


def section(body: str, anchor: str) -> str | None:
    """Outline's id for the heading GitHub calls `anchor` in `body` (a document's text without its title)."""
    return _headings(body).get(anchor.lower())


@_remembered
def _headings(body: str) -> dict[str, str | None]:
    """{GitHub's name: Outline's id} for every heading, a repeated one with its number."""
    out: dict[str, str | None] = {}
    seen: dict[str, int] = {}
    used: dict[str | None, int] = {}
    fence = None
    for line in body.split("\n"):
        mark = re.match(r"[ \t>]*(`{3,}|~{3,})", line)
        if mark and (fence is None or line.strip(" \t>").startswith(fence)):
            fence = mark.group(1) if fence is None else None
            continue
        m = None if fence else _HEADING.match(line)
        if not m:
            continue
        ours, theirs = github_anchor(m.group(2)), outline_anchor(m.group(2))
        n, k = seen.get(ours, 0), used.get(theirs, 0)
        seen[ours], used[theirs] = n + 1, k + 1
        out.setdefault(f"{ours}-{n}" if n else ours, theirs and (f"{theirs}-{k}" if k else theirs))
    return out
