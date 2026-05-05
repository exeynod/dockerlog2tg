"""Functional tests for dockerlog2tg/monitor.py.

Tests target the *correct* behavior of the monitor, not its current
implementation: if a regression slips in (e.g. dedup uses `<=` vs `<`,
or pattern accidentally matches `ExceptionGroup`), these tests fail.
Implementation details (exact log strings, internal state shape) are
avoided where possible.
"""
from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

import monitor
from monitor import (
    PATTERN,
    Dedup,
    container_chat_id,
    container_pattern,
    send_tg,
    tail_container,
)


# ---------------------------------------------------------------------------
# Dedup
# ---------------------------------------------------------------------------


class TestDedup:
    def test_first_call_allows(self):
        d = Dedup(window_s=60)
        assert d.should_send("a") is True

    def test_repeat_within_window_blocks(self):
        d = Dedup(window_s=60)
        d.should_send("a")
        assert d.should_send("a") is False

    def test_after_window_allows_again(self):
        d = Dedup(window_s=1)
        d.should_send("a")
        time.sleep(1.05)
        assert d.should_send("a") is True

    def test_independent_fingerprints_dont_interfere(self):
        d = Dedup(window_s=60)
        assert d.should_send("a") is True
        assert d.should_send("b") is True
        # Both blocked on second call
        assert d.should_send("a") is False
        assert d.should_send("b") is False

    def test_window_boundary(self):
        """At exactly window_s seconds elapsed, the next call MUST allow."""
        d = Dedup(window_s=60)
        # Inject artificial timestamp 60s in the past
        d.seen["a"] = time.time() - 60.0
        assert d.should_send("a") is True


# ---------------------------------------------------------------------------
# DEFAULT_PATTERN
# ---------------------------------------------------------------------------


class TestDefaultPattern:
    @pytest.mark.parametrize(
        "line",
        [
            "ERROR: failed to connect to db",
            "CRITICAL: out of memory",
            "FATAL: panic in main",
            "PANIC: kernel oops",
            "Traceback (most recent call last):",
            "Unhandled exception in thread main",
            "RuntimeError: Exception thrown",
            "process killed: SEGFAULT in libfoo",
            "abort: core dumped at 0x7fff...",
            'INFO: ...; "RuntimeError: Exception ..." raised',
        ],
    )
    def test_matches_known_error_lines(self, line):
        assert PATTERN.search(line) is not None, f"expected match: {line!r}"

    @pytest.mark.parametrize(
        "line",
        [
            "INFO: server started",
            "DEBUG: cache hit",
            "warning: deprecated config field",
            "ExceptionGroup encountered: 3 sub-exceptions",
            "an erroneous condition was reported",
            "no_error_here",
            "errors=0 warnings=2",
            "",
        ],
    )
    def test_skips_non_error_lines(self, line):
        assert PATTERN.search(line) is None, f"expected NO match: {line!r}"


# ---------------------------------------------------------------------------
# container_pattern / container_chat_id
# ---------------------------------------------------------------------------


def _container(name="test", labels=None, log_lines=None):
    """Build a mock container compatible with docker-py's Container API
    enough for the code under test."""
    c = MagicMock()
    c.name = name
    c.id = "cid-" + name
    c.labels = labels or {}
    if log_lines is not None:
        c.logs = MagicMock(return_value=iter(log_lines))
    return c


class TestContainerPattern:
    def test_returns_default_when_no_label(self):
        assert container_pattern(_container()) is PATTERN

    def test_uses_custom_when_label_valid(self):
        c = _container(labels={"monitoring.match_regex": r"\bWHATEVER\b"})
        custom = container_pattern(c)
        assert custom is not PATTERN
        assert custom.search("found WHATEVER here")
        # Default error keyword no longer triggers — proves we used custom
        assert custom.search("ERROR something") is None

    def test_falls_back_when_label_is_invalid_regex(self):
        c = _container(name="bad", labels={"monitoring.match_regex": "[invalid("})
        assert container_pattern(c) is PATTERN  # graceful fallback


class TestContainerChatId:
    def test_default_when_no_label(self):
        assert container_chat_id(_container()) == monitor.TG_CHAT_ID

    def test_overridden_when_label_set(self):
        c = _container(labels={"monitoring.tg_chat_id": "-100abc"})
        assert container_chat_id(c) == "-100abc"


# ---------------------------------------------------------------------------
# send_tg
# ---------------------------------------------------------------------------


