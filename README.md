# LogSentry Agent

Tails log files on a server and ships them to a LogSentry backend, plus a
CPU/RAM/disk sample every ten seconds.

**One agent per server, collecting for every project on it.** Each project has its
own API key and its own log paths. Adding the fourth project tomorrow is one
command, and it does not interrupt the three already running.

It reads plain log files, globs, and the stdout of containers (Docker's
`json-file` driver), on Linux, Windows and macOS, natively or in a container.

---

## Install

```bash
git clone https://github.com/Rushi-eluminous/logsentry-agent.git
cd logsentry-agent
sudo ./install.sh --server-url https://logsentry.example.com
```

Copy that block from your project page in the dashboard — it comes with your own
backend URL already filled in. Without `--server-url` the installer asks for it.

It then asks for a project API key and the log paths to collect, installs a systemd
service and starts collecting.

**Run the same command again to add another project.** It notices the agent is
already installed, skips the install, shows what is already collecting, and asks
which project to add next.

```bash
logsentry list      # what this server is collecting
logsentry check     # health; the exit code is the answer too
```

Python 3.9+. No root at runtime — the service runs as an unprivileged user.

> **→ [PROD_README.md](PROD_README.md) is the runbook: every command, in the
> order you need them.** Start there for anything operational.

---

## What it actually does

| Behaviour                      | How                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| ------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Many projects, one process** | Each project has its own key, paths, batch, backoff and retry buffer. A rotated key deactivates that project _only_ — everything else keeps shipping.                                                                                                                                                                                                                                                                                                 |
| **Offset persistence**         | A byte offset per file in `logsentry.state.yml`, written atomically. A restart resumes where it stopped instead of re-sending the file.                                                                                                                                                                                                                                                                                                               |
| **Rotation detection**         | Three signals. POSIX: inode change (definitive). Windows: `st_ino` is unreliable, so size-shrunk-below-offset plus `st_ctime`, which there is _creation_ time. Both platforms: a 64-byte signature of the file's head, compared every poll — this is what catches `copytruncate`, where the inode and creation time are unchanged and the file may already have grown back past our offset. All three fail toward "re-read" rather than "lose lines". |
| **Multi-line joining**         | A line without a leading timestamp or level — or one that is indented, or starts with `at `, `Caused by:`, `File "`, `Traceback (` — belongs to the previous record and ships in `stack_trace`. This is what makes a generic `retry 1/3 failed` group with its real cause.                                                                                                                                                                            |
| **Globs**                      | `log_paths` entries may be patterns, re-expanded every 15s, so tomorrow's log file and a redeployed container are picked up on their own. Rotated and compressed files are excluded by default.                                                                                                                                                                                                                                                       |
| **Docker stdout**              | `format: docker-json` unwraps the json-file driver's envelope and rejoins lines over 16 KiB that Docker split across records — before any parsing, so a split stack trace is not classified on half of itself.                                                                                                                                                                                                                                        |
| **Batching**                   | Flush at 50 records, 6 MiB, or 2 seconds, whichever comes first. Chunked to the backend's 500-entry limit.                                                                                                                                                                                                                                                                                                                                            |
| **Partial lines**              | Only newline-terminated lines are consumed, and offsets only advance past them, so a line being written right now is picked up whole next poll.                                                                                                                                                                                                                                                                                                       |
| **Disk-backed retry**          | If the backend is down, records go to `buffer/<slug>.jsonl` (5000 per project, oldest dropped) and replay oldest-first. Offsets advance only once a record is at the backend or on disk — never only in RAM.                                                                                                                                                                                                                                          |
| **Exponential backoff**        | 2s → 4s → … → 60s on network errors and 5xx, reset on the first success.                                                                                                                                                                                                                                                                                                                                                                              |
| **413 and 422 defence**        | An oversized batch is halved and retried; a single record that is still too large is truncated, then dropped with a warning. A permanently rejected record is bisected out and dropped rather than wedging the queue behind it forever.                                                                                                                                                                                                               |
| **Metrics**                    | `psutil` every 10s. One sample per tick, reused for every project — sampling per project would give the first a real number and the rest zero.                                                                                                                                                                                                                                                                                                        |
| **Clean shutdown**             | Closes any open multi-line record, drains every file once more, flushes, persists offsets, then exits.                                                                                                                                                                                                                                                                                                                                                |

