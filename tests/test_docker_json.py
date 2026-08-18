"""The docker json-file driver: envelope unwrapping and split-line reassembly.

The reassembly is the reason this file exists. Docker splits any log line longer
than 16 KiB across several JSON objects, and only the last fragment's "log" ends
with a newline. Get it wrong and every large stack trace in a dashboard arrives as
three unreadable pieces.
"""
import json
import time

import logsentry_agent as A
import logsentry_tail as T


def _ctx():
    return {"agent_version": "0.2.0", "host": "web-test-01",
            "tuning": dict(A.TUNING_DEFAULTS), "host_root": None}


def _source(path, **extra):
    source = {"pattern": str(path), "format": "docker-json", "service": None,
              "stderr_level": None, "exclude": [], "files": {},
              "resolved_service": {}, "truncated": False}
    source.update(extra)
    return source


def _write(path, objects):
    with open(path, "w", encoding="utf-8") as f:
        for obj in objects:
            f.write(json.dumps(obj) + "\n")


def _drain(path, source, ctx=None):
    ctx = ctx or _ctx()
    state = T.new_file_state(0)
    pending = []
    T.drain_file(str(path), str(path), state, source, pending, time.monotonic(), ctx)
    T.close_open_record(str(path), state, source, pending, ctx)
    return pending


def test_envelope_is_unwrapped(tmp_path):
    log = tmp_path / "abc-json.log"
    _write(log, [{"log": "2026-01-01T12:00:00Z ERROR boom\n", "stream": "stderr",
                  "time": "2026-01-01T12:00:00.123456789Z"}])
    records = _drain(log, _source(log))
    assert len(records) == 1
    assert records[0]["message"] == "boom"
    assert records[0]["level"] == "ERROR"
    assert records[0]["meta"]["stream"] == "stderr"


def test_raw_is_the_log_line_not_the_json_envelope(tmp_path):
    """The backend re-parses `raw` when a field is None. Handing it JSON ruins that."""
    log = tmp_path / "abc-json.log"
    _write(log, [{"log": "plain message with no level\n", "stream": "stdout",
                  "time": "2026-01-01T12:00:00.000000000Z"}])
    records = _drain(log, _source(log))
    assert records[0]["raw"] == "plain message with no level"
    assert not records[0]["raw"].startswith("{")


def test_a_split_line_is_rejoined_into_one_record(tmp_path):
    log = tmp_path / "abc-json.log"
    line = "2026-01-01T12:00:01Z INFO " + "X" * 20000
    _write(log, [
        {"log": line[:16000], "stream": "stdout", "time": "2026-01-01T12:00:01.0Z"},
        {"log": line[16000:] + "\n", "stream": "stdout", "time": "2026-01-01T12:00:01.0Z"},
    ])
    records = _drain(log, _source(log))
    assert len(records) == 1, "the fragments were not rejoined"
    assert records[0]["message"].startswith("X")
    # Truncated to max_field_chars on the way out, which is expected and separate.
    assert len(records[0]["raw"]) == A.TUNING_DEFAULTS["max_field_chars"]


def test_timestamp_falls_back_to_the_envelope(tmp_path):
    log = tmp_path / "abc-json.log"
    _write(log, [{"log": "no timestamp in this line\n", "stream": "stdout",
                  "time": "2026-01-01T12:00:02.123456789Z"}])
    records = _drain(log, _source(log))
    assert records[0]["ts"] == "2026-01-01T12:00:02.123456+00:00"


def test_stderr_does_not_become_error_by_default(tmp_path):
    """Python logging, uvicorn, nginx and most Go apps write everything to stderr.

    Defaulting stderr -> ERROR would fabricate Issues at scale.
    """
    log = tmp_path / "abc-json.log"
    _write(log, [{"log": "just an informational line\n", "stream": "stderr",
                  "time": "2026-01-01T12:00:03.000000000Z"}])
    assert _drain(log, _source(log))[0]["level"] is None


def test_stderr_level_when_explicitly_opted_in(tmp_path):
    log = tmp_path / "abc-json.log"
    _write(log, [{"log": "just an informational line\n", "stream": "stderr",
                  "time": "2026-01-01T12:00:03.000000000Z"}])
    records = _drain(log, _source(log, stderr_level="ERROR"))
    assert records[0]["level"] == "ERROR"


def test_a_level_in_the_line_always_wins_over_the_stream_hint(tmp_path):
    log = tmp_path / "abc-json.log"
    _write(log, [{"log": "INFO deliberately on stderr\n", "stream": "stderr",
                  "time": "2026-01-01T12:00:03.000000000Z"}])
    assert _drain(log, _source(log, stderr_level="ERROR"))[0]["level"] == "INFO"


def test_a_non_json_file_degrades_to_plain_text_instead_of_dying(tmp_path):
    """Docker's `local` driver is protobuf-framed and is a default on some distros."""
    log = tmp_path / "abc-json.log"
    log.write_text("2026-01-01T12:00:00Z ERROR not json at all\n")
    records = _drain(log, _source(log))
    assert len(records) == 1
    assert records[0]["message"] == "not json at all"


def test_service_template_expands_the_container_id(tmp_path):
    container = "a" * 64
    d = tmp_path / container
    d.mkdir()
    log = d / ("%s-json.log" % container)
    _write(log, [{"log": "hello\n", "stream": "stdout",
                  "time": "2026-01-01T12:00:00.0Z"}])
    source = _source(log, service="docker:{container_id}")
    source["resolved_service"][str(log)] = A._render_service(
        "docker:{container_id}", str(log))
    records = _drain(log, source)
    assert records[0]["meta"]["service"] == "docker:" + "a" * 12


def test_stack_traces_still_join_after_unwrapping(tmp_path):
    """docker-json is a transport; the normal multi-line rules run on top of it."""
    log = tmp_path / "abc-json.log"
    _write(log, [
        {"log": "2026-01-01T12:00:00Z ERROR boom\n", "stream": "stderr",
         "time": "2026-01-01T12:00:00.0Z"},
        {"log": "    at Foo.bar (/app/x.js:1:1)\n", "stream": "stderr",
         "time": "2026-01-01T12:00:00.0Z"},
        {"log": "    at Baz.qux (/app/y.js:2:2)\n", "stream": "stderr",
         "time": "2026-01-01T12:00:00.0Z"},
    ])
    records = _drain(log, _source(log))
    assert len(records) == 1
    assert "Foo.bar" in records[0]["stack_trace"]
    assert "Baz.qux" in records[0]["stack_trace"]
