#!/usr/bin/env python3
"""
LogSentry agent - everything that talks to the backend.

    logsentry_tail.py   parsing + tailing        (no local imports)
    logsentry_ship.py   <- you are here          (imports tail)
    logsentry_agent.py  CLI + config + run loop  (imports tail + ship)

The HTTP contract, all authenticated with the X-API-Key header:

    POST /api/v1/ingest/handshake  {hostname, os, agent_version, log_paths}
                                -> {project_id, project_name, environment, server_id}
    POST /api/v1/ingest/logs      {server_id, entries: [...]}   max 500 entries
    POST /api/v1/ingest/metrics   {server_id, samples: [...]}   max 200 samples

TWO THINGS ABOUT THAT CONTRACT THAT DRIVE THE CODE BELOW:

1. `handshake` OVERWRITES Server.log_paths with whatever it is given. Calling it with
   an empty list - which v0.1.0 did, just to check a key was valid - silently blanks
   the path list shown in the dashboard. So it is only ever called when we genuinely
   mean to register, and always with the full expanded path list. The assertion in
   do_handshake() enforces that, because getting it wrong is invisible.

2. `POST /logs` with an empty `entries` list returns 200 BEFORE touching the database,
   but only after the api-key dependency has already run. That makes it a perfect
   zero-side-effect key validator, which is what `check` and `add-project` use.
"""

import json
import os
import time
from datetime import datetime, timezone

import httpx
import psutil

from logsentry_tail import AuthError, ARROW, DOT, log_info, log_warn

# The backend's own pydantic limit (schemas/ingest.py). Sending more is a 422.
SERVER_MAX_ENTRIES = 500
SERVER_MAX_SAMPLES = 200

# How far send_chunked may bisect a batch chasing a 413 before giving up.
MAX_SPLIT_DEPTH = 6

# What a single record is truncated to when it is rejected as too large on its own.
TRUNCATE_413_CHARS = 2000


def build_client(tuning):
    """One shared client for every project.

    The API key is a per-request header, so a shared connection pool is both correct
    and cheaper than one client per project. The connect timeout is separate and short:
    it is what bounds how long a single dead backend can stall the whole loop.
    """
    timeout = httpx.Timeout(
        connect=tuning["http_connect_timeout"],
        read=tuning["http_timeout"],
        write=tuning["http_timeout"],
        pool=tuning["http_connect_timeout"],
    )
    return httpx.Client(timeout=timeout, headers={"User-Agent": "logsentry-agent"})


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

def _url(proj, path):
    return proj["server_url"].rstrip("/") + path


def _headers(proj):
    return {"X-API-Key": proj["api_key"]}


def ping_backend(client, server_url):
    """(ok, detail) against the unauthenticated /health endpoint."""
    try:
        resp = client.get(server_url.rstrip("/") + "/health")
    except httpx.HTTPError as exc:
        return False, "%s: %s" % (type(exc).__name__, exc)
    if resp.status_code >= 400:
        return False, "HTTP %s" % resp.status_code
    return True, resp.headers.get("Date", "")


def validate_key(client, proj):
    """Is this API key live? Zero side effects - no Server row, no log rows, no writes.

    Uses the empty-batch early return in the backend's ingest_logs handler. Never use
    /handshake for this: it would blank Server.log_paths (see the module docstring).

    Raises AuthError on 401. Returns True on success, raises httpx.HTTPError otherwise.
    """
    resp = client.post(_url(proj, "/api/v1/ingest/logs"),
                       json={"entries": []}, headers=_headers(proj))
    if resp.status_code == 401:
        raise AuthError(_auth_detail(resp))
    resp.raise_for_status()
    return True


def do_handshake(client, proj, host_paths, hostname, os_str, agent_version):
    """Register or refresh this machine's Server row for one project.

    ALWAYS pass the full current path list. The backend assigns it verbatim, so an
    empty list here wipes what the dashboard shows.
    """
    assert host_paths, (
        "do_handshake called with no log_paths - this would blank Server.log_paths "
        "in the dashboard. Use validate_key() to check a key instead."
    )
    payload = {
        "hostname": hostname,
        "os": os_str,
        "agent_version": agent_version,
        "log_paths": list(host_paths),
    }
    resp = client.post(_url(proj, "/api/v1/ingest/handshake"),
                       json=payload, headers=_headers(proj))
    if resp.status_code == 401:
        raise AuthError(_auth_detail(resp))
    resp.raise_for_status()
    return resp.json()


