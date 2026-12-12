"""A session that cannot start must fail fast with its reason, not time out silently."""
from __future__ import annotations

from blackthorn.tools.security import _daemon_ready_failure


def test_a_failed_ready_line_is_reported_verbatim():
    log = ('{"ok": true, "action": "daemon_ready", "pid": 1}\n'
           '{"ok": false, "action": "daemon_ready", "error": "RuntimeError: missing libnss3"}\n')
    assert _daemon_ready_failure(log) == "RuntimeError: missing libnss3"


def test_a_healthy_or_empty_log_is_not_a_failure():
    assert _daemon_ready_failure('{"ok": true, "action": "daemon_ready"}') is None
    assert _daemon_ready_failure("") is None
    assert _daemon_ready_failure("Traceback (most recent call last):") is None


def test_the_reason_is_bounded():
    reason = _daemon_ready_failure('{"ok": false, "action": "daemon_ready", "error": "' + "x" * 900 + '"}')
    assert reason is not None and len(reason) <= 300
