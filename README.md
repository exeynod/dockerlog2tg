# dockerlog2tg

A small sidecar that streams Docker container logs and posts ERROR-class
lines to a Telegram chat. Containers opt in via labels — no code changes,
no separate logging stack.

Roughly: `docker events` + `docker logs --follow` + `regex` + Telegram Bot API.

## Why

For single-host deployments where you want to know **right now** when
something is on fire, but don't want to run Sentry / Loki / Datadog.
Trade-offs:

- ✅ Language-agnostic — catches Python tracebacks, Go panics, segfaults,
  HTTP 5xx, generic ERROR/CRITICAL/FATAL keywords
- ✅ Zero changes to monitored apps — just two labels in their compose
- ✅ Catches container crashes (non-zero exit) too
- ❌ No structured logs / search — go to Loki/Grafana for that
- ❌ No graphs / aggregation / breadcrumbs — go to Sentry for that
- ❌ Single host (one `docker.sock`) — for multi-host run one per host

## Quick start

```bash
git clone https://github.com/exeynod/dockerlog2tg.git
cd dockerlog2tg
cp .env.example .env
$EDITOR .env       # set TG_BOT_TOKEN, TG_CHAT_ID, DOCKER_GID
docker compose up -d --build
```

Then on any container you want monitored, add labels:

```yaml
services:
  my-service:
    labels:
      monitoring.alerts: "true"
```

Recreate the container (`docker compose up -d`) — the monitor picks it up
via `docker events` and starts tailing.

## Configuration

| ENV var | Default | Meaning |
|---|---|---|
| `TG_BOT_TOKEN` | — (required) | Bot token from `@BotFather` |
| `TG_CHAT_ID` | — (required) | Numeric user/chat id; bot must have an active chat with this id |
| `MATCH_REGEX` | see below | Python regex deciding which lines trigger alerts |
| `DEDUP_WINDOW_S` | `300` | Identical alert is suppressed for N seconds |
| `NOTIFY_CRASHES` | `true` | Also alert when a labeled container exits non-zero |
| `DOCKER_GID` | `990` | Host's `docker` group GID, mapped into the container so the non-root `monitor` user can read `docker.sock` |

Default `MATCH_REGEX`:

```
\b(ERROR|CRITICAL|FATAL|PANIC|Traceback|Unhandled|Exception(?!\s*Group)|SEGFAULT|core dumped)\b
```

`Exception(?!\s*Group)` deliberately excludes Python `ExceptionGroup` to
avoid noisy hits on legitimate logging.

## Per-container overrides

Either label can be overridden on a specific container:

```yaml
labels:
  monitoring.alerts: "true"
  monitoring.tg_chat_id: "-100123456789"          # different chat (e.g. team group)
  monitoring.match_regex: "FATAL|kernel panic"    # narrower pattern for noisy app
```

## What you get in Telegram

```
⚠️ my-service-1
ERROR: failed to connect to redis
```

```
💀 my-service-1 exited with code 137
```

(137 = OOMKilled.)

Special HTML chars (`<`, `>`, `&`) in log lines are escaped — no markup
breakage and no risk of injection in the chat message.

## Limitations

- The monitor itself isn't monitored. If `dockerlog2tg` crashes, you stop
  getting alerts. Pair with an external dead-man's-switch (e.g.
  [healthchecks.io](https://healthchecks.io)) if you care.
- Polling-style problems (slow shedulers, stuck workers, DB queries
  hanging) won't appear unless they emit an error log line. Add an
  in-app heartbeat for those.
- `docker.sock` access = effective root on the host. The container runs
  as a non-root user (uid 1000) and mounts the socket read-only, but a
  compromised monitor container with socket access can still escape.
- Default UTF-16 character counting in Telegram (4096 char limit) — we
  cap at 3900 chars and append `[truncated]`.

## Tests

```bash
docker run --rm -v "$PWD:/src:ro" python:3.12-slim sh -c \
  'cp -r /src /work && cd /work && pip install -q docker requests pytest && pytest'
```

45 functional tests covering:
- `Dedup` window semantics
- `DEFAULT_PATTERN` against known-error and known-non-error lines
  (including `ExceptionGroup` exclusion)
- Per-container overrides for chat_id and regex
- `send_tg` truncation, network/HTTP error handling, HTML parse mode
- `tail_container` end-to-end with mocked container: ERROR alerts,
  dedup, HTML escaping, broken UTF-8, recovery after `send_tg` failure

## License

MIT.
