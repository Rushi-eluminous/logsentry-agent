#!/usr/bin/env python3
"""
LogSentry agent - ONE agent per server, shipping logs for MANY projects.

    logsentry_tail.py   parsing + tailing        (no local imports)
    logsentry_ship.py   http + buffer + backoff  (imports tail)
    logsentry_agent.py  <- you are here          (imports tail + ship)

Two files on disk, and only two:

    logsentry.yml         YOURS. Every project, its API key and its log paths.
                          `run` NEVER writes to it. Only `add-project` and `remove`
                          touch it, and both back it up and refuse to save a file
                          that no longer parses.
    logsentry.state.yml   OURS. Byte offsets, rotation fingerprints and the
                          server_id handed back by the backend, for every project.
                          Delete it and the agent re-registers and re-reads; you
                          never need to edit it.

The one command you need:

    sudo ./install.sh      installs if absent, otherwise skips straight to
                           "add another project". Safe to run any number of times.

See PROD_README.md for every other command.

Python 3.9+. Runs natively on Linux, Windows and macOS, and in Docker.
No root and no Administrator needed, as long as the user can read the log files.
"""

import hashlib
import json
import os
import platform
import re
import shutil
import signal
import socket
import sys
import time
from datetime import datetime, timezone

import click
import httpx
import yaml

import logsentry_ship as ship
import logsentry_tail as tail
from logsentry_tail import (ARROW, BAD, DOT, OK, AuthError, ConfigError,
                            StateVersionError, log_info, log_warn, say)

AGENT_VERSION = "0.2.0"
STATE_VERSION = 1

DEFAULT_CONFIG_NAME = "logsentry.yml"
SYSTEM_CONFIG = "/etc/logsentry/logsentry.yml"

# Exit codes. `check` and `run` share them so one cron probe understands both.
EXIT_OK = 0
EXIT_WARN = 1
EXIT_FAIL = 2
EXIT_CONFIG = 3
EXIT_ALL_DEAD = 78          # EX_CONFIG - every project is deactivated

TUNING_DEFAULTS = {
    "batch_max_lines": 50,
    "batch_max_seconds": 2.0,
    "max_batch_bytes": 6 * 1024 * 1024,
    "metrics_interval": 10.0,
    "poll_interval": 0.25,
    "multiline_idle": 1.0,
    "glob_rescan_interval": 15.0,
    "glob_max_files": 200,
    "max_files_per_project": 500,
    "buffer_max_lines": 5000,
    "buffer_chunk": 200,
    "backoff_start": 2.0,
    "backoff_max": 60.0,
    "http_timeout": 15.0,
    "http_connect_timeout": 5.0,
    "max_field_chars": 8000,
    "start_from_zero_max_bytes": 2 * 1024 * 1024,
    "state_ttl_days": 14,
}

DEFAULT_EXCLUDES = ["*.gz", "*.zip", "*.bz2", "*.[0-9]", "*.old"]

VALID_FORMATS = ("text", "docker-json")

# How often a deactivated project re-announces itself, so a dead key cannot be
# scrolled off the top of `journalctl -f` and forgotten.
DEAD_NAG_SECONDS = 300


# ---------------------------------------------------------------------------
# Config: discovery, loading, ${ENV} expansion, validation
# ---------------------------------------------------------------------------

def script_dir():
    return os.path.dirname(os.path.abspath(__file__))


def find_config(explicit=None):
    """--config > $LOGSENTRY_CONFIG > ./logsentry.yml > /etc/logsentry > next to the script."""
    if explicit:
        return os.path.abspath(explicit)
    env = os.environ.get("LOGSENTRY_CONFIG")
    if env:
        return os.path.abspath(env)
    for candidate in (os.path.join(os.getcwd(), DEFAULT_CONFIG_NAME),
                      SYSTEM_CONFIG,
                      os.path.join(script_dir(), DEFAULT_CONFIG_NAME)):
        if os.path.isfile(candidate):
            return candidate
    return SYSTEM_CONFIG if os.name != "nt" else os.path.join(script_dir(),
                                                              DEFAULT_CONFIG_NAME)


ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def expand_env(value, where):
    """${VAR} and ${VAR:-default} in a config string.

    An unresolved variable is a hard error, never passed through. Letting the literal
    "${PAYMENTS_KEY}" reach the backend would just 401 with a confusing message.
    """
    if not isinstance(value, str):
        return value

    def sub(m):
        name, default = m.group(1), m.group(2)
        got = os.environ.get(name)
        if got:
            return got
        if default is not None:
            return default
        raise ConfigError(
            "%s references ${%s} but that environment variable is not set.\n"
            "    Either export it, use ${%s:-default}, or put the value in the file."
            % (where, name, name))

    return ENV_RE.sub(sub, value)


def slugify(name):
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return slug or "project"


def read_raw_config(path):
    if not os.path.isfile(path):
        raise ConfigError(
            "No config at %s\n"
            "    Run:  logsentry init --server-url http://your-backend:8000\n"
            "    (or:  sudo ./install.sh  which does that for you)" % path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    except yaml.YAMLError as exc:
        raise ConfigError("%s is not valid YAML:\n    %s" % (path, exc))
    if not isinstance(cfg, dict):
        raise ConfigError("%s must be a YAML mapping at the top level" % path)
    return cfg


def load_config(path):
    """Read, expand and validate logsentry.yml. Raises ConfigError with a fixable message."""
    cfg = read_raw_config(path)

    tuning = dict(TUNING_DEFAULTS)
    for key, value in (cfg.get("tuning") or {}).items():
        if key not in TUNING_DEFAULTS:
            log_warn("unknown tuning key '%s' in %s - ignoring" % (key, path))
            continue
        tuning[key] = type(TUNING_DEFAULTS[key])(value)

    defaults = cfg.get("defaults") or {}
    global_url = cfg.get("server_url")
    host_root = os.environ.get("LOGSENTRY_HOST_ROOT") or cfg.get("host_root")

    if host_root and os.name == "nt":
        raise ConfigError(
            "host_root is set but this is Windows. It only means anything when the "
            "agent runs in a container with the host filesystem bind-mounted. Remove it.")
    if host_root and not os.path.isdir(host_root):
        raise ConfigError(
            "host_root is %s but that directory does not exist.\n"
            "    Is it mounted?  -v /var/log:%s/var/log:ro" % (host_root, host_root))

    raw_projects = cfg.get("projects") or []
    if not isinstance(raw_projects, list) or not raw_projects:
        raise ConfigError(
            "%s has no projects yet.\n"
            "    Run:  logsentry add-project" % path)

    projects = []
    seen_slugs = {}
    for i, entry in enumerate(raw_projects):
        if not isinstance(entry, dict):
            raise ConfigError("projects[%d] in %s must be a mapping" % (i, path))
        projects.append(_build_project_config(entry, i, defaults, global_url,
                                              seen_slugs, path))

    return {
        "path": path,
        "server_url": global_url,
        "hostname": cfg.get("hostname"),
        "host_root": host_root,
        "state_file": cfg.get("state_file") or _default_state_file(path),
        "buffer_dir": cfg.get("buffer_dir") or _default_buffer_dir(path),
        "tuning": tuning,
        "defaults": defaults,
        "projects": projects,
    }


def _default_state_file(config_path):
    if os.path.dirname(config_path) == "/etc/logsentry":
        return "/var/lib/logsentry/logsentry.state.yml"
    return os.path.join(os.path.dirname(config_path) or ".", "logsentry.state.yml")


def _default_buffer_dir(config_path):
    if os.path.dirname(config_path) == "/etc/logsentry":
        return "/var/lib/logsentry/buffer"
    return os.path.join(os.path.dirname(config_path) or ".", "buffer")


def _build_project_config(entry, index, defaults, global_url, seen_slugs, path):
    name = entry.get("name") or entry.get("slug") or "project-%d" % (index + 1)
    slug = entry.get("slug") or slugify(name)
    where = "projects[%d] (%s)" % (index, name)

    if slug in seen_slugs:
        raise ConfigError(
            "two projects both derive the slug '%s' (%s and %s).\n"
            "    Set an explicit `slug:` on one of them." % (slug, seen_slugs[slug], name))
    seen_slugs[slug] = name

    has_key = bool(entry.get("api_key"))
    has_file = bool(entry.get("api_key_file"))
    if has_key == has_file:
        raise ConfigError("%s must set exactly one of `api_key` or `api_key_file`" % where)

    if has_file:
        key_file = expand_env(str(entry["api_key_file"]), where)
        try:
            with open(key_file, "r", encoding="utf-8") as f:
                api_key = f.read().strip()
        except (IOError, OSError) as exc:
            raise ConfigError("%s: cannot read api_key_file %s (%s)" % (where, key_file, exc))
        if not api_key:
            raise ConfigError("%s: api_key_file %s is empty" % (where, key_file))
    else:
        api_key = expand_env(str(entry["api_key"]), where).strip()

    server_url = entry.get("server_url") or global_url
    if not server_url:
        raise ConfigError(
            "%s has no server_url, and there is no top-level server_url in %s" % (where, path))

    raw_paths = entry.get("log_paths") or []
    if not isinstance(raw_paths, list) or not raw_paths:
        raise ConfigError("%s has no log_paths" % where)

    base_excludes = list(defaults.get("exclude") or DEFAULT_EXCLUDES)
    base_format = defaults.get("format", "text")

    sources = []
    for j, item in enumerate(raw_paths):
        if isinstance(item, str):
            item = {"path": item}
        if not isinstance(item, dict) or not item.get("path"):
            raise ConfigError("%s log_paths[%d] must be a path string or a mapping "
                              "with a `path:` key" % (where, j))
        fmt = item.get("format", base_format)
        if fmt not in VALID_FORMATS:
            raise ConfigError("%s log_paths[%d] has format '%s'; valid values are %s"
                              % (where, j, fmt, " / ".join(VALID_FORMATS)))
        pattern = expand_env(str(item["path"]), where).strip()
        sources.append({
            "pattern": pattern,
            "format": fmt,
            "service": item.get("service"),
            "stderr_level": item.get("stderr_level"),
            "exclude": base_excludes + list(item.get("exclude") or []),
            "files": {},
            "resolved_service": {},
            "truncated": False,
        })

    metrics = entry.get("metrics", defaults.get("metrics", True))

    return {
        "slug": slug,
        "name": name,
        "api_key": api_key,
        "server_url": server_url.rstrip("/"),
        "enabled": bool(entry.get("enabled", True)),
        "metrics": bool(metrics),
        "sources": sources,
    }


def key_fingerprint(api_key):
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:8]


