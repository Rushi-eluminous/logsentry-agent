#!/usr/bin/env python3
"""
Generate realistic, deliberately messy log output so you can prove the agent works
without wiring up a real application first.

    python tools/fake_logs.py --dir ./sample-logs --rate 2

It writes the shapes that actually break naive log shippers:

  * four different formats in one file (ISO+level, Monolog/Laravel, bracketed
    logger, one-JSON-object-per-line)
  * multi-line Node and Python stack traces, which must arrive as ONE record with
    the frames in stack_trace - not as five orphaned lines
  * an exception header line ("TypeError: x is not a function") above its own
    indented frames, which is the case that splits a trace in two if the parser
    gets it wrong
  * log rotation, in either `rename` or `copytruncate` mode
  * optionally a docker json-file driver log containing a >16 KiB line split
    across several JSON objects, which must be rejoined before parsing

Stdlib only. No dependencies, on purpose - this has to run anywhere.
"""

import argparse
import json
import os
import random
import sys
import time
from datetime import datetime, timezone

SERVICES = ["orders", "auth", "billing", "search", "webhooks"]

INFO_MESSAGES = [
    "GET /api/orders 200 in 34ms",
    "POST /api/checkout 201 in 128ms",
    "cache warm complete (1284 keys)",
    "scheduled job 'reconcile' finished in 2.1s",
    "user 8821 signed in",
    "handled an error gracefully, retrying",
]

WARN_MESSAGES = [
    "slow query took 1832ms: SELECT * FROM orders WHERE ...",
    "connection pool at 87% capacity",
    "retry 1/3 failed, backing off",
    "deprecated endpoint /v1/pay called by mobile/3.2.1",
]

NODE_TRACE = """TypeError: Cannot read properties of undefined (reading 'total')
    at calculateTotal (/app/src/checkout.js:42:19)
    at processOrder (/app/src/orders.js:118:22)
    at async Router.handle (/app/node_modules/express/lib/router/index.js:284:7)
    at async /app/src/server.js:61:5"""

PY_TRACE = """Traceback (most recent call last):
  File "/app/worker.py", line 88, in run
    result = self.dispatch(job)
  File "/app/worker.py", line 132, in dispatch
    return handler(job.payload)
redis.exceptions.ConnectionError: Error 111 connecting to redis:6379. Connection refused."""

JAVA_TRACE = """java.sql.SQLTransientConnectionException: HikariPool-1 - Connection is not available
    at com.zaxxer.hikari.pool.HikariPool.createTimeoutException(HikariPool.java:696)
    at com.zaxxer.hikari.pool.HikariPool.getConnection(HikariPool.java:197)
Caused by: java.net.SocketTimeoutException: connect timed out
    at java.base/java.net.PlainSocketImpl.socketConnect(Native Method)"""

TRACES = [NODE_TRACE, PY_TRACE, JAVA_TRACE]

