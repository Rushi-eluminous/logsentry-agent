# Changelog

## Unreleased

**PHP `error_log` timestamps are recognised.** `[10-Aug-2026 12:04:11 UTC] PHP
Warning: ...` — day first, month as a word — matched neither of the two shapes the
line parser knew, so every such line fell through `is_record_start()` to
"continuation". A WordPress `debug.log` therefore arrived as **one** record, glued
together and truncated at `max_field_chars`, which in a dashboard looks exactly like
the logs never arrived. Each PHP error is now its own record.

The timestamp itself is still handed to the backend as raw text rather than
normalised — `normalize_ts` only emits what `datetime.fromisoformat` accepts, and
this shape is not one of them. Splitting is what was broken; that is what is fixed.

No action needed on upgrade beyond `sudo ./install.sh --upgrade`. To re-read a
`debug.log` you already collected under the old parser, remove and re-add that
project with `--purge-state` so its offsets reset.

## 0.2.0 — many projects per server

The agent went from "one install per project" to **one install per server, serving
every project on it**. Each project has its own API key, its own log paths, its own
batch, its own backoff and its own retry buffer.

Upgrading from 0.1.0? Read [docs/UPGRADING.md](docs/UPGRADING.md) — `logsentry
migrate` carries your offsets across so nothing is re-sent.

### Behaviour changes — read these before upgrading

**A large file you have never collected before now starts at the END, not byte 0.**
Any file bigger than `tuning.start_from_zero_max_bytes` (default 2 MB) that has no
saved offset is opened at its end and only new lines are shipped. Smaller files are
still read in full.

> This is the change most likely to look like a bug. It exists because adding one
> glob on a busy server used to mean shipping every byte of history it matched —
> potentially tens of gigabytes, all at once, all counted against your account.
> To backfill deliberately: `logsentry run --from-start`, or raise the threshold.

**A rejected API key no longer stops the agent.** In 0.1.0 a 401 called
`sys.exit(1)`. With several projects on one server that would let one rotated key
take every other project down with it. Now the affected project alone is
deactivated: its pending records are parked on disk, its offsets are frozen and
persisted, and a warning naming it is printed every five minutes. Everything else
keeps shipping.

The process exits only when **every** project is dead — with code **78**, after a
60-second pause, so systemd marks the unit `failed` and monitoring notices. A
process that is alive but shipping nothing is an invisible outage.

**Records that will never be accepted are now dropped instead of retried forever.**
In 0.1.0, one oversized or malformed record poisoned the retry buffer permanently —
every replay re-sent the same rejected chunk, so everything queued behind it never
arrived. Now:

- a **413** halves the batch and retries; a single record that is still too large is
  truncated to 2000 chars and retried once, then dropped with a warning naming its
  `source_file`;
- any other permanent 4xx is bisected to isolate the offending record, which is
  dropped (with its first 200 characters logged) while the rest of the batch goes
  through.

**Config and state are two different files.** `config.yaml` + `.offsets.json` +
`.retry-buffer.jsonl` became:

| | |
|---|---|
| `logsentry.yml` | **Yours.** Every project, its key, its paths. `run` never writes to it. |
| `logsentry.state.yml` | **The agent's.** Offsets, rotation fingerprints and server ids for every project. |
| `buffer/<slug>.jsonl` | One retry buffer per project, created only while it is needed. |

The file holding your API keys is no longer rewritten every couple of seconds by a
running process.

**The agent refuses to start if it would report a container id as its hostname.**
Inside a container `gethostname()` returns a 12-hex id, and the backend keys its
`Server` rows on (project, hostname) — so shipping under that name created a brand
new host in your dashboard on every restart. Set `LOGSENTRY_HOSTNAME` (or
`hostname:` in the config) and it starts normally.

**Handshake is only called when registering.** 0.1.0's `init` handshook with an
empty path list purely to validate a key, which silently blanked the log-path list
shown in the dashboard for an already-registered server. Key validation now uses a
call with no side effects at all.

### Added

- **Multi-project.** One `logsentry.yml` with a `projects:` list. Per-project
  `enabled`, `metrics`, `server_url` and `slug`.