def key_prefix(api_key):
    return (api_key[:12] + u"…") if len(api_key) > 12 else api_key


# ---------------------------------------------------------------------------
# Identity: hostname and OS string
# ---------------------------------------------------------------------------

CONTAINER_ID_RE = re.compile(r"^[0-9a-f]{12}$")


def resolve_hostname(cfg, override=None):
    """How this machine identifies itself to the backend.

    One Server row exists per (project, hostname), so this value is the difference
    between "web-prod-01 is shipping" and a fresh junk row after every restart.

    Env before config file on purpose: a containerised install sets LOGSENTRY_HOSTNAME
    in compose without having to edit a config that is meant to stay portable between
    machines.
    """
    for candidate in (override,
                      os.environ.get("LOGSENTRY_HOSTNAME"),
                      cfg.get("hostname")):
        if candidate:
            return str(candidate).strip()

    host_root = cfg.get("host_root")
    if host_root:
        try:
            with open(os.path.join(host_root, "etc", "hostname"), "r",
                      encoding="utf-8") as f:
                found = f.readline().strip()
            if found:
                return found
        except (IOError, OSError):
            pass

    guess = socket.gethostname()
    if CONTAINER_ID_RE.match(guess) and os.path.exists("/.dockerenv"):
        raise ConfigError(
            "this looks like a container and the hostname is '%s' - a container id.\n"
            "    Shipping under that name creates a brand new Server row on every\n"
            "    restart, and your dashboard fills up with dead hosts.\n"
            "    Fix:  set LOGSENTRY_HOSTNAME=<the real host name> in your compose\n"
            "          file or .env, or `hostname:` in logsentry.yml." % guess)
    return guess


def os_string():
    return "%s %s" % (platform.system(), platform.release())


# ---------------------------------------------------------------------------
# State file - agent-owned, one for the whole server
# ---------------------------------------------------------------------------

def load_state(path, hostname):
    """Read logsentry.state.yml, applying every invalidation rule.

    The rules are what make "copy logsentry.yml to a new server and it just works"
    true, and what stop a copied state file from making host B post into host A's
    Server row.
    """
    if not os.path.isfile(path):
        return {"version": STATE_VERSION, "hostname": hostname, "projects": {}}

    try:
        with open(path, "r", encoding="utf-8") as f:
            state = yaml.safe_load(f) or {}
    except (IOError, OSError, yaml.YAMLError) as exc:
        corrupt = "%s.corrupt-%d" % (path, int(time.time()))
        log_warn("state file %s is unreadable (%s)" % (path, exc))
        log_warn("moving it to %s and starting fresh - offsets are lost, so some" % corrupt)
        log_warn("lines may be re-sent. Nothing else is affected.")
        try:
            os.replace(path, corrupt)
        except OSError:
            pass
        return {"version": STATE_VERSION, "hostname": hostname, "projects": {}}

    version = state.get("version")
    if version is not None and version > STATE_VERSION:
        raise StateVersionError(
            "%s was written by agent state version %s, but this agent only understands "
            "%s.\n    Upgrade the agent, or delete the state file to start fresh."
            % (path, version, STATE_VERSION))

    state.setdefault("projects", {})

    previous = state.get("hostname")
    if previous and previous != hostname:
        log_warn("state file was written by host '%s', this host is '%s'"
                 % (previous, hostname))
        log_warn("re-registering every project - offsets are kept, server ids are not")
        for entry in state["projects"].values():
            entry.pop("server_id", None)
            entry.pop("project_id", None)
    state["hostname"] = hostname

    return state


def gc_state(state, ttl_days):
    """Forget files nobody has seen for a while.

    Not optional. A `/var/lib/docker/containers/*/*-json.log` glob mints a brand new
    64-hex path every time a container is recreated, so without this the state file
    grows without bound on any box that redeploys.
    """
    cutoff = time.time() - ttl_days * 86400
    removed = 0
    for entry in state.get("projects", {}).values():
        files = entry.get("files") or {}
        for path in [p for p, f in files.items()
                     if (f or {}).get("last_seen", 0) and f["last_seen"] < cutoff]:
            del files[path]
            removed += 1
    if removed:
        log_info("forgot %d log file(s) not seen in %d days" % (removed, ttl_days))


def state_for_project(state, proj):
    """This project's state entry, discarded if the slug now points at a different key."""
    entry = state.setdefault("projects", {}).setdefault(proj["slug"], {})
    fingerprint = key_fingerprint(proj["api_key"])
    stored = entry.get("key_fingerprint")
    if stored and stored != fingerprint:
        log_warn("[%s] the API key changed - re-registering and re-reading its files"
                 % proj["slug"])
        entry.clear()
    entry["key_fingerprint"] = fingerprint
    entry["name"] = proj["name"]
    entry.setdefault("files", {})
    return entry


def save_state(path, state, projects):
    """Atomic write. A killed agent must never read back a half-written state file."""
    state["version"] = STATE_VERSION
    state["agent_version"] = AGENT_VERSION
    state["updated_at"] = datetime.now(timezone.utc).isoformat()

    for proj in projects:
        entry = state.setdefault("projects", {}).setdefault(proj["slug"], {})
        entry["name"] = proj["name"]
        entry["key_fingerprint"] = key_fingerprint(proj["api_key"])
        if proj.get("project_id"):
            entry["project_id"] = proj["project_id"]
        if proj.get("server_id"):
            entry["server_id"] = proj["server_id"]
        if proj.get("last_shipped_at"):
            entry["last_shipped_at"] = proj["last_shipped_at"]
        files = entry.setdefault("files", {})
        now = time.time()
        for source in proj["sources"]:
            for host_path, fstate in source["files"].items():
                files[host_path] = {
                    "offset": fstate.get("offset", 0),
                    "inode": fstate.get("inode"),
                    "ctime": fstate.get("ctime"),
                    "head": fstate.get("head"),
                    # WALL-CLOCK, always stamped here rather than carried from the
                    # file state. Only files a glob currently matches reach this
                    # loop, so "we were watching it at this moment" is exactly what
                    # gc_state needs; anything no longer matched keeps its old
                    # timestamp and ages out. Never store a monotonic value here.
                    "last_seen": now,
                }

    parent = os.path.dirname(os.path.abspath(path))
    tmp = path + ".tmp"
    try:
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            yaml.safe_dump(state, f, sort_keys=False, default_flow_style=False,
                           allow_unicode=True, width=4096)
        os.replace(tmp, path)
    except (IOError, OSError) as exc:
        log_warn("could not persist state: %s" % exc)


def ensure_writable(path, what):
    """Fail before any network call, not two hours into a run."""
    parent = path if os.path.isdir(path) else os.path.dirname(os.path.abspath(path))
    try:
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        probe = os.path.join(parent, ".logsentry-write-probe")
        with open(probe, "w") as f:
            f.write("ok")
        os.remove(probe)
    except (IOError, OSError) as exc:
        raise ConfigError(
            "%s (%s) is not writable by this user: %s\n"
            "    Fix the permissions, or point it somewhere writable in logsentry.yml."
            % (what, parent, exc))


# ---------------------------------------------------------------------------
# Building the live project objects
# ---------------------------------------------------------------------------

def build_projects(cfg, state, only=None):
    projects = []
    for pcfg in cfg["projects"]:
        if only and pcfg["slug"] not in only:
            continue
        entry = state_for_project(state, pcfg)
        proj = dict(pcfg)
        proj.update({
            "project_id": entry.get("project_id"),
            "server_id": entry.get("server_id"),
            "last_shipped_at": entry.get("last_shipped_at"),
            "pending": [],
            "pending_bytes": 0,
            "last_flush": 0.0,
            "next_attempt": 0.0,
            "next_handshake": 0.0,
            "backoff": 0.0,
            "buffer_path": os.path.join(cfg["buffer_dir"], "%s.jsonl" % pcfg["slug"]),
            "active": pcfg["enabled"],
            "dead_reason": None if pcfg["enabled"] else "disabled in logsentry.yml",
            "dead_nagged_at": 0.0,
            "metrics_off_reason": None,
            "sent_total": 0,
            "dropped_total": 0,
        })
        projects.append(proj)
    if only:
        missing = set(only) - {p["slug"] for p in projects}
        if missing:
            raise ConfigError("no such project(s): %s" % ", ".join(sorted(missing)))
    return projects


