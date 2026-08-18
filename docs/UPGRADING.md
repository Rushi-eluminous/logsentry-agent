# Upgrading

## Routine upgrade (0.2.x → 0.2.y)

```bash
cd logsentry-agent
git pull
sudo ./install.sh --upgrade
```

`--upgrade` re-copies the code, refreshes dependencies and restarts the service
without asking about projects. Your config, offsets and buffered records are
untouched, so collection resumes at the exact byte it paused at.

Read [CHANGELOG.md](../CHANGELOG.md) first — it lists behaviour changes, not just
fixes.

Docker:

```bash
git pull
docker compose up -d --build
```

The state volume persists, so nothing is re-read.

---

## 0.1.0 → 0.2.0

0.1.0 was one file, one config, one project per install. 0.2.0 is one install per
**server**, serving every project on it.

### What changes on disk

| 0.1.0 | 0.2.0 |
|---|---|
| `config.yaml` — one project | `logsentry.yml` — a `projects:` list |
| `.offsets.json` | `logsentry.state.yml` (all projects, plus server ids) |
| `.retry-buffer.jsonl` | `buffer/<slug>.jsonl`, one per project |
| everything beside the script | `/etc/logsentry/` and `/var/lib/logsentry/` |
| `python logsentry_agent.py run` | `logsentry run` (a shim is installed) |

### Migrate

**Do not skip the migrate step.** Without it the agent has no saved offsets and
re-reads every configured log file from the top — which re-sends the whole history
and counts against your account.

```bash
# 1. Install alongside the old one. --no-project because migrate adds it.
git clone https://github.com/Rushi-eluminous/logsentry-agent.git
cd logsentry-agent
sudo ./install.sh --no-project --server-url https://logsentry.example.com

# 2. Stop the old agent so the two never tail the same file at once.
sudo systemctl stop logsentry-agent-old      # or however you were running it

# 3. Import the key, the log paths AND the byte offsets.
sudo logsentry migrate --from /opt/logsentry-old

# 4. Check, then start.
logsentry check
sudo systemctl start logsentry-agent
```

`migrate` reads the old `config.yaml` and `.offsets.json`, appends an equivalent
project block to `logsentry.yml`, seeds the state file with the old offsets
verbatim (the field names are identical, so it is a straight copy), carries over
the old `server_id`, and moves `.retry-buffer.jsonl` to `buffer/<slug>.jsonl` so
anything queued during the cutover still gets delivered.

`--slug my-slug` if you want a specific slug rather than one derived from the old
`project_name`.

If there is no `logsentry.yml` yet, `migrate` prints the block for you to paste
instead of writing anything.

### Then remove the old install

Once you have confirmed lines are arriving:

```bash
sudo rm -rf /opt/logsentry-old
```

### Adding your other projects

This is the point of the upgrade. For every other project that was running its own
copy of the agent on this server:

```bash
sudo ./install.sh          # detects the install, skips it, asks for the next project
```

Then delete that project's old agent directory and service unit.

---

## Behaviour changes to expect

Full detail in [CHANGELOG.md](../CHANGELOG.md). The ones that will actually change
what you see:

**Large new files start at the end.** Any file with no saved offset that is bigger
than 2 MB is opened at its end. `migrate` carries your offsets over, so this only
affects files you add *later*. If you deliberately want a backfill:
`logsentry run --from-start`, or raise `tuning.start_from_zero_max_bytes`.

**A rotated key no longer kills the agent.** 0.1.0 exited on 401. Now that project
alone is deactivated — with its records parked on disk and a warning every five
minutes — and everything else keeps shipping. The process exits (code 78) only when
every project is dead.

**Issues show a real hostname.** The agent now sends `meta.host` and `meta.service`,
which the backend prefers over the server UUID and the logger name. Issues created
before the upgrade keep their old grouping; new ones will read `web-prod-01 / nginx`
instead of `b6cb4acb-f9e4-…`.

**Oversized and malformed records are dropped, not retried forever.** In 0.1.0 one
bad record poisoned the retry buffer permanently and everything behind it never
arrived. Now it is isolated and dropped with a warning naming its `source_file`.

**Your config is no longer rewritten by the running agent.** `logsentry.yml` is
yours; state lives in a separate file. You can edit it by hand while the agent runs
(then `logsentry check` and restart).

**Containers must declare a hostname.** If you run the agent in Docker, set
`LOGSENTRY_HOSTNAME`. The agent refuses to start under a container id, because that
created a new Server row on every restart.

---

## Rolling back

The 0.2.0 state file is not readable by 0.1.0, but nothing is destroyed:

```bash
sudo systemctl stop logsentry-agent
# put the old agent back, with its config.yaml and .offsets.json
```

If you already deleted the old install, reconstruct `config.yaml` from
`/etc/logsentry/logsentry.yml` (`server_url`, `api_key`, `log_paths` for the one
project) and `.offsets.json` from the `files:` block of that project in
`/var/lib/logsentry/logsentry.state.yml` — the per-file fields (`offset`, `inode`,
`ctime`, `head`) are byte-for-byte the same shape 0.1.0 wrote.

Keep `/var/lib/logsentry/` until you are confident, and prefer `uninstall.sh`
without `--purge`, which leaves both the config and the state in place.