- **Globs** in `log_paths`, re-expanded every 15s, so tomorrow's dated log file and
  a redeployed container are picked up on their own. Rotated and compressed files
  (`*.gz`, `*.[0-9]`, `*.old`, …) are excluded by default.
- **`format: docker-json`** — reads container stdout from Docker's `json-file`
  driver. Unwraps the envelope, and rejoins lines over 16 KiB that Docker splits
  across several records *before* parsing, so a split stack trace is not classified
  on half of itself. Falls back to the envelope timestamp when the line has none.
- **`meta.host` and `meta.service`** are now sent. The backend prefers them over
  the server UUID and the logger name, so Issues finally show a real hostname
  instead of `b6cb4acb-f9e4-…`.
- **New commands:** `add-project`, `list`, `remove`, `enable`, `disable`, `check`,
  `paths`, `discover-docker`, `migrate`.
- **`logsentry check`** with meaningful exit codes — 0 green, 1 warnings, 2 broken,
  3 no config — for cron and monitoring. Also warns on clock skew above 120s, a
  real and confusing cause of "logs arrive at the wrong time".
- **An idempotent `install.sh`.** The same `sudo ./install.sh` installs on a fresh
  server and, on a server that already has the agent, skips the install and goes
  straight to adding another project.
- **`host_root`** for containerised installs. The config keeps real host paths and
  the prefix is applied only when a file is opened, so moving between a native and
  a containerised agent never resets an offset.
- **`${VAR}`, `${VAR:-default}` and `api_key_file`** so keys can come from the
  environment or a secrets mount. An unresolved variable is a startup error, never
  passed through as a literal.
- **Byte-size batch cap** (`max_batch_bytes`, 6 MiB) alongside the record count,
  and chunking to the backend's 500-entry limit.
- **Metrics recovery.** A 404 from `/metrics` (the Server row was deleted, or state
  was copied between hosts) triggers one re-registration instead of failing
  silently forever.
- **State invalidation rules.** A state file written by a different host discards
  its server ids and re-registers; a slug whose key changed discards its offsets; a
  corrupt file is quarantined rather than crashing; entries for files not seen in
  14 days are garbage collected.
- **Self-exclusion.** A `/var/lib/docker/containers/*/*-json.log` glob would
  otherwise match the agent's own container log, and every line it printed would
  become a line it shipped, forever.
- `tools/fake_logs.py`, a dependency-free generator producing mixed log formats,
  stack traces, rotation and a split docker-json line — enough to prove the whole
  pipeline with nothing else installed.
- A test suite (`pytest tests`).

### Changed

- Three files instead of one: `logsentry_tail.py` (parsing, tailing),
  `logsentry_ship.py` (http, buffering), `logsentry_agent.py` (config, state, CLI,
  run loop). Still no classes; the parsing and rotation code is carried over
  verbatim.
- One `psutil` sample per tick is now reused for every project.
  `cpu_percent(interval=None)` returns the delta since the previous call, so
  sampling per project would give the first a real number and the rest ~0.
- Config is looked up in order: `--config`, `$LOGSENTRY_CONFIG`, `./logsentry.yml`,
  `/etc/logsentry/logsentry.yml`, then next to the script.
- The systemd unit runs as an unprivileged user with `ProtectSystem=full`,
  `NoNewPrivileges` and a 20s stop timeout so the shutdown flush can finish.

### Known limitations

- **Delivery is at-least-once.** If the process is killed between a successful POST
  and the state write, those records ship again on restart. The backend has no
  idempotency key.
- **One thread for all projects.** Correct when every project points at the same
  backend, which is the normal case. If one project points at a *different*,
  *dead* backend, the others pay one connect timeout per backoff window. See
  [docs/MULTI_PROJECT.md](docs/MULTI_PROJECT.md).
- **Container stdout needs root.** `/var/lib/docker/containers` is `0700
  root:root`. See [docs/DOCKER.md](docs/DOCKER.md).

---

## 0.1.0

First release. Single file, single project per install. Offset persistence,
three-signal rotation detection, multi-line joining, disk-backed retry buffer,
exponential backoff, host metrics.
