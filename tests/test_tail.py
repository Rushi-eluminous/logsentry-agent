"""Tailing: offsets, multi-line joining, the three rotation modes, globs.

Losing lines here is silent, which is why rotation gets one test per mechanism
rather than one test for "rotation".
"""
import os
import time

import logsentry_agent as A
import logsentry_tail as T


def _ctx(host="web-test-01"):
    return {"agent_version": "0.2.0", "host": host,
            "tuning": dict(A.TUNING_DEFAULTS), "host_root": None}


def _source(path, **extra):
    source = {"pattern": str(path), "format": "text", "service": None,
              "stderr_level": None, "exclude": [], "files": {},
              "resolved_service": {}, "truncated": False}
    source.update(extra)
    return source


def _drain(path, state, source, ctx=None):
    ctx = ctx or _ctx()
    pending = []
    T.drain_file(str(path), str(path), state, source, pending, time.monotonic(), ctx)
    T.close_open_record(str(path), state, source, pending, ctx)
    return pending


def test_stack_frames_are_folded_into_one_record(tmp_path):
    log = tmp_path / "app.log"
    log.write_text(
        "2026-01-01T10:00:00Z INFO started\n"
        "2026-01-01T10:00:01Z ERROR boom\n"
        "    at Foo.bar (/app/x.js:1:1)\n"
        "    at Baz.qux (/app/y.js:2:2)\n"
        "2026-01-01T10:00:02Z INFO done\n")
    records = _drain(log, T.new_file_state(0), _source(log))
    assert [r["message"] for r in records] == ["started", "boom", "done"]
    assert "Foo.bar" in records[1]["stack_trace"]
    assert "Baz.qux" in records[1]["stack_trace"]


def test_offsets_advance_so_a_second_poll_sends_nothing(tmp_path):
    log = tmp_path / "app.log"
    log.write_text("2026-01-01T10:00:00Z INFO one\n")
    state = T.new_file_state(0)
    assert len(_drain(log, state, _source(log))) == 1
    assert _drain(log, state, _source(log)) == []


def test_a_half_written_line_is_not_consumed_until_it_is_finished(tmp_path):
    log = tmp_path / "app.log"
    with open(log, "w") as f:
        f.write("2026-01-01T10:00:00Z INFO complete\n")
        f.write("2026-01-01T10:00:01Z INFO half")      # no newline yet
    state = T.new_file_state(0)
    records = _drain(log, state, _source(log))
    assert [r["message"] for r in records] == ["complete"]

    with open(log, "a") as f:
        f.write(" written\n")
    records = _drain(log, state, _source(log))
    assert [r["message"] for r in records] == ["half written"]


def test_rotation_by_truncate(tmp_path):
    log = tmp_path / "app.log"
    log.write_text("2026-01-01T10:00:00Z INFO before\n" * 5)
    state = T.new_file_state(0)
    _drain(log, state, _source(log))
    assert state["offset"] > 0

    log.write_text("2026-01-01T11:00:00Z INFO after\n")     # truncate + rewrite
    records = _drain(log, state, _source(log))
    assert [r["message"] for r in records] == ["after"]


def test_rotation_by_rename_and_create(tmp_path):
    log = tmp_path / "app.log"
    log.write_text("2026-01-01T10:00:00Z INFO before\n")
    state = T.new_file_state(0)
    _drain(log, state, _source(log))

    os.replace(str(log), str(tmp_path / "app.log.1"))
    time.sleep(0.01)
    log.write_text("2026-01-01T11:00:00Z INFO fresh file\n")
    records = _drain(log, state, _source(log))
    assert [r["message"] for r in records] == ["fresh file"]


def test_rotation_by_copytruncate_even_when_the_file_grew_back(tmp_path):
    """The nastiest case: same inode, same ctime, size already back past our offset.

    Only the head-signature check catches this one.
    """
    log = tmp_path / "app.log"
    log.write_text("2026-01-01T10:00:00Z INFO aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n" * 4)
    state = T.new_file_state(0)
    _drain(log, state, _source(log))
    old_offset = state["offset"]

    with open(log, "r+") as f:            # copytruncate: truncate in place, same inode
        f.truncate(0)
    log.write_text("2026-01-01T11:00:00Z INFO bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\n" * 6)
    assert os.path.getsize(log) > old_offset, "the test needs the file to have grown back"

    records = _drain(log, state, _source(log))
    assert len(records) == 6
    assert all("bbbb" in r["message"] for r in records)


def test_a_missing_file_is_not_fatal(tmp_path):
    missing = tmp_path / "not-there.log"
    assert _drain(missing, T.new_file_state(0), _source(missing)) == []


def test_globs_skip_rotated_and_compressed_files(tmp_path):
    for name in ("a.log", "b.log", "c.log.1", "d.log.gz", "e.log.old"):
        (tmp_path / name).write_text("x\n")
    matched, truncated = T.expand_pattern(
        str(tmp_path / "*").replace("\\", "/"), None, A.DEFAULT_EXCLUDES, 200, None)
    assert sorted(os.path.basename(m) for m in matched) == ["a.log", "b.log"]
    assert truncated is False


def test_glob_cap_keeps_the_newest(tmp_path):
    for i in range(6):
        p = tmp_path / ("f%d.log" % i)
        p.write_text("x\n")
        os.utime(p, (1000 + i, 1000 + i))
    matched, truncated = T.expand_pattern(
        str(tmp_path / "*.log").replace("\\", "/"), None, [], 3, None)
    assert truncated is True
    assert sorted(os.path.basename(m) for m in matched) == ["f3.log", "f4.log", "f5.log"]


def test_a_non_glob_pattern_is_a_one_element_expansion(tmp_path):
    log = tmp_path / "app.log"
    log.write_text("")
    matched, _ = T.expand_pattern(str(log), None, A.DEFAULT_EXCLUDES, 200, None)
    assert matched == [str(log)]


def test_initial_offset_starts_big_files_at_the_end(tmp_path):
    small = tmp_path / "small.log"
    small.write_text("x\n" * 10)
    assert T.initial_offset(str(small), False, 1024 * 1024) == 0

    big = tmp_path / "big.log"
    big.write_text("x" * 5000)
    assert T.initial_offset(str(big), False, 1024) == 5000
    assert T.initial_offset(str(big), True, 1024) == 0, "--from-start must override"


def test_host_root_is_applied_once_and_never_twice(monkeypatch):
    monkeypatch.setattr(os, "name", "posix")
    assert T.resolve_path("/var/log/a.log", "/hostfs") == "/hostfs/var/log/a.log"
    assert T.resolve_path("/hostfs/var/log/a.log", "/hostfs") == "/hostfs/var/log/a.log"
    assert T.resolve_path("/var/log/a.log", "/hostfs/") == "/hostfs/var/log/a.log"
    assert T.resolve_path("/var/log/a.log", None) == "/var/log/a.log"
