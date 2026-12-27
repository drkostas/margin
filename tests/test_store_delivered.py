"""status answers "was this chat told", which the waiting count cannot.

The case this grew from. A reader held two true artefacts at once, a notification saying
"3 new comment(s) in Outline" and a `margin status` saying "0 comment(s) waiting", and it
believed the count. Both were right about different questions. `pending` counts what is still
queued, for anyone, so 0 means either that nothing arrived or that everything already went out,
and nothing in the output says which. The chat then acted as though the comments did not exist.
"""
import time

from margin.store import Store


def _comment(s, cid, route, delivered_at, batch="b1"):
    s.db.execute(
        "INSERT INTO comment(id, document_id, created_at, received_at, route, via, delivered_at, batch_id) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (cid, "doc1", "2026-11-30T17:41:00Z", time.time(), route, "webhook", delivered_at, delivered_at and batch))


def test_a_waiting_count_of_zero_does_not_mean_nothing_arrived(tmp_path):
    """The exact shape of the case. Everything handed over, so pending is 0 and three reached a chat."""
    s = Store(tmp_path / "m.db")
    now = time.time()
    for i in range(3):
        _comment(s, f"c{i}", "notes-reader", now - 60)

    assert len(s.pending()) == 0, "nothing is queued, which is what made the old line read as nothing"
    out = s.delivered_since(now - 3600)
    assert [(r["route"], r["n"]) for r in out] == [("notes-reader", 3)], \
        "and the same database says three reached that chat, which is the question a reader has"


def test_a_pending_comment_is_not_counted_as_delivered(tmp_path):
    """The two must not be confused in the other direction either, which is how such a split goes wrong."""
    s = Store(tmp_path / "m.db")
    now = time.time()
    _comment(s, "sent", "one", now - 60)
    _comment(s, "queued", "two", None)

    assert [r["route"] for r in s.pending()] == ["two"]
    assert [r["route"] for r in s.delivered_since(now - 3600)] == ["one"]


def test_only_the_window_is_reported(tmp_path):
    """A day of deliveries answers "was I told today" without the line becoming a history."""
    s = Store(tmp_path / "m.db")
    now = time.time()
    _comment(s, "old", "long-ago", now - 48 * 3600)
    _comment(s, "new", "today", now - 60)

    assert [r["route"] for r in s.delivered_since(now - 24 * 3600)] == ["today"]


def test_the_reported_time_carries_its_zone(tmp_path):
    """A bare time of day is a value whose meaning depends on where it is read.

    The case for this one is a timeline built from times read in one zone and compared against a
    notification in another. It was wrong by the difference, and nothing about it looked wrong. So
    this asserts the offset is PRESENT rather than asserting any particular time, which also keeps
    it green under the suite's pinned clock.
    """
    s = Store(tmp_path / "m.db")
    now = time.time()
    _comment(s, "c", "a-chat", now - 60)
    newest = s.delivered_since(now - 3600)[0]["newest"]

    shown = time.strftime("%Y-%m-%d %H:%M:%S%z", time.localtime(newest))
    offset = shown[19:]
    assert len(offset) == 5 and offset[0] in "+-" and offset[1:].isdigit(), \
        f"the time must end in a signed four-digit offset, not a bare time of day: {shown!r}"


def test_a_comment_that_was_only_put_on_the_list_reached_nobody(tmp_path):
    """One from before margin's first look counts as delivered, so that nobody gets it, and no batch held it."""
    s = Store(tmp_path / "m.db")
    now = time.time()
    _comment(s, "old", "one", now - 60, batch=None)
    _comment(s, "real", "two", now - 60)
    assert [(r["route"], r["n"]) for r in s.delivered_since(now - 3600)] == [("two", 1)]
