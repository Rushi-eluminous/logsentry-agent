# LogSentry Agent — Production Runbook

Every command you will need, in the order you will need them.
One agent per server. That one agent collects for **every project on the server**,
each with its own API key and its own log paths.

The command you actually have to remember is **`sudo ./install.sh`**.
Run it the first time to install. Run the _same_ command months later to add
another project — it notices the agent is already there, skips the install, and
goes straight to asking which project to add.

> **Jump to:** [First install](#1-first-install-on-a-server) ·
> [Add another project](#2-add-another-project-to-a-server-that-already-has-the-agent) ·
> [Everyday commands](#3-everyday-commands) ·
> [Managing projects](#4-managing-projects) ·
> [Docker apps](#5-collecting-from-apps-that-run-in-docker) ·
> [Agent in Docker](#6-running-the-agent-itself-in-docker) ·
> [New server](#7-moving-to-a-new-server) ·
> [Upgrading](#8-upgrading) ·
> [Uninstall](#9-uninstall) ·
> [Troubleshooting](#10-troubleshooting)

---

## 1. First install on a server

You need the project's **API key** from the LogSentry dashboard (it is shown once,
when the project is created) and the **absolute paths** of the log files you want
collected.

```bash
git clone https://github.com/Rushi-eluminous/logsentry-agent.git
cd logsentry-agent
sudo ./install.sh --server-url https://logsentry.example.com
```

The dashboard's project page prints that block with your own backend URL already
in it — copy it rather than typing the address.

It then asks two things:

| It asks         | You answer                                                                            |
| --------------- | ------------------------------------------------------------------------------------- |
| Project API key | paste it; it is validated against the backend before anything is written              |
| Log file paths  | one per line, blank line to finish. Globs are fine: `/var/www/app/storage/logs/*.log` |

Leave `--server-url` off and it asks for the backend URL first — the address of
your LogSentry dashboard, e.g. `https://logsentry.example.com`. On a server that
already has the agent the flag is ignored: the backend in
`/etc/logsentry/logsentry.yml` wins.

What it does, in order:

```
1. Agent          python check, creates the `logsentry` system user, installs to
                  /opt/logsentry with its own venv, installs the `logsentry`
                  command and the systemd unit
2. Configuration  writes /etc/logsentry/logsentry.yml (chmod 600 — it holds keys)
3. Projects       validates your key, checks every path is really readable,
                  appends the project, registers this server with the backend
4. Service        enables and starts logsentry-agent, then runs a health check
```

Verify:

```bash
logsentry list                        # what this server is collecting
logsentry check                       # health; exit 0 means everything is fine
journalctl -u logsentry-agent -f      # watch lines ship
```

Within a couple of seconds new log lines appear in the dashboard's Live Logs, and
within ten seconds the CPU/RAM chart starts filling in.

**No root is needed at runtime.** The agent runs as the unprivileged `logsentry`
user. `sudo` is only needed by the installer, to create the user and the service.
The one exception is reading other containers' stdout — see [section 5](#5-collecting-from-apps-that-run-in-docker).

<details>
<summary>Fully scripted install (Ansible, re-imaging, no prompts)</summary>

```bash
sudo ./install.sh \
  --server-url https://logsentry.example.com \
  --key "$LOGSENTRY_KEY" \
  --name "Payments API" \
  --path /var/www/payments/storage/logs/laravel.log \
  --path /var/log/nginx/payments-error.log \
  --yes
```

`--key-env VAR` and `--key-file /path` work instead of `--key` if you would rather
not put a key on the command line, where it lands in shell history and `ps`.

</details>

---

## 2. Add another project to a server that already has the agent

**Same command.** It works out that the agent is already installed.

```bash
cd logsentry-agent
sudo ./install.sh
```

```
  LogSentry Agent  v0.2.0

1. Agent
  ✓ agent v0.2.0 already installed — skipping install

2. Configuration
  ✓ already configured — /etc/logsentry/logsentry.yml
  backend: https://logsentry.example.com

  Projects already collecting on this server:
    ✓ Payments API
        slug     payments-api
        key      ls_prod_9f4c…
        files    2 matched
    ✓ CRM
        slug     crm
        key      ls_prod_1b7e…
        files    1 matched

3. Projects

  Add a project to this server now? [Y/n] y
  Project API key: ****************************************
  ✓ Key accepted by https://logsentry.example.com

  Which log files should this project collect?
  1) /var/www/shop/storage/logs/*.log
     ✓ /var/www/shop/storage/logs/*.log → 3 file(s)
  2)

  ✓ Added "Shop" to /etc/logsentry/logsentry.yml  (backup: …/logsentry.yml.bak)
  ✓ Registered this server ("web-prod-01") with the project

  Add a project to this server now? [Y/n] n

4. Service
  ✓ restarted logsentry-agent — every project resumes at the byte it stopped at
```

**Nothing already collecting is disturbed.** Adding a project appends to the
config file and restarts the service; every existing project resumes at the exact
byte offset it stopped at, so there is no gap and nothing is re-sent.

If you would rather not use the installer, the same thing without it:

```bash
sudo logsentry add-project
sudo systemctl restart logsentry-agent
```

---

## 3. Everyday commands

```bash
logsentry list                        # every project, its key prefix, its files
logsentry check                       # health check; the exit code is the answer
logsentry paths                       # where the config, state and buffer live
logsentry --version

sudo systemctl status  logsentry-agent
sudo systemctl restart logsentry-agent      # safe any time; offsets are kept
sudo systemctl stop    logsentry-agent      # flushes cleanly on the way out
journalctl -u logsentry-agent -f            # live output
journalctl -u logsentry-agent --since "1 hour ago"
```

`logsentry check` exit codes — designed so a cron job or monitoring probe can use
them directly (there is a ready-made one in `deploy/logsentry-check.cron`):

| Code | Meaning                                                                                                       |
| ---- | ------------------------------------------------------------------------------------------------------------- |
| `0`  | everything green                                                                                              |
| `1`  | warnings only — an unreadable path, a glob matching nothing, a large backlog, a clock skew. Still collecting. |
| `2`  | broken — a rejected API key, an unreachable backend, an unwritable state directory                            |
| `3`  | no usable config at all                                                                                       |

```bash
logsentry check --json                # for scripts
logsentry check --quiet               # prints nothing; only the exit code
logsentry check --project payments-api
```

### Where everything lives

| Path                                          | What it is                                                                                                           |
| --------------------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| `/etc/logsentry/logsentry.yml`                | **Yours.** Every project, its key, its log paths. `chmod 600`. `run` never writes to it.                             |
| `/var/lib/logsentry/logsentry.state.yml`      | **The agent's.** Byte offsets, rotation fingerprints, server ids. Delete it and the agent re-registers and re-reads. |
| `/var/lib/logsentry/buffer/<slug>.jsonl`      | Records held while the backend was unreachable. Only exists while there are any.                                     |
| `/opt/logsentry/`                             | The agent and its venv.                                                                                              |
| `/etc/systemd/system/logsentry-agent.service` | The service.                                                                                                         |

---

## 4. Managing projects

```bash
sudo logsentry add-project                    # interactive
sudo logsentry add-project --key "$K" --path /var/log/app.log --yes

logsentry list                                # slugs, keys (prefix only), files

sudo logsentry disable crm                    # pause; keeps the config and offsets
sudo logsentry enable  crm                    # resume from the exact byte it stopped at

sudo logsentry remove crm                     # DRY RUN — shows the lines it would delete
sudo logsentry remove crm --yes               # actually do it
sudo logsentry remove crm --yes --purge-state # ...and forget its offsets and buffer

sudo systemctl restart logsentry-agent        # after any of the above
```

Prefer `disable` over `remove` when you are unsure — it is reversible and keeps
the byte offsets, so resuming does not re-send anything.

### After rotating a key in the dashboard

Rotating a key kills the old one immediately. The agent notices on its next POST
and **stops that project only** — every other project on the server keeps
shipping — and it prints a loud warning every five minutes until you fix it:

```
  ✗ ====================================================================
  ✗ PROJECT "CRM" HAS STOPPED COLLECTING
  ✗   reason : the backend rejected the API key (401: …)
  ✗   key    : ls_prod_1b7e…
  ✗   Everything already read is safe on disk and will be sent once this
  ✗   is fixed. Every other project on this server is still shipping.
```

Fix:

```bash
sudo logsentry remove crm --yes         # keeps the offsets
sudo logsentry add-project              # paste the new key, same paths
sudo systemctl restart logsentry-agent
```

Nothing is lost. Whatever the agent had already read was parked on disk when the
key died and is replayed as soon as a working key is in place.

### Editing the config by hand

Perfectly fine — it is your file, and `run` never writes to it.

```bash
sudo nano /etc/logsentry/logsentry.yml
logsentry check                         # catches mistakes before you restart
sudo systemctl restart logsentry-agent
```

`logsentry.example.yml` in this repo documents every option with comments.

---

## 5. Collecting from apps that run in Docker

**Read this first.** `/var/lib/docker/containers` is `0700 root:root`. An agent
running as the unprivileged `logsentry` user **cannot read it**, and no group
membership changes that — being in the `docker` group grants access to the
_socket_, not to those files. There are three honest options:

| Option                                                                                                                  | Verdict                                                           |
| ----------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------- |
| Have the app write to a bind-mounted directory on the host                                                              | **Best.** Then it is just a normal path and none of this applies. |
| Run the agent as a container with that directory mounted read-only ([section 6](#6-running-the-agent-itself-in-docker)) | **Recommended** when you need container stdout.                   |
| Run the agent natively as root                                                                                          | Works. Gives up the unprivileged-service property.                |

### The app writes to a mounted directory (the easy case)

Nothing special — it is a file path:

```bash
sudo logsentry add-project --key "$K" --path '/srv/myapp/logs/*.log' --yes
```

### The app only writes to stdout

Find the log files:

```bash
sudo logsentry discover-docker            # human readable
sudo logsentry discover-docker --yaml     # paste-ready config block
```

This reads the Docker socket **once, right now**. The agent never touches the
socket while it runs. Containers not using the `json-file` log driver are listed
and skipped with a note — Docker's `local` driver is protobuf-framed and cannot
be tailed as a file at all.

Then in `/etc/logsentry/logsentry.yml`:

```yaml
log_paths:
  # A glob, so a redeployed container (new id, new path) is picked up on its
  # own within 15 seconds. Pinning one container id would break on every deploy.
  - path: /var/lib/docker/containers/*/*-json.log
    format: docker-json
    service: "docker:{container_id}"
```

`format: docker-json` unwraps Docker's `{"log": "...", "stream": "...", "time": "..."}`
envelope, rejoins lines longer than 16 KiB that Docker split across several
records, and falls back to the envelope's timestamp when the line itself has none.
Normal multi-line stack-trace joining then happens on top of that as usual.

`{container_id}` becomes the short container id. `discover-docker --yaml` emits
real container names instead, which read better if you do not need the glob.

> **`stderr` does not become `ERROR`.** Python's `logging`, uvicorn, nginx and
> most Go apps write _everything_ to stderr, so treating it as an error level
> would file an Issue for every INFO line. `meta.stream` is always recorded, and
> `stderr_level: ERROR` on a source opts in for a container you know writes
> structured stderr.

---

## 6. Running the agent itself in Docker

Use this when your apps are containerised, or when you would rather not install
Python on the host. Otherwise `./install.sh` is simpler.

```bash
git clone https://github.com/Rushi-eluminous/logsentry-agent.git
cd logsentry-agent
cp .env.example .env
```

Set in `.env`:

```ini
LOGSENTRY_HOSTNAME=web-prod-01     # REQUIRED — the machine's real name
LOGSENTRY_HOST_ROOT=/hostfs
APP_LOG_DIR=/srv                   # where your apps write
```

```bash
touch logsentry.yml
docker compose up -d
docker compose exec agent logsentry add-project      # repeatable, any time
docker compose restart agent
```

Everyday commands are the same, prefixed:

```bash
docker compose exec agent logsentry list
docker compose exec agent logsentry check
docker compose logs -f agent
```

Three things this file gets right, and why:

- **`LOGSENTRY_HOSTNAME` is mandatory.** Inside a container `gethostname()` is a
  12-hex container id. Shipping under that would create a brand-new Server row in
  your dashboard on every restart, so the agent refuses to start instead — and
  compose fails loudly rather than coming up broken.
- **`logsentry.yml` is mounted read-write.** `run` never writes to it, but
  `docker compose exec agent logsentry add-project` does, and that is the
  supported way to add project #2 here.
- **State is on a named volume.** Offsets survive `docker compose down`, so a
  restart does not re-read every log file from the top.

Your config keeps **real host paths** (`/srv/myapp/logs/app.log`, never
`/hostfs/...`). `LOGSENTRY_HOST_ROOT` is applied only when a file is opened, so
the same `logsentry.yml` works native or containerised and switching between them
never resets an offset.

To collect other containers' stdout, uncomment the
`/var/lib/docker/containers` mount **and** the `user: "0:0"` line in
`docker-compose.yml` — see [section 5](#5-collecting-from-apps-that-run-in-docker)
for why root is unavoidable there.

---

## 7. Moving to a new server

Copy **`logsentry.yml` only**. Never copy `logsentry.state.yml`.

```bash
# on the new machine
git clone https://github.com/Rushi-eluminous/logsentry-agent.git
cd logsentry-agent
sudo ./install.sh --no-project              # install, no prompts

sudo cp /path/from/old/logsentry.yml /etc/logsentry/logsentry.yml
sudo chown logsentry:logsentry /etc/logsentry/logsentry.yml
sudo chmod 600 /etc/logsentry/logsentry.yml

logsentry check
sudo systemctl restart logsentry-agent
```

The same key can be used from any number of servers. The backend keeps one
`Server` row per (project, hostname), so each machine appears separately in the
dashboard and the original host is never interrupted.

Two things to know:

- **`hostname:` should stay unset** in `logsentry.yml` on a native install.
  Unset means "ask the machine", which is exactly what makes the file portable.
  If it is set, the new server will report itself as the old one.
- **The state file is per-machine.** If you copy it anyway, the agent notices the
  hostname changed, discards every `server_id` and re-registers — it will not post
  into the other machine's rows. It keeps the byte offsets, which are harmless.

---

## 8. Upgrading

```bash
cd logsentry-agent
git pull
sudo ./install.sh --upgrade
```

`--upgrade` re-copies the code, refreshes dependencies and restarts the service
without asking about projects. Your config, offsets and buffered records are all
untouched, so collection resumes exactly where it paused.

Read `CHANGELOG.md` first — it lists behaviour changes, not just fixes.

<details>
<summary>Coming from agent v0.1.0 (the single-file, one-project version)</summary>

```bash
sudo ./install.sh --no-project
sudo logsentry migrate --from /opt/logsentry-old
sudo systemctl restart logsentry-agent
```

`migrate` carries over the key, the log paths **and the saved byte offsets**, so
nothing is re-sent. Without it, cutting over re-reads every log file from the top.

</details>

---

## 9. Uninstall

```bash
cd logsentry-agent
sudo ./uninstall.sh              # stops it, removes the software
sudo ./uninstall.sh --purge      # ALSO deletes your config (keys) and offsets
```

Without `--purge`, `/etc/logsentry` and `/var/lib/logsentry` are kept, so
re-running `install.sh` later resumes with the same projects at the same offsets.

---

## 10. Troubleshooting

Start here, always:

```bash
logsentry check
logsentry paths
journalctl -u logsentry-agent -n 100 --no-pager
```

| Symptom                                                                     | Cause and fix                                                                                                                                                                                                                                     |
| --------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `✗ Invalid API key`                                                         | Wrong or rotated key. Copy it again from the project page, then `logsentry remove <slug> --yes && logsentry add-project`.                                                                                                                         |
| One project stopped, the rest are fine                                      | Its key was rotated or the project was deactivated. The warning in the log names it. This is by design — one dead key never takes the others down.                                                                                                |
| The service is in `failed` and exited **78**                                | _Every_ project is deactivated. `logsentry check` will say which and why. Exiting is deliberate: a process that is alive but shipping nothing is an invisible outage.                                                                             |
| `not readable by this user`                                                 | Permissions. On Linux the agent needs `r` on the file **and** `x` on **every** parent directory. Check with `sudo -u logsentry head -c1 /path/to/app.log`. For `/var/log/*`, `sudo usermod -aG adm logsentry` (the installer already tries this). |
| Nothing ships and there are no errors                                       | Most likely no new lines since the saved offset. Confirm with `logsentry list` (look at the file count) or run once with `--from-start`.                                                                                                          |
| A big file is not being backfilled                                          | Deliberate. A file over 2 MB that the agent has never seen starts at the **end**, so adding one glob cannot ship 100 GB of history. `sudo -u logsentry logsentry run --from-start` once to backfill, or lower `tuning.start_from_zero_max_bytes`. |
| `logsentry check` warns about a glob matching nothing                       | Normal if the app has not written yet, or if a container is not running. It is re-checked every 15 seconds.                                                                                                                                       |
| "backend unreachable" warnings                                              | Expected while the backend restarts. Records go to `buffer/<slug>.jsonl` and replay automatically; backoff climbs 2s → 60s. Nothing is lost unless the buffer cap (5000 records/project) is hit.                                                  |
| Agent refuses to start: "this looks like a container and the hostname is …" | Set `LOGSENTRY_HOSTNAME` to the machine's real name. Shipping under a container id would create a new Server row on every restart.                                                                                                                |
| Timestamps in the dashboard look wrong                                      | Clock skew. `logsentry check` warns above 120s. Fix NTP on the host.                                                                                                                                                                              |
| `state file was written by host X, this host is Y`                          | You copied `logsentry.state.yml` between machines. Harmless — the agent re-registers. Copy only `logsentry.yml` next time.                                                                                                                        |
| Duplicate lines after a crash                                               | Expected. Delivery is **at-least-once**: if the process is killed between a successful POST and the offset write, those records ship again.                                                                                                       |
| Container stdout logs are unreadable                                        | `/var/lib/docker/containers` is `0700 root:root`. See [section 5](#5-collecting-from-apps-that-run-in-docker).                                                                                                                                    |
| `discover-docker` skipped my container                                      | It is not using the `json-file` log driver. Docker's `local` driver cannot be tailed as a file — switch the driver, or have the app write to a real file.                                                                                         |

### Two behaviours that surprise people, and are on purpose

**One dead project does not stop the others.** A 401 deactivates that project
alone, parks whatever it had already read on disk, and repeats a warning every
five minutes. Every other project keeps shipping. Only when _all_ of them are
dead does the process exit (code 78), so your supervisor notices.

**Nothing in memory is ever the only copy.** A record is either at the backend or
in `buffer/<slug>.jsonl` before its offset advances. Stopping the service, losing
the network, or rotating a key does not lose lines.

### Reset one project without touching the others

```bash
sudo systemctl stop logsentry-agent
sudo logsentry remove <slug> --yes --purge-state
sudo logsentry add-project
sudo systemctl start logsentry-agent
```

### Complete reset

```bash
sudo systemctl stop logsentry-agent
sudo rm /var/lib/logsentry/logsentry.state.yml
sudo rm -rf /var/lib/logsentry/buffer/*
sudo systemctl start logsentry-agent
```

The config and its keys are untouched; the agent re-registers every project and
re-reads files according to the size rule above.
