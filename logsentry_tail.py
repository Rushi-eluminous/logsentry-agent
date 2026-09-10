#!/usr/bin/env python3
"""
LogSentry agent - console output, log-line parsing, file tailing.

The LEAF module: it imports nothing from the other two. That is why the console
helpers live here rather than in logsentry_agent.py - both other modules need
them, and this is the only file both can import without a cycle.

    logsentry_tail.py   <- you are here (no local imports)
    logsentry_ship.py   <- imports tail
    logsentry_agent.py  <- imports tail + ship

Everything in the "Line parsing" and "Tailing" sections is carried over verbatim
from the v0.1.0 single-file agent, comments included. It was correct; leave it
alone. The new code is the glob expansion, the host_root translation and the
docker-json decoder.
"""

import fnmatch
import glob as globmod
import json
import os
import re
import sys
from datetime import datetime

import click

MAX_FIELD_CHARS_DEFAULT = 8000


# ---------------------------------------------------------------------------
# Console output. Windows terminals still default to cp1252 in plenty of setups,
# so probe once and fall back to ASCII instead of crashing on a tick mark.
# ---------------------------------------------------------------------------
def _unicode_ok():
    enc = getattr(sys.stdout, "encoding", None) or "ascii"
    try:
        u"✓✗→·".encode(enc)
        return True
    except (UnicodeEncodeError, LookupError):
        return False


_UNI = _unicode_ok()
OK = u"✓" if _UNI else "[ok]"
BAD = u"✗" if _UNI else "[!]"
ARROW = u"→" if _UNI else "->"
DOT = u"·" if _UNI else "-"
UP = u"↑" if _UNI else "^"


def say(msg=""):
    click.echo(msg)


def stamp():
    return datetime.now().strftime("%H:%M:%S")


def log_info(msg):
    click.echo("  %s  %s" % (stamp(), msg))


def log_warn(msg):
    click.echo("  %s  %s %s" % (stamp(), BAD, msg), err=True)


# Warnings that would otherwise repeat on every 0.25s poll. Keyed by a caller
# supplied string; the same key is only ever printed once per process.
_ONCE = set()


def log_once(key, msg):
    if key in _ONCE:
        return
    _ONCE.add(key)
    log_warn(msg)


class AuthError(Exception):
    """The API key was rejected. Never retried - the key is wrong or was rotated."""


class ConfigError(Exception):
    """logsentry.yml is missing, unparseable, or semantically wrong."""


class StateVersionError(Exception):
    """The state file was written by a newer agent than this one."""


# ---------------------------------------------------------------------------
# Line parsing   (verbatim from v0.1.0)
# ---------------------------------------------------------------------------

# Timestamp at the very start of a line. Covers ISO-8601 (winston, Laravel,
# python logging), the classic syslog "Aug 10 12:04:11" shape, and PHP's
# error_log "10-Aug-2026 12:04:11 UTC" shape (day first, month as a word).
#
# PHP matters more than it looks: without it every WordPress debug.log line falls
# through is_record_start() to "continuation", so a whole file of repeating notices
# is glued into ONE record and truncated at max_field_chars.
#
# The (?=\]) on PHP's trailing zone name is load-bearing. PHP writes "[<date> UTC]",
# and swallowing the zone is what keeps it out of the message - but an unguarded
# \s+[A-Za-z]\w* would also eat the "PHP" of an unbracketed "10-Aug-2026 12:04:11
# PHP Notice: ...". Only consume the zone when a closing bracket follows it.
TS_START_RE = re.compile(
    r"^\s*[\[\(]?"
    r"(?P<ts>"
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d{1,9})?(?:Z|[+-]\d{2}:?\d{2})?"
    r"|\d{1,2}-[A-Z][a-z]{2}-\d{4}[T ]\d{2}:\d{2}:\d{2}(?:\s+[A-Za-z][A-Za-z0-9_+\-/]*(?=\]))?"
    r"|[A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}"
    r")"
)

# EMERGENCY must precede EMERG: the \b after the shorter one fails mid-word, and
# alternation is leftmost-first, so the long form has to get the first look.
LEVEL_WORDS = (r"TRACE|DEBUG|INFO|INFORMATION|NOTICE|WARN|WARNING|ERROR|ERR|"
               r"FATAL|CRITICAL|SEVERE|EMERGENCY|EMERG|ALERT|DEPRECATED")

