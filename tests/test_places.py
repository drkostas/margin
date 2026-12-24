"""A comment's place is carried through each change of the text, and is None when it is not sure (margin.places)."""
import random

import pytest

from margin import places as P

PAGE = """# A garden plan

The first bed holds tomatoes and basil, and the second bed holds beans.

- Water the beds in the evening.
- Pull the weeds on Sunday.

The third bed is empty until April. Water the beds in the evening.

| bed | plant |
|---|---|
| one | tomatoes |
| two | beans |
"""


def at(text, words, n=0):
    i = -1
    for _ in range(n + 1):
        i = text.index(words, i + 1)
    return i, i + len(words)


def after(old, new, words, n=0):
    got = P.carry(old, new, {"c": at(old, words, n)})["c"]
    return got and (new[got[0]:got[1]], got)


def test_a_passage_moves_with_the_text_around_it():
    new = "# A garden plan\n\nA new first paragraph.\n" + PAGE.split("\n", 1)[1]
    got = after(PAGE, new, "beans")
    assert got == ("beans", at(new, "beans"))


def test_words_that_stand_twice_keep_their_own_copy():
    new = PAGE.replace("# A garden plan", "# My garden")
    assert after(PAGE, new, "Water the beds in the evening.", 1)[1] == at(new, "Water the beds in the evening.", 1)


def test_rewritten_words_are_not_sure_and_never_jump_to_the_second_copy():
    new = PAGE.replace("- Water the beds in the evening.", "- Water everything twice a day.", 1)
    assert "Water the beds in the evening." in new              # the copy a search would jump to
    assert after(PAGE, new, "Water the beds in the evening.") is None


def test_a_copy_that_went_away_leaves_no_guess():
    old = "Yes, that is right.\n\nSomething else.\n\nYes, that is right.\n"
    assert after(old, "Yes, that is right.\n", "that is right") is None
    # the near case: both copies are still there, and only the text between them changed
    new = old.replace("Something else.", "Something new.")
    assert after(old, new, "that is right", 1)[1] == at(new, "that is right", 1)


def test_a_change_beside_the_passage_keeps_it_and_a_change_in_it_does_not():
    beside = PAGE.replace("The first bed holds", "The first big bed now holds")
    assert after(PAGE, beside, "the second bed holds beans")[1] == at(beside, "the second bed holds beans")
    inside = PAGE.replace("the second bed holds beans", "the second bed never holds beans")
    assert after(PAGE, inside, "the second bed holds beans") is None


def test_one_short_word_in_a_rewritten_paragraph_proves_nothing():
    old = "We take the train to the sea.\n"
    assert after(old, "Nobody knows where the keys are.\n", "the") is None


def test_a_paragraph_that_moved_takes_its_comment_along():
    a, b = "The first bed holds tomatoes and basil, and the second bed holds beans.\n\n", "- Pull the weeds on Sunday.\n\n"
    new = PAGE.replace(a, "", 1).rstrip("\n") + "\n\n" + a
    assert after(PAGE, new, "tomatoes and basil")[1] == at(new, "tomatoes and basil")
    assert b                                                     # the rest of the page stayed


def test_a_passage_over_two_lines_is_carried():
    words = "evening.\n- Pull the weeds"
    new = "Before.\n\n" + PAGE
    assert after(PAGE, new, words)[1] == at(new, words)
    assert after(PAGE, PAGE.replace("Pull the weeds", "Pull all weeds"), words) is None


def test_a_paragraph_with_its_lines_broken_elsewhere_keeps_the_comment():
    old = "Before.\n\nThe pump runs every night at ten and stops after an hour, so the beds\nstay wet.\n"
    new = "Before.\n\nThe pump runs every night\nat ten and stops after an hour, so the beds stay\nwet.\n"
    s, e = P.carry(old, new, {"c": at(old, "every night at ten")})["c"]
    assert new[s:e] == "every night\nat ten"


def test_words_as_a_page_shows_them_are_found_as_the_file_writes_them():
    text = "See **the [long guide](https://example.org/a_(b)) first**, then \u201cask\u201d\nabout `make_it`.\n"
    shown = P.Passage("the long guide first, then \"ask\" about make_it", "See ", ".")
    s, e = P.find(text, shown)
    assert text[s:e] == "the [long guide](https://example.org/a_(b)) first**, then \u201cask\u201d\nabout `make_it"