def rescan_sources(proj, cfg, state_entry, from_start, self_exclude, first_time=False):
    """Re-expand every glob and start tailing anything new. -> number of live files."""
    tuning = cfg["tuning"]
    host_root = cfg["host_root"]
    saved = (state_entry.get("files") or {}) if not from_start else {}
    total = 0

    for source in proj["sources"]:
        matched, truncated = tail.expand_pattern(
            source["pattern"], host_root, source["exclude"],
            tuning["glob_max_files"], self_exclude)

        if truncated and not source["truncated"]:
            log_warn("[%s] %s matches more than %d files - tailing the %d most recently "
                     "modified. Narrow the pattern to be sure of what you collect."
                     % (proj["slug"], source["pattern"], tuning["glob_max_files"],
                        tuning["glob_max_files"]))
        source["truncated"] = truncated

        if total + len(matched) > tuning["max_files_per_project"]:
            matched = matched[: max(0, tuning["max_files_per_project"] - total)]
            log_warn("[%s] hit max_files_per_project (%d) - ignoring the rest"
                     % (proj["slug"], tuning["max_files_per_project"]))
        total += len(matched)

        gone = set(source["files"]) - set(matched)
        for host_path in gone:
            # Keep the OFFSET in the state file - a file that comes back must resume
            # where it stopped. Only stop stat-ing it every quarter second.
            del source["files"][host_path]
            log_info("[%s] %s is gone - no longer watching it" % (proj["slug"], host_path))

        for host_path in matched:
            if host_path in source["files"]:
                continue
            resolved = tail.resolve_path(host_path, host_root)
            prior = saved.get(host_path) or {}
            if prior.get("offset") is not None and not from_start:
                fstate = tail.new_file_state(prior.get("offset", 0))
                fstate["inode"] = prior.get("inode")
                fstate["ctime"] = prior.get("ctime")
                fstate["head"] = prior.get("head")
            else:
                fstate = tail.new_file_state(
                    tail.initial_offset(resolved, from_start,
                                        tuning["start_from_zero_max_bytes"]))
            fstate["last_seen"] = time.time()
            source["files"][host_path] = fstate
            source["resolved_service"][host_path] = _render_service(
                source.get("service"), host_path)
            if not first_time:
                log_info("[%s] now watching %s (from byte %d)"
                         % (proj["slug"], host_path, fstate["offset"]))
            ok, why = tail.check_readable(resolved)
            if not ok:
                log_warn("[%s] %s %s - will keep retrying, check permissions"
                         % (proj["slug"], host_path, why))

    return total


def _render_service(template, host_path):
    """`service: "docker:{container_id}"` -> "docker:9f2a1b3c4d5e" for this file."""
    if not template:
        return None
    dirname = os.path.dirname(host_path)
    container = os.path.basename(dirname)
    if re.match(r"^[0-9a-f]{64}$", container):
        container = container[:12]
    return (template
            .replace("{container_id}", container)
            .replace("{basename}", os.path.basename(host_path))
            .replace("{dirname}", dirname))


def project_paths(proj):
    """Every host path this project currently tails - what handshake must be given."""
    paths = []
    for source in proj["sources"]:
        paths.extend(sorted(source["files"]))
    return paths or [s["pattern"] for s in proj["sources"]]


# ---------------------------------------------------------------------------
# The run loop
# ---------------------------------------------------------------------------

def handshake_project(client, proj, hostname, tuning):
    """Register/refresh this project's Server row. Never fatal except on 401."""
    try:
        info = ship.do_handshake(client, proj, project_paths(proj), hostname,
                                 os_string(), AGENT_VERSION)
    except AuthError as exc:
        raise
    except (httpx.HTTPError, Exception) as exc:      # noqa: BLE001 - deliberate
        proj["next_handshake"] = time.monotonic() + 60
        tail.log_once("hs:" + proj["slug"],
                      "[%s] could not register with the backend yet (%s) - tailing and "
                      "buffering anyway" % (proj["slug"], type(exc).__name__))
        return False
    proj["project_id"] = str(info.get("project_id") or "") or None
    proj["server_id"] = str(info.get("server_id") or "") or None
    proj["environment"] = info.get("environment")
    proj["next_handshake"] = 0.0
    log_info("[%s] registered %s project \"%s\" (%s)"
             % (proj["slug"], ARROW, info.get("project_name"), info.get("environment")))
    return True


def deactivate(proj, reason, tuning):
    """Stop ONE project without touching the others.

    v0.1.0 called sys.exit(1) here. With several projects on one server that would let
    a single rotated key take every other project down with it, which is exactly the
    failure this release exists to prevent.
    """
    if proj["pending"]:
        ship.buffer_append(proj["buffer_path"], proj["pending"], tuning, proj["slug"])
        proj["pending"] = []
        proj["pending_bytes"] = 0
    proj["active"] = False
    proj["dead_reason"] = reason
    proj["dead_nagged_at"] = time.monotonic()
    _announce_dead(proj)


def _announce_dead(proj):
    say()
    log_warn("=" * 68)
    log_warn("PROJECT \"%s\" HAS STOPPED COLLECTING" % proj["name"])
    log_warn("  reason : %s" % proj["dead_reason"])
    log_warn("  key    : %s" % key_prefix(proj["api_key"]))
    log_warn("  Everything already read is safe on disk and will be sent once this")
    log_warn("  is fixed. Every other project on this server is still shipping.")
    log_warn("  Fix: copy the current key from the dashboard, then")
    log_warn("       logsentry remove %s  &&  logsentry add-project" % proj["slug"])
    log_warn("=" * 68)
    say()


def run_loop(cfg, state, projects, hostname, from_start):
    tuning = cfg["tuning"]
    self_exclude = tail.own_container_id()
    if self_exclude:
        log_info("excluding own container log %s from any docker glob"
                 % self_exclude[:12])

    ctx = {"agent_version": AGENT_VERSION, "host": hostname, "tuning": tuning,
           "host_root": cfg["host_root"]}
    client = ship.build_client(tuning)

    for i, proj in enumerate(projects):
        entry = state.setdefault("projects", {}).setdefault(proj["slug"], {})
        count = rescan_sources(proj, cfg, entry, from_start, self_exclude, first_time=True)
        # Stagger the flush clocks so N projects do not all POST on the same tick.
        proj["last_flush"] = -(i * tuning["batch_max_seconds"] / max(len(projects), 1))
        proj["file_count"] = count

    _print_banner(cfg, projects, hostname)

    for proj in projects:
        if not proj["active"]:
            continue
        try:
            handshake_project(client, proj, hostname, tuning)
        except AuthError as exc:
            deactivate(proj, "the backend rejected the API key (401: %s)" % exc, tuning)

    stop = {"flag": False}

    def _handle_signal(signum, frame):
        stop["flag"] = True

    for signame in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, signame, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except (ValueError, OSError):
                pass

    psutil_prime()

    last_rescan = time.monotonic()
    last_metrics = time.monotonic()
    last_state_write = 0.0
    state_dirty = False

    try:
        while not stop["flag"]:
            now = time.monotonic()

            if now - last_rescan >= tuning["glob_rescan_interval"]:
                last_rescan = now
                for proj in projects:
                    if proj["active"]:
                        entry = state["projects"].get(proj["slug"], {})
                        proj["file_count"] = rescan_sources(
                            proj, cfg, entry, False, self_exclude)

            metrics_due = now - last_metrics >= tuning["metrics_interval"]
            sample = ship.collect_metrics() if metrics_due else None
            if metrics_due:
                last_metrics = now

            for proj in projects:
                if not proj["active"]:
                    if now - proj["dead_nagged_at"] >= DEAD_NAG_SECONDS:
                        proj["dead_nagged_at"] = now
                        _announce_dead(proj)
                    continue
                try:
                    state_dirty |= _tick_project(client, proj, ctx, now, sample,
                                                 hostname, tuning)
                except AuthError as exc:
                    deactivate(proj, "the backend rejected the API key "
                                     "(401: %s)" % exc, tuning)
                    state_dirty = True

            if state_dirty and now - last_state_write >= 1.0:
                save_state(cfg["state_file"], state, projects)
                last_state_write = now
                state_dirty = False

            if not any(p["active"] for p in projects):
                return _all_dead(cfg, state, projects, client)

            time.sleep(tuning["poll_interval"])

    except KeyboardInterrupt:
        pass

    return _shutdown(cfg, state, projects, client, ctx)


def _tick_project(client, proj, ctx, now, sample, hostname, tuning):
    """One project, one poll. Returns True if the state file needs rewriting."""
    dirty = False
    host_root = ctx.get("host_root")

    for source in proj["sources"]:
        for host_path, fstate in source["files"].items():
            resolved = tail.resolve_path(host_path, host_root)
            tail.drain_file(host_path, resolved, fstate, source,
                            proj["pending"], now, ctx)

    proj["pending_bytes"] = sum(r.get("_bytes", 512) for r in proj["pending"])

    if not proj.get("server_id") and now >= proj["next_handshake"]:
        handshake_project(client, proj, hostname, tuning)

    due = (len(proj["pending"]) >= tuning["batch_max_lines"]
           or proj["pending_bytes"] >= tuning["max_batch_bytes"]
           or now - proj["last_flush"] >= tuning["batch_max_seconds"])

    if due:
        proj["last_flush"] = now
        if proj["pending"] or ship.buffer_count(proj["buffer_path"]):
            if now >= proj["next_attempt"]:
                ship.flush_project(client, proj, tuning)
                dirty = True
            elif len(proj["pending"]) >= tuning["batch_max_lines"]:
                # Backing off, but memory is filling up - park it on disk now.
                ship.buffer_append(proj["buffer_path"], proj["pending"], tuning,
                                   proj["slug"])
                proj["pending"] = []
                proj["pending_bytes"] = 0
                dirty = True

    if sample and proj["metrics"] and not proj["metrics_off_reason"]:
        result = ship.post_metrics(client, proj, sample)
        if result == "unknown-server":
            dirty = True
            log_warn("[%s] the backend does not know this server any more - re-registering"
                     % proj["slug"])
            proj["server_id"] = None
            if handshake_project(client, proj, hostname, tuning):
                if ship.post_metrics(client, proj, sample) != "ok":
                    proj["metrics_off_reason"] = "server row rejected twice"
                    log_warn("[%s] metrics disabled for this session" % proj["slug"])
            else:
                proj["metrics_off_reason"] = "could not re-register"

    return dirty


