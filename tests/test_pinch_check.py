"""pinch_check.judge: a pinch on a fold page passes only when all four limits hold."""
import pytest

from margin import pinch_check as pc
from margin.pinch_check import Page, expected, judge, plan, ready, table


def reading(**kw):
    base = {"before": 2, "level": 3, "y": 400.0, "anchor": {"id": "a1", "top": 380.0, "height": 100.0, "frac": 0.2},
            "after": {"top": 390.0, "height": 50.0}, "scale": 1.0, "max_scale": 1.0, "max_frame_ms": 18.0}
    base.update(kw)
    return base


def test_one_level_in_place_no_zoom_smooth_passes():
    # the point at 20% of the paragraph: 390 + 0.2 * 50 = 400, where the fingers were
    assert judge(reading(), "in") == []


def test_the_level_must_move_by_exactly_one_in_the_pinchs_direction():
    assert judge(reading(level=4), "in") == ["level 2 went to 4, not 3"]
    assert judge(reading(level=2, after=None), "in") == ["level 2 went to 2, not 3"]
    assert judge(reading(level=3), "out")[0] == "level 2 went to 3, not 1"


def test_at_the_end_of_the_scale_nothing_changing_is_right():
    assert expected(1, "out") == 1 and expected(5, "in") == 5 and expected(3, "in") == 4
    assert judge(reading(before=1, level=1, anchor=None, after=None), "out") == []
    assert judge(reading(before=5, level=5, anchor=None, after=None), "in") == []


def test_the_paragraph_under_the_fingers_must_stay_within_24_px():
    assert judge(reading(after={"top": 413.0, "height": 50.0}), "in") == []          # 23 px
    assert judge(reading(after={"top": 430.0, "height": 50.0}), "in") == ["the paragraph under the fingers moved 40 px"]
    assert judge(reading(after=None), "in") == ["the paragraph under the fingers could not be found after the change"]


def test_the_browser_must_not_zoom_even_for_a_moment():
    assert judge(reading(max_scale=1.4), "in") == ["the browser zoomed to 1.40"]
    assert judge(reading(scale=1.2, max_scale=1.2), "in") == ["the browser zoomed to 1.20"]


def test_no_frame_over_50_ms():
    assert judge(reading(max_frame_ms=50.0), "in") == []
    assert judge(reading(max_frame_ms=120.0), "in") == ["a frame took 120 ms"]
    assert judge(reading(max_frame_ms=None), "in") == ["no frame was drawn while it changed"]


def test_no_reading_is_a_failure():
    assert judge(None, "in") == ["the page reported no two-finger gesture"]


def test_the_plan_checks_the_bound_then_three_places_quick_and_slow():
    p = plan()
    assert p[0] == (0.1, "out", False) and len(p) == 19
    assert {place for place, _d, _s in p} == {0.1, 0.5, 0.85}
    assert sum(1 for _p, _d, slow in p if slow) == 6


def test_the_table_has_a_row_a_pinch_with_its_result():
    rows = [{"place": 0.1, "direction": "in", "slow": False, "reading": reading(), "why": []},
            {"place": 0.5, "direction": "out", "slow": True, "reading": None, "why": ["not pinched: the phone is locked"]}]
    t = table(rows).splitlines()
    assert len(t) == 4 and "| 1 | 10% | in | quick | 2 to 3 | 0 | 1.00 | 18 | pass |" == t[2]
    assert t[3].endswith("FAIL not pinched: the phone is locked |")


def test_the_test_starts_only_on_an_awake_unlocked_phone_nobody_is_using():
    assert ready("  mWakefulness=Awake\n", False, 61.0)
    assert not ready("  mWakefulness=Awake\n", True, 61.0)
    assert not ready("  mWakefulness=Dozing\n", False, 61.0) and not ready("", False, 61.0)
    assert not ready("  mWakefulness=Awake\n", False, 5.0)
    assert not ready("  mWakefulness=Awake\n", False, None)
    assert ready("  mWakefulness=Awake\n", False, 5.0, quiet=3.0)


