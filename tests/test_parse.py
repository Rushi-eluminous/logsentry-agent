"""Golden cases for the line parser.

This code was carried over from v0.1.0 unchanged, and these tests exist to keep it
that way: every one of them describes a real log format the agent is expected to
handle, and a regression here silently mangles every message in a dashboard.
"""
import pytest

import logsentry_tail as T


@pytest.mark.parametrize("line,level,logger,message", [
    # winston / python logging - ISO timestamp then a level word
    ("2026-01-01T10:00:00Z ERROR boom", "ERROR", None, "boom"),
    ("2026-01-01 10:00:00,123 WARNING disk filling", "WARN", None, "disk filling"),
    # bracketed level and logger, in either order
    ("2026-01-01T10:00:00Z [error] [http] request failed", "ERROR", "http",
     "request failed"),
    ("2026-01-01T10:00:00Z [http] ERROR: request failed", "ERROR", "http",
     "request failed"),
    # Monolog / Laravel - channel and level fused with a dot
    ("[2026-01-01 10:00:00] production.ERROR: SQLSTATE gone away", "ERROR",
     "production", "SQLSTATE gone away"),
    # syslog shape
    ("Jan  1 10:00:00 kernel: out of memory", None, None, "kernel: out of memory"),
    # level with no timestamp at all
    ("FATAL cannot bind port", "FATAL", None, "cannot bind port"),
    # a message that merely CONTAINS the word error is not an error
    ("2026-01-01T10:00:00Z INFO handled an error gracefully", "INFO", None,
     "handled an error gracefully"),
])
def test_parse_line(line, level, logger, message):
    _ts, got_level, got_logger, got_message = T.parse_line(line)
    assert got_level == level
    assert got_logger == logger
    assert got_message == message


@pytest.mark.parametrize("line", [
    "2026-01-01T10:00:00Z INFO hello",
    "ERROR something",
    "production.ERROR: something",
    '{"level":"error","msg":"hello"}',
])
def test_these_start_a_new_record(line):
    assert T.is_record_start(line) is True


@pytest.mark.parametrize("line", [
    "    at Foo.bar (/app/x.js:1:1)",           # indented stack frame
    "\tat Foo.bar(Foo.java:10)",
    "Caused by: java.lang.NullPointerException",
    'File "/app/x.py", line 3, in <module>',
    "Traceback (most recent call last):",
    "TypeError: x is not a function",           # node prints this ABOVE its frames
    "redis.exceptions.ConnectionError: refused",
    "",
])
def test_these_continue_the_previous_record(line):
    assert T.is_record_start(line) is False


@pytest.mark.parametrize("raw,expected", [
    ("2026-01-01T10:00:00Z", "2026-01-01T10:00:00+00:00"),
    ("2026-01-01 10:00:00,123", "2026-01-01T10:00:00.123"),
    ("2026-01-01T10:00:00+0530", "2026-01-01T10:00:00+05:30"),
    # docker emits 9 fractional digits; fromisoformat on 3.9 only takes 3 or 6
    ("2026-01-01T10:00:00.123456789Z", "2026-01-01T10:00:00.123456+00:00"),
])
def test_normalize_ts(raw, expected):
    assert T.normalize_ts(raw) == expected


def test_normalize_ts_gives_up_rather_than_guessing():
    """A timestamp we are not sure about is left to the backend to re-parse."""
    assert T.normalize_ts("not a date") is None
    assert T.normalize_ts("") is None


def test_meta_carries_host_and_service():
    """Without these the backend files the Issue under a server UUID."""
    rec = T.new_record("2026-01-01T10:00:00Z ERROR boom", "/var/log/a.log",
                       "0.2.0", "web-prod-01", service="nginx")
    assert rec["meta"]["host"] == "web-prod-01"
    assert rec["meta"]["service"] == "nginx"
    assert rec["meta"]["agent_version"] == "0.2.0"


def test_record_bytes_is_attached_at_finalize():
    rec = T.new_record("2026-01-01T10:00:00Z ERROR boom", "/var/log/a.log",
                       "0.2.0", "h")
    rec = T.finalize_record(rec)
    assert rec["_bytes"] > 0