def psutil_prime():
    import psutil
    psutil.cpu_percent(interval=None)   # the first call always reads 0.0


def _print_banner(cfg, projects, hostname):
    active = [p for p in projects if p["active"]]
    files = sum(p.get("file_count", 0) for p in active)
    say()
    say("  LogSentry Agent v%s" % AGENT_VERSION)
    say("  %s host \"%s\"  %s  %d project(s), %d log file(s)"
        % (ARROW, hostname, DOT, len(active), files))
    for proj in projects:
        if not proj["active"]:
            say("      %s %-20s DISABLED (%s)" % (BAD, proj["slug"], proj["dead_reason"]))
            continue
        say("      %s %-20s %s  %s" % (DOT, proj["slug"], proj["server_url"],
                                       key_prefix(proj["api_key"])))
        for source in proj["sources"]:
            if not source["files"]:
                say("          (no files match %s yet)" % source["pattern"])
            for host_path, fstate in sorted(source["files"].items()):
                fmt = "" if source["format"] == "text" else "  [%s]" % source["format"]
                say("          %s (from byte %d)%s" % (host_path, fstate["offset"], fmt))
        backlog = ship.buffer_count(proj["buffer_path"])
        if backlog:
            say("          %d record(s) waiting in the retry buffer" % backlog)
    say("    Ctrl-C to stop.")
    say()


def _all_dead(cfg, state, projects, client):
    say()
    log_warn("EVERY project on this server has stopped collecting:")
    for proj in projects:
        log_warn("  %s %-20s %s" % (DOT, proj["slug"], proj["dead_reason"]))
    log_warn("Nothing is being shipped. Exiting so your supervisor notices -")
    log_warn("a process that is alive but silent is the worst kind of outage.")
    save_state(cfg["state_file"], state, projects)
    client.close()
    # The pause exists only so systemd / docker cannot hot-loop the backend.
    time.sleep(60)
    return EXIT_ALL_DEAD


def _shutdown(cfg, state, projects, client, ctx):
    say()
    log_info("shutting down %s flushing pending lines" % ARROW)
    tuning = cfg["tuning"]
    now = time.monotonic()

    for proj in projects:
        if not proj["active"]:
            continue
        for source in proj["sources"]:
            for host_path, fstate in source["files"].items():
                resolved = tail.resolve_path(host_path, cfg["host_root"])
                tail.drain_file(host_path, resolved, fstate, source,
                                proj["pending"], now, ctx)
                tail.close_open_record(host_path, fstate, source, proj["pending"], ctx)
        try:
            ship.flush_project(client, proj, tuning)
        except AuthError:
            ship.buffer_append(proj["buffer_path"], proj["pending"], tuning, proj["slug"])
            proj["pending"] = []

    save_state(cfg["state_file"], state, projects)
    client.close()

    say()
    for proj in projects:
        log_info(ship.summarise(proj))
    return EXIT_OK


# ---------------------------------------------------------------------------
# Writing to logsentry.yml - the ONLY place the agent edits your file
# ---------------------------------------------------------------------------

def render_project_block(entry, indent=2):
    """One project as YAML text, indented to sit under `projects:`."""
    body = yaml.safe_dump([entry], sort_keys=False, default_flow_style=False,
                          allow_unicode=True, width=1000)
    pad = " " * indent
    lines = []
    for line in body.rstrip("\n").split("\n"):
        lines.append(pad + line if line.strip() else line)
    stampline = "%s# added by `logsentry add-project` on %s" % (
        pad, datetime.now().strftime("%Y-%m-%d %H:%M"))
    return stampline + "\n" + "\n".join(lines) + "\n"


def _detect_newline(text):
    return "\r\n" if text.count("\r\n") > text.count("\n") - text.count("\r\n") else "\n"


def _detect_indent(lines):
    for line in lines:
        m = re.match(r"^(\s*)-\s", line)
        if m and m.group(1):
            return len(m.group(1))
    return 2


def append_project(config_path, entry):
    """Insert one project into logsentry.yml without disturbing anything else.

    Never safe_load -> safe_dump: that would destroy every comment in the file,
    reorder the keys, and reformat blocks the operator wrote by hand. So this is
    text surgery, guarded by a full parse-and-compare of the result before it
    replaces the original.
    """
    with open(config_path, "r", encoding="utf-8", newline="") as f:
        original = f.read()

    before = read_raw_config(config_path)
    before_projects = before.get("projects") or []
    before_keys = {p.get("slug") or slugify(p.get("name", "")): p.get("api_key")
                   for p in before_projects if isinstance(p, dict)}

    newline = _detect_newline(original)
    lines = original.replace("\r\n", "\n").split("\n")
    indent = _detect_indent(lines)
    block = render_project_block(entry, indent)

    updated = _insert_block(lines, block)
    text = newline.join(updated)

    backup = config_path + ".bak"
    tmp = config_path + ".tmp"
    try:
        shutil.copy2(config_path, backup)
        _chmod600(backup)
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        _chmod600(tmp)

        check = yaml.safe_load(open(tmp, "r", encoding="utf-8")) or {}
        after = check.get("projects") or []
        if len(after) != len(before_projects) + 1:
            raise ValueError("project count went %d -> %d, expected %d"
                             % (len(before_projects), len(after), len(before_projects) + 1))
        after_keys = {p.get("slug") or slugify(p.get("name", "")): p.get("api_key")
                      for p in after if isinstance(p, dict)}
        for slug, api_key in before_keys.items():
            if after_keys.get(slug) != api_key:
                raise ValueError("existing project '%s' was altered" % slug)
        if entry["slug"] not in after_keys:
            raise ValueError("the new project is not in the result")

        os.replace(tmp, config_path)
        _chmod600(config_path)
        return True, backup

    except Exception as exc:                              # noqa: BLE001 - deliberate
        try:
            os.remove(tmp)
        except OSError:
            pass
        say()
        say("  %s Could not edit %s safely (%s)." % (BAD, config_path, exc))
        say("    Your file has NOT been changed. Paste this under `projects:` yourself:")
        say()
        say(block)
        return False, None


def _insert_block(lines, block):
    """Put `block` at the end of the existing projects: list, or create the list."""
    block_lines = block.rstrip("\n").split("\n")

    for i, line in enumerate(lines):
        if re.match(r"^projects:\s*\[\s*\]\s*$", line):
            return lines[:i] + ["projects:"] + block_lines + lines[i + 1:]

    start = None
    for i, line in enumerate(lines):
        if re.match(r"^projects:\s*$", line):
            start = i
            break

    if start is None:
        out = list(lines)
        while out and not out[-1].strip():
            out.pop()
        return out + ["", "projects:"] + block_lines + [""]

    # Walk to the end of the block: the last line that still belongs to `projects:`,
    # i.e. everything up to the next key at column 0. Trailing comments and blank
    # lines after the list stay where the operator put them.
    end = len(lines)
    for j in range(start + 1, len(lines)):
        stripped = lines[j].strip()
        if not stripped:
            continue
        if not lines[j][:1].isspace() and not stripped.startswith("#"):
            end = j
            break
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1

    return lines[:end] + block_lines + lines[end:]


def remove_project_block(config_path, slug, dry_run=True):
    """Delete one project's entry. Same backup + validate + replace discipline."""
    with open(config_path, "r", encoding="utf-8", newline="") as f:
        original = f.read()

    before = read_raw_config(config_path)
    before_projects = before.get("projects") or []
    target = None
    for p in before_projects:
        if isinstance(p, dict) and (p.get("slug") or slugify(p.get("name", ""))) == slug:
            target = p
            break
    if target is None:
        raise ConfigError("no project with slug '%s' in %s" % (slug, config_path))

    newline = _detect_newline(original)
    lines = original.replace("\r\n", "\n").split("\n")
    span = _find_project_span(lines, target, slug)
    if span is None:
        raise ConfigError(
            "found '%s' when parsing %s, but could not locate its lines to delete.\n"
            "    Remove the block by hand." % (slug, config_path))

    start, end = span
    if dry_run:
        return start, end, lines[start:end]

    updated = lines[:start] + lines[end:]
    text = newline.join(updated)

    backup = config_path + ".bak"
    tmp = config_path + ".tmp"
    shutil.copy2(config_path, backup)
    _chmod600(backup)
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    _chmod600(tmp)

    # Same discipline as append_project: the edit only lands if the result still
    # parses AND still contains every project we did not mean to touch.
    try:
        with open(tmp, "r", encoding="utf-8") as f:
            check = yaml.safe_load(f) or {}
        after = check.get("projects") or []
        after_slugs = {p.get("slug") or slugify(p.get("name", ""))
                       for p in after if isinstance(p, dict)}
        if len(after) != len(before_projects) - 1 or slug in after_slugs:
            raise ValueError("project count went %d -> %d"
                             % (len(before_projects), len(after)))
        for p in before_projects:
            if not isinstance(p, dict):
                continue
            other = p.get("slug") or slugify(p.get("name", ""))
            if other != slug and other not in after_slugs:
                raise ValueError("it would also have removed '%s'" % other)
    except (yaml.YAMLError, ValueError) as exc:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise ConfigError(
            "could not remove '%s' safely (%s).\n"
            "    %s has NOT been changed. Delete the block by hand, or pause it with:\n"
            "        logsentry disable %s" % (slug, exc, config_path, slug))

    os.replace(tmp, config_path)
    _chmod600(config_path)
    return start, end, lines[start:end]


