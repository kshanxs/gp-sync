"""Alerts: a push notification and an activity line for things the owner should know."""

import notify
from settings import get_settings
from store import log


def alert(title, message, tags="", event=None):
    cfg = get_settings()["notify"]
    if event and not cfg.get(event, True):
        return
    notify.send(cfg, title, message, tags, on_done=lambda r: _alert_result(title, r))


def _alert_result(title, result):
    bad = {k: v for k, v in result.items() if v != "ok"}
    if bad:
        log(f"Alert '{title}' failed: {bad}", "error")