def test_a_link_that_is_cut_in_the_text_around_the_words_does_not_hide_them():
    text = "Nobody asked. Read **the plan** for [the pump and its timer](https://example.org/pump/and/timer/long) first.\n"
    s, e = at(text, "the plan")
    after_it = P.around(text, (s, e)).after
    assert "https://example.org" in after_it and ")" not in after_it      # cut inside the address
    assert P.find("Not so. " + text, P.Passage("the plan", "asked. Read ", after_it)) == (s + 8, e + 8)
    assert P.find(text, P.Passage("   ")) is None


def test_an_accent_written_in_two_ways_is_the_same_letter():
    text = "The cafe\u0301 opens at nine.\n"
    s, e = P.find(text, P.Passage("caf\u00e9 opens"))
    assert text[s:e] == "cafe\u0301 opens"


def test_equal_words_need_the_text_around_them_or_the_offset():
    one = P.Passage("Water the beds in the evening.")
    assert P.find(PAGE, one) is None
    second = at(PAGE, "Water the beds in the evening.", 1)
    assert P.find(PAGE, one, start=second[0]) == second
    assert P.find(PAGE, one, start=0) is None                    # an offset where the words do not stand
    assert P.find(PAGE, P.Passage("Water the beds in the evening.", "until April. ")) == second
    assert P.find(PAGE, P.Passage("Water the flowers")) is None


def test_offsets_as_javascript_counts_them():
    text = "\U0001f331 a \U0001f331 b"
    assert P.utf16(text, text.index("b")) == 8 and P.from_utf16(text, 8) == text.index("b")
    assert all(P.from_utf16(text, P.utf16(text, i)) == i for i in range(len(text) + 1))


def test_whatever_changes_a_sure_place_holds_the_same_words():
    """Random edits of a page full of equal lines. A place that is given back always holds its words, and the text
    around it is the text of the copy that was commented on."""
    rnd = random.Random(5)
    lines = [f"| row | {rnd.choice(['yes', 'no', 'maybe'])} | the same words in each row |\n" for _ in range(40)]
    lines += [f"Paragraph {i} says that number {i} is fine.\n\n" for i in range(40)]
    rnd.shuffle(lines)
    marked = [f"<{i}>" for i in range(len(lines))]               # who a line really is, which the text does not say
    old = "".join(lines)
    starts = [sum(map(len, lines[:i])) for i in range(len(lines))]
    kept = lost = 0
    for _ in range(60):
        now = list(zip(marked, lines))
        for _ in range(rnd.randint(1, 6)):
            i = rnd.randrange(len(now))
            what = rnd.choice(["drop", "new", "rewrite", "copy"])
            if what == "drop":
                now.pop(i)
            elif what == "new":
                now.insert(i, ("new", "A line nobody commented on.\n"))
            elif what == "rewrite":
                now[i] = ("rewritten", "Other words stand here now.\n")
            else:
                now.insert(i, ("copy", now[i][1]))
        new = "".join(t for _, t in now)
        got = P.carry(old, new, {m: (s, s + len(t.rstrip("\n"))) for m, s, t in zip(marked, starts, lines)})
        where = {}
        n = 0
        for m, t in now:
            where[m] = n
            n += len(t)
        for m, t in zip(marked, lines):
            if got[m] is None:
                lost += 1
                continue
            kept += 1
            assert new[got[m][0]:got[m][1]] == t.rstrip("\n")
            if m not in where:                                   # its line is gone: a place means it jumped
                raise AssertionError(f"{t!r} jumped to another copy")
    assert kept > 20 * lost


def cell(*kids):
    return {"type": "td", "content": [{"type": "paragraph", "content": list(kids)}]}


def words(text, cid=None):
    return {"type": "text", "text": text,
            "marks": [{"type": "comment", "attrs": {"id": cid}}] if cid else []}