def _projects_block(lines):
    """(first_line_after_'projects:', end_of_block, item_indent) or None.

    end_of_block is the first line at column 0 that is not a comment - i.e. the next
    top-level key. Everything between belongs to the list.
    """
    start = None
    for i, line in enumerate(lines):
        if re.match(r"^projects:\s*$", line):
            start = i + 1
            break
    if start is None:
        return None

    end = len(lines)
    for j in range(start, len(lines)):
        stripped = lines[j].strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not lines[j][:1].isspace():
            end = j
            break

    indent = None
    for j in range(start, end):
        m = re.match(r"^(\s+)-\s", lines[j])
        if m:
            indent = len(m.group(1))
            break
    return start, end, (indent if indent is not None else 2)


def _project_item_starts(lines):
    """Line indices where a PROJECT list item begins.

    Must not match nested sequence items - `log_paths:` entries are also "  - foo",
    just more deeply indented, and treating one as a project start is how a remove
    ends up slicing a file in half.
    """
    block = _projects_block(lines)
    if block is None:
        return [], 0, 0
    start, end, indent = block
    marker = " " * indent + "-"
    starts = [j for j in range(start, end)
              if lines[j].startswith(marker) and re.match(r"^\s+-\s", lines[j])]
    return starts, start, end


def _find_project_span(lines, target, slug):
    """(start, end) line indices of the list item for `slug`, comments above included."""
    marker = target.get("api_key")
    name = target.get("name")
    item_starts, _block_start, block_end = _project_item_starts(lines)

    for idx, i in enumerate(item_starts):
        end = item_starts[idx + 1] if idx + 1 < len(item_starts) else block_end
        chunk = "\n".join(lines[i:end])
        hit = (marker and marker in chunk) or ("slug: %s" % slug) in chunk
        if not hit and name:
            hit = re.search(r"name:\s*[\"']?%s[\"']?\s*$" % re.escape(name),
                            chunk, re.M) is not None
        if hit:
            start = i
            while start > 0 and lines[start - 1].strip().startswith("#"):
                start -= 1
            while end > start and not lines[end - 1].strip():
                end -= 1
            return start, end
    return None


def set_project_flag(config_path, slug, key, value):
    """Flip a single scalar (`enabled: true/false`) inside one project's block."""
    with open(config_path, "r", encoding="utf-8", newline="") as f:
        original = f.read()
    cfg = read_raw_config(config_path)
    target = None
    for p in cfg.get("projects") or []:
        if isinstance(p, dict) and (p.get("slug") or slugify(p.get("name", ""))) == slug:
            target = p
            break
    if target is None:
        raise ConfigError("no project with slug '%s' in %s" % (slug, config_path))

    newline = _detect_newline(original)
    lines = original.replace("\r\n", "\n").split("\n")
    span = _find_project_span(lines, target, slug)
    if span is None:
        raise ConfigError("could not locate '%s' in the file" % slug)
    start, end = span

    rendered = "%s: %s" % (key, "true" if value is True else
                           ("false" if value is False else value))
    for i in range(start, end):
        m = re.match(r"^(\s*)-?\s*%s\s*:" % re.escape(key), lines[i])
        if m:
            prefix = re.match(r"^(\s*(?:-\s+)?)", lines[i]).group(1)
            lines[i] = prefix + rendered
            break
    else:
        m = re.match(r"^(\s*)-\s", lines[start]) or re.match(r"^(\s*)", lines[start])
        pad = " " * (len(m.group(1)) + 2)
        lines.insert(start + 1, pad + rendered)

    backup = config_path + ".bak"
    tmp = config_path + ".tmp"
    shutil.copy2(config_path, backup)
    _chmod600(backup)
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(newline.join(lines))
    _chmod600(tmp)

    try:
        with open(tmp, "r", encoding="utf-8") as f:
            check = yaml.safe_load(f) or {}
        if len(check.get("projects") or []) != len(cfg.get("projects") or []):
            raise ValueError("the project list changed length")
    except (yaml.YAMLError, ValueError) as exc:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise ConfigError("could not set %s on '%s' (%s) - %s is unchanged"
                          % (key, slug, exc, config_path))

    os.replace(tmp, config_path)
    _chmod600(config_path)


def _chmod600(path):
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

CONFIG_OPTION = click.option("--config", "config_path", default=None,
                             help="Path to logsentry.yml")


@click.group()
@click.version_option(AGENT_VERSION, prog_name="logsentry-agent")
def cli():
    """LogSentry agent - one install per server, many projects.

    \b
    Everyday commands:
      logsentry list           what this server is collecting
      logsentry check          is everything healthy? (the exit code says so too)
      logsentry add-project    add another project to this server
      logsentry run            tail and ship (systemd does this for you)
    """


def _load_or_die(config_path):
    path = find_config(config_path)
    try:
        return load_config(path)
    except ConfigError as exc:
        say()
        say("  %s %s" % (BAD, exc))
        say()
        sys.exit(EXIT_CONFIG)


@cli.command()
@click.option("--server-url", default=None, help="Backend base URL, e.g. https://logs.example.com")
@click.option("--hostname", "hostname_opt", default=None,
              help="How this machine reports itself (needed in containers)")
@CONFIG_OPTION
@click.option("--force", is_flag=True, help="Overwrite an existing config")
def init(server_url, hostname_opt, config_path, force):
    """Write a fresh, project-less logsentry.yml and check the backend is reachable."""
    path = os.path.abspath(config_path or find_config(None))

    if os.path.isfile(path) and not force:
        say()
        say("  %s %s already exists." % (BAD, path))
        say("    To add another project to it:   logsentry add-project")
        say("    To start over:                  logsentry init --force")
        say()
        sys.exit(EXIT_FAIL)

    say()
    say("  LogSentry Agent v%s" % AGENT_VERSION)
    if not server_url:
        server_url = click.prompt("  Backend URL").strip()
    server_url = server_url.rstrip("/")

    with httpx.Client(timeout=10.0) as client:
        ok, detail = ship.ping_backend(client, server_url)
    if ok:
        say("  %s %s is reachable" % (OK, server_url))
    else:
        say("  %s %s did not answer /health (%s)" % (BAD, server_url, detail))
        say("    Writing the config anyway - the agent buffers to disk until it does.")

    state_file = _default_state_file(path)
    buffer_dir = _default_buffer_dir(path)

    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)

    with open(path, "w", encoding="utf-8") as f:
        f.write(_skeleton(server_url, hostname_opt, state_file, buffer_dir))
    _chmod600(path)

    try:
        ensure_writable(state_file, "state_file")
        ensure_writable(buffer_dir, "buffer_dir")
    except ConfigError as exc:
        say("  %s %s" % (BAD, exc))
        sys.exit(EXIT_FAIL)

    say()
    say("  %s Wrote %s" % (OK, path))
    say("      state  %s" % state_file)
    say("      buffer %s" % buffer_dir)
    say()
    say("  Next:")
    say("    logsentry add-project")
    say()


def _skeleton(server_url, hostname_opt, state_file, buffer_dir):
    host_line = ("hostname: %s\n" % hostname_opt) if hostname_opt else \
        "# hostname: web-prod-01     # set this in containers; unset is right on a real host\n"
    return (
        "# ---------------------------------------------------------------------------\n"
        "#  LogSentry agent - ONE file per server, listing every project on it.\n"
        "#\n"
        "#  This file is YOURS. `logsentry run` never writes to it. Only\n"
        "#  `logsentry add-project` and `logsentry remove` edit it, and both take a\n"
        "#  .bak copy first and refuse to save anything that no longer parses.\n"
        "#\n"
        "#  IT CONTAINS LIVE API KEYS -> keep it chmod 600.\n"
        "#\n"
        "#  Add a project:   logsentry add-project      (or just: sudo ./install.sh)\n"
        "#  See everything:  logsentry list\n"
        "#  Health check:    logsentry check\n"
        "# ---------------------------------------------------------------------------\n"
        "\n"
        "server_url: %s\n"
        "\n"
        "%s"
        "\n"
        "# Only when the agent runs in a container and the host's logs are mounted under\n"
        "# a prefix. log_paths below stay REAL HOST PATHS either way.\n"
        "# host_root: /hostfs\n"
        "\n"
        "state_file: %s\n"
        "buffer_dir: %s\n"
        "\n"
        "# Applied to every project unless it overrides them.\n"
        "defaults:\n"
        "  metrics: true\n"
        "  exclude: [\"*.gz\", \"*.zip\", \"*.bz2\", \"*.[0-9]\", \"*.old\"]\n"
        "\n"
        "projects: []\n"
        % (server_url, host_line, state_file, buffer_dir)
    )


