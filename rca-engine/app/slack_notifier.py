"""
CAIRE Slack Notifier
====================
Sends a real-time Slack message for every crash CAIRE handles, with
an emoji status indicating whether it was auto-fixed or needs a human.
"""

from __future__ import annotations

import logging
import os
from typing import Optional

import requests

from .healer import RemediationResult

logger = logging.getLogger("caire.slack_notifier")

REQUEST_TIMEOUT_SECONDS = 10


class SlackNotifier:
    def __init__(self, webhook_url: Optional[str] = None) -> None:
        self.webhook_url = webhook_url or os.environ.get("SLACK_WEBHOOK_URL")
        if not self.webhook_url:
            logger.warning(
                "SlackNotifier initialized without SLACK_WEBHOOK_URL — "
                "notifications will be skipped."
            )

    @property
    def _enabled(self) -> bool:
        return bool(self.webhook_url)

    def notify(self, result: RemediationResult, issue_url: Optional[str] = None) -> bool:
        if not self._enabled:
            logger.info("Slack notifications disabled; skipping.")
            return False

        report = result.crash_report

        if result.circuit_breaker_tripped:
            emoji = "🛑"
            headline = f"Manual intervention required — circuit breaker tripped for `{report.deployment}`"
        elif result.success:
            emoji = "✅"
            headline = f"Fixed in {result.duration_seconds:.0f} seconds"
        else:
            emoji = "⚠️"
            headline = "Manual intervention required"

        text = (
            f"{emoji} *{headline}*\n"
            f"> *Pod:* `{report.pod_name}`  *Namespace:* `{report.namespace}`\n"
            f"> *Crash Type:* `{report.crash_type.value}`  *Action:* `{result.action_taken}`\n"
            f"> {result.detail}"
        )
        if issue_url:
            text += f"\n> <{issue_url}|View full RCA report on GitHub>"

        payload = {"text": text}

        try:
            resp = requests.post(
                self.webhook_url, json=payload, timeout=REQUEST_TIMEOUT_SECONDS
            )
            resp.raise_for_status()
            logger.info("Slack notification sent for pod=%s", report.pod_name)
            return True
        except requests.RequestException as exc:
            logger.error("Failed to send Slack notification: %s", exc)
            return False
