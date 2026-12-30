import json
import subprocess
import time
from datetime import timedelta

import pytest

from nightwatchman import collect
from nightwatchman.collect import TRACEBACK, Line, find_events, fingerprint, split
from nightwatchman.config import Source
from nightwatchman.redact import redact
from nightwatchman.store import MAX_REOPENS, Store, now

TB = """INFO before
ERROR the job failed
Traceback (most recent call last):
  File "/app/shop/page.py", line 7, in label
    average(x)
  File "/app/shop/ratings.py", line 3, in average
    return a / b
ZeroDivisionError: division by zero
INFO after"""


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "x.db")
    yield s
    s.close()


@pytest.fixture
def log(tmp_path):
    path = tmp_path / "app.log"
    path.write_text("ERROR an old one\n", encoding="utf-8")
    return path


def feed(store, log, *texts, mode="a"):
    """One tick after each piece of text; returns the messages now on file."""
    src, told = Source(name="app", path=str(log)), []
    for t in texts:
        with open(log, mode, encoding="utf-8", newline="") as f:
            f.write(t)
        collect.collect(store, [src], told.append)
    return [i["message"] for i in store.all()], told


def test_a_traceback_and_the_line_above_it_are_one_event():
    events, rest = find_events(split(TB), Source())
    assert [(e.message, e.where) for e in events] == [("ZeroDivisionError: division by zero", "ratings.py:average")]
    assert "INFO before" in events[0].evidence and rest == 0


def test_chained_tracebacks_end_at_the_last_exception():
    text = TB.replace("INFO after", """
During handling of the above exception, another exception occurred:

Traceback (most recent call last):
  File "/app/x.py", line 1, in main
    raise RuntimeError("page failed")
RuntimeError: page failed
INFO after""")
    lines = [Line(t, now()) for t in text.split("\n")]
    assert [e.message for e in find_events(lines, Source())[0]] == ["RuntimeError: page failed"]


def test_an_invisible_line_separator_does_not_split_a_line():
    """U+2028 and U+0085 end a line for str.splitlines(), and cut structured log lines in half."""
    assert [ln.text for ln in split("ERROR a\u2028b\u0085c\nINFO d\n")] == ["ERROR a\u2028b\u0085c", "INFO d"]


def test_a_journal_entry_with_an_invisible_separator_is_read_and_a_broken_one_is_skipped():
    def entry(msg, n):
        return json.dumps({"MESSAGE": msg, "__REALTIME_TIMESTAMP": "1790000000000000", "__CURSOR": f"c{n}"}, ensure_ascii=False)

    class P:
        returncode, stderr = 0, ""
        stdout = "\n".join([entry("ERROR a\u2028b", 1), '{"MESSAGE": "cut', entry(list("ERROR é".encode()), 2), "17"])
    lines, cursor = collect.read_journal(Source(unit="x"), "c0", run=lambda *a, **k: P)
    assert [ln.text for ln in lines] == ["ERROR a\u2028b", "ERROR é"] and cursor == "c2"


def test_old_errors_are_history_and_new_ones_count(store, log):
    assert feed(store, log, "") == ([], [])
    assert feed(store, log, "ERROR new\n")[0] == ["ERROR new"]
    assert feed(store, log, "")[0] == ["ERROR new"] and store.all()[0]["count"] == 1


def test_a_line_and_a_traceback_cut_by_the_end_of_the_file_are_read_whole(store, log):
    head, tail = TB[:TB.index("ZeroDiv") - 30], TB[TB.index("ZeroDiv") - 30:] + "\n"
    messages, _ = feed(store, log, "", head, tail, "ERROR ha", "lf\n")
    assert "ZeroDivisionError: division by zero" in messages and "ERROR half" in messages
    assert "ERROR ha" not in messages


def test_a_rotated_log_is_read_from_its_start(store, log):
    feed(store, log, "", "INFO " + "x" * 200 + "\n")
    assert feed(store, log, "ERROR after rotation\n", mode="w")[0] == ["ERROR after rotation"]


def test_numbers_do_not_make_a_new_error_but_another_place_does():
    a, b = (find_events(split(f"ERROR order {n} failed after {n}.5 s"), Source())[0][0] for n in (17, 9000))
    assert fingerprint("s", a) == fingerprint("s", b)
    x = find_events(split(TB), Source())[0][0]
    y = find_events(split(TB.replace("in average", "in median")), Source())[0][0]
    assert fingerprint("s", x) != fingerprint("s", y)


def test_ignored_lines_and_tracebacks_are_dropped():
    src = Source(ignore=["division by zero", "job failed", "cache miss"])
    assert find_events(split(TB + "\nERROR cache miss"), src)[0] == []


def test_a_blind_source_raises_the_alarm_once_and_does_not_stop_the_others(store, log, tmp_path):
    gone, fine = Source(name="gone", path=str(tmp_path / "no.log")), Source(name="app", path=str(log))
    told = []
    for _ in range(5):
        collect.collect(store, [gone, fine], told.append)
    assert len(told) == 1 and "gone" in told[0]
    assert collect.blind(store, [gone, fine], timedelta(minutes=5)) == ["gone"]