@cli.command("add-project")
@click.option("--key", "api_key", default=None, help="Project API key (else you are prompted)")
@click.option("--key-env", default=None, help="Read the key from this environment variable")
@click.option("--key-file", default=None, help="Read the key from this file")
@click.option("--name", default=None, help="Display name (default: whatever the backend says)")
@click.option("--slug", default=None, help="Short id used in logs and state (default: from name)")
@click.option("--path", "paths", multiple=True, help="Log path or glob (repeatable)")
@click.option("--format", "fmt", default="text",
              type=click.Choice(VALID_FORMATS), help="Format of the --path entries")
@click.option("--service", default=None, help="meta.service label for the --path entries")
@click.option("--no-metrics", is_flag=True, help="Do not send host CPU/RAM for this project")
@click.option("--allow-empty", is_flag=True, help="Accept a glob that matches nothing yet")
@click.option("--server-url", default=None, help="Override the backend URL for this project")
@CONFIG_OPTION
@click.option("--yes", is_flag=True, help="No prompts (requires --key and --path)")
def add_project(api_key, key_env, key_file, name, slug, paths, fmt, service,
                no_metrics, allow_empty, server_url, config_path, yes):
    """Add a project to this server. Existing projects keep running untouched."""
    path = find_config(config_path)
    if not os.path.isfile(path):
        say()
        say("  %s No config at %s - run `logsentry init` first" % (BAD, path))
        say("     (or just run  sudo ./install.sh  which does everything)")
        say()
        sys.exit(EXIT_CONFIG)

    raw = read_raw_config(path)
    backend = server_url or raw.get("server_url")
    if not backend:
        say("  %s %s has no server_url" % (BAD, path))
        sys.exit(EXIT_CONFIG)
    backend = backend.rstrip("/")

    say()
    say("  LogSentry Agent v%s %s adding a project to %s" % (AGENT_VERSION, ARROW, path))
    say()

    if key_env:
        api_key = os.environ.get(key_env, "").strip()
        if not api_key:
            say("  %s $%s is empty" % (BAD, key_env))
            sys.exit(EXIT_FAIL)
    elif key_file:
        try:
            with open(key_file, "r", encoding="utf-8") as f:
                api_key = f.read().strip()
        except (IOError, OSError) as exc:
            say("  %s cannot read %s (%s)" % (BAD, key_file, exc))
            sys.exit(EXIT_FAIL)
    if not api_key:
        if yes:
            say("  %s --yes needs --key / --key-env / --key-file" % BAD)
            sys.exit(EXIT_FAIL)
        api_key = click.prompt("  Project API key", hide_input=True).strip()

    existing = raw.get("projects") or []
    for p in existing:
        if isinstance(p, dict) and p.get("api_key") == api_key:
            say("  %s That key is already configured here as '%s'."
                % (BAD, p.get("slug") or slugify(p.get("name", ""))))
            say("     Nothing to do. To change its log paths, edit %s." % path)
            sys.exit(EXIT_FAIL)

    probe = {"slug": "probe", "api_key": api_key, "server_url": backend}
    with httpx.Client(timeout=15.0) as client:
        try:
            ship.validate_key(client, probe)
        except AuthError as exc:
            say("  %s Invalid API key (%s)" % (BAD, exc))
            say("     Copy it again from the project page - it may have been rotated.")
            sys.exit(EXIT_FAIL)
        except httpx.HTTPError as exc:
            say("  %s Could not reach %s (%s)" % (BAD, backend, type(exc).__name__))
            sys.exit(EXIT_FAIL)
    say("  %s Key accepted by %s" % (OK, backend))

    host_root = os.environ.get("LOGSENTRY_HOST_ROOT") or raw.get("host_root")
    excludes = list((raw.get("defaults") or {}).get("exclude") or DEFAULT_EXCLUDES)

    collected = []
    if paths:
        for p in paths:
            ok, detail = _accept_path(p, host_root, excludes, allow_empty)
            say("     %s %s" % (OK if ok else BAD, detail))
            if not ok:
                sys.exit(EXIT_FAIL)
            collected.append(p)
    else:
        if yes:
            say("  %s --yes needs at least one --path" % BAD)
            sys.exit(EXIT_FAIL)
        say()
        say("  Which log files should this project collect?")
        say("  Absolute paths. Globs are allowed, e.g. /var/www/app/storage/logs/*.log")
        say("  Blank line when you are done.")
        while True:
            entered = click.prompt("  %d)" % (len(collected) + 1), default="",
                                   show_default=False, prompt_suffix=" ")
            entered = entered.strip().strip('"').strip("'")
            if not entered:
                if collected:
                    break
                say("     %s at least one path is required" % BAD)
                continue
            entered = os.path.expanduser(os.path.expandvars(entered))
            if entered in collected:
                say("     %s already added" % BAD)
                continue
            ok, detail = _accept_path(entered, host_root, excludes, allow_empty=True)
            say("     %s %s" % (OK if ok else BAD, detail))
            if ok:
                collected.append(entered)

    if not name:
        name = click.prompt("  Name for this project", default=slug or "", show_default=bool(slug)) \
            if not yes else (slug or "project")
        name = (name or slug or "project").strip()
    final_slug = slug or slugify(name)
    for p in existing:
        if isinstance(p, dict) and (p.get("slug") or slugify(p.get("name", ""))) == final_slug:
            say("  %s A project called '%s' is already configured here." % (BAD, final_slug))
            say("     Choose another with --slug.")
            sys.exit(EXIT_FAIL)

    entry = {"name": name, "slug": final_slug, "api_key": api_key,
             "enabled": True, "metrics": not no_metrics}
    if server_url:
        entry["server_url"] = backend
    entry["log_paths"] = [_path_entry(p, fmt, service) for p in collected]

    written, backup = append_project(path, entry)
    if not written:
        sys.exit(EXIT_FAIL)
    say()
    say("  %s Added \"%s\" to %s  (backup: %s)" % (OK, name, path, backup))

    # Only NOW do we handshake - it overwrites Server.log_paths with whatever it is
    # given, so it must never be called before we know the real path list.
    try:
        cfg = load_config(path)
        hostname = resolve_hostname(cfg)
        state = load_state(cfg["state_file"], hostname)
        projects = build_projects(cfg, state, only={final_slug})
        proj = projects[0]
        self_exclude = tail.own_container_id()
        entry_state = state["projects"].setdefault(final_slug, {})
        rescan_sources(proj, cfg, entry_state, False, self_exclude, first_time=True)
        with ship.build_client(cfg["tuning"]) as client:
            handshake_project(client, proj, hostname, cfg["tuning"])
        save_state(cfg["state_file"], state, projects)
        say("  %s Registered this server (\"%s\") with the project" % (OK, hostname))
    except (ConfigError, AuthError, httpx.HTTPError) as exc:
        say("  %s Added to the config, but could not register yet: %s" % (BAD, exc))
        say("     The agent will register itself when it next starts.")

    say()
    say("  Start collecting:")
    say("    %s" % _restart_hint())
    say()


def _path_entry(pattern, fmt, service):
    if fmt == "text" and not service:
        return pattern
    item = {"path": pattern}
    if fmt != "text":
        item["format"] = fmt
    if service:
        item["service"] = service
    return item


def _accept_path(pattern, host_root, excludes, allow_empty):
    if tail.is_glob(pattern):
        matched, _ = tail.expand_pattern(pattern, host_root, excludes, 0, None)
        if not matched and not allow_empty:
            return False, "%s matches no files yet (use --allow-empty if that is expected)" \
                          % pattern
        return True, "%s %s %d file(s)" % (pattern, ARROW, len(matched))
    resolved = tail.resolve_path(pattern, host_root)
    ok, why = tail.check_readable(resolved)
    if not ok:
        return False, "%s %s" % (pattern, why)
    return True, "%s  readable" % pattern


def _restart_hint():
    if os.path.exists("/etc/systemd/system/logsentry-agent.service"):
        return "sudo systemctl restart logsentry-agent"
    if os.path.exists("/.dockerenv"):
        return "docker compose restart agent      # from the host"
    return "logsentry run"


@cli.command("list")
@CONFIG_OPTION
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def list_projects(config_path, as_json):
    """Show every project this server collects for."""
    cfg = _load_or_die(config_path)
    hostname = resolve_hostname(cfg)
    state = load_state(cfg["state_file"], hostname)
    projects = build_projects(cfg, state)
    self_exclude = tail.own_container_id()

    rows = []
    for proj in projects:
        entry = state["projects"].get(proj["slug"], {})
        count = rescan_sources(proj, cfg, entry, False, self_exclude, first_time=True)
        rows.append({
            "slug": proj["slug"],
            "name": proj["name"],
            "enabled": proj["enabled"],
            "key": key_prefix(proj["api_key"]),
            "server_url": proj["server_url"],
            "patterns": [s["pattern"] for s in proj["sources"]],
            "files": count,
            "server_id": proj.get("server_id"),
            "backlog": ship.buffer_count(proj["buffer_path"]),
            "last_shipped_at": proj.get("last_shipped_at"),
        })

    if as_json:
        click.echo(json.dumps({"hostname": hostname, "config": cfg["path"],
                               "projects": rows}, indent=2))
        return

    say()
    say("  host %s  %s  config %s" % (hostname, DOT, cfg["path"]))
    say()
    for row in rows:
        flag = OK if row["enabled"] else BAD
        say("  %s %s" % (flag, row["name"]))
        say("      slug     %s" % row["slug"])
        say("      key      %s" % row["key"])
        say("      backend  %s" % row["server_url"])
        say("      files    %d matched" % row["files"])
        for pattern in row["patterns"]:
            say("               %s" % pattern)
        say("      server   %s" % (row["server_id"] or "not registered yet"))
        if row["backlog"]:
            say("      backlog  %d record(s) waiting to be sent" % row["backlog"])
        if row["last_shipped_at"]:
            say("      last     %s" % row["last_shipped_at"])
        say()


