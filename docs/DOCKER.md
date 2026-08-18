# Collecting logs from apps that run in Docker

## Read this first: the permission problem

**`/var/lib/docker/containers` is `0700 root:root`.**

An agent running as the unprivileged `logsentry` user **cannot read it**, and no
group membership fixes that. Being in the `docker` group grants access to the
*socket* — it does not change the mode bits on those directories. This surprises
people on install day more than anything else in this project, so it is the first
thing on the page.

Your options, honestly ranked:

| Option | Verdict |
|---|---|
| **Have the app write to a bind-mounted directory on the host** | **Best.** Then it is an ordinary file path and none of this applies. |
| **Run the agent as a container**, with that directory mounted read-only and `user: "0:0"` | **Recommended** when you genuinely need container stdout. Root is confined to the agent container, which mounts one directory read-only. |
| Run the agent natively as root | Works. Gives up the unprivileged-service property for the whole agent. |
| `setfacl -R -m u:logsentry:rX /var/lib/docker/containers` | **Fragile — not recommended.** The Docker daemon creates a new directory per container, and a default ACL on a daemon-managed tree is easy to lose on a Docker upgrade. It fails silently, by which time you have lost logs. |

---

## Option 1 — the app writes to a mounted directory

If you control the app's compose file, this is much the easiest path:

```yaml
services:
  myapp:
    volumes:
      - /srv/myapp/logs:/app/logs
```

Then the agent just reads a path:

```bash
sudo logsentry add-project --key "$KEY" --path '/srv/myapp/logs/*.log' --yes
```

Nothing in the rest of this document matters. No `format:`, no root, no socket.

---

## Option 2 — reading container stdout

### Find the log files

```bash
sudo logsentry discover-docker            # human readable
sudo logsentry discover-docker --yaml     # paste-ready config block
```

```
  api-gateway    node:20-alpine    /var/lib/docker/containers/9f2a…/9f2a…-json.log
  worker         myorg/worker:3.1  /var/lib/docker/containers/c41b…/c41b…-json.log

  ✗ Skipped 1 container(s) that do not use the json-file log driver:
      redis  (driver: local)
    The `local` driver is protobuf-framed and cannot be tailed as a file.
```

This reads the Docker socket **once, right now**. The agent never touches the
socket while it runs — there is no runtime Docker dependency, and nothing in the
service needs socket access.

If the socket is unreadable, `discover-docker` tells you to
`sudo usermod -aG docker $USER` (and log out and back in), or just to run it with
`sudo`. Docker group membership is effectively root, which is acceptable for a
one-shot interactive command and is exactly why nothing at runtime uses it.

### Configure it

Prefer the **glob** over the specific paths `discover-docker` prints:

```yaml
    log_paths:
      - path: /var/lib/docker/containers/*/*-json.log
        format: docker-json
        service: "docker:{container_id}"
```

A container's log path contains its id, and the id changes on every `docker compose
up --force-recreate`. Pinning specific paths means editing the config after every
deploy; the glob is re-expanded every 15 seconds, so a redeployed container is
picked up on its own and the old file quietly goes away.

Use the specific form from `--yaml` when you want **real container names** in the
dashboard and you are not redeploying constantly:

```yaml
      - path: /var/lib/docker/containers/9f2a…/9f2a…-json.log
        format: docker-json
        service: api-gateway
```

### Run the agent as a container

In `docker-compose.yml`, uncomment both lines:

```yaml
    volumes:
      - /var/lib/docker/containers:/hostfs/var/lib/docker/containers:ro
    user: "0:0"
```

`:ro` and a single mounted directory keep the blast radius small — the agent can
read those files and nothing else on the host beyond what you already mounted.

```bash
docker compose up -d
docker compose exec agent logsentry check
```

Confirm in the startup output:

```
  excluding own container log 3f8a1c9b2d4e from any docker glob
