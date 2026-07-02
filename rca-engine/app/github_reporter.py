"""
CAIRE GitHub Reporter
======================
Creates a GitHub issue for every crash CAIRE handles, giving 100%
incident traceability with full RCA detail in the issue body.
"""

from __future__ import annotations

import logging
import os
from typing import Optional

import requests

from .classifier import CrashReport
from .healer import RemediationResult

logger = logging.getLogger("caire.github_reporter")

GITHUB_API_BASE = "https://api.github.com"
REQUEST_TIMEOUT_SECONDS = 10


class GitHubReporter:
    def __init__(
        self,
        token: Optional[str] = None,
        repo: Optional[str] = None,
    ) -> None:
        self.token = token or os.environ.get("GITHUB_TOKEN")
        self.repo = repo or os.environ.get("GITHUB_REPO")  # format: "owner/repo"
        if not self.token or not self.repo:
            logger.warning(
                "GitHubReporter initialized without GITHUB_TOKEN/GITHUB_REPO — "
                "issue creation will be skipped."
            )

    @property
    def _enabled(self) -> bool:
        return bool(self.token and self.repo)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def create_incident_issue(
        self, result: RemediationResult, timestamp: str
    ) -> Optional[str]:
        """
        Returns the created issue URL, or None if reporting is disabled
        or the request failed (failures are logged, never raised — a
        GitHub outage must not block remediation).
        """
        if not self._enabled:
            logger.info("GitHub reporting disabled; skipping issue creation.")
            return None

        report: CrashReport = result.crash_report
        title = f"[CAIRE] Crash detected in pod {report.pod_name} at {timestamp}"
        body = self._build_issue_body(result, timestamp)
        labels = ["caire", "auto-healed" if result.success else "needs-human"]

        url = f"{GITHUB_API_BASE}/repos/{self.repo}/issues"
        payload = {"title": title, "body": body, "labels": labels}

        try:
            resp = requests.post(
                url, json=payload, headers=self._headers(), timeout=REQUEST_TIMEOUT_SECONDS
            )
            resp.raise_for_status()
            issue_url = resp.json().get("html_url")
            logger.info("Created GitHub issue: %s", issue_url)
            return issue_url
        except requests.RequestException as exc:
            logger.error("Failed to create GitHub issue: %s", exc)
            return None

    @staticmethod
    def _build_issue_body(result: RemediationResult, timestamp: str) -> str:
        report = result.crash_report
        status_emoji = "✅" if result.success else "⚠️"
        events_block = "\n".join(f"- {e}" for e in report.raw_events[:10]) or "_none captured_"
        logs_block = report.log_tail[-1500:] if report.log_tail else "_no logs captured_"

        return f"""## {status_emoji} CAIRE Incident Report

| Field | Value |
|---|---|
| **Pod** | `{report.pod_name}` |
| **Namespace** | `{report.namespace}` |
| **Deployment** | `{report.deployment}` |
| **Crash Type** | `{report.crash_type.value}` |
| **Detection Time** | {timestamp} |
| **Restart Count** | {report.restart_count} |
| **Exit Code** | {report.exit_code if report.exit_code is not None else "n/a"} |
| **Classification Confidence** | {report.confidence:.0%} |

### Action Taken
**{result.action_taken}** — {"Succeeded" if result.success else "Failed"}

{result.detail}

Remediation completed in **{result.duration_seconds:.1f}s**.

{"### ⚠️ Circuit Breaker Tripped\nAuto-remediation was paused for this deployment after repeated failures. Manual intervention is required." if result.circuit_breaker_tripped else ""}

### Recent Warning Events
{events_block}

### Log Tail
```
{logs_block}
```

---
*This issue was generated automatically by CAIRE (Crash Auto-Investigation & Recovery Engine).*
"""
