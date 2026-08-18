"""logsentry.yml: loading, ${ENV} expansion, and the add/remove text surgery.

The surgery tests are the important ones. That file holds every API key on the
server, and `add-project` is the only thing that writes to it - so it has to be
provably non-destructive against a file that has comments, CRLF line endings and
trailing content, which is what a real hand-edited config looks like.
"""
import os

import pytest
import yaml

import logsentry_agent as A


HANDWRITTEN = (
    "# my server\r\n"
    "server_url: http://localhost:8000\r\n"
    "hostname: web-test-01\r\n"
    "state_file: {state}\r\n"
    "buffer_dir: {buffer}\r\n"
    "\r\n"
    "defaults:\r\n"
    "  metrics: true\r\n"
    "\r\n"
    "projects:\r\n"
    "  # the first one, do not touch\r\n"
    "  - name: Alpha\r\n"
    "    api_key: ls_dev_aaaa1111\r\n"
    "    log_paths:\r\n"
    "      - {alpha}\r\n"
    "\r\n"
    "# trailing comment that must survive\r\n"
)


def _posix(path):
    return str(path).replace("\\", "/")


@pytest.fixture
def config(tmp_path):
    alpha = tmp_path / "alpha.log"
    alpha.write_text("")
    (tmp_path / "beta.log").write_text("")
    path = tmp_path / "logsentry.yml"
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(HANDWRITTEN.format(state=_posix(tmp_path / "state.yml"),
                                   buffer=_posix(tmp_path / "buffer"),
                                   alpha=_posix(alpha)))
    return str(path)


def _entry(tmp_path, name, slug, key, **extra):
    entry = {"name": name, "slug": slug, "api_key": key, "enabled": True,
             "metrics": True, "log_paths": [_posix(tmp_path / "beta.log")]}
    entry.update(extra)
    return entry


def test_loads_a_handwritten_file(config):
    cfg = A.load_config(config)
    assert [p["slug"] for p in cfg["projects"]] == ["alpha"]
    assert cfg["projects"][0]["metrics"] is True
    assert cfg["projects"][0]["sources"][0]["format"] == "text"


def test_append_keeps_comments_crlf_and_other_projects(config, tmp_path):
    before = open(config, encoding="utf-8", newline="").read()
    ok, backup = A.append_project(config, _entry(tmp_path, "Beta", "beta", "ls_dev_bbbb"))
    assert ok
    after = open(config, encoding="utf-8", newline="").read()

    assert "# the first one, do not touch" in after
    assert "# trailing comment that must survive" in after
    assert "ls_dev_aaaa1111" in after
    assert "\r\n" in after, "line ending style was changed"
    assert before.split("projects:")[0] == after.split("projects:")[0], "header changed"
    assert os.path.isfile(backup)
    assert [p["slug"] for p in A.load_config(config)["projects"]] == ["alpha", "beta"]


def test_append_is_repeatable(config, tmp_path):
    A.append_project(config, _entry(tmp_path, "Beta", "beta", "ls_dev_bbbb"))
    A.append_project(config, _entry(tmp_path, "Gamma", "gamma", "ls_dev_cccc",
                                    metrics=False))
    cfg = A.load_config(config)
    assert [p["slug"] for p in cfg["projects"]] == ["alpha", "beta", "gamma"]
    assert cfg["projects"][2]["metrics"] is False


def test_append_into_an_empty_projects_list(tmp_path):
    path = tmp_path / "logsentry.yml"
    (tmp_path / "beta.log").write_text("")
    path.write_text("server_url: http://x:8000\nstate_file: %s\nbuffer_dir: %s\n"
                    "projects: []\n" % (_posix(tmp_path / "s.yml"),
                                        _posix(tmp_path / "b")),
                    encoding="utf-8")
    ok, _ = A.append_project(str(path), _entry(tmp_path, "Only", "only", "ls_dev_1"))
    assert ok
    assert [p["slug"] for p in A.load_config(str(path))["projects"]] == ["only"]


def test_remove_takes_only_the_named_project(config, tmp_path):
    A.append_project(config, _entry(tmp_path, "Beta", "beta", "ls_dev_bbbb"))
    A.append_project(config, _entry(tmp_path, "Gamma", "gamma", "ls_dev_cccc"))

    start, end, block = A.remove_project_block(config, "beta", dry_run=True)
    assert "ls_dev_bbbb" in "\n".join(block)
    assert [p["slug"] for p in A.load_config(config)["projects"]] == \
        ["alpha", "beta", "gamma"], "dry run must not change anything"

    A.remove_project_block(config, "beta", dry_run=False)
    assert [p["slug"] for p in A.load_config(config)["projects"]] == ["alpha", "gamma"]
    assert "# the first one, do not touch" in open(config, encoding="utf-8").read()


