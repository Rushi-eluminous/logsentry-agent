# Production image for the LogSentry agent.
#
# Running the agent in a container is the right answer in exactly two cases:
#   * your apps run in Docker and you want their stdout logs, which live under
#     /var/lib/docker/containers (0700 root:root - unreadable by a native,
#     unprivileged install, and no group membership changes that); or
#   * you simply prefer not to install Python on the host.
#
# Otherwise a native install (./install.sh) is simpler: no bind mounts to get
# right, no host_root, and no hostname to override.
#
# Two things this image needs from you, both covered in docker-compose.yml:
#   LOGSENTRY_HOSTNAME   the REAL host name. gethostname() in here is a container
#                        id, and shipping under that would create a new Server row
#                        on every restart. The agent refuses to start rather than
#                        do that quietly.
#   host_root            host log paths are bind-mounted under a prefix; the config
#                        keeps real host paths and the agent translates on open.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LOGSENTRY_CONFIG=/etc/logsentry/logsentry.yml

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --timeout 120 --retries 15 -r requirements.txt

# Three files, copied explicitly rather than `COPY . .` so a docs or compose edit
# does not invalidate the pip layer above.
COPY logsentry_agent.py logsentry_tail.py logsentry_ship.py ./

# The same `logsentry` command the native install provides, so every line in
# PROD_README.md works verbatim under `docker compose exec agent ...`.
RUN printf '#!/bin/sh\nexec python /app/logsentry_agent.py "$@"\n' > /usr/local/bin/logsentry \
 && chmod 755 /usr/local/bin/logsentry \
 && mkdir -p /etc/logsentry /var/lib/logsentry/buffer

# `check` exits 0 green / 1 warnings / 2 broken, so this reports unhealthy only
# when something is genuinely wrong rather than merely noisy.
HEALTHCHECK --interval=60s --timeout=20s --start-period=30s --retries=3 \
  CMD sh -c 'logsentry check --quiet || [ $? -eq 1 ]'

CMD ["python", "logsentry_agent.py", "run"]
