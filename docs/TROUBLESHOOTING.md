# Troubleshooting

## Start here, always

```bash
logsentry check                              # what is wrong, and how wrong
logsentry paths                              # where everything actually is
logsentry list                               # per project: files matched, backlog
journalctl -u logsentry-agent -n 100 --no-pager
```

`check` validates every key against the backend, expands every glob, opens every
file, and tests that the state and buffer directories are writable. It answers with
an exit code as well as text, so a cron job can use it directly:

| Code | Meaning | Collecting? |
|---|---|---|
| `0` | everything green | yes |
| `1` | warnings only — an unreadable path, a glob matching nothing, a backlog over 1000, clock skew | yes |
| `2` | broken — a rejected key, an unreachable backend, an unwritable state directory | partly or not at all |
| `3` | no usable config — missing, unparseable, or written by a newer agent | no |

`logsentry check --json` for scripting, `--quiet` for exit-code-only,
`--project SLUG` to narrow it down. There is a ready-made cron probe in
`deploy/logsentry-check.cron`.

---

## Where everything lives

| Path | | Safe to delete? |
|---|---|---|
| `/etc/logsentry/logsentry.yml` | **Yours.** Projects, keys, log paths. `run` never writes to it. | No — it holds your keys |
| `/var/lib/logsentry/logsentry.state.yml` | **The agent's.** Offsets, rotation fingerprints, server ids. | Yes — re-registers and re-reads |
| `/var/lib/logsentry/buffer/<slug>.jsonl` | Records held while the backend was unreachable. | Yes — but you lose those records |
| `/etc/logsentry/logsentry.yml.bak` | Backup from the last `add-project`/`remove`. **Contains keys.** | Yes |
| `/opt/logsentry/` | Code and venv. | Only via `uninstall.sh` |

`logsentry paths` prints the resolved values, which may differ from the above if
you use `--config` or `$LOGSENTRY_CONFIG`. Include its output in any bug report.

---

## Symptom → cause

### Nothing arrives

| Symptom | Cause and fix |
|---|---|
| No lines, no errors in the log | Almost always: no new lines since the saved offset. Confirm with `logsentry list` (does the file count look right?), then `logsentry run --from-start` once to prove the path works. |
| A large existing file is not backfilled | **Deliberate.** A file over 2 MB with no saved offset starts at the **end**, so adding one glob cannot ship 100 GB of history. `logsentry run --from-start` to backfill, or raise `tuning.start_from_zero_max_bytes`. |
| `logsentry check` warns "matches nothing" | The glob is correct but the app has not written yet, or the container is not running. Re-checked every 15s; harmless. |
| `not readable by this user` | Permissions. See below. |
| Lines appear but very late | `batch_max_seconds` is 2s and metrics are 10s — if it is much worse than that, look for a growing backlog in `logsentry list`, which means the backend is slow or was down. |

### Permissions

`not readable by this user` almost always means a **parent directory**, not the file.
The agent needs `r` on the file *and* `x` on every directory above it.

```bash
sudo -u logsentry head -c1 /var/www/app/storage/logs/laravel.log && echo readable
namei -l /var/www/app/storage/logs/laravel.log      # shows which level blocks you
```

- `/var/log/*` → `sudo usermod -aG adm logsentry`, then restart the service.
  (`install.sh` already does this.)
- App directories → give the group `x`, or add `logsentry` to the app's group.
- `/var/lib/docker/containers` → it is `0700 root:root` and **no group fixes it**.
  See [DOCKER.md](DOCKER.md).

### Keys and authentication

| Symptom | Cause and fix |
|---|---|
| `✗ Invalid API key` from `add-project` | Wrong key, or it was rotated. Copy it again from the project page. Nothing was written to your config. |
| One project stopped; the others are fine | Its key was rotated or the project was deactivated in the dashboard. **This is by design** — see below. |
| The service is `failed`, exit code **78** | *Every* project is deactivated. `logsentry check` says which and why. |

**The 401 path, in detail.** When a key dies, that project alone is deactivated:
its pending records are parked in `buffer/<slug>.jsonl`, its offsets are frozen and
written immediately, and a warning naming the project and its key prefix is printed
every five minutes so it cannot scroll past unnoticed. Every other project keeps
shipping. Nothing is lost — whatever had been read is replayed once a working key is
in place.

```bash
sudo logsentry remove <slug> --yes     # keeps the offsets
sudo logsentry add-project             # paste the new key, same paths
sudo systemctl restart logsentry-agent
```

**Exit 78** happens only when *all* projects are dead. The agent prints a summary,
flushes state, pauses 60 seconds and exits, so systemd marks the unit `failed` and
monitoring sees it. That is deliberate: a process that is alive but shipping
nothing is an invisible outage. The pause stops a supervisor hot-looping the backend.

### Startup failures