def test_remove_refuses_an_unknown_slug(config):
    with pytest.raises(A.ConfigError):
        A.remove_project_block(config, "nope", dry_run=True)


def test_disable_and_enable(config, tmp_path):
    A.append_project(config, _entry(tmp_path, "Beta", "beta", "ls_dev_bbbb"))
    A.set_project_flag(config, "beta", "enabled", False)
    cfg = A.load_config(config)
    assert cfg["projects"][1]["enabled"] is False
    assert cfg["projects"][0]["enabled"] is True

    A.set_project_flag(config, "beta", "enabled", True)
    assert A.load_config(config)["projects"][1]["enabled"] is True


def test_env_expansion(config, monkeypatch, tmp_path):
    monkeypatch.setenv("TEST_KEY", "ls_dev_fromenv")
    A.append_project(config, _entry(tmp_path, "Env", "env", "${TEST_KEY}"))
    assert A.load_config(config)["projects"][1]["api_key"] == "ls_dev_fromenv"


def test_unresolved_env_is_an_error_not_a_literal(config, monkeypatch, tmp_path):
    """Passing "${VAR}" through would POST a nonsense key and 401 confusingly."""
    monkeypatch.delenv("TEST_KEY", raising=False)
    A.append_project(config, _entry(tmp_path, "Env", "env", "${TEST_KEY}"))
    with pytest.raises(A.ConfigError) as exc:
        A.load_config(config)
    assert "TEST_KEY" in str(exc.value)


def test_env_default_form(config, monkeypatch, tmp_path):
    monkeypatch.delenv("TEST_KEY", raising=False)
    A.append_project(config, _entry(tmp_path, "Env", "env", "${TEST_KEY:-ls_dev_fallback}"))
    assert A.load_config(config)["projects"][1]["api_key"] == "ls_dev_fallback"


def test_append_refuses_rather_than_altering_an_existing_project(config, tmp_path):
    """The last line of defence: if the result would change a project we did not
    mean to touch, the write is abandoned and the original is left byte-identical."""
    before = open(config, encoding="utf-8", newline="").read()
    ok, backup = A.append_project(config, _entry(tmp_path, "Alpha", "alpha",
                                                 "ls_dev_dup"))
    assert ok is False
    assert backup is None
    assert open(config, encoding="utf-8", newline="").read() == before
    assert not os.path.exists(config + ".tmp")


def test_duplicate_slug_is_rejected_at_load(tmp_path):
    path = tmp_path / "logsentry.yml"
    (tmp_path / "a.log").write_text("")
    path.write_text(
        "server_url: http://x:8000\n"
        "state_file: %s\nbuffer_dir: %s\n"
        "projects:\n"
        "  - name: Same Name\n    api_key: ls_dev_1\n    log_paths: [%s]\n"
        "  - name: Same Name\n    api_key: ls_dev_2\n    log_paths: [%s]\n"
        % (_posix(tmp_path / "s.yml"), _posix(tmp_path / "b"),
           _posix(tmp_path / "a.log"), _posix(tmp_path / "a.log")),
        encoding="utf-8")
    with pytest.raises(A.ConfigError) as exc:
        A.load_config(str(path))
    assert "slug" in str(exc.value)


