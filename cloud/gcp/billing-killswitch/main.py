"""Google Cloud Billing Auto-Shutoff Kill-Switch (Cloud Functions Gen 2).

Triggered by Pub/Sub notifications from Google Cloud Billing Budgets named
``cap-10usd-<PROJECT_ID>``. When reported ``costAmount`` reaches or exceeds
``budgetAmount``, this function disables billing on ``projects/<PROJECT_ID>``
via the Cloud Billing API (v1) to prevent runaway spend.
"""

from __future__ import annotations

import base64
import json
import logging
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


def _decode_pubsub_payload(cloud_event: Any) -> dict[str, Any]:
    """Decode base64 JSON payload from a Gen 2 Pub/Sub CloudEvent."""
    data = cloud_event.data or {}
    message = data.get("message", {}) if isinstance(data, dict) else {}
    raw_b64 = message.get("data", "")
    if not raw_b64:
        return {}
    decoded = base64.b64decode(raw_b64).decode("utf-8")
    return json.loads(decoded)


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
    if not payload:
        logger.warning("Received empty Pub/Sub payload; ignoring.")
        return "ignored-empty"

    budget_name = str(payload.get("budgetDisplayName", "")).strip()
    cost_amount = float(payload.get("costAmount", 0.0))
    budget_amount = float(payload.get("budgetAmount", 0.0))
    currency = str(payload.get("currencyCode", "USD"))
    threshold = payload.get("alertThresholdExceeded")

    target_project = _extract_target_project(budget_name)
    if not target_project:
        logger.error(
            "Unable to extract valid GCP project ID from budgetDisplayName=%r",
            budget_name,
        )
        return "error-no-project"

    if budget_amount <= 0:
        logger.warning(
            "Non-positive budgetAmount=%s for project=%s; skipping.",
            budget_amount,
            target_project,
        )
        return "ignored-invalid-budget"

    if cost_amount < budget_amount:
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
