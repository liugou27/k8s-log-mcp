"""Local log processing: entry splitting, time/regex filtering and size truncation.

The K8s API returns raw pod logs as text. This module keeps stack traces intact:
a timestamp line starts a new entry and the untimestamped lines that follow
(Java stack frames) belong to that entry. Filtering works on whole entries.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:[.,]\d+)?")
REL_TIME_RE = re.compile(r"(\d+)\s*([smhd])", re.I)
UNIT_KEY = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}
WHEN_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%H:%M:%S", "%H:%M")
ANCHOR_RE = re.compile(r"\[[\w$.]+\.java:\d+\]")

DEFAULT_GREP = "ERROR|Exception"
DEFAULT_SINCE = "2h"
DEFAULT_TAIL = 500
MAX_LOG_BYTES = 150 * 1024
HEAD_CHARS = 2000


class LogFilterError(ValueError):
    """Bad filter argument."""


def parse_when(s: str, now: datetime) -> datetime:
    """Parse a relative window (30m/2h/1d) or an absolute timestamp."""
    text = s.strip()
    m = REL_TIME_RE.fullmatch(text)
    if m:
        return now - timedelta(**{UNIT_KEY[m.group(2).lower()]: int(m.group(1))})
    for fmt in WHEN_FORMATS:
        try:
            t = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if fmt.startswith("%H"):
            t = t.replace(year=now.year, month=now.month, day=now.day)
        return t
    raise LogFilterError(
        f"Cannot parse time {s!r}; expected 30m/2h/1d or 'YYYY-MM-DD HH:MM:SS' / 'HH:MM'."
    )


def iter_entries(text: str):
    """Yield (entry_time, lines) pairs. Untimestamped lines extend the current entry."""
    entry_time, buf = None, []
    for line in text.splitlines():
        m = TS_RE.match(line)
        if m:
            if buf:
                yield entry_time, buf
            buf = [line]
            entry_time = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M:%S")
        elif buf:
            buf.append(line)
    if buf:
        yield entry_time, buf


def filter_log(
    text: str,
    grep: str = DEFAULT_GREP,
    since: str | None = DEFAULT_SINCE,
    until: str | None = None,
    case_sensitive: bool = False,
) -> str:
    """Filter whole log entries by time window and content, then truncate safely."""
    now = datetime.now()
    since_dt = parse_when(since, now) if since else None
    until_dt = parse_when(until, now) if until else None
    pat = re.compile(grep, 0 if case_sensitive else re.I) if grep else None

    out = []
    for entry_time, lines in iter_entries(text):
        if until_dt and entry_time and entry_time > until_dt:
            break  # logs are chronological; stop at the upper bound
        if since_dt and entry_time and entry_time < since_dt:
            continue
        if pat and not any(pat.search(line) for line in lines):
            continue
        out.append("\n".join(lines))
    return "\n".join(out)


def truncate_log(text: str) -> tuple[str, bool]:
    """Keep the head plus Java stack-anchor lines when output exceeds the budget."""
    if len(text.encode("utf-8")) <= MAX_LOG_BYTES:
        return text, False
    head = text[:HEAD_CHARS]
    anchors = [line for line in text.split("\n") if ANCHOR_RE.search(line)]
    while anchors and (
        len(head.encode("utf-8")) + len("\n".join(anchors).encode("utf-8"))
        > MAX_LOG_BYTES
    ):
        anchors.pop(0)  # drop oldest anchors first
    marker = (
        f"\n...[truncated] original {round(len(text.encode('utf-8')) / 1024)}KB "
        f"exceeds {MAX_LOG_BYTES // 1024}KB; kept the first {HEAD_CHARS} chars and "
        f"{len(anchors)} stack-anchor lines...\n"
    )
    return head + marker + "\n".join(anchors), True
