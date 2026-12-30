"""Read logs from where the last tick stopped and turn error lines into incidents.

Log text is data written by strangers. It is stored, masked and fenced, never executed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .config import Source
from .redact import clean, redact
from .store import Store, now

MAX_READ = 20_000_000                    # bytes per tick and file; the rest waits for the next tick
MAX_LINE = 4_000                         # characters kept of one line
CONTEXT = 40                             # lines kept before an error, as evidence
TRACEBACK = "Traceback (most recent call last):"
CHAIN = ("During handling of the above exception", "The above exception was the direct cause")
EXCEPTION = re.compile(r"^(?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*(?::|$)")
FRAME = re.compile(r'^\s+File "([^"]+)", line \d+, in (\S+)')


@dataclass
class Line:
    text: str
    at: datetime


@dataclass
class Event:
    message: str
    evidence: str
    at: datetime
    where: str = ""                      # the innermost frame of a traceback


NORMAL = [
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<id>"),
    (re.compile(r"\b0x[0-9a-f]+\b|\b(?=[0-9a-f]*\d)[0-9a-f]{12,}\b", re.I), "<hex>"),
    (re.compile(r"\d+"), "<n>"),
    (re.compile(r"\s+"), " "),
]


def normalise(message: str) -> str:
    """The same error with other numbers in it is the same error."""
    for rx, to in NORMAL:
        message = rx.sub(to, message)
    return message.strip()[:300]


def fingerprint(source: str, ev: Event) -> str:
    # The frame is part of it: one exception type raised in two places is two bugs.
    return hashlib.sha256(f"{source}|{ev.where}|{normalise(ev.message)}".encode()).hexdigest()[:16]


def find_events(lines: list[Line], source: Source, start: int = 0) -> tuple[list[Event], int]:
    """(events, how many trailing lines belong to a traceback that is not finished yet). Lines before `start` were
    judged by an earlier tick and only serve as evidence."""
    errors = [re.compile(p) for p in source.errors]
    ignore = [re.compile(p) for p in source.ignore]
    out: list[Event] = []

    def evidence(first: int, end: int) -> str:
        return "\n".join(ln.text for ln in lines[max(0, first - CONTEXT):end])

    i = start
    while i < len(lines):
        text = lines[i].text
        block = _bare(lines, i) if _starts_traceback(lines, i) else []
        end, message = _traceback(block) if block else (0, "")
        if block and not message and end == len(block) and i + end == len(lines):
            return out, len(lines) - i
        if message:                                        # without one, the line only quotes the words
            if not any(rx.search(message) for rx in ignore):
                # "ERROR job failed" directly above its own traceback is one failure, not two.
                if out and i and not out[-1].where and out[-1].message == lines[i - 1].text.strip():
                    out.pop()
                frames = [m for ln in block[:end] if (m := FRAME.match(ln.text))]
                file = frames[-1][1].replace("\\", "/").rsplit("/", 1)[-1] if frames else ""
                where = f"{file}:{frames[-1][2]}" if frames else ""
                out.append(Event(message, evidence(i, i + end), lines[i].at, where))
            i += end
            continue
        if any(rx.search(text) for rx in errors) and not any(rx.search(text) for rx in ignore):
            out.append(Event(text.strip(), evidence(i, i + 1), lines[i].at))
        i += 1
    return out, 0


def _starts_traceback(lines: list[Line], i: int) -> bool:
    """Not every line with these words: a stranger can put them in a request, and must not hide the error that quotes them."""
    text = lines[i].text.strip()
    if text == TRACEBACK:
        return True
    if not text.endswith(TRACEBACK):
        return False
    prefix = lines[i].text.partition(TRACEBACK)[0]
    return i + 1 == len(lines) or lines[i + 1].text.removeprefix(prefix).startswith((" ", "\t"))


def _bare(lines: list[Line], start: int) -> list[Line]:
    """The lines from `start` on, without the prefix a logger put before each line of the traceback. Without a common
    prefix, or after "ERROR job failed: Traceback ...", they stay as they are."""
    prefix = lines[start].text.partition(TRACEBACK)[0]
    if not prefix.strip() or start + 1 == len(lines) or not lines[start + 1].text.startswith(prefix):
        return lines[start:]
    end = start
    while end < len(lines) and lines[end].text.startswith(prefix):
        end += 1
    return [Line(ln.text[len(prefix):], ln.at) for ln in lines[start:end]]


def _traceback(lines: list[Line]) -> tuple[int, str]:
    """(index after the traceback that starts the lines, its last exception line). The message is empty if there is none."""
    message, expecting, i, end = "", True, 1, 1
    while i < len(lines):
        text = lines[i].text
        if text.startswith((" ", "\t")) or not text.strip() or text.startswith(CHAIN):
            pass
        elif TRACEBACK in text:
            expecting = True
        elif expecting and EXCEPTION.match(text):
            message, expecting, end = text.strip(), False, i + 1
        else:
            return end if message else i, message
        i += 1
    return end if message else i, message


# ---- where the lines come from: each returns (lines, new cursor) ------------------------------------------------
def read_file(source: Source, cursor: str) -> tuple[list[Line], str]:
    path = Path(source.path).expanduser()
    with open(path, "rb") as f:
        st = os.fstat(f.fileno())
        if not cursor:                                     # first sight: start at the end, old errors are history
            return [], json.dumps({"id": st.st_ino, "pos": st.st_size})
        c = json.loads(cursor)
        rotated = c["id"] != st.st_ino or st.st_size < c["pos"]
        pos = 0 if rotated else c["pos"]
        f.seek(pos)
        data = f.read(MAX_READ)
    rest = _rest_of(path, c) if rotated else b""
    end = data.rfind(b"\n") + 1                            # a half-written last line waits for the next tick
    if not end and len(data) == MAX_READ:                  # one endless line must not block the log for ever
        end = len(data)
    return split((rest + data[:end]).decode("utf-8", "replace")), json.dumps({"id": st.st_ino, "pos": pos + end})


def _rest_of(path: Path, c: dict) -> bytes:
    """What was written between the last look and the rotation, if the old file is now called shop.log.1."""
    try:
        with open(f"{path}.1", "rb") as f:
            if os.fstat(f.fileno()).st_ino != c["id"]:
                return b""
            f.seek(c["pos"])
            data = f.read(MAX_READ)
            return data if not data or data.endswith(b"\n") else data + b"\n"
    except OSError:
        return b""


def split(text: str) -> list[Line]:
    """Split on newline only. str.splitlines() also cuts at U+2028, U+0085 and others that may sit inside a line."""
    at = now()
    return [Line(t.rstrip("\r"), at) for t in text.split("\n") if t]


def read_journal(source: Source, cursor: str, run=subprocess.run) -> tuple[list[Line], str]:
    where = ["-n", "1"]
    if cursor:
        where = ["--since", cursor] if cursor.startswith("@") else ["--after-cursor", cursor]
    p = run(["journalctl", "-u", source.unit, "-o", "json", "--no-pager", "-q", *where],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    if p.returncode != 0:
        raise RuntimeError(f"journalctl failed: {p.stderr.strip()[-300:]}")
    lines, last = [], cursor or f"@{int(now().timestamp())}"         # an empty journal: from now on, everything counts
    for raw in p.stdout.split("\n"):
        try:
            entry = json.loads(raw)
            msg = entry.get("MESSAGE") or ""
            if isinstance(msg, list):                      # journald sends non-UTF-8 text as a list of bytes
                msg = bytes(msg).decode("utf-8", "replace")
            at = datetime.fromtimestamp(int(entry["__REALTIME_TIMESTAMP"]) / 1e6, now().tzinfo)
            last = entry["__CURSOR"]
        except (ValueError, KeyError, TypeError, AttributeError):
            continue                                       # one unreadable entry never stops the rest
        lines += [Line(t, at) for t in str(msg).split("\n")]
    return (lines if cursor else []), last


def read_docker(source: Source, cursor: str, run=subprocess.run) -> tuple[list[Line], str]:
    if not cursor:
        return [], now().isoformat()
    p = run(["docker", "logs", "--timestamps", "--since", cursor, source.container], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=300)
    if p.returncode != 0:
        raise RuntimeError(f"docker logs failed: {p.stderr.strip()[-300:]}")
    rows = []
    for raw in (p.stdout + p.stderr).split("\n"):          # an application's two streams arrive separately
        stamp, _, text = raw.partition(" ")
        if re.fullmatch(r"\d{4}-\d\d-\d\dT[\d:.]+Z", stamp) and stamp > cursor:
            rows.append((stamp, text))
    rows.sort(key=lambda r: r[0])
    lines = [Line(text, datetime.fromisoformat(stamp[:26].rstrip("Z") + "+00:00")) for stamp, text in rows]
    return lines, (rows[-1][0] if rows else cursor)


READERS = {"file": read_file, "journal": read_journal, "docker": read_docker}
FAILS_BEFORE_ALARM = 3


def collect(store: Store, sources: list[Source], tell) -> int:
    """One pass over every source. A source that cannot be read never stops the others, and it is reported:
    a watcher that has gone blind looks exactly like a night without errors."""
    found = 0
    for s in sources:
        key = f"cursor:{s.name}"
        try:
            lines, cursor = READERS[s.type](s, store.meta(key))
            # A file does not say when a line was written, only that it was after the last look. Taking that moment means
            # the last words of the old version, read minutes after a deploy, do not count against the new one.
            looked = store.meta(f"read_ok:{s.name}")
            since = datetime.fromisoformat(looked) if s.type == "file" and looked else None
            lines = [Line(clean(ln.text[:MAX_LINE]), since or ln.at) for ln in lines]
            before = json.loads(store.meta(f"context:{s.name}", '{"lines": [], "unfinished": 0}'))
            old = [Line(t, since or now()) for t in before["lines"]]
            every = old + lines
            events, unfinished = find_events(every, s, len(old) - before["unfinished"]) if lines else ([], before["unfinished"])
            for ev in events:
                store.record(fingerprint(s.name, ev), s.name, redact(ev.message), redact(ev.evidence), ev.at)
                found += 1
            store.set_meta(key, cursor)
            store.set_meta(f"context:{s.name}", json.dumps(_context([ln.text for ln in every], min(unfinished, 500))))
            store.set_meta(f"read_ok:{s.name}", now().isoformat())
            if lines:
                store.set_meta(f"active:{s.name}", max(ln.at for ln in lines).isoformat())
            store.set_meta(f"read_fails:{s.name}", "0")
        except Exception as e:  # noqa: BLE001 - reported below, and the other sources still get read
            fails = int(store.meta(f"read_fails:{s.name}", "0")) + 1
            store.set_meta(f"read_fails:{s.name}", str(fails))
            store.event(None, "source_unreadable", source=s.name, error=f"{type(e).__name__}: {e}"[:300], in_a_row=fails)
            if fails == FAILS_BEFORE_ALARM:
                tell(f"I cannot read the log \"{s.name}\" ({fails} tries in a row): {type(e).__name__}: {str(e)[:200]}. "
                     "Until this is fixed, its errors go unnoticed.")
    return found


def _context(lines: list[str], unfinished: int) -> dict:
    """What the next tick needs. Masked as blocks: line by line, only the first line of a private key looks like one."""
    def mask(part: list[str]) -> list[str]:
        return [t[:2000] for t in redact("\n".join(part)).split("\n")] if part else []
    split_at = len(lines) - unfinished
    tail = mask(lines[split_at:])
    return {"lines": mask(lines[max(0, split_at - CONTEXT):split_at]) + tail, "unfinished": len(tail)}


def blind(store: Store, sources: list[Source], older_than: timedelta) -> list[str]:
    """Sources not read successfully within `older_than` (or never)."""
    limit = (now() - older_than).isoformat()
    return [s.name for s in sources if store.meta(f"read_ok:{s.name}") < limit]
