"""dockerlog2tg — sidecar that streams Docker container logs and sends
ERROR-class lines to a Telegram chat.

Opt-in per container via labels:

    labels:
      monitoring.alerts: "true"
      # Optional overrides:
      monitoring.tg_chat_id: "..."   # default: $TG_CHAT_ID
      monitoring.match_regex: "..."  # default: $MATCH_REGEX

Required env:
    TG_BOT_TOKEN — Telegram bot token (BotFather)
    TG_CHAT_ID   — numeric chat id (or username) to post alerts to

Optional env:
    MATCH_REGEX        — Python regex; default catches Python tracebacks +
                         common error keywords across languages
    DEDUP_WINDOW_S     — suppress identical alert within N seconds (default 300)
    NOTIFY_CRASHES     — also alert when a labeled container exits non-zero
                         (default "true")

Watches all containers with the label, streams logs without polling
(`docker logs --follow`), and uses Docker events to pick up containers
started after the monitor.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import sys
import threading
import time
from html import escape

import docker
import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("dockerlog2tg")

TG_BOT_TOKEN = os.environ["TG_BOT_TOKEN"]
TG_CHAT_ID = os.environ["TG_CHAT_ID"]
DEFAULT_PATTERN = (
    r"\b(ERROR|CRITICAL|FATAL|PANIC|Traceback|Unhandled|"
    r"Exception(?!\s*Group)|SEGFAULT|core dumped)\b"
)
PATTERN = re.compile(os.environ.get("MATCH_REGEX") or DEFAULT_PATTERN)
DEDUP_WINDOW_S = int(os.environ.get("DEDUP_WINDOW_S", "300"))
NOTIFY_CRASHES = os.environ.get("NOTIFY_CRASHES", "true").lower() == "true"
LABEL_ALERTS = "monitoring.alerts"
LABEL_CHAT_ID = "monitoring.tg_chat_id"
LABEL_REGEX = "monitoring.match_regex"

TG_API = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
MAX_TG_LEN = 3900  # Telegram caps at 4096; leave room for escaping


class Dedup:
    """Suppress the same alert (by fingerprint) within window_s seconds."""

    def __init__(self, window_s: int) -> None:
        self.window_s = window_s
        self.seen: dict[str, float] = {}
        self.lock = threading.Lock()

    def should_send(self, fingerprint: str) -> bool:
        now = time.time()
        with self.lock:
            ts = self.seen.get(fingerprint)
            if ts is not None and now - ts < self.window_s:
                return False
            self.seen[fingerprint] = now
            # purge entries older than 2× window
            cutoff = now - self.window_s * 2
            self.seen = {k: v for k, v in self.seen.items() if v > cutoff}
            return True


dedup = Dedup(DEDUP_WINDOW_S)


def send_tg(chat_id: str, text: str) -> None:
    if len(text) > MAX_TG_LEN:
        text = text[:MAX_TG_LEN] + "\n... [truncated]"
    try:
        r = requests.post(
            TG_API,
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=10,
        )
        if r.ok:
            log.info("alert sent to chat=%s len=%d", chat_id, len(text))
        else:
            log.warning("TG send failed %s: %s", r.status_code, r.text[:200])
    except requests.RequestException as exc:
        log.warning("TG send exception: %s", exc)


def container_pattern(container) -> re.Pattern[str]:
    custom = container.labels.get(LABEL_REGEX)
    if custom:
        try:
            return re.compile(custom)
        except re.error as exc:
            log.warning("bad regex on %s: %s — using default", container.name, exc)
    return PATTERN


def container_chat_id(container) -> str:
    return container.labels.get(LABEL_CHAT_ID, TG_CHAT_ID)


def tail_container(container) -> None:
    name = container.name
    chat_id = container_chat_id(container)
    pattern = container_pattern(container)
    log.info("tailing %s", name)
    try:
        # since=now → only new lines, not historical noise on monitor start
        for raw in container.logs(stream=True, follow=True, since=int(time.time())):
            # Per-line try/except so a single failure (regex glitch, send_tg
            # bug, malformed bytes) does not stop the whole tail and leave
            # the container unmonitored until restart.
            try:
                line = raw.decode("utf-8", errors="replace").rstrip()
                if not line:
                    continue
                if not pattern.search(line):
                    continue
                fp = hashlib.sha1(f"{name}:{line[:200]}".encode()).hexdigest()[:16]
                if not dedup.should_send(fp):
                    continue
                msg = (
                    f"⚠️ <b>{escape(name)}</b>\n"
                    f"<code>{escape(line[:1500])}</code>"
                )
                send_tg(chat_id, msg)
            except Exception:
                log.exception("error processing line in %s", name)
    except docker.errors.NotFound:
        log.info("%s gone", name)
    except Exception:
        log.exception("tail(%s) stream broken", name)


def start_tail(threads: dict, container) -> None:
    if container.id in threads and threads[container.id].is_alive():
        return
    t = threading.Thread(target=tail_container, args=(container,), daemon=True)
    t.start()
    threads[container.id] = t


def main() -> None:
    log.info("starting dockerlog2tg, pattern=%r dedup_window=%ds", PATTERN.pattern, DEDUP_WINDOW_S)
    client = docker.from_env()
    threads: dict = {}

    # Initial scan of already-running labeled containers
    for c in client.containers.list(filters={"label": f"{LABEL_ALERTS}=true"}):
        start_tail(threads, c)

    send_tg(TG_CHAT_ID, "✅ <b>dockerlog2tg</b> started, monitoring " f"{len(threads)} container(s)")

    # Live event stream — picks up new containers and crash exits.
    # Wrap each event in try/except so one malformed event doesn't kill
    # the monitor (docker emits a wide variety of events, not all with
    # the fields we expect).
    for event in client.events(decode=True, filters={"type": "container"}):
        try:
            action = event.get("Action")
            cid = event.get("id") or event.get("Actor", {}).get("ID")
            attrs = event.get("Actor", {}).get("Attributes", {}) or {}
            if not cid or attrs.get(LABEL_ALERTS) != "true":
                continue
            name = attrs.get("name", cid[:12])

            if action == "start":
                try:
                    c = client.containers.get(cid)
                    start_tail(threads, c)
                except docker.errors.NotFound:
                    pass

            elif action == "die" and NOTIFY_CRASHES:
                exit_code = attrs.get("exitCode", "0")
                if exit_code != "0":
                    chat = attrs.get(LABEL_CHAT_ID, TG_CHAT_ID)
                    send_tg(
                        chat,
                        f"💀 <b>{escape(name)}</b> exited with code "
                        f"<code>{escape(exit_code)}</code>",
                    )
        except Exception:
            log.exception("event handler failed; continuing")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("shutting down")
