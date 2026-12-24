"""Where a comment sits in a markdown file, and where it sits after the file changed.

A place is a pair of offsets in the file's text. It is found once, when the comment arrives, from its words and
the words around them. After that it is never searched for again. Each change of the text carries it: the old
text and the new one are compared, and a passage that was not touched moves with the text around it.

Searching again after each change is what goes wrong. When the commented words are rewritten and the same words
stand a second time in the file, a search finds that second copy, and the comment moves to words nobody
commented on, with nothing to show it. So a place that is not sure is None here, and never a guess.
"""
from __future__ import annotations

import bisect
import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

#: how much of the text on each side is kept to recognise a passage
AROUND = 60
#: a passage inside a rewritten part stays only when this many words around it (or in it) stayed too
KEPT_WORDS = 4
#: a rewritten part longer than this many pieces is not compared piece by piece
LARGE = 6000

#: marks of markdown that one window shows and another does not. They are left out of both texts before the
#: words are compared, so the words as a page shows them match the words as the file writes them.
_SAME = {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2026": "..."}
#: `lead` is what opens a line of a list, and the rule under a table's head: a page shows neither as words
_RUN = re.compile(r"""(?P<link>\]\([^()\s]*(?:\([^()\s]*\)[^()\s]*)*(?:\s+"[^"]*")?\))
                   |(?P<skip>[*_`~\\|#>\[\]]+)
                   |(?P<lead>\s*\n[ \t]*(?:(?:[-+]|\d+[.)])[ \t]+|\|?[ \t]*:?-{3,}[ \t:|-]*(?=\n|$)))
                   |(?P<space>\s+)
                   |(?P<same>[\u2018\u2019\u201c\u201d\u2026])
                   |(?P<plain>[^*_`~\\|#>\[\]\s\u2018\u2019\u201c\u201d\u2026]+)""", re.X)


@dataclass(frozen=True)
class Passage:
    """The words of a comment and the text around them. `before` or `after` is None when it is not known, and
    "" when the passage opens or ends the text."""
    words: str
    before: str | None = None
    after: str | None = None


def squash(text: str) -> tuple[str, list[int]]:
    """The text as a reader sees it, roughly: no markdown marks, no link targets, one space for each run of
    white space. With it, for each character, its offset in the text that came in."""
    out: list[str] = []
    at: list[int] = []
    for m in _RUN.finditer(text):
        kind, i = m.lastgroup, m.start()
        if kind == "plain":
            run = m.group()
            if unicodedata.is_normalized("NFC", run):
                out.append(run)
                at.extend(range(i, m.end()))
                continue
            for c in re.finditer(r".[\u0300-\u036f]*", run):
                one = unicodedata.normalize("NFC", c.group())
                out.append(one)
                at.extend([i + c.start()] * len(one))
        elif kind in ("space", "lead") and at and out[-1] != " ":
            out.append(" ")
            at.append(i)
        elif kind == "same":
            one = _SAME[m.group()]
            out.append(one)
            at.extend([i] * len(one))
    return "".join(out), at


def _flat(piece: str) -> str:
    """A piece of a text as squash shows it, for a piece that may open a line."""
    return squash("\n" + piece)[0].strip()


def _tail(a: str, b: str) -> bool:
    """Whether `a` ends with `b`, or is a shorter text that `b` ends with (the passage is near the start)."""
    return a.endswith(b) or (len(a) < len(b) and b.endswith(a))


def _head(a: str, b: str) -> bool:
    return a.startswith(b) or (len(a) < len(b) and b.startswith(a))


def full(squashed: str, p: Passage) -> tuple[list[int], int]:
    """Every offset in a squashed text where the passage stands with all that is known of the text around it, and
    its length there. Words that open with a number are looked for with it (a heading) and without it (a list)."""
    before, after = p.before, p.after
    if before and len(before) >= AROUND:                       # cut somewhere, so its first piece may be half a link
        before = re.sub(r"^\S+", "", before)
    if after and len(after) >= AROUND:
        after = re.sub(r"\S+$", "", after)
    # "" means the passage opens the text, or that the text around it was only marks
    before = None if before is None else _flat(before)[-AROUND:]
    after = None if after is None else _flat(after)[:AROUND]
    hits: list[int] = []
    for words in dict.fromkeys((squash(p.words)[0].strip(), _flat(p.words))):
        if words and not hits:
            hits, n = _standing(squashed, words, before, after), len(words)
    return hits, n if hits else 0


def _standing(squashed: str, words: str, before: str | None, after: str | None) -> list[int]:
    hits, i = [], squashed.find(words)
    while i >= 0:
        j = i + len(words)
        left = before is None or _tail(squashed[max(0, i - 2 * AROUND):i].rstrip(" "), before)
        right = after is None or _head(squashed[j:j + 2 * AROUND].lstrip(" "), after)
        if left and right:
            hits.append(i)
        i = squashed.find(words, i + 1)
    return hits


def find(text: str, p: Passage, start: int | None = None) -> tuple[int, int] | None:
    """Where the passage stands in a text it was just marked in: (start, stop), or None when that is not sure.
    `start` is the offset the window gave. It decides between two equal places, and it is believed only when the
    words really stand there. Words copied from the file itself are looked for as they are, and only words taken
    from a page are compared without the marks of markdown."""
    if not p.words.strip():
        return None
    before, after, n = p.before or "", p.after or "", len(p.words)
    piece = before + p.words + after
    if start is not None and start >= len(before) and text.startswith(piece, start - len(before)):
        return start, start + n
    if start is None and p.before is not None and p.after is not None and text.count(piece) == 1:
        first = text.index(piece) + len(before)
        return first, first + n
    flat, at = squash(text)
    hits, n = full(flat, p)
    if not hits:
        return None
    if len(hits) > 1:
        if start is None:
            return None
        want = min(bisect.bisect_left(at, start), len(at) - 1)
        hits = [h for h in hits if h <= want < h + n]
        if len(hits) != 1:
            return None
    i = hits[0]
    return at[i], at[i + n - 1] + 1


def around(text: str, place: tuple[int, int]) -> Passage:
    """The passage at a place, with the text on each side of it in its paragraph as it is now."""
    s, e = place
    left, right = text[max(0, s - AROUND):s], text[e:e + AROUND]
    return Passage(text[s:e], left[left.rfind("\n\n") + 1:].lstrip("\n"), right.split("\n\n", 1)[0])


def again(text: str, p: Passage) -> tuple[int, int] | None:
    """The place of a passage that was not sure, when it stands in the text again with everything that stood
    around it, for example after a change was taken back."""
    piece = (p.before or "") + p.words + (p.after or "")
    if not p.words.strip() or _words(piece) < KEPT_WORDS or text.count(piece) != 1:
        return None
    first = text.index(piece) + len(p.before or "")
    return first, first + len(p.words)


def marked(doc: dict | None, comment_id: str) -> Passage | None:
    """The passage a comment is on, read from its mark in a document as Outline's editor holds it, or None when
    the document has no mark for it. The text around it is taken across paragraphs, because a single word such as
    a table cell is told from its other copies only by its neighbours."""
    seen: list[str] = []
    on: list[int] = []

    def walk(n) -> None:
        if not isinstance(n, dict):
            return
        kind, attrs = n.get("type"), n.get("attrs") or {}
        if kind == "text":
            if any(m.get("type") == "comment" and (m.get("attrs") or {}).get("id") == comment_id
                   for m in n.get("marks") or []):
                on.append(len(seen))
            seen.append(n.get("text") or "")
        elif kind == "mention":
            seen.append("@" + (attrs.get("label") or ""))
        elif kind == "br":
            seen.append("\n")
        elif kind in ("code_fence", "code_block") and attrs.get("language"):
            seen.append(attrs["language"] + "\n")
        elif kind == "image":
            seen.append("!" + (attrs.get("alt") or ""))
        elif kind == "heading":
            seen.append("# ")                                  # so its number is not read as a list's
        for c in n.get("content") or []:
            walk(c)
        if kind not in ("text", "mention", "br", "doc", None):
            seen.append("\n")

    walk(doc or {})
    if not on:
        return None
    return Passage("".join(seen[on[0]:on[-1] + 1]), "".join(seen[:on[0]])[-2 * AROUND:],
                   "".join(seen[on[-1] + 1:])[:2 * AROUND])


def _pieces(text: str) -> list[str]:
    return re.findall(r"\w+|\s+|[^\w\s]", text)


def _words(text: str) -> int:
    return len(re.findall(r"\w+", text))


def _same_line(a: list[str], b: list[str], line: int, old: str, new: str, was: tuple[int, int],
               now: tuple[int, int]) -> bool:
    """Whether a line that did not change is the same line, and not another copy of it. When a copy came or went,
    only the text on both sides can say which one is left."""
    if a.count(a[line]) == b.count(a[line]):
        return True
    return (old[max(0, was[0] - AROUND):was[0]] == new[max(0, now[0] - AROUND):now[0]]
            and old[was[1]:was[1] + AROUND] == new[now[1]:now[1] + AROUND])


def _level(parts: list[str]) -> list[str]:
    return [" " if p.isspace() and p.count("\n") < 2 else p for p in parts]


def _starts(parts: list[str]) -> list[int]:
    out, n = [], 0
    for p in parts:
        out.append(n)
        n += len(p)
    return out + [n]


def _through(old: str, new: str, s: int, e: int) -> tuple[int, int] | None:
    """The place of old[s:e] in a rewritten part of the text, when its own words were not touched and enough of
    what stands around it stayed too. A short word alone matches anywhere, so it proves nothing. A paragraph
    whose lines were only broken in other places has the same words."""
    a, b = _pieces(old), _pieces(new)
    if not a or not b or len(a) + len(b) > LARGE:
        return None
    sa, sb = _starts(a), _starts(b)
    ka, kb = _level(a), _level(b)
    first, last = bisect.bisect_right(sa, s) - 1, bisect.bisect_left(sa, e) - 1
    for i, j, n in SequenceMatcher(None, ka, kb, autojunk=False).get_matching_blocks():
        if n and i <= first and last < i + n:
            block = "".join(ka[i:i + n])
            if _words(block) < KEPT_WORDS or "".join(ka).count(block) != "".join(kb).count(block):
                return None
            return sb[first - i + j] + s - sa[first], sb[last - i + j] + e - sa[last]
    return None


def carry(old: str, new: str, places: dict[str, tuple[int, int]]) -> dict[str, tuple[int, int] | None]:
    """Each place of `old` in `new`, or None where it is not sure any more."""
    if old == new:
        return dict(places)
    a, b = old.splitlines(keepends=True), new.splitlines(keepends=True)
    head = 0
    while head < min(len(a), len(b)) and a[head] == b[head]:
        head += 1
    tail = 0
    while tail < min(len(a), len(b)) - head and a[-1 - tail] == b[-1 - tail]:
        tail += 1
    sa, sb = _starts(a), _starts(b)
    ops = [("equal", 0, head, 0, head)]
    middle = SequenceMatcher(None, a[head:len(a) - tail], b[head:len(b) - tail])
    ops += [(op, i1 + head, i2 + head, j1 + head, j2 + head) for op, i1, i2, j1, j2 in middle.get_opcodes()]
    ops.append(("equal", len(a) - tail, len(a), len(b) - tail, len(b)))
    out: dict[str, tuple[int, int] | None] = {}
    for key, (s, e) in places.items():
        got = None
        for n, (op, i1, i2, j1, j2) in enumerate(ops):
            if not (sa[i1] <= s < sa[i2]):
                continue
            if op == "equal" and e <= sa[i2]:
                got = s + sb[j1] - sa[i1], e + sb[j1] - sa[i1]
                if not _same_line(a, b, bisect.bisect_right(sa, s) - 1, old, new, (s, e), got):
                    got = None
            elif op != "delete" or e > sa[i2]:
                # the change begins or ends inside the passage, or beside it: compare that part piece by piece
                k1, k2, m1, m2 = i1, i2, j1, j2
                for _op, x1, x2, y1, y2 in ops[n + 1:]:
                    if e <= sa[k2]:
                        break
                    k2, m2 = x2, y2
                inside = _through(old[sa[k1]:sa[k2]], new[sb[m1]:sb[m2]], s - sa[k1], e - sa[k1])
                got = inside and (inside[0] + sb[m1], inside[1] + sb[m1])
            break
        if got is None:
            # the part moved as one piece: the passage with all the text around it stood in one place before,
            # and stands in one place now
            p = around(old, (s, e))
            piece = p.before + p.words + p.after
            if _words(piece) >= KEPT_WORDS and old.count(piece) == new.count(piece) == 1:
                first = new.index(piece) + len(p.before)
                got = first, first + e - s
        out[key] = got
    return out


def utf16(text: str, offset: int) -> int:
    """An offset as JavaScript counts it, where a character outside the first 65,536 counts twice."""
    return len(text[:offset].encode("utf-16-le", "surrogatepass")) // 2


def from_utf16(text: str, offset: int) -> int:
    """The offset here of an offset that JavaScript counted."""
    head = text[:max(0, offset)].encode("utf-16-le", "surrogatepass")[:2 * max(0, offset)]
    return len(head.decode("utf-16-le", "ignore"))


_FENCE = re.compile(r"[ \t]*(`{3,}|~{3,})")
_RULE = re.compile(r"[ \t]*\|?[ \t]*:?-{3,}:?[ \t]*(?:\|[ \t]*:?-{3,}:?[ \t]*)*\|?[ \t]*$|[ \t]*(?:\*[ \t]*){3,}$")
_OPENS = re.compile(r"[ \t]*(?:>[ \t]?)*[ \t]*(?:(?:[-+*]|\d+[.)])[ \t]+(?:\[[ xX]\][ \t]+)?)?(?:#{1,6}[ \t]+)?")
_CELL = re.compile(r"(?:\\.|[^|\\])+")
_INLINE = re.compile(r"""(?P<image>!\[(?P<alt>[^\]]*)\]\([^)]*\))
                      |(?P<link>\]\([^()\s]*(?:\([^()\s]*\)[^()\s]*)*(?:\s+"[^"]*")?\))
                      |(?P<code>(?P<tick>`+)(?P<inner>.+?)(?<!`)(?P=tick)(?!`))
                      |\\(?P<char>[!-/:-@\[-`{-~])
                      |(?P<mark>\[(?=[^\]]*\]\()|\*{1,3}(?=\S)|(?<=\S)\*{1,3}
                               |(?<!\w)_{1,3}(?=[^\s_](?:[^_\n]*[^\s_])?_)|(?<=\S)_{1,3}(?!\w)|~~)
                      |(?P<plain>[^\\*_`~\[\]!]+|.)""", re.X)
#: how much text on each side of the words is given to Outline, the least that names one place
_SIDES = (0, 30, 60, 120, 240)


def as_outline(text: str) -> tuple[str, list[int]]:
    """The text as Outline searches it: no marks, and one line break between two blocks, where a list line and a
    table cell is a block of its own. With it, for each character, its offset in the text that came in."""
    out: list[str] = []
    at: list[int] = []

    def put(s: str, i: int, step: int = 1) -> None:
        out.append(s)
        at.extend(range(i, i + len(s)) if step else [i] * len(s))

    def inline(a: int, b: int) -> None:
        for m in _INLINE.finditer(text, a, b):
            i = m.start()
            if m["image"]:
                put(f"(image: {m['alt']})" if m["alt"] else "(image)", i, 0)
            elif m["code"]:
                put(m["inner"], m.start("inner"))
            elif m["char"]:
                put(m["char"], i + 1)
            elif m["plain"]:
                put(m["plain"], i)

    fence, inside, i = "", False, 0            # `inside` is a paragraph that the next line may continue
    for line in text.splitlines(keepends=True):
        a, b = i, i + len(line.rstrip())
        i += len(line)
        mark = _FENCE.match(line)
        if fence:
            if mark and mark[1].startswith(fence):
                fence = ""
            else:
                put("\n", a)
                put(text[a:b], a)
        elif mark:
            fence, inside = mark[1], False
        elif a == b or _RULE.match(line.rstrip()):
            inside = False
        elif line.lstrip().startswith("|"):
            inside = False
            for cell in _CELL.finditer(text, text.index("|", a), b):
                put("\n", cell.start())
                inline(cell.start() + len(_OPENS.match(cell.group().rstrip())[0]), cell.start() + len(cell.group().rstrip()))
        else:
            opens = _OPENS.match(line)[0]
            put(" " if inside and not opens.strip() else "\n", a)
            inline(a + len(opens), b)
            inside = "#" not in opens
    return "".join(out), at


def anchors(read: tuple[str, list[int]], place: tuple[int, int]) -> list[dict]:
    """How to tell Outline which words a place holds, in a text that as_outline read. It takes the first copy of
    the words that fits, so each form here names one place in the whole text, and there is no form when that
    cannot be done."""
    plain, at = read
    i, j = bisect.bisect_left(at, place[0]), bisect.bisect_left(at, place[1])
    while i < j and plain[i].isspace():
        i += 1
    while i < j and plain[j - 1].isspace():
        j -= 1
    if i == j:
        return []
    words = plain[i:j]
    for n in _SIDES:
        before, after = plain[max(0, i - n):i], plain[j:j + n]
        forms = [f for f in ((before, after), (before, ""), ("", after))
                 if plain.count(f[0] + words + f[1]) == 1]
        if forms:
            break
    return [{k: v for k, v in (("anchorText", words), ("anchorPrefix", b), ("anchorSuffix", a)) if v}
            for b, a in dict.fromkeys(forms)]