@cli.command()
@click.argument("slug")
@CONFIG_OPTION
@click.option("--yes", is_flag=True, help="Actually do it (without this it is a dry run)")
@click.option("--purge-state", is_flag=True, help="Also forget its offsets and drop its buffer")
def remove(slug, config_path, yes, purge_state):
    """Remove a project from this server. Dry run unless you pass --yes."""
    path = find_config(config_path)
    try:
        start, end, block = remove_project_block(path, slug, dry_run=not yes)
    except ConfigError as exc:
        say("  %s %s" % (BAD, exc))
        sys.exit(EXIT_CONFIG)

    say()
    if not yes:
        say("  Would delete lines %d-%d of %s:" % (start + 1, end, path))
        say()
        for line in block:
            say("    | %s" % line)
        say()
        say("  Nothing has changed. To do it:  logsentry remove %s --yes" % slug)
        say("  To pause it instead (reversible, keeps offsets):")
        say("      logsentry disable %s" % slug)
        say()
        return

    say("  %s Removed '%s' from %s  (backup: %s.bak)" % (OK, slug, path, path))

    if purge_state:
        cfg = read_raw_config(path)
        state_file = cfg.get("state_file") or _default_state_file(path)
        buffer_dir = cfg.get("buffer_dir") or _default_buffer_dir(path)
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                state = yaml.safe_load(f) or {}
            state.get("projects", {}).pop(slug, None)
            with open(state_file, "w", encoding="utf-8") as f:
                yaml.safe_dump(state, f, sort_keys=False, allow_unicode=True)
            say("  %s Forgot its offsets" % OK)
        except (IOError, OSError, yaml.YAMLError):
            pass
        try:
            os.remove(os.path.join(buffer_dir, "%s.jsonl" % slug))
            say("  %s Dropped its retry buffer" % OK)
        except OSError:
            pass

    say()
    say("  %s" % _restart_hint())
    say()


@cli.command()
@click.argument("slug")
@CONFIG_OPTION
def disable(slug, config_path):
    """Pause a project without deleting it. Offsets are kept."""
    path = find_config(config_path)
    try:
        set_project_flag(path, slug, "enabled", False)
    except ConfigError as exc:
        say("  %s %s" % (BAD, exc))
        sys.exit(EXIT_CONFIG)
    say("  %s '%s' is paused. %s" % (OK, slug, _restart_hint()))


@cli.command()
@click.argument("slug")
@CONFIG_OPTION
def enable(slug, config_path):
    """Resume a paused project, from the byte it stopped at."""
    path = find_config(config_path)
    try:
        set_project_flag(path, slug, "enabled", True)
    except ConfigError as exc:
        say("  %s %s" % (BAD, exc))
        sys.exit(EXIT_CONFIG)
    say("  %s '%s' is active again. %s" % (OK, slug, _restart_hint()))


@cli.command()
@click.option("--project", "only", multiple=True, help="Check just this project (repeatable)")
@CONFIG_OPTION
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
@click.option("--quiet", is_flag=True, help="Print nothing; the exit code is the answer")
def check(only, config_path, as_json, quiet):
    """Health check. Exit 0 ok / 1 warnings / 2 broken / 3 no usable config."""
    try:
        cfg = load_config(find_config(config_path))
        hostname = resolve_hostname(cfg)
    except (ConfigError, StateVersionError) as exc:
        if not quiet:
            say("  %s %s" % (BAD, exc))
        sys.exit(EXIT_CONFIG)

    problems, warnings, report = [], [], []

    for label, target in (("state_file", cfg["state_file"]), ("buffer_dir", cfg["buffer_dir"])):
        try:
            ensure_writable(target, label)
        except ConfigError as exc:
            problems.append(str(exc))

    if cfg["host_root"] and not os.path.isdir(cfg["host_root"]):
        problems.append("host_root %s is not mounted" % cfg["host_root"])

    state = load_state(cfg["state_file"], hostname)
    projects = build_projects(cfg, state, only=set(only) if only else None)
    self_exclude = tail.own_container_id()

    with httpx.Client(timeout=15.0) as client:
        ok, detail = ship.ping_backend(client, cfg["server_url"] or "")
        if not ok:
            problems.append("backend %s unreachable (%s)" % (cfg["server_url"], detail))
        elif detail:
            skew = _clock_skew(detail)
            if skew is not None and abs(skew) > 120:
                warnings.append("this host's clock is %.0fs off the backend's - log "
                                "timestamps will look wrong" % skew)

        for proj in projects:
            item = {"slug": proj["slug"], "enabled": proj["enabled"], "issues": []}
            if not proj["enabled"]:
                item["status"] = "disabled"
                report.append(item)
                continue

            try:
                ship.validate_key(client, proj)
                item["key"] = "valid"
            except AuthError as exc:
                item["key"] = "INVALID"
                item["issues"].append("API key rejected (%s)" % exc)
                problems.append("[%s] API key rejected" % proj["slug"])
            except httpx.HTTPError as exc:
                item["key"] = "unknown"
                item["issues"].append("could not reach the backend (%s)"
                                      % type(exc).__name__)
                problems.append("[%s] backend unreachable" % proj["slug"])

            entry = state["projects"].get(proj["slug"], {})
            count = rescan_sources(proj, cfg, entry, False, self_exclude, first_time=True)
            item["files"] = count
            for source in proj["sources"]:
                if not source["files"]:
                    item["issues"].append("%s matches nothing" % source["pattern"])
                    warnings.append("[%s] %s matches nothing"
                                    % (proj["slug"], source["pattern"]))
                for host_path in source["files"]:
                    readable, why = tail.check_readable(
                        tail.resolve_path(host_path, cfg["host_root"]))
                    if not readable:
                        item["issues"].append("%s %s" % (host_path, why))
                        warnings.append("[%s] %s %s" % (proj["slug"], host_path, why))

            backlog = ship.buffer_count(proj["buffer_path"])
            item["backlog"] = backlog
            if backlog > 1000:
                warnings.append("[%s] %d records waiting to be sent"
                                % (proj["slug"], backlog))
            item["server_id"] = proj.get("server_id")
            if not proj.get("server_id"):
                item["issues"].append("not registered with the backend yet")
            item["status"] = "error" if item["key"] == "INVALID" else (
                "warn" if item["issues"] else "ok")
            report.append(item)

    code = EXIT_FAIL if problems else (EXIT_WARN if warnings else EXIT_OK)

    if quiet:
        sys.exit(code)
    if as_json:
        click.echo(json.dumps({"hostname": hostname, "exit_code": code,
                               "problems": problems, "warnings": warnings,
                               "projects": report}, indent=2))
        sys.exit(code)

    say()
    say("  host %s  %s  %s" % (hostname, DOT, cfg["path"]))
    say()
    for item in report:
        mark = {"ok": OK, "warn": DOT, "error": BAD, "disabled": DOT}[item["status"]]
        extra = "" if item["status"] != "disabled" else "  (paused)"
        say("  %s %-20s %s file(s)%s" % (mark, item["slug"], item.get("files", 0), extra))
        for issue in item["issues"]:
            say("      %s %s" % (BAD, issue))
    say()
    for w in warnings:
        say("  %s %s" % (DOT, w))
    for p in problems:
        say("  %s %s" % (BAD, p))
    say()
    say("  %s" % {EXIT_OK: "%s all good" % OK,
                  EXIT_WARN: "%s warnings only - still collecting" % DOT,
                  EXIT_FAIL: "%s something is broken" % BAD}[code])
    say()
    sys.exit(code)


def _clock_skew(date_header):
    try:
        from email.utils import parsedate_to_datetime
        server = parsedate_to_datetime(date_header)
        if server.tzinfo is None:
            server = server.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - server).total_seconds()
    except Exception:                                     # noqa: BLE001
        return None


@cli.command()
@click.option("--project", "only", multiple=True, help="Run just this project (repeatable)")
@CONFIG_OPTION
@click.option("--from-start", is_flag=True, help="Ignore saved offsets, read every file from byte 0")
@click.option("--hostname", "hostname_opt", default=None, help="Override the reported hostname")
@click.option("--once", is_flag=True, help="Drain, flush once, exit (for smoke tests)")
def run(only, config_path, from_start, hostname_opt, once):
    """Tail every configured file and ship to the backend. This is what systemd runs."""
    try:
        cfg = load_config(find_config(config_path))
        hostname = resolve_hostname(cfg, hostname_opt)
        ensure_writable(cfg["state_file"], "state_file")
        ensure_writable(cfg["buffer_dir"], "buffer_dir")
        state = load_state(cfg["state_file"], hostname)
        gc_state(state, cfg["tuning"]["state_ttl_days"])
        projects = build_projects(cfg, state, only=set(only) if only else None)
    except (ConfigError, StateVersionError) as exc:
        say()
        say("  %s %s" % (BAD, exc))
        say()
        sys.exit(EXIT_CONFIG)

    if not any(p["active"] for p in projects):
        say("  %s Every project in %s is disabled - nothing to do." % (BAD, cfg["path"]))
        sys.exit(EXIT_CONFIG)

    if once:
        sys.exit(_run_once(cfg, state, projects, hostname, from_start))
    sys.exit(run_loop(cfg, state, projects, hostname, from_start))