# A level sitting in a *header* position: "[error]", "ERROR ", "warn:", "<INFO>", "|WARN|".
# Anchored, because "error" appearing in the middle of a sentence is not a level.
LEVEL_TOKEN_RE = re.compile(
    r"^\s*[\[\(<|]?\s*(?P<lvl>" + LEVEL_WORDS + r")\b\s*[\]\)>|]?\s*[:\-]?\s*",
    re.IGNORECASE,
)

# A logger/component name in a header position: "[http]", "[app.orders]".
LOGGER_TOKEN_RE = re.compile(r"^\s*\[(?P<name>[^\]\s]{1,60})\]\s*[:\-|]?\s*")

# Monolog / Laravel: "production.ERROR: message" - channel and level fused with a dot.
MONOLOG_RE = re.compile(
    r"^\s*(?P<chan>[\w.\-]{1,60})\.(?P<lvl>" + LEVEL_WORDS + r")\b\s*:\s*",
    re.IGNORECASE,
)

# The first line of an exception dump: "Error: x", "TypeError: x",
# "redis.exceptions.ConnectionError: x". CASE-SENSITIVE on purpose - that is exactly
# what tells it apart from a real "ERROR: x" level prefix, which is conventionally
# upper-case. Node prints this line above its indented frames, so without this rule
# every stack trace would be split into two records.
EXC_HEADER_RE = re.compile(r"^[\w.$]*(?:Error|Exception|Throwable|Fault)\s*:")

LEVEL_MAP = {
    "TRACE": "DEBUG", "DEBUG": "DEBUG",
    "INFO": "INFO", "INFORMATION": "INFO", "NOTICE": "INFO", "DEPRECATED": "INFO",
    "WARN": "WARN", "WARNING": "WARN",
    "ERR": "ERROR", "ERROR": "ERROR",
    "FATAL": "FATAL", "CRITICAL": "FATAL", "SEVERE": "FATAL", "EMERG": "FATAL",
    "EMERGENCY": "FATAL", "ALERT": "FATAL",
}

# PHP writes the level as prose - "PHP Fatal error:" is neither a bare level token
# nor a channel.LEVEL pair, so without this every WordPress and php-fpm fatal is
# left unlevelled and lands as INFO, which is what suppresses the alert.
PHP_ERRORLOG_RE = re.compile(
    r"^\s*PHP\s+(?P<lvl>Recoverable\s+fatal\s+error|Fatal\s+error|Parse\s+error"
    r"|Core\s+warning|Core\s+error|Startup\s+error|Strict\s+Standards"
    r"|Deprecated|Warning|Notice)\s*:\s*",
    re.IGNORECASE,
)

# Notice/Deprecated stay INFO and Warning stays WARN on purpose: only ERROR and
# FATAL raise an issue, so a noisy debug.log cannot turn into an alert storm.
PHP_LEVEL_MAP = {
    "FATAL ERROR": "FATAL", "PARSE ERROR": "FATAL",
    "CORE ERROR": "FATAL", "STARTUP ERROR": "FATAL",
    "RECOVERABLE FATAL ERROR": "ERROR",
    "WARNING": "WARN", "CORE WARNING": "WARN",
    "NOTICE": "INFO", "DEPRECATED": "INFO", "STRICT STANDARDS": "INFO",
}

# Lines that are unambiguously stack-trace / traceback continuations even though
# they might otherwise sneak past the "no timestamp" test.
CONTINUATION_RE = re.compile(
    r"^\s*(at\s|Caused by:|\.{3}\s|File\s+\"|Traceback\s*\(|--- End of|\}|\])"
)


def is_record_start(line):
    """True if this line begins a new log record; False means it belongs to the previous one.

    Only ever consulted when a record is already open - the first line after a gap
    always starts a record, otherwise it would be orphaned.

    The rule from the spec: a line that does not start with a timestamp/level pattern
    is a stack-trace continuation. Indentation is the other universal tell - every
    stack-trace format on earth indents its frames.
    """
    if not line.strip():
        return False
    if line[:1] in (" ", "\t"):
        return False
    if TS_START_RE.match(line):
        return True
    if EXC_HEADER_RE.match(line):
        return False
    if CONTINUATION_RE.match(line):
        return False
    if LEVEL_TOKEN_RE.match(line) or MONOLOG_RE.match(line):
        return True
    if PHP_ERRORLOG_RE.match(line):
        return True
    if line.lstrip().startswith("{"):   # one-JSON-object-per-line loggers
        return True
    return False


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}