def _auth_detail(resp):
    try:
        return resp.json().get("detail", "invalid API key")
    except ValueError:
        return "invalid API key"


def post_logs(client, proj, records):
    """Send one already-sized chunk. (ok, retryable) - AuthError propagates."""
    body = {"server_id": proj.get("server_id"), "entries": _strip(records)}
    try:
        resp = client.post(_url(proj, "/api/v1/ingest/logs"),
                           json=body, headers=_headers(proj))
    except httpx.HTTPError as exc:
        log_warn("[%s] backend unreachable (%s)" % (proj["slug"], type(exc).__name__))
        return False, True
    if resp.status_code == 401:
        raise AuthError(_auth_detail(resp))
    if resp.status_code < 300:
        return True, False
    return False, resp


def _strip(records):
    """Drop the agent's private bookkeeping keys before serialising."""
    return [{k: v for k, v in rec.items() if not k.startswith("_")} for rec in records]


def post_metrics(client, proj, sample):
    """Metrics are a continuously-resampled signal, so a failed POST is dropped, not buffered.

    Returns "ok" | "retry" | "unknown-server". The last one matters: the backend 404s an
    unknown server_id, which happens when the Server row was deleted in the dashboard or
    the state file was copied between hosts. v0.1.0 had no recovery for it at all.
    """
    if not proj.get("server_id"):
        return "retry"
    body = {"server_id": proj["server_id"], "samples": [sample]}
    try:
        resp = client.post(_url(proj, "/api/v1/ingest/metrics"),
                           json=body, headers=_headers(proj))
    except httpx.HTTPError:
        return "retry"
    if resp.status_code == 401:
        raise AuthError(_auth_detail(resp))
    if resp.status_code == 404:
        return "unknown-server"
    return "ok" if resp.status_code < 300 else "retry"


def collect_metrics():
    mem = psutil.virtual_memory()
    # Disk usage of the drive the agent lives on. Unprivileged everywhere.
    try:
        disk = psutil.disk_usage(os.path.abspath(os.sep)).percent
    except (OSError, ValueError):
        disk = None
    return {
        "ts": datetime.now(timezone.utc).isoformat(),
        # interval=None reads the delta since the previous call - never blocks the loop.
        # Collected ONCE per tick and reused for every project: calling it per project
        # would give the first project a real number and the rest ~0.0.
        "cpu_percent": psutil.cpu_percent(interval=None),
        "mem_percent": mem.percent,
        "mem_used_mb": round(mem.used / 1048576.0, 1),
        "mem_total_mb": round(mem.total / 1048576.0, 1),
        "disk_percent": disk,
    }


# ---------------------------------------------------------------------------
# Chunking, and the two failure modes that used to wedge the agent forever
# ---------------------------------------------------------------------------

def _retryable_status(resp):
    """A response we should back off and retry, versus one that will never succeed."""
    code = resp.status_code
    if code in (408, 429):
        return True
    return code >= 500


def send_chunked(client, proj, records, tuning):
    """Send `records`, respecting BOTH server-side caps. -> (accepted, unsent).

    The single place the caps are enforced, so no call path can violate them:
      * <= 500 entries       - the backend's pydantic max_length
      * <= max_batch_bytes   - two nginx hops in front of it allow 32m; we stay well
                               under, and split further if a proxy is stricter still.
    """
    accepted = 0
    unsent = []
    idx = 0
    max_bytes = tuning["max_batch_bytes"]

    while idx < len(records):
        chunk = []
        size = 0
        while idx < len(records) and len(chunk) < SERVER_MAX_ENTRIES:
            rec_size = records[idx].get("_bytes", 512)
            if chunk and size + rec_size > max_bytes:
                break
            chunk.append(records[idx])
            size += rec_size
            idx += 1

        got, failed = _send_one(client, proj, chunk, tuning, depth=0)
        accepted += got
        if failed is not None:
            # A retryable failure stops the whole run: everything after it must keep
            # its order in the buffer, so it is parked rather than skipped.
            unsent.extend(failed)
            unsent.extend(records[idx:])
            return accepted, unsent

    return accepted, unsent