```

That line matters. The glob matches **the agent's own log file**, so without
self-exclusion every warning the agent printed would become a line it shipped,
which would produce more output, forever. It is automatic; the log line is there so
you can see it happened.

---

## What `format: docker-json` actually does

Docker's `json-file` driver writes one JSON object per physical line:

```json
{"log":"boom\n","stream":"stderr","time":"2026-02-01T12:00:00.123456789Z"}
```

The agent, in order:

1. **Parses the envelope.** A file that is not JSON degrades to plain text with one
   warning per file, rather than dropping everything on the floor.
2. **Rejoins split lines.** Any log line longer than 16 KiB is split across several
   objects, and only the final fragment's `log` ends with a newline. The agent
   accumulates fragments until it sees that newline. **This happens before any
   parsing**, because otherwise a split stack-trace header gets classified on half
   of itself and one trace arrives as three unreadable pieces. Two safety valves: a
   fragment buffer past four times `max_field_chars` is forced out, and so is one
   that has been open longer than twice `multiline_idle` — a container killed
   mid-line must not strand its last fragment until the agent restarts.
3. **Parses the logical line** with the normal rules. `docker-json` is a transport,
   not a log format, so multi-line stack-trace joining works exactly as it does for
   a plain file.
4. **Fills the timestamp** from the envelope's `time` if the line itself has none.
   Docker emits RFC3339 with nine fractional digits; the agent truncates to six.
5. **Records `meta.stream`** (`stdout` / `stderr`), always.
6. Sets `raw` to the **unwrapped log line**, never the JSON envelope. This is not
   cosmetic: the backend re-parses `raw` whenever a field is missing, and handing it
   the envelope would produce garbage messages in the dashboard.

### `stderr` does not mean `ERROR`

It is tempting to map `"stream": "stderr"` to the ERROR level. Don't, and the agent
doesn't by default.

Python's `logging` writes to stderr by default. So do uvicorn, nginx, and most Go
runtimes. Mapping stderr to ERROR would file an Issue for **every INFO line** those
apps emit — the noise would drown the real errors, and it would spend your analysis
quota doing it.

Opt in per source when you know a container writes structured stderr:

```yaml
      - path: /var/lib/docker/containers/*/*-json.log
        format: docker-json
        stderr_level: ERROR
```

Even then it only applies when the line carries no level of its own. A line reading
`INFO starting up` on stderr stays INFO.

---

## Docker's own log rotation

With `--log-opt max-size=10m --log-opt max-file=3`, Docker rotates
`abc-json.log` → `abc-json.log.1` and creates a fresh `abc-json.log`.

Both halves are handled already:

- the new file at the same path has a new inode, which the agent's rotation
  detection catches (and the head-signature check catches the copy-truncate case
  where the inode does not change);
- `abc-json.log.1` is excluded by the default `*.[0-9]` pattern in
  `defaults.exclude`, so it is never tailed as if it were a separate live file.

If you override `defaults.exclude`, keep `*.[0-9]` in it.

---

## The `local` log driver

Docker's `local` driver is **protobuf-framed, not JSON**, and it is the default on
some distributions and in some Docker Desktop configurations. It cannot be tailed
as a file by anything that expects text or JSON.

- `discover-docker` detects it and refuses to emit a path, with a note.
- If you configure one by hand anyway, the decoder warns once per file and falls
  back to treating the bytes as plain text, which will produce nonsense.

Check what a container uses:

```bash
docker inspect -f '{{.HostConfig.LogConfig.Type}}' <container>
```

Switch it to `json-file`:

```yaml
services:
  myapp:
    logging:
      driver: json-file
      options: { max-size: "10m", max-file: "3" }
```

Or, better, have the app write to a real file on a mounted volume — Option 1.

---

## Verifying it works

```bash
docker run -d --name jsontest --log-driver json-file busybox \
  sh -c 'i=0; while true; do echo "step $i"; i=$((i+1)); sleep 1; done'

sudo logsentry discover-docker --yaml
# add the glob to logsentry.yml, then
sudo systemctl restart logsentry-agent      # or: docker compose restart agent
```

Within 15 seconds (one glob rescan) lines appear in the dashboard. Check:

- `source_file` is the **host** path (`/var/lib/docker/containers/...`), not
  `/hostfs/...` — the config and the dashboard both stay in host terms;
- `meta.service` is what you set;
- `meta.stream` is `stdout`;
- a line over 20 KB arrives as **one** record, not three;
- `docker restart jsontest` produces a new container id, and the new file is picked
  up within 15s while the old one goes quiet without errors;
- the startup output contains `excluding own container log`.

Then clean up: `docker rm -f jsontest`.

---

## Troubleshooting

| Symptom | Cause |
|---|---|
| `not readable by this user` on a `/var/lib/docker/containers` path | The `0700 root:root` problem at the top of this page. |
| `does not look like a json-file driver log` | The container uses the `local` driver, or the path is not a Docker log at all. |
| `discover-docker` skipped a container | Same — it is not using `json-file`. |
| `Could not talk to the docker socket` | Run it with `sudo`, or `usermod -aG docker $USER` and log out and back in. |
| A container's logs stopped after a deploy | You pinned a container id. Use the glob form. |
| One huge line arrives split across records | The source is not marked `format: docker-json`, so the envelopes are being read as plain text. |
| Every INFO line became an Issue | `stderr_level` is set on a container that writes everything to stderr. Remove it. |
| The agent ships its own log lines in a loop | Self-exclusion did not identify the container. Check for `excluding own container log` at startup and add an explicit `exclude` for the agent's own container id. |