class FakeBrowser:
    """claude_human.android_browser as Page uses it: the first port stops answering after one call."""

    class BrowserError(RuntimeError):
        pass

    def __init__(self):
        self.ports, self.calls, self.removed = iter([5001, 5002]), [], []

    def forward(self, serial, package, run):
        return next(self.ports)

    def unforward(self, serial, port, run):
        self.removed.append(port)

    def evaluate(self, port, url, js):
        self.calls.append((port, js))
        if port == 5001 and len(self.calls) > 1:
            raise self.BrowserError("the browser did not answer /json/list: connection refused")
        if js == "throw":
            raise self.BrowserError("the script threw: ReferenceError")
        return js


def test_a_port_that_stops_answering_is_forwarded_again_once():
    ab = FakeBrowser()
    page = Page(ab, "dev", "com.example.browser", "http://127.0.0.1:1/p.html", run_adb=None)
    assert page.eval("a") == "a" and page.eval("b") == "b"
    assert ab.removed == [5001] and page.port == 5002 and ab.calls[-1] == (5002, "b")


def test_a_script_error_is_not_retried():
    ab = FakeBrowser()
    page = Page(ab, "dev", "com.example.browser", "http://127.0.0.1:1/p.html", run_adb=None)
    page.port = 5002
    try:
        page.eval("throw")
    except ab.BrowserError as e:
        assert "threw" in str(e) and ab.removed == []
    else:
        raise AssertionError("a script error was swallowed")


# --- the phone is silenced for the run, and taken out of it however the run ends ---

def test_set_dnd_sends_the_phones_own_words_and_reports_what_it_took():
    sent = []

    def run_adb(args):
        sent.append(args)
        return (0, "", "")

    assert pc.set_dnd("HOST:PORT", run_adb, "priority") is True
    assert sent == [["-s", "HOST:PORT", "shell", "cmd", "notification", "set_dnd", "priority"]]


def test_set_dnd_reports_false_when_the_phone_refuses_it():
    assert pc.set_dnd("HOST:PORT", lambda _a: (1, "", "no such command"), "off") is False


def test_a_run_asks_for_full_silence_and_leaves_the_phone_as_it_found_it():
    # full silence during the run, because the priority mode still lets a heads-up banner through,
    # and a banner over the page moves what is under the fingers. The mode left behind is off, so
    # the phone is never quieter afterwards than the person left it.
    assert (pc.DND_DURING, pc.DND_AFTER) == ("on", "off")


def _fake_runner(sent, codes=None):
    """stand in for android._runner: record every adb call, answer 0 unless told otherwise"""
    def runner(args):
        sent.append(args)
        return ((codes or {}).get(tuple(args[-2:]), 0), "", "")
    return lambda _adb, _x: runner


def _dnd_calls(sent):
    return [a[-1] for a in sent if "set_dnd" in a]


def test_with_quiet_the_run_silences_the_phone_and_restores_it_even_when_it_refuses(tmp_path, monkeypatch):
    android = pytest.importorskip("claude_human.android",
                                  reason="pinch_check.run talks to a phone through claude_human, which is "
                                         "not one of margin's test dependencies")
    sent = []
    monkeypatch.setattr(android, "_runner", _fake_runner(sent))
    monkeypatch.setattr(pc, "wait_ready", lambda *a, **k: "the phone is locked")
    page = tmp_path / "page.html"
    page.write_text("<html></html>")
    # the run cannot start (the phone is refused), which is exactly the path that used to leave
    # a phone silent when the caller's own script forgot its trap
    assert pc.run(page, "HOST:PORT", out=tmp_path / "out", quiet=True) == 2
    assert _dnd_calls(sent) == ["on", "off"]


def test_without_quiet_the_run_touches_the_phones_notifications_at_all(tmp_path, monkeypatch):
    android = pytest.importorskip("claude_human.android",
                                  reason="pinch_check.run talks to a phone through claude_human, which is "
                                         "not one of margin's test dependencies")
    sent = []
    monkeypatch.setattr(android, "_runner", _fake_runner(sent))
    monkeypatch.setattr(pc, "wait_ready", lambda *a, **k: "the phone is locked")
    page = tmp_path / "page.html"
    page.write_text("<html></html>")
    assert pc.run(page, "HOST:PORT", out=tmp_path / "out") == 2
    assert _dnd_calls(sent) == []