class TestSendTg:
    def test_posts_chat_and_text_to_telegram_api(self):
        with patch("monitor.requests.post") as p:
            p.return_value = SimpleNamespace(ok=True, status_code=200, text="")
            send_tg("12345", "hello")
            assert p.called
            payload = p.call_args.kwargs["json"]
            assert payload["chat_id"] == "12345"
            assert payload["text"] == "hello"

    def test_uses_html_parse_mode(self):
        # html parse_mode is required for the <b>/<code> formatting in
        # alert messages — without it Telegram returns 400.
        with patch("monitor.requests.post") as p:
            p.return_value = SimpleNamespace(ok=True, status_code=200, text="")
            send_tg("12345", "x")
            assert p.call_args.kwargs["json"]["parse_mode"] == "HTML"

    def test_truncates_messages_above_telegram_limit(self):
        # Telegram caps at 4096; we cap below that, append a marker.
        with patch("monitor.requests.post") as p:
            p.return_value = SimpleNamespace(ok=True, status_code=200, text="")
            send_tg("12345", "x" * 10000)
            sent = p.call_args.kwargs["json"]["text"]
            assert len(sent) < 4096
            assert "[truncated]" in sent

    def test_does_not_truncate_short_messages(self):
        with patch("monitor.requests.post") as p:
            p.return_value = SimpleNamespace(ok=True, status_code=200, text="")
            send_tg("12345", "small")
            assert p.call_args.kwargs["json"]["text"] == "small"

    def test_swallows_network_exception(self):
        with patch("monitor.requests.post", side_effect=requests.RequestException("boom")):
            send_tg("12345", "x")  # must not raise

    def test_swallows_http_error_response(self):
        with patch("monitor.requests.post") as p:
            p.return_value = SimpleNamespace(
                ok=False, status_code=400, text='{"error":"bad chat"}'
            )
            send_tg("12345", "x")  # must not raise


# ---------------------------------------------------------------------------
# tail_container — functional (the heart of the monitor)
# ---------------------------------------------------------------------------


class TestTailContainer:
    def test_alerts_on_error_line(self):
        c = _container(
            "svc",
            log_lines=[b"INFO: ok\n", b"ERROR: connection refused\n"],
        )
        with patch("monitor.send_tg") as send:
            tail_container(c)
        assert send.call_count == 1
        chat, text = send.call_args.args
        assert chat == monitor.TG_CHAT_ID
        assert "ERROR: connection refused" in text
        assert "svc" in text  # container name in alert

    def test_no_alert_on_normal_lines(self):
        c = _container("svc", log_lines=[b"INFO: ok\n", b"DEBUG: cache hit\n"])
        with patch("monitor.send_tg") as send:
            tail_container(c)
        send.assert_not_called()

    def test_skips_empty_lines(self):
        c = _container("svc", log_lines=[b"\n", b"   \n", b"ERROR: x\n"])
        with patch("monitor.send_tg") as send:
            tail_container(c)
        assert send.call_count == 1

    def test_uses_per_container_chat_override(self):
        c = _container(
            "svc",
            labels={"monitoring.tg_chat_id": "-100override"},
            log_lines=[b"ERROR: x\n"],
        )
        with patch("monitor.send_tg") as send:
            tail_container(c)
        chat, _ = send.call_args.args
        assert chat == "-100override"

    def test_uses_per_container_pattern_override(self):
        c = _container(
            "svc",
            labels={"monitoring.match_regex": r"\bSPECIFIC\b"},
            log_lines=[
                b"ERROR: not what we look for here\n",
                b"random SPECIFIC keyword\n",
            ],
        )
        with patch("monitor.send_tg") as send:
            tail_container(c)
        # Only the custom pattern's match should fire
        assert send.call_count == 1
        _, text = send.call_args.args
        assert "SPECIFIC" in text

    def test_dedups_repeated_identical_errors(self):
        c = _container(
            "svc",
            log_lines=[
                b"ERROR: same exact line\n",
                b"INFO: in between\n",
                b"ERROR: same exact line\n",
            ],
        )
        with patch("monitor.send_tg") as send:
            tail_container(c)
        assert send.call_count == 1  # second occurrence is deduped

    def test_dedup_is_per_container_not_global(self):
        # The same error in two different containers should both alert
        c1 = _container("svc-a", log_lines=[b"ERROR: shared msg\n"])
        c2 = _container("svc-b", log_lines=[b"ERROR: shared msg\n"])
        with patch("monitor.send_tg") as send:
            tail_container(c1)
            tail_container(c2)
        assert send.call_count == 2

    def test_html_special_chars_are_escaped(self):
        # The alert is sent with parse_mode=HTML. Raw <, >, & in log lines
        # would otherwise either fail (400) or be interpreted as markup.
        c = _container(
            "svc",
            log_lines=[b"ERROR: <script>alert(1)</script> & boom\n"],
        )
        with patch("monitor.send_tg") as send:
            tail_container(c)
        _, text = send.call_args.args
        assert "<script>" not in text
        assert "&lt;script&gt;" in text
        assert "&amp;" in text

    def test_invalid_utf8_does_not_crash(self):
        c = _container(
            "svc",
            log_lines=[b"\xff\xfeERROR: bad bytes here\n"],
        )
        with patch("monitor.send_tg") as send:
            tail_container(c)
        # The ERROR keyword is still detected; no exception bubbles up.
        assert send.called

    def test_returns_when_log_stream_ends(self):
        # When container.logs() iterator exhausts, tail_container should
        # return cleanly (not loop, not raise).
        c = _container("svc", log_lines=[b"INFO: byebye\n"])
        with patch("monitor.send_tg"):
            tail_container(c)  # no hang, no exception

    def test_continues_after_send_tg_failure(self):
        c = _container(
            "svc",
            log_lines=[b"ERROR: first\n", b"ERROR: second\n"],
        )
        with patch("monitor.send_tg", side_effect=[Exception("net"), None]) as send:
            tail_container(c)
        # Both lines should have been processed (send_tg was called twice)
        assert send.call_count == 2