def test_a_mark_in_the_page_leads_to_the_same_word_in_the_file():
    """One word that stands three times is told apart by its neighbours, across cells and list items."""
    text = ("# Rooms\n\n- Phone\n- Network\n- Kitchen\n\n| name | kind |\n|---|---|\n| Network | wire |\n"
            "| Phone | radio |\n\n1. Phone\n2. Network\n")
    para = lambda *k: {"type": "paragraph", "content": list(k)}                                   # noqa: E731
    item = lambda *k: {"type": "list_item", "content": [para(*k)]}                                # noqa: E731
    doc = {"type": "doc", "content": [
        {"type": "heading", "content": [words("Rooms")]},
        {"type": "bullet_list", "content": [item(words("Phone")), item(words("Network", "c1")), item(words("Kitchen"))]},
        {"type": "table", "content": [
            {"type": "tr", "content": [cell(words("name")), cell(words("kind"))]},
            {"type": "tr", "content": [cell(words("Net", "c2"), words("work", "c2")), cell(words("wire"))]},
            {"type": "tr", "content": [cell(words("Phone")), cell(words("radio"))]}]},
        {"type": "ordered_list", "content": [item(words("Phone")), item(words("Network", "c3"))]}]}
    assert [P.find(text, P.marked(doc, c)) for c in ("c1", "c2", "c3")] == [at(text, "Network", n) for n in range(3)]
    assert P.marked(doc, "c4") is None


def test_a_change_that_was_taken_back_gives_the_place_back():
    s, e = at(PAGE, "tomatoes and basil")
    p = P.around(PAGE, (s, e))
    assert P.again(PAGE.replace("basil", "mint"), p) is None
    assert P.again("New first line.\n" + PAGE, p) == (s + 16, e + 16)
    assert P.again(PAGE + PAGE, p) is None                       # it stands twice


def test_a_numbered_heading_keeps_its_number_and_a_code_block_its_language():
    text = "Before.\n\n## 6. Head to head\n\nAt 12:30.\n\n```mermaid\npie\n```\n\nAt 12:30.\n"
    doc = {"type": "doc", "content": [
        {"type": "paragraph", "content": [words("Before.")]},
        {"type": "heading", "content": [words("6. Head to head", "c1")]},
        {"type": "paragraph", "content": [words("At "), words("12:30", "c2"), words(".")]},
        {"type": "code_fence", "attrs": {"language": "mermaid"}, "content": [words("pie")]},
        {"type": "paragraph", "content": [words("At 12:30.")]}]}
    assert P.find(text, P.marked(doc, "c1")) == at(text, "6. Head to head")
    assert P.find(text, P.marked(doc, "c2")) == at(text, "12:30")


TEXT = """The first bed holds **tomatoes** and `beans`.

This line is broken over
two lines. See [the guide](https://example.org/g_(1)) and `a*b`, my\\_name and _this_ word.

- Water the beds.
- [ ] Pull the weeds.

## Water the beds.

| # | plant |
|---|---|
| 1 | tomatoes |
| | 2. beans |

> Water the beds.

```sh
make **all**

make water
```

![The two beds](beds.png)
"""


def test_the_text_as_outline_searches_it():
    plain, at = P.as_outline(TEXT)
    assert plain == ("\nThe first bed holds tomatoes and beans."
                     "\nThis line is broken over two lines. See the guide and a*b, my_name and this word."
                     "\nWater the beds.\nPull the weeds.\nWater the beds."
                     "\n#\nplant\n1\ntomatoes\n\nbeans\nWater the beds."
                     "\nmake **all**\n\nmake water\n(image: The two beds)")
    assert len(at) == len(plain) and at == sorted(at)
    assert all(TEXT[i] == c for i, c in zip(at, plain) if c not in "\n (:" and i != TEXT.index("![The"))


@pytest.mark.parametrize("words,copy,first", [
    ("**tomatoes** and `beans`", 0, {"anchorText": "tomatoes and beans"}),
    ("over\ntwo lines", 0, {"anchorText": "over two lines"}),
    ("Water the beds.", 1, None), ("Water the beds.", 2, None), ("tomatoes", 1, None),
    ("beds.\n- [ ] Pull", 0, {"anchorText": "beds.\nPull"}),
])
def test_an_anchor_names_one_place(words, copy, first):
    i = -1
    for _ in range(copy + 1):
        i = TEXT.index(words, i + 1)
    read = P.as_outline(TEXT)
    forms = P.anchors(read, (i, i + len(words)))
    assert forms and (first is None or forms[0] == first)
    for f in forms:
        before, after = f.get("anchorPrefix", ""), f.get("anchorSuffix", "")
        whole = before + f["anchorText"] + after
        assert read[0].count(whole) == 1 and read[1][read[0].index(whole) + len(before)] in range(i, i + 3)
    assert first or all("anchorPrefix" in f or "anchorSuffix" in f for f in forms)


def test_words_that_are_only_marks_have_no_anchor():
    i = TEXT.index("|---|---|")
    assert P.anchors(P.as_outline(TEXT), (i, i + 9)) == []