def test_a_phone_that_will_not_take_it_is_not_restored_and_the_run_goes_on(tmp_path, monkeypatch):
    android = pytest.importorskip("claude_human.android",
                                  reason="pinch_check.run talks to a phone through claude_human, which is "
                                         "not one of margin's test dependencies")
    sent = []
    # the phone refuses set_dnd outright
    monkeypatch.setattr(android, "_runner",
                        _fake_runner(sent, {("set_dnd", "on"): 1, ("set_dnd", "off"): 1}))
    monkeypatch.setattr(pc, "wait_ready", lambda *a, **k: "the phone is locked")
    page = tmp_path / "page.html"
    page.write_text("<html></html>")
    assert pc.run(page, "HOST:PORT", out=tmp_path / "out", quiet=True) == 2
    # it tried once and did not pretend to put back something it never set
    assert _dnd_calls(sent) == ["on"]


def test_a_lost_focus_is_the_one_loss_a_run_can_undo():
    # the message claude_human.android.why_not gives when another window is in front
    assert pc._lost_focus("not pinched: com.example.browser does not have focus (Window{a.launcher})")
    # NEAR MISSES: losses that name the same app and the same run, and are not about focus at all.
    # A run that treated these as recoverable would start the app again and pinch into a banner.
    assert not pc._lost_focus("not pinched: a heads-up notification takes touches on the screen")
    assert not pc._lost_focus("not pinched: somebody touched the phone 1 s ago")
    assert not pc._lost_focus("could not open the page in com.example.browser")


def _focus_run(tmp_path, monkeypatch, *, comes_back=True, attempts=5):
    """Drive run() with every attempt losing the app's focus, and report what it did."""
    android = pytest.importorskip("claude_human.android",
                                  reason="pinch_check.run talks to a phone through claude_human, which is "
                                         "not one of margin's test dependencies")
    monkeypatch.setattr(android, "_runner", _fake_runner([]))
    waits = []

    def ready(*_a, **k):
        waits.append(k.get("quiet"))
        return None            # the phone is awake, unlocked and idle every time

    monkeypatch.setattr(pc, "wait_ready", ready)
    monkeypatch.setattr(android, "launch_how",
                        lambda *_a, **_k: "activity com.example.browser/.Main" if comes_back else None)
    monkeypatch.setattr(android, "focus",
                        lambda *_a, **_k: "Window{com.example.browser/.Main}" if comes_back else "Window{a.launcher}")
    monkeypatch.setattr(pc, "_attempt", lambda *_a, **_k: (_ for _ in ()).throw(
        pc.PhoneLost("not pinched: com.example.browser does not have focus (Window{a.launcher})")))
    page = tmp_path / "page.html"
    page.write_text("<html></html>")
    out = tmp_path / "out"
    out.mkdir()
    code = pc.run(page, "HOST:PORT", package="com.example.browser", out=out, quiet=False, attempts=attempts)
    return code, waits


def test_a_browser_pushed_aside_is_brought_back_a_bounded_number_of_times(tmp_path, monkeypatch, capsys):
    code, waits = _focus_run(tmp_path, monkeypatch)
    said = capsys.readouterr().out
    assert code == 2
    # it wins the app back exactly WINS_BACK times, and says so each time with which way worked
    assert said.count("brought it back by activity com.example.browser/.Main") == pc.WINS_BACK
    # and while it is winning the app back it is not charged the long window, which is the whole
    # point: that window is for a phone somebody is using, not for a window the run can restore
    assert waits[:pc.WINS_BACK + 1] == [pc.QUIET] * (pc.WINS_BACK + 1)
    # once the bound is spent the loss is treated as the phone being busy again
    assert waits[pc.WINS_BACK + 1:] == [pc.QUIET_AFTER_LOSS] * (len(waits) - pc.WINS_BACK - 1)
    # and the refusal says which of the two happened, so a reader does not have to guess
    assert f"brought back to the front {pc.WINS_BACK} time(s) of the {pc.WINS_BACK} allowed" in said


def test_a_browser_that_will_not_come_to_the_front_is_said_so_and_not_counted(tmp_path, monkeypatch, capsys):
    code, waits = _focus_run(tmp_path, monkeypatch, comes_back=False)
    said = capsys.readouterr().out
    assert code == 2
    # starting it again did not put it in front, so the run says that rather than claiming a win
    assert "did not put it in front (Window{a.launcher})" in said
    assert "brought it back by" not in said
    # and such an attempt is charged the long window, because the run has no way to fix it
    assert waits[1:] == [pc.QUIET_AFTER_LOSS] * (len(waits) - 1)
