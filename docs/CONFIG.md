# Configuration reference

Everything lives in one file per server, `logsentry.yml`.

**You own it.** `logsentry run` never writes to it. The only commands that edit it
are `add-project`, `remove`, `enable` and `disable` — each takes a `.bak` first,
validates the result before it replaces the original, and refuses to save anything
that no longer parses or that would alter a project it was not asked to touch.

[logsentry.example.yml](../logsentry.example.yml) is the same reference with the
comments inline. This page is the lookup table.

- [Where the config is found](#where-the-config-is-found)
- [Server-wide keys](#server-wide-keys)
- [Per-project keys](#per-project-keys)
- [log_paths](#log_paths)
- [Tuning](#tuning)
- [Environment variables](#environment-variables)
- [Validation](#validation-what-stops-the-agent-starting)
- [The state file](#the-state-file)

---

## Where the config is found

First hit wins:

1. `--config PATH`
2. `$LOGSENTRY_CONFIG`
3. `./logsentry.yml`
4. `/etc/logsentry/logsentry.yml`
5. `logsentry.yml` next to `logsentry_agent.py`

`logsentry paths` prints what was resolved, along with the state file, buffer
directory, host root and hostname. It is the first thing to check when something
behaves unexpectedly.

---

## Server-wide keys

| Key | Default | |
|---|---|---|
| `server_url` | — | **Required** unless every project sets its own. The backend address *from the agent's point of view*. |
| `hostname` | `gethostname()` | How this machine identifies itself. **Leave unset on a native install** — unset means "ask the machine", which is what makes the file portable. Set it in containers. |
| `host_root` | unset | Only for a containerised agent whose host filesystem is bind-mounted under a prefix. See below. |
| `state_file` | `/var/lib/logsentry/logsentry.state.yml` when the config is in `/etc/logsentry`, else next to the config | Agent-owned. Offsets, rotation fingerprints, server ids. |
| `buffer_dir` | `/var/lib/logsentry/buffer`, same rule | One `<slug>.jsonl` per project, created only while the backend is unreachable. |
| `defaults` | see below | Applied to every project that does not override them. |
| `tuning` | see below | Delete the block to accept every default. |
| `projects` | — | **Required**, non-empty. |

### `hostname` — precedence

The backend keeps one `Server` row per **(project, hostname)**, so this value is
the difference between "web-prod-01 is shipping" and a fresh junk row every restart.

1. `--hostname` flag (`run`, `check`)
2. `$LOGSENTRY_HOSTNAME`
3. `hostname:` in this file
4. the first line of `<host_root>/etc/hostname`, if `host_root` is set and it is
   readable — this makes `-v /:/hostfs:ro` self-configuring
5. `socket.gethostname()`

Environment before file, on purpose: a containerised install sets it in compose
without editing a config that is meant to stay portable between machines.

**Hard guard.** If the resolved hostname looks like a container id (`^[0-9a-f]{12}$`)
and `/.dockerenv` exists, the agent **refuses to start**. Shipping under a container
id creates a brand-new host in your dashboard on every restart, and a warning would
be scrolled past.

### `host_root` — containerised agents

Your `log_paths` always hold **real host paths**. That is what you typed, what the
dashboard shows as `source_file`, and what offsets are keyed by. `host_root` is
prepended only at the moment a file is opened.

```yaml
host_root: /hostfs
projects:
  - log_paths:
      - /var/log/nginx/error.log     # opened at /hostfs/var/log/nginx/error.log
```

| Situation | Result |
|---|---|
| unset | path unchanged |
| Windows | rejected at load — it only means something for a Linux container |
| path already starts with `host_root` | unchanged (idempotent; no `/hostfs/hostfs/…`) |
| path looks like `C:\…` | unchanged, warned once |
| otherwise | `host_root` + path |

Because only *opening* uses the prefix, moving the agent between a native install
and a container never resets a single byte offset.

---

## Per-project keys

| Key | Default | |
|---|---|---|
| `name` | `project-N` | Display name. Also the source of `slug`. |
| `slug` | derived from `name` | Short id used in logs, state and buffer filenames. Must be unique. |
| `api_key` | — | Exactly one of `api_key` or `api_key_file`. |
| `api_key_file` | — | Read at startup. For Docker/Kubernetes secrets. |
| `enabled` | `true` | `false` parks the project: validated, never tailed, offsets kept. |
| `metrics` | `defaults.metrics` (`true`) | Send host CPU/RAM/disk under this project's key. |
| `server_url` | the top-level value | Per-project override. Rare. |
| `log_paths` | — | **Required**, non-empty. See below. |

### `defaults`

```yaml
defaults:
  metrics: true
  format: text
  exclude: ["*.gz", "*.zip", "*.bz2", "*.[0-9]", "*.old"]
```

`exclude` is what stops a `/var/log/*` glob from tailing rotated and compressed
copies. A per-source `exclude` is added to this list, not substituted for it.

### `metrics` — why the default is `true` everywhere

CPU, RAM and disk describe the **machine**, not a project. With N projects the same
sample is posted N times, once per key. That is deliberate: metrics under one
project only would leave every other project's dashboard with a permanently empty
CPU chart, which reads as a broken agent. The cost is roughly six rows per minute
per project.

The agent collects **one** sample per tick and reuses it for every project.
`psutil.cpu_percent(interval=None)` returns the delta since the previous call, so
sampling per project would give the first a real number and the rest ~0.

---

## `log_paths`

A plain string, or a mapping.

```yaml
log_paths:
  - /var/www/app/storage/logs/laravel.log          # string form

  - path: /var/log/nginx/error.log                 # mapping form
    service: nginx

  - path: /var/lib/docker/containers/*/*-json.log
    format: docker-json
    service: "docker:{container_id}"
    stderr_level: ERROR
    exclude: ["*/f3a2b1*"]
```

| Key | Default | |
|---|---|---|
| `path` | — | Absolute path or glob. |
| `format` | `defaults.format` (`text`) | `text` or `docker-json`. |
| `service` | unset | Becomes `meta.service`, which the backend groups Issues by. Templates: `{container_id}` (parent directory, shortened to 12 chars), `{basename}`, `{dirname}`. |
| `stderr_level` | unset | docker-json only, **opt-in**. See below. |
| `exclude` | — | Added to `defaults.exclude` for this source. |

### Globs

Any entry containing `*`, `?` or `[` is a glob. `**` works.

- Re-expanded every `glob_rescan_interval` (15s), so tomorrow's dated file and a
  redeployed container are picked up on their own.
- A file that disappears **keeps its offset** — if it comes back, collection resumes
  where it stopped, and the rotation check catches the case where it is actually a
  different file.
- Capped at `glob_max_files` per pattern (200) and `max_files_per_project` (500).
  Past the cap the most recently modified files win — the right tiebreak for
  container logs — and a warning is logged. Nothing is capped silently.
- A `/var/lib/docker/containers/*/*-json.log` glob would match the agent's own
  container log, so its container id is excluded automatically. Without that, every
  line the agent printed would become a line it shipped, forever.

### `format: docker-json`

Reads Docker's `json-file` driver output:

```json
{"log":"boom\n","stream":"stderr","time":"2026-02-01T12:00:00.123456789Z"}
```

- unwraps `log` — `raw` is the **log line**, never the envelope, because the backend
  re-parses `raw` whenever a field is missing;
- **rejoins lines over 16 KiB** that Docker splits across several records, before
  any parsing, so a split stack-trace header is not classified on half of itself;
- fills `ts` from `time` when the line itself has no timestamp;
- records `stream` in `meta.stream`;
- normal multi-line stack-trace joining then runs on top, unchanged;
- a file that is not JSON degrades to plain text with one warning. Docker's `local`
  driver is protobuf-framed and cannot be tailed at all.

### `stderr_level` — opt-in on purpose

Python's `logging`, uvicorn, nginx and most Go runtimes write **everything** to
stderr. Treating stderr as an error level would file an Issue for every INFO line
from those apps.

So `meta.stream` is always recorded (free, and queryable), and `stderr_level: ERROR`
opts in for a container you know writes structured stderr. Even then it only applies
when the line itself carries no level — a level in the text always wins.

---

## Tuning

Every value below is the default. Delete the `tuning:` block to accept all of them.

```yaml
tuning:
  batch_max_lines: 50
  batch_max_seconds: 2.0
  max_batch_bytes: 6291456
  metrics_interval: 10.0
  poll_interval: 0.25
  multiline_idle: 1.0
  glob_rescan_interval: 15.0
  glob_max_files: 200
  max_files_per_project: 500
  buffer_max_lines: 5000
  buffer_chunk: 200
  backoff_start: 2.0
  backoff_max: 60.0
  http_timeout: 15.0
  http_connect_timeout: 5.0
  max_field_chars: 8000
  start_from_zero_max_bytes: 2097152
  state_ttl_days: 14
```

| Key | |
|---|---|
| `batch_max_lines` / `batch_max_seconds` / `max_batch_bytes` | Flush when any one is hit. The byte cap sits under the 32 MB nginx limit in front of the backend; batches are also chunked to the backend's 500-entry maximum. |
| `metrics_interval` | psutil sample cadence. One sample, reused for every project. |
| `poll_interval` | How often files are checked for new bytes. |
| `multiline_idle` | How long a possibly-multi-line record stays open waiting for more stack frames. Also bounds how long a docker fragment can be stranded. |
| `glob_rescan_interval` | How often globs are re-expanded. Not every poll — that would be a syscall storm for no gain. |
| `glob_max_files` / `max_files_per_project` | Caps, with a warning when hit. |
| `buffer_max_lines` | Per project. Past it the oldest records are dropped, with a warning. |
| `buffer_chunk` | Records replayed per request when catching up. |
| `backoff_start` / `backoff_max` | 2s → 4s → … → 60s, reset on the first success. |
| `http_timeout` / `http_connect_timeout` | The connect timeout is what bounds how long one dead backend can stall the shared loop. |
| `max_field_chars` | Single absurd lines are truncated, not dropped. |
| `start_from_zero_max_bytes` | **Behaviour change in 0.2.0.** See below. |
| `state_ttl_days` | Offsets for files not seen this long are forgotten. Not optional with a docker glob: every container recreation mints a new 64-hex path. |

### `start_from_zero_max_bytes`

A file with **no saved offset**:

```
logsentry run --from-start   ->  byte 0, always
size <= 2 MB                 ->  byte 0
size >  2 MB                 ->  the END, with a log line saying so
```

0.1.0 always started at byte 0. That is right for a demo and wrong for a server:
adding one glob could otherwise ship a hundred gigabytes of history in one go. To
backfill deliberately, run once with `--from-start`, or raise the threshold.

---

## Environment variables

| Variable | |
|---|---|
| `LOGSENTRY_CONFIG` | Config path. Set by the CLI shim and both compose files. |
| `LOGSENTRY_HOSTNAME` | Overrides `hostname:`. **Required in containers.** |
| `LOGSENTRY_HOST_ROOT` | Overrides `host_root:`. |

Any string value in the config supports `${VAR}` and `${VAR:-default}`:

```yaml
api_key: ${PAYMENTS_API_KEY}
api_key: ${PAYMENTS_API_KEY:-ls_dev_fallback}
```

**An unresolved `${VAR}` with no default is a hard startup error**, naming the
project and the variable. It is never passed through as a literal — doing so would
POST the string `${PAYMENTS_API_KEY}` as a key and 401 with a baffling message.

---

## Validation — what stops the agent starting

All of these are checked before any network call, and every message names the
offending project.

| Rule | |
|---|---|
| `server_url` present at the top level or on every project | error |
| `projects` present and non-empty | error |
| slugs unique after derivation | error — "set `slug:` explicitly on one of them" |
| exactly one of `api_key` / `api_key_file` | error |
| `api_key_file` readable and non-empty | error |
| `${VAR}` unresolved and no `:-default` | error |
| `log_paths` non-empty | error |
| `format` is `text` or `docker-json` | error |
| `host_root` set on Windows | error |
| `host_root` set but not mounted | error — "is /hostfs mounted?" |
| `state_file` and `buffer_dir` writable | error, before anything else |
| hostname looks like a container id inside a container | error |

`logsentry check` runs all of this **plus** key validation and path readability
against the live backend, and answers with an exit code: 0 green, 1 warnings, 2
broken, 3 no usable config.

---

## The state file

Written by the agent, never by you. One file for the whole server.

```yaml
version: 1
agent_version: 0.2.0
hostname: web-prod-01
updated_at: '2026-08-18T09:12:44+00:00'
projects:
  payments-api:
    name: Payments API
    project_id: 47516929-…
    server_id:  b6cb4acb-…
    key_fingerprint: 3f9a1c2d          # first 8 hex of sha256(api_key)
    last_shipped_at: '2026-08-18T09:12:40+00:00'
    files:
      /var/www/payments/storage/logs/laravel.log:
        offset: 148213
        inode: 665711
        ctime: 1755400000.0
        head: '323032362d30382d31385430393a'
        last_seen: 1755412345.0
```

Keys are **host paths**, not resolved paths, so switching between a native and a
containerised agent does not reset anything.

Written atomically (temp file, then rename) and coalesced to at most once per
second — with several projects, writing on every flush would be several writes a
second for no benefit.

It is safe to delete: the agent re-registers every project and re-reads files
according to the size rule above.

### Invalidation

These rules are what make "copy `logsentry.yml` to a new server and it just works"
true, and what stop a copied state file from causing cross-host confusion.

| Situation | What happens |
|---|---|
| `hostname` differs from this host | Every `server_id`/`project_id` is discarded and re-registered, with a warning. Offsets are kept — they are per-path and harmless. This is what stops host B posting into host A's Server row. |
| `key_fingerprint` differs for a slug | That project's ids **and** offsets are discarded — the slug now points at a different project. |
| `version` is newer than this agent | Refuses to start (exit 3). |
| File is corrupt | Renamed to `.corrupt-<epoch>`, warned loudly, start fresh. Never crashes. |
| A file has not been seen in `state_ttl_days` | Its entry is garbage collected. |