# PHP's error_log date: "01-Jan-2026 10:00:00", optionally followed by a zone
# NAME ("UTC", "Asia/Kolkata") rather than an offset.
PHP_TS_RE = re.compile(
    r"^(?P<d>\d{1,2})-(?P<mon>[A-Za-z]{3})-(?P<y>\d{4})[T ](?P<time>\d{2}:\d{2}:\d{2})"
    r"(?:\s+[A-Za-z][A-Za-z0-9_+\-/]*)?$"
)


def _php_ts_to_iso(raw):
    """"01-Jan-2026 10:00:00 UTC" -> "2026-01-01T10:00:00", or None.

    A month lookup rather than strptime("%b"), which is locale-dependent and
    would stop matching on a host running a non-English locale. The zone name is
    dropped: mapping it needs a tz database, and a naive stamp is what the
    backend already documents as "assume UTC".
    """
    m = PHP_TS_RE.match(raw.strip())
    if not m:
        return None
    month = _MONTHS.get(m.group("mon").lower())
    if month is None:
        return None
    return "%s-%02d-%02dT%s" % (m.group("y"), month, int(m.group("d")), m.group("time"))


def normalize_ts(raw):
    """Best-effort ISO-8601 string the backend's pydantic model will accept, or None.

    We only send a timestamp we are confident about; anything else is left as None
    and the backend re-parses `raw` itself.
    """
    if not raw:
        return None
    php = _php_ts_to_iso(raw)
    if php:
        raw = php
    s = raw.strip().replace(" ", "T").replace(",", ".")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # "+0530" -> "+05:30" (datetime.fromisoformat on 3.9 insists on the colon)
    s = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", s)
    # fromisoformat on 3.9 only accepts 3 or 6 fractional digits
    m = re.search(r"\.(\d+)", s)
    if m:
        frac = m.group(1)
        if len(frac) not in (3, 6):
            s = s[: m.start()] + "." + (frac + "000000")[:6] + s[m.end():]
    try:
        datetime.fromisoformat(s)
    except ValueError:
        return None
    return s


def parse_line(line):
    """(ts, level, logger, message) - cheap work only. The backend re-parses what is None.

    Header tokens are peeled off the front one at a time, in whatever order the logger
    wrote them ("[error] [http]:" and "[http] ERROR:" are both common), so the message
    we send is the message a human would read.
    """
    rest = line
    ts = None
    m = TS_START_RE.match(line)
    if m:
        ts = normalize_ts(m.group("ts"))
        rest = line[m.end():].lstrip(" \t]|-")   # close a "[<ts>]" wrapper / separator

    level = None
    logger_name = None

    m = MONOLOG_RE.match(rest)
    if m:
        level = LEVEL_MAP.get(m.group("lvl").upper())
        logger_name = m.group("chan")
        rest = rest[m.end():]

    if level is None:
        m = PHP_ERRORLOG_RE.match(rest)
        if m:
            level = PHP_LEVEL_MAP.get(re.sub(r"\s+", " ", m.group("lvl")).upper())
            logger_name = logger_name or "php"
            rest = rest[m.end():]

    for _ in range(3):
        if level is None:
            m = LEVEL_TOKEN_RE.match(rest)
            if m:
                level = LEVEL_MAP.get(m.group("lvl").upper())
                rest = rest[m.end():]
                continue
        m = LOGGER_TOKEN_RE.match(rest)
        if m:
            if logger_name is None:
                logger_name = m.group("name")
            rest = rest[m.end():]
            continue
        break

    message = rest.strip()
    if not message:
        message = line.strip()
    return ts, level, logger_name, message


def new_record(line, source_file, agent_version, host, service=None,
               extra_meta=None, max_chars=MAX_FIELD_CHARS_DEFAULT):
    """Build one outgoing record from one logical log line.

    `host` and `service` are new in v0.2 and are not cosmetic: the backend's
    issue_service prefers meta.host / meta.service over the server UUID and the
    logger name (see backend/app/services/issue_service.py), so sending them is
    what makes an Issue say "web-prod-01 / nginx" instead of a bare UUID.
    """
    ts, level, logger_name, message = parse_line(line)
    meta = {"agent_version": agent_version}
    if host:
        meta["host"] = host
    if service:
        meta["service"] = service
    if extra_meta:
        meta.update(extra_meta)
    return {
        "ts": ts,
        "level": level,
        "message": message[:max_chars],
        "raw": line[:max_chars],
        "logger": logger_name,
        "stack_trace": None,
        "source_file": source_file,
        "meta": meta,
        "_cont": [],
    }