ERRORS = [
    "payment gateway returned 502 for charge ch_1P9",
    "could not connect to redis:6379",
    "checkout failed for order 44182",
    "SQLSTATE[HY000] [2002] Connection refused",
]


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + \
        "%03dZ" % (datetime.now().microsecond // 1000)


def make_line():
    """One record - sometimes several physical lines, which is the whole point."""
    service = random.choice(SERVICES)
    roll = random.random()

    if roll < 0.55:
        style = random.randint(0, 3)
        msg = random.choice(INFO_MESSAGES)
        if style == 0:
            return "%s INFO %s" % (now_iso(), msg)
        if style == 1:
            return "[%s] production.INFO: %s" % (now_iso(), msg)
        if style == 2:
            return "%s [%s] INFO %s" % (now_iso(), service, msg)
        return json.dumps({"time": now_iso(), "level": "info",
                           "service": service, "msg": msg})

    if roll < 0.75:
        return "%s WARN [%s] %s" % (now_iso(), service, random.choice(WARN_MESSAGES))

    if roll < 0.90:
        return "%s ERROR [%s] %s" % (now_iso(), service, random.choice(ERRORS))

    # A record whose continuation lines must be folded into stack_trace.
    return "%s ERROR [%s] %s\n%s" % (now_iso(), service,
                                     random.choice(ERRORS), random.choice(TRACES))


def rotate(path, mode):
    """Exercise the agent's rotation detection.

    rename        the classic: move the file aside, a fresh one appears.
    copytruncate  the nasty one: same inode, same creation time, and the file may
                  already have grown back past the reader's offset. Only the
                  head-signature check catches it.
    """
    if mode == "rename":
        try:
            os.replace(path, path + ".1")
        except OSError:
            pass
        open(path, "w").close()
    else:
        with open(path, "r+") as f:
            f.truncate(0)


def write_docker_json(path):
    """A json-file driver log, including a >16 KiB line split across records.

    Docker splits any log line longer than 16 KiB into several JSON objects, and
    only the last fragment's "log" ends with a newline. An agent that does not
    rejoin them turns one stack trace into three unreadable pieces.
    """
    long_line = "%s ERROR [search] index rebuild failed: %s" % (
        now_iso(), "x" * 20000)
    records = [
        {"log": "%s INFO [search] container started\n" % now_iso(),
         "stream": "stdout", "time": now_iso()},
        {"log": "%s WARN [search] shard 3 lagging\n" % now_iso(),
         "stream": "stderr", "time": now_iso()},
        # the split line - note only the second fragment ends with \n
        {"log": long_line[:16000], "stream": "stderr", "time": now_iso()},
        {"log": long_line[16000:] + "\n", "stream": "stderr", "time": now_iso()},
        {"log": "%s ERROR [search] boom\n" % now_iso(),
         "stream": "stderr", "time": now_iso()},
        {"log": "    at Index.rebuild (/app/index.js:9:1)\n",
         "stream": "stderr", "time": now_iso()},
    ]
    with open(path, "a", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec) + "\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default="./sample-logs", help="where to write")
    ap.add_argument("--rate", type=float, default=2.0, help="records per second")
    ap.add_argument("--rotate-every", type=int, default=0,
                    help="rotate app.log after this many records (0 = never)")
    ap.add_argument("--rotate-mode", choices=("rename", "copytruncate"),
                    default="copytruncate")
    ap.add_argument("--docker-json", action="store_true",
                    help="also write a docker json-file driver log")
    ap.add_argument("--count", type=int, default=0, help="stop after N records")
    args = ap.parse_args()

    os.makedirs(args.dir, exist_ok=True)
    app_log = os.path.join(args.dir, "app.log")
    err_log = os.path.join(args.dir, "error.log")
    open(app_log, "a").close()
    open(err_log, "a").close()

    docker_dir = None
    if args.docker_json:
        cid = "f3a2b1c4d5e6" + "0" * 52
        docker_dir = os.path.join(args.dir, "containers", cid)
        os.makedirs(docker_dir, exist_ok=True)
        write_docker_json(os.path.join(docker_dir, "%s-json.log" % cid))

    print("writing to %s" % args.dir, flush=True)
    print("  app.log    mixed formats, stack traces%s" %
          (", rotating every %d (%s)" % (args.rotate_every, args.rotate_mode)
           if args.rotate_every else ""), flush=True)
    print("  error.log  errors only", flush=True)
    if docker_dir:
        print("  containers/<id>/<id>-json.log   docker json-file driver, with a "
              "split >16KiB line", flush=True)
    print("Ctrl-C to stop.", flush=True)

    written = 0
    delay = 1.0 / args.rate if args.rate > 0 else 0.5
    try:
        while True:
            line = make_line()
            with open(app_log, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            if " ERROR " in line.split("\n")[0]:
                with open(err_log, "a", encoding="utf-8") as f:
                    f.write(line + "\n")

            written += 1
            if args.rotate_every and written % args.rotate_every == 0:
                rotate(app_log, args.rotate_mode)
                print("rotated app.log (%s) after %d records"
                      % (args.rotate_mode, written), flush=True)
            if docker_dir and written % 50 == 0:
                write_docker_json(os.path.join(
                    docker_dir, "%s-json.log" % os.path.basename(docker_dir)))
            if args.count and written >= args.count:
                break
            time.sleep(delay)
    except KeyboardInterrupt:
        pass

    print("\nwrote %d record(s)" % written, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