Delivery is **at-least-once**. If the process is killed between a successful POST
and the offset write, those records ship again on restart.

---

## Configuration

One file per server, `logsentry.yml`, which **you** own — `run` never writes to it.

```yaml
server_url: https://logsentry.example.com
state_file: /var/lib/logsentry/logsentry.state.yml
buffer_dir: /var/lib/logsentry/buffer

projects:
  - name: Payments API
    api_key: ls_prod_9f4c2a7e6b1d8035ae91cc4d2f7b6e08
    log_paths:
      - /var/www/payments/storage/logs/*.log
      - path: /var/log/nginx/payments-error.log
        service: nginx

  - name: CRM
    api_key: ${CRM_API_KEY} # ${VAR} and ${VAR:-default} both work
    log_paths:
      - path: /var/lib/docker/containers/*/*-json.log
        format: docker-json
        service: "docker:{container_id}"
```

**[logsentry.example.yml](logsentry.example.yml) documents every option with
comments** — it is the best reference in this repo. `logsentry add-project`
writes this for you, appending without disturbing what is already there.

The agent keeps its own state in a **separate** file, so the file holding your API
keys is never rewritten by a running process.

---

## Running it in Docker

For containerised apps, or when you would rather not install Python on the host:

```bash
cp .env.example .env        # set LOGSENTRY_HOSTNAME to the real host name
docker compose up -d
docker compose exec agent logsentry add-project
```

See [PROD_README.md §6](PROD_README.md#6-running-the-agent-itself-in-docker).

---

## Try it without a real app

```bash
cp .env.example .env
docker compose -f docker-compose.dev.yml up -d --build
docker compose -f docker-compose.dev.yml exec agent logsentry add-project
```

`tools/fake_logs.py` writes a mixed stream — ISO+level, Monolog, bracketed
logger, one-JSON-per-line, Node/Python/Java stack traces — rotates it to exercise
rotation detection, and emits a docker-json file with a deliberately split
20 KB line. Enough to prove the whole pipeline with nothing else installed.

---

## Documentation

|                                                    |                                                                      |
| -------------------------------------------------- | -------------------------------------------------------------------- |
| **[PROD_README.md](PROD_README.md)**               | **The runbook. Every command.**                                      |
| [logsentry.example.yml](logsentry.example.yml)     | Every config option, annotated                                       |
| [docs/INSTALL.md](docs/INSTALL.md)                 | Linux, Windows, Docker; permissions matrix                           |
| [docs/MULTI_PROJECT.md](docs/MULTI_PROJECT.md)     | How projects are isolated, and what that does and does not guarantee |
| [docs/DOCKER.md](docs/DOCKER.md)                   | Collecting from containers, and the `0700 root:root` problem         |
| [docs/CONFIG.md](docs/CONFIG.md)                   | Full schema reference                                                |
| [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) | Symptom → cause                                                      |
| [docs/UPGRADING.md](docs/UPGRADING.md)             | 0.1.0 → 0.2.0, including `migrate`                                   |
| [CHANGELOG.md](CHANGELOG.md)                       | Behaviour changes, not just fixes                                    |

---

## Layout

Three files, no classes, linear top to bottom. You are about to run this on a
production server; you should be able to read it before you do.

```
logsentry_tail.py    console, line parsing, tailing, rotation, globs, docker-json
logsentry_ship.py    http, batching, retry buffer, backoff, metrics
logsentry_agent.py   CLI, config, state, the multi-project run loop
```

`tail ← ship ← agent`. No cycles.

```bash
pip install -r requirements-dev.txt
pytest tests -q
```