def _send_one(client, proj, chunk, tuning, depth):
    """Send one chunk. -> (accepted, unsent_or_None). AuthError propagates.

    unsent is None on success and on a permanent rejection we handled by dropping;
    a list means "retry this later".
    """
    if not chunk:
        return 0, None

    ok, resp = post_logs(client, proj, chunk)
    if ok:
        return len(chunk), None
    if resp is True:            # transport error, already logged
        return 0, chunk
    if resp is False:
        return 0, chunk

    code = resp.status_code

    if code == 413:
        return _handle_413(client, proj, chunk, tuning, depth)

    if _retryable_status(resp):
        log_warn("[%s] ingest/logs %s HTTP %s %s"
                 % (proj["slug"], ARROW, code, resp.text[:160]))
        return 0, chunk

    # Any other 4xx is a permanent rejection: retrying it forever would wedge the
    # buffer and block every good record queued behind it. Find the poison and drop
    # only that. This is a bigger real-world win than the 413 case.
    return isolate_and_drop(client, proj, chunk, tuning, code, resp.text[:200])


def _handle_413(client, proj, chunk, tuning, depth):
    """Payload too large. Never re-buffer as-is - that is an infinite loop."""
    if len(chunk) > 1 and depth < MAX_SPLIT_DEPTH:
        mid = len(chunk) // 2
        a_ok, a_left = _send_one(client, proj, chunk[:mid], tuning, depth + 1)
        b_ok, b_left = _send_one(client, proj, chunk[mid:], tuning, depth + 1)
        left = (a_left or []) + (b_left or [])
        return a_ok + b_ok, (left or None)

    rec = chunk[0]
    if not rec.get("meta", {}).get("truncated_413"):
        log_warn("[%s] one record rejected as too large - truncating and retrying (%s)"
                 % (proj["slug"], rec.get("source_file")))
        for field in ("raw", "message", "stack_trace"):
            if rec.get(field):
                rec[field] = rec[field][:TRUNCATE_413_CHARS]
        rec.setdefault("meta", {})["truncated_413"] = True
        ok, _ = post_logs(client, proj, [rec])
        if ok:
            return 1, None

    proj["dropped_total"] = proj.get("dropped_total", 0) + 1
    log_warn("[%s] DROPPED 1 record - rejected as too large even after truncation (%s)"
             % (proj["slug"], rec.get("source_file")))
    return 0, None


def isolate_and_drop(client, proj, chunk, tuning, code, detail):
    """Bisect a permanently-rejected chunk to find the poison record, drop only it."""
    if len(chunk) == 1:
        rec = chunk[0]
        proj["dropped_total"] = proj.get("dropped_total", 0) + 1
        log_warn("[%s] DROPPED 1 record rejected with HTTP %s: %s"
                 % (proj["slug"], code, detail))
        log_warn("           source: %s" % rec.get("source_file"))
        log_warn("           raw:    %s" % (rec.get("raw") or "")[:200])
        return 0, None

    mid = len(chunk) // 2
    a_ok, a_left = _send_one(client, proj, chunk[:mid], tuning, depth=MAX_SPLIT_DEPTH)
    b_ok, b_left = _send_one(client, proj, chunk[mid:], tuning, depth=MAX_SPLIT_DEPTH)
    left = (a_left or []) + (b_left or [])
    return a_ok + b_ok, (left or None)


# ---------------------------------------------------------------------------
# Disk retry buffer - one file per project
# ---------------------------------------------------------------------------