def finalize_record(rec, max_chars=MAX_FIELD_CHARS_DEFAULT):
    """Fold the collected continuation lines into stack_trace and drop bookkeeping."""
    cont = rec.pop("_cont", [])
    if cont:
        rec["stack_trace"] = "\n".join(cont)[:max_chars]
        rec["raw"] = (rec["raw"] + "\n" + "\n".join(cont))[:max_chars]
    rec["_bytes"] = record_bytes(rec)
    return rec


def record_bytes(rec):
    """Serialized size of one record, so a batch can be capped by BYTES as well as count.

    Computed once, at finalize time, and carried on the record - recomputing it per
    flush would mean re-serializing the whole batch just to measure it.
    """
    try:
        payload = {k: v for k, v in rec.items() if not k.startswith("_")}
        return len(json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8"))
    except (TypeError, ValueError):
        return len(rec.get("raw", "")) * 2 + 256


# ---------------------------------------------------------------------------
# Paths: host_root translation, globs, readability
# ---------------------------------------------------------------------------

GLOB_CHARS_RE = re.compile(r"[*?\[]")
WINDOWS_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")


def is_glob(pattern):
    return bool(GLOB_CHARS_RE.search(pattern))


def resolve_path(host_path, host_root):
    """Translate a HOST path into a path this process can actually open.

    The config always holds real host paths - that is what the operator typed, what
    the dashboard shows as source_file, and what the state file is keyed by. When the
    agent runs in a container with the host's filesystem bind-mounted under a prefix
    (-v /var/log:/hostfs/var/log:ro), only the *open* needs the prefix.

    Deliberately idempotent: a path that already starts with host_root is left alone,
    so /hostfs/hostfs/var/log can never happen.
    """
    if not host_root:
        return host_path
    if os.name == "nt":
        return host_path                       # validation rejects host_root on Windows
    if WINDOWS_ABS_RE.match(host_path):
        log_once("winpath:" + host_path,
                 "%s looks like a Windows path but host_root is set - opening it unchanged"
                 % host_path)
        return host_path
    root = host_root.rstrip("/")
    if host_path == root or host_path.startswith(root + "/"):
        return host_path
    return root + host_path


def check_readable(path):
    """(ok, reason) - existence AND readability, because 'exists' is not enough on Linux."""
    if not os.path.exists(path):
        return False, "does not exist"
    if os.path.isdir(path):
        return False, "is a directory (give me a file)"
    if not os.access(path, os.R_OK):
        return False, "not readable by this user"
    try:
        with open(path, "rb") as f:
            f.read(1)
    except (IOError, OSError) as exc:
        return False, "not readable (%s)" % exc.__class__.__name__
    return True, ""


def expand_pattern(pattern, host_root, excludes, max_files, self_exclude=None):
    """Expand one log_paths entry into the list of HOST paths it currently matches.

    Returns (host_paths, truncated). Non-glob patterns short-circuit to a one-element
    list so there is exactly one code path for both cases.

    Matching happens on the RESOLVED path (that is where the files really are) but the
    values returned are HOST paths, so offsets and source_file stay stable no matter
    how the agent is deployed.
    """
    if not is_glob(pattern):
        return [pattern], False

    resolved_pattern = resolve_path(pattern, host_root)
    try:
        matches = globmod.glob(resolved_pattern, recursive=True)
    except (OSError, ValueError) as exc:
        log_once("glob:" + pattern, "could not expand %s (%s)" % (pattern, exc))
        return [], False

    root = (host_root or "").rstrip("/")
    keep = []
    for resolved in matches:
        if os.path.isdir(resolved):
            continue
        host_path = resolved
        if root and resolved.startswith(root + "/"):
            host_path = resolved[len(root):]
        if _excluded(host_path, excludes) or _excluded(resolved, excludes):
            continue
        if self_exclude and self_exclude in resolved:
            continue
        keep.append(host_path)

    truncated = False
    if max_files and len(keep) > max_files:
        # Newest-by-mtime is the right tiebreak: for container logs the newest
        # directories are the running containers, which is what anyone cares about.
        keep.sort(key=lambda p: _mtime(resolve_path(p, host_root)), reverse=True)
        keep = keep[:max_files]
        truncated = True

    keep.sort()
    return keep, truncated


def _mtime(path):
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def _excluded(path, excludes):
    if not excludes:
        return False
    base = os.path.basename(path)
    for pat in excludes:
        if fnmatch.fnmatch(path, pat) or fnmatch.fnmatch(base, pat):
            return True
    return False


def own_container_id():
    """This process's own container id, or None when not containerised.

    Matters because a `/var/lib/docker/containers/*/*-json.log` glob WILL match the
    agent's own log. Every warning the agent prints would then become a line it ships,
    which produces another warning, forever. Self-exclusion is not optional.
    """
    if not os.path.exists("/.dockerenv") and not os.path.exists("/proc/self/mountinfo"):
        return None
    hostname = os.environ.get("HOSTNAME", "")
    if re.match(r"^[0-9a-f]{12,64}$", hostname):
        return hostname
    try:
        with open("/proc/self/mountinfo", "r", encoding="utf-8", errors="replace") as f:
            blob = f.read()
    except (IOError, OSError):
        return None
    m = re.search(r"/containers/([0-9a-f]{64})/", blob)
    if m:
        return m.group(1)
    m = re.search(r"/docker/([0-9a-f]{64})", blob)
    return m.group(1) if m else None


def initial_offset(resolved_path, from_start, threshold_bytes):
    """Where to start reading a file we have no saved offset for.

    v0.1.0 always started at byte 0. That is right for a demo and wrong for a server:
    adding one glob could otherwise ship a hundred gigabytes of history in one go. So
    small files are still backfilled in full, and big ones start at the end unless the
    operator explicitly asked for a backfill.
    """
    if from_start:
        return 0
    try:
        size = os.path.getsize(resolved_path)
    except OSError:
        return 0
    if size <= threshold_bytes:
        return 0
    log_info("%s is %.1f MB %s starting at the end (use --from-start to backfill)"
             % (os.path.basename(resolved_path), size / 1048576.0, ARROW))
    return size


# ---------------------------------------------------------------------------
# Tailing   (verbatim from v0.1.0)
# ---------------------------------------------------------------------------

HEAD_BYTES = 64     # how much of the file's first line we remember as a fingerprint


def new_file_state(offset=0):
    return {
        "offset": offset,
        "inode": None,
        "ctime": None,
        "head": None,
        "open_record": None,
        "open_at": 0.0,
        "partial": "",          # docker-json only: fragments of a >16KiB split line
        "partial_at": 0.0,
        "missing_warned": False,
        "last_seen": 0.0,
    }


def looks_rotated(st, state):
    """Cheap stat-only check: is the file at this path a *different* file than last time?

    Linux/macOS: st_ino is a real inode, so an inode change is definitive.
    Windows: os.stat().st_ino is 0 or unstable depending on the filesystem, so we lean
    on two weaker signals instead -
      1. size shrank below our stored offset (truncate, or a smaller replacement file), and
      2. st_ctime, which on Windows is the *creation* time, so a brand-new file at the
         same path bumps it.
    Neither is airtight (see the head-signature check in read_new_lines for the case
    they miss), but both are free. The cost of a false positive is re-sending a file
    from the top; the cost of a false negative is losing lines - so they are written to
    fail toward the former.
    """
    offset = state.get("offset", 0)
    if st.st_size < offset:
        return True
    if os.name != "nt":
        prev_ino = state.get("inode")
        if prev_ino and st.st_ino and st.st_ino != prev_ino:
            return True
    else:
        prev_ctime = state.get("ctime")
        if prev_ctime is not None and st.st_ctime > prev_ctime + 1:
            return True
    return False


def head_changed(head, state):
    """Did the first bytes of the file change? Then it is not the file we were reading.

    This is what catches copy-truncate rotation, which the stat checks can miss: the
    rotator copies the file aside, truncates it in place (same inode, same creation
    time on Windows) and the app immediately writes new lines - so by the time we poll,
    the size may already be back above our offset and nothing looks wrong.

    Growth is not a change: while the file is still shorter than HEAD_BYTES one side is
    a prefix of the other, so a young file isn't mistaken for a rotated one.
    """
    stored_hex = state.get("head")
    if not stored_hex:
        return False
    try:
        stored = bytes.fromhex(stored_hex)
    except ValueError:
        return False
    return not (head.startswith(stored) or stored.startswith(head))


def read_new_lines(host_path, resolved_path, state):
    """Read whole lines appended since the last read. Advances state['offset'].

    Only complete (newline-terminated) lines are consumed, and the offset is only
    advanced past them - so a half-written line is picked up on the next poll and a
    restart mid-write never loses or splits it.
    """
    try:
        st = os.stat(resolved_path)
    except OSError:
        if not state.get("missing_warned"):
            log_warn("%s is not readable right now - will keep trying" % host_path)
            state["missing_warned"] = True
        return []
    state["missing_warned"] = False

    rotated = looks_rotated(st, state)
    state["inode"] = getattr(st, "st_ino", 0)
    state["ctime"] = st.st_ctime

    try:
        with open(resolved_path, "rb") as f:
            head = f.read(HEAD_BYTES)
            if head_changed(head, state):
                rotated = True
            state["head"] = head.hex()

            if rotated:
                log_info("%s rotated %s re-reading from the top"
                         % (os.path.basename(host_path), ARROW))
                state["offset"] = 0
                state["partial"] = ""

            offset = state.get("offset", 0)
            if st.st_size <= offset:
                return []
            f.seek(offset)
            data = f.read()
    except (IOError, OSError) as exc:
        log_warn("read failed on %s: %s" % (host_path, exc))
        return []

    cut = data.rfind(b"\n")
    if cut == -1:
        return []                       # only a partial line so far
    state["offset"] = offset + cut + 1
    text = data[: cut + 1].decode("utf-8", "replace")
    return [ln.rstrip("\r") for ln in text.split("\n")[:-1]]


# ---------------------------------------------------------------------------
# docker-json decoding
# ---------------------------------------------------------------------------

def decode_docker_line(physical_line, host_path, state, tuning, now):
    """One physical json-file-driver line -> (logical_line, meta) or (None, None).

    The json-file driver writes one JSON object per physical line:

        {"log":"boom\\n","stream":"stderr","time":"2026-02-01T12:00:00.123456789Z"}

    and SPLITS any log line longer than 16 KiB across several objects, where only the
    final fragment's "log" ends with a newline. So fragments have to be rejoined here,
    BEFORE is_record_start ever sees them - otherwise a split stack-trace header gets
    classified on half of itself.

    Returns (None, None) while a line is still being assembled.
    """
    try:
        obj = json.loads(physical_line)
        chunk = obj["log"]
    except (ValueError, KeyError, TypeError):
        # Docker's `local` driver is protobuf-framed, not JSON, and is a default on
        # some distros. Fail soft rather than dropping the whole file on the floor.
        log_once("notjson:" + host_path,
                 "%s does not look like a json-file driver log - treating lines as plain "
                 "text (the `local` log driver cannot be tailed; see docs/DOCKER.md)"
                 % host_path)
        return physical_line, None

    if not isinstance(chunk, str):
        return None, None

    state["partial"] = state.get("partial", "") + chunk
    if not state.get("partial_at"):
        state["partial_at"] = now

    complete = chunk.endswith("\n")
    overlong = len(state["partial"]) > tuning["max_field_chars"] * 4
    if not complete and not overlong:
        return None, None
    if overlong and not complete:
        log_once("bigpartial:" + host_path,
                 "%s emitted a single line over %d chars - forcing it out in pieces"
                 % (host_path, tuning["max_field_chars"] * 4))

    logical = state["partial"].rstrip("\n")
    state["partial"] = ""
    state["partial_at"] = 0.0

    meta = {"stream": obj.get("stream")}
    if obj.get("time"):
        meta["docker_time"] = obj["time"]
    return logical, meta


def flush_stale_partial(state, tuning, now):
    """Force out a docker partial that has been open too long.

    A container killed mid-line would otherwise strand its last fragment in memory
    until the agent restarts.
    """
    if not state.get("partial"):
        return None
    if now - state.get("partial_at", now) < tuning["multiline_idle"] * 2:
        return None
    logical = state["partial"].rstrip("\n")
    state["partial"] = ""
    state["partial_at"] = 0.0
    return logical


# ---------------------------------------------------------------------------
# Draining a file into a project's pending batch
# ---------------------------------------------------------------------------

def drain_file(host_path, resolved_path, state, source, pending, now, ctx):
    """Turn new bytes into records, honouring multi-line joining across polls.

    `source` carries the per-path settings (format, service template, stderr_level);
    `ctx` carries the per-agent settings (agent_version, host, tuning). Records are
    appended to `pending`, which is the project's outgoing batch.
    """
    tuning = ctx["tuning"]
    max_chars = tuning["max_field_chars"]
    is_docker = source.get("format") == "docker-json"
    service = source.get("resolved_service", {}).get(host_path) or source.get("service")

    # NOTE: `now` here is time.monotonic() — it drives the multi-line idle timer
    # and nothing else. It must never be written into state["last_seen"], which is
    # WALL-CLOCK and is what the state-file garbage collector compares against.
    # (A monotonic value there reads as 1970 to the GC, which then forgets every
    # file's offset on the next start and re-reads them all.)
    physical = read_new_lines(host_path, resolved_path, state)

    for raw_line in physical:
        extra_meta = None
        if is_docker:
            line, extra_meta = decode_docker_line(raw_line, host_path, state, tuning, now)
            if line is None:
                continue
        else:
            line = raw_line

        open_rec = state.get("open_record")
        if open_rec is not None and not is_record_start(line):
            open_rec["_cont"].append(line[:max_chars])
            state["open_at"] = now
            continue
        if open_rec is not None:
            pending.append(finalize_record(open_rec, max_chars))
        rec = new_record(line, host_path, ctx["agent_version"], ctx["host"],
                         service=service, extra_meta=extra_meta, max_chars=max_chars)
        _apply_docker_hints(rec, extra_meta, source)
        state["open_record"] = rec
        state["open_at"] = now

    if is_docker:
        stranded = flush_stale_partial(state, tuning, now)
        if stranded:
            open_rec = state.get("open_record")
            if open_rec is not None:
                pending.append(finalize_record(open_rec, max_chars))
            state["open_record"] = new_record(
                stranded, host_path, ctx["agent_version"], ctx["host"],
                service=service, max_chars=max_chars)
            state["open_at"] = now

    # A record stays open in case the next poll brings more stack frames. Close it
    # once the file has gone quiet, otherwise the last line of a log would never ship.
    open_rec = state.get("open_record")
    if open_rec is not None and now - state.get("open_at", now) >= tuning["multiline_idle"]:
        pending.append(finalize_record(open_rec, max_chars))
        state["open_record"] = None


def _apply_docker_hints(rec, extra_meta, source):
    """Fill ts/level from the docker envelope, but only where we found nothing ourselves.

    stderr -> ERROR is OPT-IN per source, deliberately. Python's logging, uvicorn,
    nginx and most Go runtimes write everything to stderr, so making it a default
    would turn every INFO line from those apps into a fabricated Issue.
    """
    if not extra_meta:
        return
    if rec.get("ts") is None and extra_meta.get("docker_time"):
        rec["ts"] = normalize_ts(extra_meta["docker_time"])
    if rec.get("level") is None and extra_meta.get("stream") == "stderr":
        hint = source.get("stderr_level")
        if hint:
            rec["level"] = hint


def close_open_record(host_path, state, source, pending, ctx):
    """Shutdown helper: emit everything still half-assembled for one file.

    Two things can be mid-flight: an open multi-line record waiting for more stack
    frames, and (docker-json only) an unterminated fragment of a split line. Both are
    real log content and both must ship before the process exits.
    """
    tuning = ctx["tuning"]
    max_chars = tuning["max_field_chars"]
    service = source.get("resolved_service", {}).get(host_path) or source.get("service")

    stranded = state.get("partial")
    if stranded:
        state["partial"] = ""
        state["partial_at"] = 0.0
        line = stranded.rstrip("\n")
        open_rec = state.get("open_record")
        if open_rec is not None and not is_record_start(line):
            open_rec["_cont"].append(line[:max_chars])
        else:
            if open_rec is not None:
                pending.append(finalize_record(open_rec, max_chars))
            state["open_record"] = new_record(
                line, host_path, ctx["agent_version"], ctx["host"],
                service=service, max_chars=max_chars)

    open_rec = state.get("open_record")
    if open_rec is not None:
        pending.append(finalize_record(open_rec, max_chars))
        state["open_record"] = None