| Message | Fix |
|---|---|
| `this looks like a container and the hostname is 'a1b2c3d4e5f6'` | Set `LOGSENTRY_HOSTNAME` to the machine's real name. Shipping under a container id creates a new host in your dashboard on every restart, so the agent refuses rather than doing it quietly. |
| `references ${VAR} but that environment variable is not set` | Export it, use `${VAR:-default}`, or put the value in the file. It is never passed through literally — that would POST a nonsense key. |
| `two projects both derive the slug 'x'` | Two projects have names that slugify identically. Add an explicit `slug:` to one. |
| `host_root is /hostfs but that directory does not exist` | The bind mount is missing from your compose file. |
| `state_file ... is not writable by this user` | Ownership. `chown -R logsentry:logsentry /var/lib/logsentry`. |
| `was written by agent state version N` | The state file is from a newer agent. Upgrade, or delete the state file. |
| `is not valid YAML` | You hand-edited the config. `logsentry check` gives the line number; `logsentry.yml.bak` is the last good copy. |

### Network and delivery

| Symptom | Cause and fix |
|---|---|
| `backend unreachable` warnings | Expected while the backend restarts. Records go to `buffer/<slug>.jsonl` and replay automatically; backoff climbs 2s → 60s. Nothing is lost unless the buffer cap (5000/project) is hit, which is warned separately. |
| Backlog keeps growing | The backend is down, or slower than your log volume. `logsentry list` shows the depth per project. |
| `retry buffer full - dropped N oldest record(s)` | The backend has been unreachable long enough to hit `buffer_max_lines`. Raise it if you expect long outages. |
| `DROPPED 1 record - rejected as too large` | A single record exceeded a proxy's body limit even after truncation to 2000 chars. It names the `source_file`. Dropping is correct — re-buffering it would block everything queued behind it forever. |
| `DROPPED 1 record rejected with HTTP 422` | One malformed record was isolated by bisection and dropped; the rest of the batch went through. Its first 200 characters are logged. |
| Duplicate lines after a crash | **Expected.** Delivery is at-least-once: if the process is killed between a successful POST and the offset write, those records ship again. |
| Timestamps look wrong in the dashboard | Clock skew. `logsentry check` warns above 120s. Fix NTP on the host. |

### Rotation

| Symptom | Cause |
|---|---|
| `app.log rotated → re-reading from the top` in the log | Normal. One of three signals fired: inode change (POSIX), size-shrank-plus-ctime (Windows), or the head signature changed (catches `copytruncate` on both). |
| Occasional duplicate lines around a rotation | The signals deliberately fail toward re-reading rather than losing lines. A few duplicates beat a gap. |
| A rotated file is being tailed as if it were live | Your `defaults.exclude` no longer contains `*.[0-9]` / `*.gz`. |

### Multi-project

| Symptom | Cause |
|---|---|
| `state file was written by host X, this host is Y` | You copied `logsentry.state.yml` between machines. Harmless — the agent re-registers. Copy only `logsentry.yml` next time. |
| `the API key changed - re-registering and re-reading its files` | That slug's key differs from the one in the state file, so its offsets were discarded on purpose — the slug now points at a different project. |
| The same CPU value under several projects | Correct. Host metrics are host-wide and are sent once per project so every dashboard has a live chart. `metrics: false` per project to opt out. |
| One slow backend delays other projects | One thread is shared. Bounded by a 5s connect timeout and the per-project backoff gate. See [MULTI_PROJECT.md](MULTI_PROJECT.md). |
| `now watching <path>` appearing repeatedly | A glob is matching files that keep appearing and disappearing — often container logs on a redeploy loop. |

---

## Recovery recipes

### Re-read one file from the beginning

```bash
sudo systemctl stop logsentry-agent
sudo -u logsentry logsentry run --project <slug> --from-start --once
sudo systemctl start logsentry-agent
```

### Reset one project, leaving the others alone

```bash
sudo systemctl stop logsentry-agent
sudo logsentry remove <slug> --yes --purge-state
sudo logsentry add-project
sudo systemctl start logsentry-agent
```

### Full reset (keys kept)

```bash
sudo systemctl stop logsentry-agent
sudo rm /var/lib/logsentry/logsentry.state.yml
sudo rm -rf /var/lib/logsentry/buffer/*
sudo systemctl start logsentry-agent
```

Every project re-registers and files are re-read according to the size rule.

### Pause a noisy project without losing its place

```bash
sudo logsentry disable <slug>
sudo systemctl restart logsentry-agent
# later
sudo logsentry enable <slug>
sudo systemctl restart logsentry-agent
```

`disable` keeps the offsets, so resuming does not re-send anything.

### Recover a config you broke by hand

```bash
sudo cp /etc/logsentry/logsentry.yml.bak /etc/logsentry/logsentry.yml
logsentry check
```

`add-project` and `remove` write that backup before every edit — and if the result
would not parse, or would alter a project they were not asked to touch, they abandon
the write and leave your file byte-identical rather than saving something broken.

---

## Reporting a problem

Include:

```bash
logsentry --version
logsentry paths
logsentry check --json
journalctl -u logsentry-agent -n 200 --no-pager
```

**Redact your API keys.** `logsentry list` and `check` only ever print a 12-character
prefix, but `logsentry.yml` itself holds them in full, so do not paste that file.
