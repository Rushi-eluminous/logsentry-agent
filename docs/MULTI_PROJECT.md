# Many projects on one server

This is the thing the agent exists to do, so it is worth being precise about what
is and is not guaranteed.

## The model

One agent process. One config file. N projects.

```
/etc/logsentry/logsentry.yml          you own this
    projects:
      - Payments API   key ls_prod_9f4c…   /var/www/payments/storage/logs/*.log
      - CRM            key ls_prod_1b7e…   /srv/crm/logs/app.log
      - Shop           key ls_prod_4d2a…   /var/lib/docker/containers/*/*-json.log

/var/lib/logsentry/logsentry.state.yml   the agent owns this
    per project: server_id, and a byte offset per file

/var/lib/logsentry/buffer/<slug>.jsonl   one per project, only while it is needed
```

On the backend, a project is identified **entirely by its API key**. The agent
never sends a project id. That is why one process can serve any number of
projects with no server-side change: each POST carries that project's key in the
`X-API-Key` header.

The backend keeps one `Server` row per **(project, hostname)** pair. So one
machine running three projects appears as three `Server` rows, all with the same
hostname, one under each project — which is exactly right: each project's
dashboard shows the machine, and neither can see the other's logs.

## Adding a project

```bash
sudo ./install.sh          # or: sudo logsentry add-project
```

What happens, in order:

1. The key is validated against the backend with a **zero-side-effect** call — an
   empty log batch, which the backend rejects with 401 for a bad key but which
   writes nothing for a good one. The handshake endpoint is deliberately *not*
   used here: it overwrites the recorded log-path list, so validating with it
   would blank what the dashboard shows for a server that is already registered.
2. Every path is expanded and checked for real readability by the user that will
   run the agent — not `os.path.exists`, which happily passes on a file you
   cannot open.
3. The project is **appended** to `logsentry.yml` as text. The file is never
   round-tripped through a YAML parser, because that would destroy every comment
   and reorder every key. A `.bak` is taken first, the result is parsed and
   compared before it replaces the original, and if anything looks wrong the
   original is left byte-identical and the block is printed for you to paste.
4. Only now is the handshake called, with the real path list, registering this
   machine with that project.
5. The service restarts. Every other project resumes at its exact saved offset.

**Restarting is not disruptive.** Offsets are persisted continuously and on a
clean shutdown, and the shutdown path drains every file one last time. There is
no gap in the timeline and nothing is re-sent.

## What is isolated

| | Isolated per project? |
|---|---|
| API key | yes |
| Log paths and their offsets | yes |
| Outgoing batch | yes |
| Backoff clock and retry timer | yes |
| Retry buffer file | yes — `buffer/<slug>.jsonl` |
| A 401 / rotated key | yes — deactivates that project alone |
| A permanently rejected (poison) record | yes |
| `server_id` from the handshake | yes |
| **The process** | **no — one process for all of them** |
| **The poll thread** | **no — one thread** |
| **The HTTP connection pool** | **no — one shared client** |

### The 401 case, in detail

This is the failure worth understanding, because it is the common one.

When a key is rotated in the dashboard, the old key dies immediately. On its next
POST the agent gets a 401 and, for that project only:

- parks whatever it had already read into `buffer/<slug>.jsonl` — nothing is lost;
- freezes its offsets in the state file and persists them immediately, so fixing
  the key resumes at exactly the right byte;
- stops tailing its files and stops sending its metrics;
- prints a loud warning naming the project and its key prefix, and repeats it
  every five minutes so it cannot be scrolled off the top of `journalctl -f`.

Every other project keeps shipping, unaffected. The process stays alive.

Only when **every** project is deactivated does the agent print a summary, flush
state, pause 60 seconds and exit **78**. That exit is deliberate: a process that
is alive but shipping nothing is an invisible outage, and exiting is what makes
systemd mark the unit `failed` where monitoring can see it. The 60-second pause
exists so a supervisor cannot hot-loop the backend.

## What one thread does and does not cost

Every project shares one `httpx.Client` and one poll loop. This is a deliberate
trade, and it is right in the normal case: every project on a server almost always
points at the *same* backend, so per-project threads would buy nothing and cost
the readability that is the point of this codebase.

The residual risk is that a genuinely slow backend stalls the loop for other
projects. Two things bound it:

- a 5-second connect timeout and a 15-second read timeout, so one request cannot
  hang indefinitely;
- the per-project `next_attempt` gate, so a *dead* backend is attempted once per
  backoff window (2s growing to 60s), not once per 0.25-second tick.

The case where this would actually hurt is projects pointing at **different**
backends, one of which is down. Then the healthy projects pay one connect timeout
per backoff window. If you need that, run a second agent with its own config:

```bash
sudo logsentry run --config /etc/logsentry/other.yml
```

`--project SLUG` (repeatable) also runs a subset from one config, which is the
easier way to split one server across two service units if you ever need to.

## Host metrics with several projects

CPU, RAM and disk describe the **machine**, not a project. With N projects the
same sample is posted N times, once under each key, and stored N times.

That is the default, on purpose: the alternative — metrics under one project only
— leaves every other project's dashboard with a permanently empty CPU chart,
which reads as a broken agent. The cost is about six rows per minute per project,
which is nothing next to the log volume.

Turn it off for a project that does not need it:

```yaml
  - name: CRM
    metrics: false
```

One implementation detail that matters if you ever read the code:
`psutil.cpu_percent(interval=None)` returns the delta *since the previous call*.
The agent collects **one** sample per tick and posts that same dict to every
project — sampling per project would give the first a real number and the rest
approximately zero.

## Conventions worth adopting

- **Let slugs be derived from names.** `Payments API` → `payments-api`. Set
  `slug:` explicitly only to resolve a collision; the agent refuses to start on
  a duplicate rather than guessing.
- **Prefer globs over listing files.** `/var/www/app/storage/logs/*.log` keeps
  working when the app starts writing `laravel-2026-08-19.log`. Rotated and
  compressed files are excluded by default.
- **Use `disable`, not `remove`, when you are unsure.** It keeps the config and
  the offsets, so `enable` resumes without re-sending anything.
- **Keep keys out of the file if you can.** `api_key: ${CRM_API_KEY}` or
  `api_key_file: /run/secrets/crm_key`. An unresolved `${VAR}` is a hard startup
  error, never passed through as a literal.
- **Run `logsentry check` after every change.** It validates every key, expands
  every glob and tests every path before you restart anything.