def _run_once(cfg, state, projects, hostname, from_start):
    """One drain + one flush. Used by the test suite and by compose smoke checks."""
    tuning = cfg["tuning"]
    ctx = {"agent_version": AGENT_VERSION, "host": hostname, "tuning": tuning,
           "host_root": cfg["host_root"]}
    self_exclude = tail.own_container_id()
    client = ship.build_client(tuning)
    for proj in projects:
        if not proj["active"]:
            continue
        entry = state["projects"].setdefault(proj["slug"], {})
        rescan_sources(proj, cfg, entry, from_start, self_exclude, first_time=True)
        try:
            handshake_project(client, proj, hostname, tuning)
            now = time.monotonic()
            for source in proj["sources"]:
                for host_path, fstate in source["files"].items():
                    resolved = tail.resolve_path(host_path, cfg["host_root"])
                    tail.drain_file(host_path, resolved, fstate, source,
                                    proj["pending"], now, ctx)
                    tail.close_open_record(host_path, fstate, source, proj["pending"], ctx)
            ship.flush_project(client, proj, tuning)
            # One metrics sample too, so --once exercises the whole contract
            # rather than only the log path. cpu_percent reads 0.0 on a first
            # call with no interval; that is fine here, the point is that the
            # endpoint accepts it.
            if proj["metrics"] and proj.get("server_id"):
                ship.post_metrics(client, proj, ship.collect_metrics())
        except AuthError as exc:
            deactivate(proj, str(exc), tuning)
    save_state(cfg["state_file"], state, projects)
    client.close()
    for proj in projects:
        log_info(ship.summarise(proj))
    return EXIT_OK if any(p["active"] for p in projects) else EXIT_FAIL


@cli.command("discover-docker")
@click.option("--socket", "sock", default="/var/run/docker.sock", help="Docker socket path")
@click.option("--yaml", "as_yaml", is_flag=True, help="Emit a paste-ready log_paths block")
def discover_docker(sock, as_yaml):
    """List running containers and the host path of each one's log file.

    Reads the Docker socket ONCE, right now, and never again - the agent itself never
    touches it at runtime. Paste what this prints into logsentry.yml.
    """
    if not os.path.exists(sock):
        say("  %s No docker socket at %s" % (BAD, sock))
        sys.exit(EXIT_FAIL)

    transport = httpx.HTTPTransport(uds=sock)
    try:
        with httpx.Client(transport=transport, base_url="http://docker",
                          timeout=10.0) as client:
            containers = client.get("/containers/json").json()
            rows, skipped = [], []
            for c in containers:
                cid = c["Id"]
                name = (c.get("Names") or ["/?"])[0].lstrip("/")
                try:
                    detail = client.get("/containers/%s/json" % cid).json()
                    driver = detail["HostConfig"]["LogConfig"]["Type"]
                except (httpx.HTTPError, KeyError, ValueError):
                    driver = "?"
                if driver != "json-file":
                    skipped.append((name, driver))
                    continue
                rows.append((name, c.get("Image", "?"),
                             "/var/lib/docker/containers/%s/%s-json.log" % (cid, cid)))
    except httpx.HTTPError as exc:
        say("  %s Could not talk to the docker socket (%s)" % (BAD, type(exc).__name__))
        say("     Try:  sudo usermod -aG docker $USER   (then log out and back in)")
        say("     Or run this command with sudo.")
        sys.exit(EXIT_FAIL)

    say()
    if skipped:
        say("  %s Skipped %d container(s) that do not use the json-file log driver:"
            % (BAD, len(skipped)))
        for name, driver in skipped:
            say("      %s  (driver: %s)" % (name, driver))
        say("    The `local` driver is protobuf-framed and cannot be tailed as a file.")
        say("    Either switch them to json-file, or have the app write to a real file.")
        say()

    if not rows:
        say("  No tailable containers found.")
        say()
        return

    if as_yaml:
        say("  # paste under this project's log_paths:")
        for name, _image, logpath in rows:
            say("    - path: %s" % logpath)
            say("      format: docker-json")
            say("      service: %s" % name)
        say()
        say("  # NOTE: these paths change when a container is recreated. A glob keeps")
        say("  # working across redeploys:")
        say("    - path: /var/lib/docker/containers/*/*-json.log")
        say("      format: docker-json")
        say('      service: "docker:{container_id}"')
    else:
        for name, image, logpath in rows:
            say("  %-24s %-30s %s" % (name, image[:30], logpath))
    say()
    say("  Reminder: /var/lib/docker/containers is 0700 root:root. An agent running as")
    say("  an unprivileged user cannot read it - see docs/DOCKER.md.")
    say()


@cli.command()
@CONFIG_OPTION
def paths(config_path):
    """Print every path this agent uses. The first thing to check when something is odd."""
    path = find_config(config_path)
    say()
    say("  config       %s   %s" % (path, "(exists)" if os.path.isfile(path) else "(MISSING)"))
    if os.path.isfile(path):
        try:
            cfg = load_config(path)
            say("  state_file   %s" % cfg["state_file"])
            say("  buffer_dir   %s" % cfg["buffer_dir"])
            say("  host_root    %s" % (cfg["host_root"] or "(not set)"))
            say("  server_url   %s" % cfg["server_url"])
            say("  hostname     %s" % resolve_hostname(cfg))
            say("  projects     %d" % len(cfg["projects"]))
        except ConfigError as exc:
            say("  %s %s" % (BAD, exc))
    say("  agent        %s (v%s)" % (os.path.abspath(__file__), AGENT_VERSION))
    say("  python       %s" % sys.version.split()[0])
    say()


@cli.command()
@click.option("--from", "old_dir", required=True, help="Directory holding the v0.1.0 agent")
@click.option("--slug", default=None, help="Slug for the migrated project")
@CONFIG_OPTION
def migrate(old_dir, slug, config_path):
    """Import a v0.1.0 single-project install: its key, its paths and its offsets.

    Without this, cutting over re-reads every log file from the top.
    """
    old_config = os.path.join(old_dir, "config.yaml")
    old_offsets = os.path.join(old_dir, ".offsets.json")
    if not os.path.isfile(old_config):
        say("  %s No config.yaml in %s" % (BAD, old_dir))
        sys.exit(EXIT_FAIL)

    with open(old_config, "r", encoding="utf-8") as f:
        old = yaml.safe_load(f) or {}
    name = old.get("project_name") or "migrated"
    final_slug = slug or slugify(name)

    entry = {"name": name, "slug": final_slug, "api_key": old.get("api_key"),
             "enabled": True, "metrics": True,
             "log_paths": list(old.get("log_paths") or [])}

    path = find_config(config_path)
    say()
    say("  Migrating \"%s\" from %s" % (name, old_dir))
    if not os.path.isfile(path):
        say("  %s No %s yet - run `logsentry init` first, then re-run this." % (BAD, path))
        say("     Meanwhile, here is the block to add:")
        say()
        say(render_project_block(entry))
        sys.exit(EXIT_CONFIG)

    written, backup = append_project(path, entry)
    if not written:
        sys.exit(EXIT_FAIL)
    say("  %s Added to %s (backup: %s)" % (OK, path, backup))

    cfg = load_config(path)
    hostname = resolve_hostname(cfg)
    state = load_state(cfg["state_file"], hostname)
    carried = 0
    if os.path.isfile(old_offsets):
        try:
            with open(old_offsets, "r", encoding="utf-8") as f:
                old_state = json.load(f)
            files = state["projects"].setdefault(final_slug, {}).setdefault("files", {})
            for host_path, fstate in old_state.items():
                files[host_path] = {
                    "offset": fstate.get("offset", 0),
                    "inode": fstate.get("inode"),
                    "ctime": fstate.get("ctime"),
                    "head": fstate.get("head"),
                    "last_seen": time.time(),
                }
                carried += 1
        except (IOError, OSError, ValueError):
            pass
    state["projects"].setdefault(final_slug, {})["key_fingerprint"] = \
        key_fingerprint(old.get("api_key") or "")
    if old.get("server_id"):
        state["projects"][final_slug]["server_id"] = old["server_id"]
    save_state(cfg["state_file"], state, [])
    say("  %s Carried over %d file offset(s) - nothing will be re-sent" % (OK, carried))

    old_buffer = os.path.join(old_dir, ".retry-buffer.jsonl")
    if os.path.isfile(old_buffer):
        target = os.path.join(cfg["buffer_dir"], "%s.jsonl" % final_slug)
        os.makedirs(cfg["buffer_dir"], exist_ok=True)
        shutil.move(old_buffer, target)
        say("  %s Moved its retry buffer to %s" % (OK, target))

    say()
    say("  %s" % _restart_hint())
    say()


if __name__ == "__main__":
    # windows_expand_args=False is load-bearing, not tidiness. On Windows click
    # expands glob patterns in argv itself (cmd.exe does not do it for you), so
    #     add-project --path C:\logs\*.log
    # would arrive as one --path plus N stray positional arguments, and the
    # command would fail with "unexpected extra argument". The agent expands
    # globs itself, on a schedule, so it must receive the pattern verbatim.
    cli(windows_expand_args=False)