def buffer_append(path, records, tuning, slug):
    """Park records on disk while the backend is unreachable, newest-wins under the cap."""
    if not records:
        return
    try:
        parent = os.path.dirname(path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            for rec in records:
                f.write(json.dumps({k: v for k, v in rec.items()
                                    if not k.startswith("_")}, default=str) + "\n")
    except (IOError, OSError) as exc:
        log_warn("[%s] could not write retry buffer: %s" % (slug, exc))
        return
    _buffer_trim(path, tuning["buffer_max_lines"], slug)


def _buffer_trim(path, cap, slug):
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except (IOError, OSError):
        return
    if len(lines) <= cap:
        return
    dropped = len(lines) - cap
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(lines[-cap:])
    except (IOError, OSError):
        return
    log_warn("[%s] retry buffer full - dropped %d oldest record(s)" % (slug, dropped))


def buffer_count(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return sum(1 for _ in f)
    except (IOError, OSError):
        return 0


def drain_buffer(client, proj, tuning):
    """Replay buffered records oldest-first. Returns False on the first retryable failure."""
    path = proj["buffer_path"]
    if not os.path.isfile(path):
        return True
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
    except (IOError, OSError):
        return True
    if not lines:
        _remove(path)
        return True

    log_info("[%s] replaying %d buffered record(s)" % (proj["slug"], len(lines)))
    idx = 0
    chunk_size = tuning["buffer_chunk"]
    while idx < len(lines):
        raw_chunk = lines[idx: idx + chunk_size]
        records = []
        for ln in raw_chunk:
            try:
                rec = json.loads(ln)
            except ValueError:
                continue    # a torn line from a hard kill - drop it, don't wedge the queue
            rec["_bytes"] = len(ln.encode("utf-8"))
            records.append(rec)
        if records:
            _, unsent = send_chunked(client, proj, records, tuning)
            if unsent:
                _rewrite(path, lines[idx:], proj["slug"])
                return False
        idx += len(raw_chunk)

    _remove(path)
    return True


def _rewrite(path, lines, slug):
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except (IOError, OSError) as exc:
        log_warn("[%s] could not rewrite retry buffer: %s" % (slug, exc))


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Flush
# ---------------------------------------------------------------------------

def flush_project(client, proj, tuning):
    """Replay this project's disk buffer, then send its pending batch.

    Anything that fails to send goes to the disk buffer, so offsets can safely advance
    afterwards: a record is either at the backend or on our disk, never only in RAM.

    The backoff clock starts *after* the failed request returns (a dead host can block
    for seconds), otherwise the wait silently shrinks by the request duration.

    A 401 propagates out and deactivates ONLY this project - the other projects on this
    server keep shipping. The batch is parked on disk first, so fixing the key and
    restarting resumes at exactly the byte this stopped at.
    """
    batch, proj["pending"] = proj["pending"], []
    proj["pending_bytes"] = 0
    slug = proj["slug"]
    backoff = proj["backoff"]

    try:
        buffered_ok = drain_buffer(client, proj, tuning)
    except AuthError:
        if batch:
            buffer_append(proj["buffer_path"], batch, tuning, slug)
        raise

    if not buffered_ok:
        if batch:
            buffer_append(proj["buffer_path"], batch, tuning, slug)
        return 0, _backoff_next(proj, tuning, "buffering to disk")

    if batch:
        try:
            accepted, unsent = send_chunked(client, proj, batch, tuning)
        except AuthError:
            buffer_append(proj["buffer_path"], batch, tuning, slug)
            raise
        if unsent:
            buffer_append(proj["buffer_path"], unsent, tuning, slug)
            if accepted:
                log_info("[%s] shipped %d line(s)" % (slug, accepted))
            return accepted, _backoff_next(
                proj, tuning, "buffering %d line(s) to disk" % len(unsent))
        if accepted:
            proj["sent_total"] = proj.get("sent_total", 0) + accepted
            proj["last_shipped_at"] = datetime.now(timezone.utc).isoformat()
            log_info("[%s] shipped %d line(s)" % (slug, accepted))

    proj["backoff"] = 0.0                 # success resets the backoff
    proj["next_attempt"] = 0.0
    return len(batch), 0.0


def _backoff_next(proj, tuning, why):
    backoff = proj["backoff"]
    backoff = tuning["backoff_start"] if backoff <= 0 else min(
        backoff * 2, tuning["backoff_max"])
    proj["backoff"] = backoff
    proj["next_attempt"] = time.monotonic() + backoff
    log_warn("[%s] %s, retrying in %.0fs" % (proj["slug"], why, backoff))
    return backoff


def summarise(proj):
    return "%s %s shipped %d %s buffered %d %s dropped %d" % (
        proj["slug"], DOT,
        proj.get("sent_total", 0), DOT,
        buffer_count(proj["buffer_path"]), DOT,
        proj.get("dropped_total", 0),
    )
