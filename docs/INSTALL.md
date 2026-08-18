# Installing the agent

One agent per server. It collects for **every project on that server**.

- [Linux (recommended)](#linux)
- [Required permissions](#required-permissions) ← read this if anything is unreadable
- [Docker](#docker)
- [Windows](#windows)
- [macOS](#macos)
- [What the installer actually does](#what-the-installer-actually-does)

---

## Linux

```bash
git clone https://github.com/Rushi-eluminous/logsentry-agent.git
cd logsentry-agent
sudo ./install.sh --server-url https://logsentry.example.com
```

Your project page in the dashboard prints this exact block with your own backend
URL already in it — copy it from there. Drop `--server-url` and the installer asks
for the URL instead; on a server that already has the agent the flag is ignored and
the saved backend is kept.

It then asks for a project API key and the log paths to collect, installs a systemd
service, and starts collecting.

**Run the same command again whenever you add another project to that server.** It
detects the existing install, skips it, lists what is already collecting, and asks
for the next project. Nothing already running is interrupted.

Requires Python 3.9+. On a minimal Debian/Ubuntu image you may need
`apt-get install -y python3 python3-venv` first — the installer says so if it does.

Verify:

```bash
logsentry list
logsentry check
journalctl -u logsentry-agent -f
```

### Scripted (Ansible, re-imaging)

```bash
sudo ./install.sh \
  --server-url https://logsentry.example.com \
  --key "$LOGSENTRY_KEY" \
  --name "Payments API" \
  --path '/var/www/payments/storage/logs/*.log' \
  --yes
```

| Flag                                         |                                                                               |
| -------------------------------------------- | ----------------------------------------------------------------------------- |
| `--server-url URL`                           | backend address (first install only)                                          |
| `--key K` / `--key-env VAR` / `--key-file F` | the project key; the env and file forms keep it out of shell history and `ps` |
| `--path P`                                   | repeatable; globs allowed                                                     |
| `--name N`                                   | display name                                                                  |
| `--yes`                                      | never prompt (needs `--key` and at least one `--path`)                        |
| `--no-project`                               | install or upgrade only, skip the project step                                |
| `--upgrade`                                  | re-copy the code, refresh dependencies, restart                               |

---

## Required permissions

**No root and no Administrator is needed at runtime**, as long as the user running
the agent can read the log files. `sudo` is needed once, by the installer, to
create the service user and the systemd unit.

| Need                                            | Linux                                                                                                                                                                                                            | Windows                                               |
| ----------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------- |
| Read the log files                              | the agent user needs `r` on the file **and** `x` on every parent directory. For `/var/log/*` add it to the `adm` group (`usermod -aG adm logsentry`) — **root is not required**. `install.sh` does this for you. | read permission on the folder. **No admin required.** |
| System CPU / RAM / disk % via psutil            | none — unprivileged                                                                                                                                                                                              | none — unprivileged                                   |
| Per-process details of _other users'_ processes | root (we do not need this)                                                                                                                                                                                       | admin (not needed)                                    |
| Outbound network to the backend                 | outbound TCP to the backend port                                                                                                                                                                                 | outbound TCP                                          |
| Run as a service                                | `systemd` — sudo once, to install the unit                                                                                                                                                                       | NSSM or Task Scheduler                                |
| **Read another container's stdout**             | **root** — `/var/lib/docker/containers` is `0700 root:root`. See [DOCKER.md](DOCKER.md).                                                                                                                         | n/a                                                   |

`psutil.cpu_percent()`, `virtual_memory()` and `disk_usage()` read `/proc` and the
Win32 performance counters, both readable by any local user. The agent never
inspects other users' processes, so it never touches the privileged paths in psutil.

**The `x`-on-every-parent-directory rule catches people out.** A file can be
world-readable and still unreachable because a directory above it is `0700`. Check
the real thing rather than the mode bits:

```bash
sudo -u logsentry head -c1 /var/www/app/storage/logs/laravel.log && echo readable
```

`logsentry check` runs exactly this test — it opens each file and reads a byte,
rather than trusting `os.path.exists`, which happily passes on a file you cannot open.

---

## Docker

Use this when your apps run in containers, or when you would rather not install
Python on the host. Otherwise the native install is simpler — no mounts, no
`host_root`, no hostname to override.

```bash
git clone https://github.com/Rushi-eluminous/logsentry-agent.git
cd logsentry-agent
cp .env.example .env
```

Set in `.env`:

```ini
LOGSENTRY_HOSTNAME=web-prod-01     # REQUIRED — this machine's real name
LOGSENTRY_HOST_ROOT=/hostfs
APP_LOG_DIR=/srv                   # where your apps write
```

```bash
touch logsentry.yml
docker compose up -d
docker compose exec agent logsentry add-project     # repeatable, any time
docker compose restart agent
```

Three things to understand:

- **`LOGSENTRY_HOSTNAME` is mandatory.** Inside a container `gethostname()` returns
  a 12-hex container id. The backend keys `Server` rows on (project, hostname), so
  shipping under that would create a new host in your dashboard on every restart.
  The agent refuses to start rather than do that quietly.
- **Host paths stay host paths.** `logsentry.yml` holds `/srv/app/logs/app.log`,
  never `/hostfs/srv/...`. `LOGSENTRY_HOST_ROOT` is applied only when a file is
  opened, so the same config works native or containerised and switching between
  them never resets a byte offset.
- **`logsentry.yml` is mounted read-write.** `run` never writes to it, but
  `add-project` does, and that is how you add project #2 here.

To collect other containers' stdout you also need the
`/var/lib/docker/containers` mount and `user: "0:0"` — both are in
`docker-compose.yml`, commented out. Read [DOCKER.md](DOCKER.md) first.

---

## Windows

There is no installer. Run it directly or as a service.

```powershell
git clone https://github.com/Rushi-eluminous/logsentry-agent.git
cd logsentry-agent
pip install -r requirements.txt

python logsentry_agent.py init --server-url http://your-backend:8000
python logsentry_agent.py add-project
python logsentry_agent.py run
```

`init` writes `logsentry.yml` next to the script, and every command finds it there.

Rotation detection works but leans on different signals than on Linux: `st_ino` is
unreliable on Windows, so the agent uses size-shrunk-below-offset plus `st_ctime`
(which is _creation_ time there) plus a signature of the file's first 64 bytes.
`host_root` is rejected on Windows — it only means anything for a Linux container.

**As a service**, with [NSSM](https://nssm.cc/):

```powershell
nssm install LogSentryAgent "C:\Python312\python.exe" "C:\logsentry-agent\logsentry_agent.py run"
nssm set LogSentryAgent AppDirectory C:\logsentry-agent
nssm start LogSentryAgent
```

Or a Task Scheduler task set to "Run whether user is logged on or not". Neither
needs the highest-privileges checkbox.

---

## macOS

Same as Windows — run it directly, or wrap it in a `launchd` plist. Everything
except `host_root` behaves as it does on Linux, including inode-based rotation
detection.

```bash
pip3 install -r requirements.txt
python3 logsentry_agent.py init --server-url http://your-backend:8000
python3 logsentry_agent.py add-project
python3 logsentry_agent.py run
```

---

## What the installer actually does

Every step re-checks itself, which is what makes re-running safe.

```
1. Agent
   python3 >= 3.9                       stops with the distro's install line if missing
   useradd --system logsentry           skipped if the user exists
   usermod -aG adm logsentry            so /var/log is readable without root
   /opt/logsentry/                      the three .py files + requirements.txt,
                                        ALWAYS re-copied — this is also the upgrade path
   /opt/logsentry/venv/                 created once, dependencies refreshed each run
   /etc/logsentry/  /var/lib/logsentry/ owned by logsentry, 750
   /usr/local/bin/logsentry             the CLI shim, so every documented command works
   systemd unit + daemon-reload

2. Configuration
   no config  -> asks for the backend URL, runs `logsentry init`
   config     -> prints the backend it points at and lists the projects already collecting

3. Projects
   loops `logsentry add-project` until you say no
   nothing here touches an existing project's block, offsets or in-flight buffer

4. Service
   not running -> systemctl enable --now
   running     -> systemctl restart   (projects resume at their exact saved offsets)
   then runs `logsentry check`
```

Installed layout:

| Path                                          |                                                              |
| --------------------------------------------- | ------------------------------------------------------------ |
| `/etc/logsentry/logsentry.yml`                | **Yours.** Projects, keys, log paths. `chmod 600`.           |
| `/var/lib/logsentry/logsentry.state.yml`      | **The agent's.** Offsets, rotation fingerprints, server ids. |
| `/var/lib/logsentry/buffer/<slug>.jsonl`      | Records held while the backend was unreachable.              |
| `/opt/logsentry/`                             | Code and venv.                                               |
| `/usr/local/bin/logsentry`                    | The CLI.                                                     |
| `/etc/systemd/system/logsentry-agent.service` | The service.                                                 |

### Uninstall

```bash
sudo ./uninstall.sh            # stops it, removes the software
sudo ./uninstall.sh --purge    # ALSO deletes your config (keys) and offsets
```

Without `--purge`, re-running `install.sh` later resumes with the same projects at
the same byte offsets.
