"""Google Cloud Billing Auto-Shutoff Kill-Switch (Cloud Functions Gen 2).

Triggered by Pub/Sub notifications from Google Cloud Billing Budgets named
``cap-10usd-<PROJECT_ID>``. When reported ``costAmount`` reaches or exceeds
``budgetAmount``, this function disables billing on ``projects/<PROJECT_ID>``
via the Cloud Billing API (v1) to prevent runaway spend.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import math
import os
import re
from typing import Any

import functions_framework
from googleapiclient import discovery

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BUDGET_NAME_RE = re.compile(r"^cap-\d+usd-([a-z][a-z0-9-]{4,28}[a-z0-9])$")
PROJECT_ID_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")


def _extract_target_project(budget_display_name: str) -> str:
    """Resolve the target GCP project ID from the budget name or env fallback."""
    match = BUDGET_NAME_RE.match(budget_display_name.strip())
    if match:
        return match.group(1)
    fallback = os.environ.get("TARGET_PROJECT_ID", "").strip()
    if fallback and PROJECT_ID_RE.match(fallback):
        return fallback
    return ""


def _parse_allowed_projects() -> set[str] | None:
    """Return optional allowlist of project IDs from ALLOWED_PROJECT_IDS env var."""
    raw = os.environ.get("ALLOWED_PROJECT_IDS", "").strip()
    if not raw:
        return None
    allowed = {p.strip() for p in raw.split(",") if p.strip() and PROJECT_ID_RE.match(p.strip())}
    return allowed


def _decode_pubsub_payload(cloud_event: Any) -> dict[str, Any] | None:
    """Safely decode base64 JSON payload from a Gen 2 Pub/Sub CloudEvent."""
    try:
        data = getattr(cloud_event, "data", None) or {}
        if not isinstance(data, dict):
            return None
        message = data.get("message", {})
        if not isinstance(message, dict):
            return None
        raw_b64 = message.get("data", "")
        if not raw_b64:
            return {}
        if not isinstance(raw_b64, (str, bytes)):
            return None
        decoded = base64.b64decode(raw_b64, validate=True).decode("utf-8")
        parsed = json.loads(decoded)
        if not isinstance(parsed, dict):
            return None
        return parsed
    except (ValueError, TypeError, binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("Failed to decode Pub/Sub payload (%s); ignoring.", type(exc).__name__)
        return None


def _parse_finite_float(raw: Any) -> float | None:
    """Parse a finite non-boolean numeric value, returning None on invalid inputs."""
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return val


def _is_billing_enabled(billing_client: Any, project_name: str) -> bool:
    info = billing_client.projects().getBillingInfo(name=project_name).execute()
    return bool(info.get("billingEnabled", False))


def _disable_billing(billing_client: Any, project_name: str) -> dict[str, Any]:
    return (
        billing_client.projects()
        .updateBillingInfo(name=project_name, body={"billingAccountName": ""})
        .execute()
    )


@functions_framework.cloud_event
def stop_billing(cloud_event: Any) -> str:
    """Pub/Sub CloudEvent entry point for automatic billing shutoff."""
    payload = _decode_pubsub_payload(cloud_event)
    if payload is None:
        return "ignored-malformed"
    if not payload:
        logger.warning("Received empty Pub/Sub payload; ignoring.")
        return "ignored-empty"

    budget_name = str(payload.get("budgetDisplayName", "")).strip()
    cost_amount = _parse_finite_float(payload.get("costAmount"))
    budget_amount = _parse_finite_float(payload.get("budgetAmount"))
    currency = str(payload.get("currencyCode", "")).strip().upper()
    threshold = payload.get("alertThresholdExceeded")

    target_project = _extract_target_project(budget_name)
    if not target_project:
        logger.error(
            "Unable to extract valid GCP project ID from budgetDisplayName=%r",
            budget_name,
        )
        return "error-no-project"

    allowed_projects = _parse_allowed_projects()
    if allowed_projects is not None and target_project not in allowed_projects:
        logger.error(
            "Target project %r is not in ALLOWED_PROJECT_IDS; refusing to modify billing.",
            target_project,
        )
        return "ignored-project-not-allowed"

    if currency != "USD":
        logger.warning(
            "Unexpected currencyCode=%r for project=%s; skipping.",
            currency,
            target_project,
        )
        return "ignored-non-usd"

    if (
        cost_amount is None
        or budget_amount is None
        or not math.isfinite(cost_amount)
        or not math.isfinite(budget_amount)
        or budget_amount <= 0
        or cost_amount < 0
    ):
        logger.warning(
            "Invalid amounts costAmount=%r budgetAmount=%r for project=%s; skipping.",
            payload.get("costAmount"),
            payload.get("budgetAmount"),
            target_project,
        )
        return "ignored-invalid-amounts"

    # Fail-safe inverted guard: NaN or under-budget can NEVER fall through to billing shutoff
    if not (cost_amount >= budget_amount):
        logger.info(
            "[OK] Project %s spend %.2f %s < cap %.2f %s (threshold=%s). No action.",
            target_project,
            cost_amount,
            currency,
            budget_amount,
            currency,
            threshold,
        )
        return "within-budget"

    project_name = f"projects/{target_project}"
    billing_client = discovery.build(
        "cloudbilling", "v1", cache_discovery=False
    )

    if not _is_billing_enabled(billing_client, project_name):
        logger.info(
            "[INFO] Billing already disabled on %s; no further action needed.",
            project_name,
        )
        return "already-disabled"

    result = _disable_billing(billing_client, project_name)
    logger.warning(
        "[KILL-SWITCH] Disabled billing on %s (cost=%.2f %s >= cap=%.2f %s). Result=%s",
        project_name,
        cost_amount,
        currency,
        budget_amount,
        currency,
        result.get("billingEnabled"),
    )
    return "billing-disabled"