def test_api_key_file(config, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("ls_dev_fromfile\n")
    A.append_project(config, {"name": "Sec", "slug": "sec",
                              "api_key_file": _posix(secret), "enabled": True,
                              "log_paths": [_posix(tmp_path / "beta.log")]})
    assert A.load_config(config)["projects"][1]["api_key"] == "ls_dev_fromfile"


def test_both_key_forms_is_an_error(config, tmp_path):
    A.append_project(config, {"name": "Sec", "slug": "sec", "api_key": "ls_dev_x",
                              "api_key_file": "/nope", "enabled": True,
                              "log_paths": [_posix(tmp_path / "beta.log")]})
    with pytest.raises(A.ConfigError):
        A.load_config(config)


def test_state_roundtrip_and_key_change_invalidation(tmp_path):
    state_path = str(tmp_path / "state.yml")
    state = A.load_state(state_path, "host-a")
    proj = {"slug": "p", "name": "P", "api_key": "ls_dev_one"}
    entry = A.state_for_project(state, proj)
    entry["server_id"] = "srv-1"
    entry["files"] = {"/var/log/a.log": {"offset": 42, "last_seen": 1}}
    A.save_state(state_path, state, [])

    # Same key -> everything survives.
    again = A.load_state(state_path, "host-a")
    kept = A.state_for_project(again, proj)
    assert kept["server_id"] == "srv-1"
    assert kept["files"]["/var/log/a.log"]["offset"] == 42

    # Different key on the same slug -> the whole entry is discarded.
    swapped = A.state_for_project(again, {"slug": "p", "name": "P",
                                          "api_key": "ls_dev_two"})
    assert "server_id" not in swapped
    assert swapped["files"] == {}


def test_moving_the_state_file_to_another_host_drops_server_ids(tmp_path):
    """The specific failure this rule exists to prevent: host B posting as host A."""
    state_path = str(tmp_path / "state.yml")
    state = A.load_state(state_path, "host-a")
    state["projects"]["p"] = {"server_id": "srv-a", "project_id": "prj",
                              "files": {"/var/log/a.log": {"offset": 99, "last_seen": 1}}}
    A.save_state(state_path, state, [])

    moved = A.load_state(state_path, "host-b")
    assert "server_id" not in moved["projects"]["p"]
    assert "project_id" not in moved["projects"]["p"]
    assert moved["projects"]["p"]["files"]["/var/log/a.log"]["offset"] == 99, \
        "offsets are per-path and must survive the move"


def test_corrupt_state_is_quarantined_not_fatal(tmp_path):
    state_path = tmp_path / "state.yml"
    state_path.write_text("{{{ not yaml at all\n:::")
    state = A.load_state(str(state_path), "host-a")
    assert state["projects"] == {}
    assert any(p.name.startswith("state.yml.corrupt-") for p in tmp_path.iterdir())


def test_state_from_the_future_refuses_to_start(tmp_path):
    state_path = tmp_path / "state.yml"
    yaml.safe_dump({"version": A.STATE_VERSION + 1, "projects": {}},
                   open(state_path, "w", encoding="utf-8"))
    with pytest.raises(A.StateVersionError):
        A.load_state(str(state_path), "host-a")


def test_saved_last_seen_is_wall_clock_and_survives_gc(tmp_path):
    """Regression: last_seen was once written from time.monotonic().

    A monotonic value (seconds since boot) reads as ~1970 to gc_state, which then
    forgot every file's offset on the next start and re-read every log file from
    the top. The failure is silent and only shows up as duplicate lines.
    """
    import time as _time

    state_path = str(tmp_path / "state.yml")
    state = A.load_state(state_path, "host-a")
    proj = {
        "slug": "p", "name": "P", "api_key": "ls_dev_one",
        "sources": [{
            "pattern": "/var/log/a.log",
            # a plausible mid-run file state, carrying a MONOTONIC last_seen
            "files": {"/var/log/a.log": {"offset": 4242, "inode": 1, "ctime": 2.0,
                                         "head": "ab", "last_seen": _time.monotonic()}},
        }],
    }
    A.save_state(state_path, state, [proj])

    written = A.load_state(state_path, "host-a")
    stamped = written["projects"]["p"]["files"]["/var/log/a.log"]["last_seen"]
    assert stamped > _time.time() - 60, "last_seen is not wall-clock"

    A.gc_state(written, ttl_days=14)
    assert written["projects"]["p"]["files"]["/var/log/a.log"]["offset"] == 4242, \
        "gc_state discarded a file we are actively watching"


def test_state_gc_forgets_long_gone_files(tmp_path):
    state = {"projects": {"p": {"files": {
        "/fresh.log": {"offset": 1, "last_seen": __import__("time").time()},
        "/ancient.log": {"offset": 1, "last_seen": 1.0},
    }}}}
    A.gc_state(state, ttl_days=14)
    assert "/fresh.log" in state["projects"]["p"]["files"]
    assert "/ancient.log" not in state["projects"]["p"]["files"]


def test_hostname_precedence(monkeypatch):
    cfg = {"hostname": "from-file", "host_root": None}
    assert A.resolve_hostname(cfg, "from-flag") == "from-flag"
    monkeypatch.setenv("LOGSENTRY_HOSTNAME", "from-env")
    assert A.resolve_hostname(cfg) == "from-env"
    monkeypatch.delenv("LOGSENTRY_HOSTNAME")
    assert A.resolve_hostname(cfg) == "from-file"