def test_a_closed_error_that_returns_opens_again_until_a_person_must_look(store):
    for n in range(MAX_REOPENS + 1):
        iid = store.record("f", "s", "m", "e", now())
        assert store.get(iid)["status"] == "open", n
        store.set(iid, "done")
    assert store.get(store.record("f", "s", "m", "e", now()))["status"] == "needs_human"
    store.set(1, "ignored")
    store.record("f", "s", "m", "e", now())
    assert store.get(1)["status"] == "ignored"


@pytest.mark.parametrize("line, secret", [
    ("Authorization: Bearer abcdef1234567890", "abcdef"), ("password=hunter2 next", "hunter2"),
    ('{"api_key": "zzz-123"}', "zzz"), ("postgres://app:s3cret@db/x", "s3cret"),
    ("using sk-" + "ant-" + "Zz9" * 10, "Zz9"), ("ghp_" + "a1B2" * 9, "a1B2")])
def test_secrets_are_masked(line, secret):
    assert secret not in redact(line) and "[REDACTED]" in redact(line)


def test_ordinary_lines_are_not_masked():
    line = "ERROR order 17 failed: tokenizer returned 3 items for user/17 at https://example.com/a:b"
    assert redact(line) == line


def test_a_coloured_error_is_found_and_its_codes_never_reach_your_terminal(store, log):
    messages, _ = feed(store, log, "", "\x1b[31mERROR\x1b[0m disk \x1b]0;title\x07full\r\n")
    assert messages == ["ERROR disk full"]


def test_a_private_key_stays_masked_when_the_error_comes_later(store, log):
    key = ["MIIEowIBAAKCAQEA0firstsecretline", "SECRETsecondline" * 4, "lastsecretline=="]
    whole = "-----BEGIN RSA PRIVATE KEY-----\n" + "\n".join(key) + "\n-----END RSA PRIVATE KEY-----\n"
    cut = whole.index("SECRET")
    for parts in ([whole], [whole[:cut], whole[cut:]]):
        feed(store, log, "", *parts, "ERROR could not load key\n")
        evidence = store.all()[-1]["evidence"]
        assert "ERROR could not load key" in evidence and not any(k in evidence for k in key)


# ---- found by the second independent review ------------------------------------------------------------------------
@pytest.mark.parametrize("line", ["a" * 200_000, "eyJ-" * 50_000, "token" * 40_000, "a." * 100_000, "x://" * 50_000, "cookie " * 30_000])
def test_no_line_a_stranger_writes_takes_long(line):
    started = time.perf_counter()
    redact("GET /" + line)
    assert time.perf_counter() - started < 2


def test_a_line_that_only_quotes_a_traceback_is_still_an_error():
    for end in ("'\nINFO ok", "\nINFO: ok", "'", f"\nERROR payment failed for ua='{TRACEBACK}\nINFO: ok"):
        events, _ = find_events(split(f"ERROR payment failed for ua='{TRACEBACK}{end}\n"), Source(name="s", path="x"))
        assert {e.message[:20] for e in events} == {"ERROR payment failed"}


def test_a_traceback_with_a_prefix_on_every_line_is_found():
    text = f"INFO a\nt1 app {TRACEBACK}\nt1 app   File \"a.py\", line 1, in f\nt1 app ValueError: x\nINFO b\n"
    events, _ = find_events(split(text), Source(name="s", path="x"))
    assert [(e.message, e.where) for e in events] == [("ValueError: x", "a.py:f")]


def test_the_last_lines_before_a_rotation_are_read(store, log):
    s = [Source(name="s", path=str(log))]
    log.write_bytes(b"INFO a\n")
    collect.collect(store, s, print)
    with open(log, "ab") as f:
        f.write(b"ERROR just before midnight\n")
    log.rename(f"{log}.1")
    log.write_bytes(b"ERROR just after midnight\n")
    collect.collect(store, s, print)
    assert [i["message"] for i in store.all()] == ["ERROR just before midnight", "ERROR just after midnight"]


def test_the_first_words_of_a_silent_unit_count():
    said = []

    def run(args, **k):
        said.append(args)
        out = json.dumps({"MESSAGE": "ERROR first", "__REALTIME_TIMESTAMP": "1", "__CURSOR": "c"}) if len(said) > 1 else ""
        return subprocess.CompletedProcess(args, 0, out, "")
    lines, cursor = collect.read_journal(Source(name="s", unit="u"), "", run)
    assert lines == [] and cursor.startswith("@")
    since = cursor
    lines, cursor = collect.read_journal(Source(name="s", unit="u"), cursor, run)
    assert [ln.text for ln in lines] == ["ERROR first"] and f"--since {since}" in " ".join(said[1]) and cursor == "c"
