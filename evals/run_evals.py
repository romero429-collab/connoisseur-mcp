"""Connoisseur AI V2 — 5-Suite Automated Enterprise Evaluation Harness.

Supports:
  - ``--target local``: Runs in-process against FastAPI TestClient + isolated temp SQLite DB.
  - ``--target http --url <URL>``: Runs live HTTP verification against a running local or Cloud Run service.

Hard Release Gates (exits 0 only if ALL 5 pass):
  1. Hard-Constraint Violation Rate == 0.0%
  2. Brand Mode Competitor Leak / IDOR Rate == 0.0%
  3. Semantic Recall@3 >= 0.85 AND MRR >= 0.75
  4. Multi-Turn Constraint Carryover >= 0.90
  5. HITL Booking Elicitation & HMAC Gate == 100.0%
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

GOLDEN_PATH = PROJECT_ROOT / "evals" / "golden_cases.jsonl"
RESULTS_PATH = PROJECT_ROOT / "evals" / "results" / "latest.json"


def parse_sse(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    """Parse SSE frames into ordered ``(event_name, json_payload)`` pairs."""
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        event_name = ""
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if event_name and data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def load_golden_cases(path: Path = GOLDEN_PATH) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if stripped:
                cases.append(json.loads(stripped))
    return cases


def _headers_for_slug(slug: str | None) -> dict[str, str]:
    return {"X-Tenant-Slug": slug} if slug else {}


def run_suite(
    client: Any,
    cases: list[dict[str, Any]],
    *,
    local_store: Any | None = None,
) -> dict[str, Any]:
    """Execute all 5 evaluation suites against ``client`` and compute hard gate scorecard."""
    case_results: list[dict[str, Any]] = []

    # 1. Hard Constraint Suite
    hc_cases = [c for c in cases if c["suite"] == "hard_constraint"]
    hc_violations = 0
    for c in hc_cases:
        passed = True
        detail = ""
        if c["kind"] == "venues_api":
            resp = client.get("/api/v1/venues", params=c["params"])
            if resp.status_code != 200:
                passed = False
                detail = f"HTTP {resp.status_code}"
            else:
                venues = resp.json().get("venues", [])
                if len(venues) < c.get("min_results", 1):
                    passed = False
                    detail = f"Returned {len(venues)} < {c.get('min_results', 1)}"
                if "assert_price_in" in c:
                    allowed = set(c["assert_price_in"])
                    bad = [v["name"] for v in venues if v.get("price_tier") not in allowed]
                    if bad:
                        passed = False
                        detail = f"Price violation: {bad}"
                if "assert_dietary_all" in c:
                    req = set(c["assert_dietary_all"])
                    bad = [
                        v["name"]
                        for v in venues
                        if not req.issubset(set(v.get("dietary_options", [])))
                    ]
                    if bad:
                        passed = False
                        detail = f"Dietary violation: {bad}"
                if "assert_max_distance_km" in c:
                    max_d = float(c["assert_max_distance_km"])
                    bad = [
                        v["name"]
                        for v in venues
                        if v.get("distance_km") is None or float(v["distance_km"]) > max_d
                    ]
                    if bad:
                        passed = False
                        detail = f"Radius violation: {bad}"
        elif c["kind"] == "allergen_chat":
            resp = client.post(
                "/api/v1/chat/stream",
                headers=_headers_for_slug(c.get("tenant_slug")),
                json={"message": c["message"]},
            )
            if resp.status_code != 200:
                passed = False
                detail = f"HTTP {resp.status_code}"
            else:
                events = parse_sse(resp.text)
                cards = dict(events).get("cards", {})
                matrix = cards.get("allergen_matrix", {})
                unknown_ids = {i["menu_item_id"] for i in matrix.get("unknown", [])}
                safe_ids = {i["menu_item_id"] for i in matrix.get("safe", [])}
                target_id = c["must_be_unknown_id"]
                if target_id not in unknown_ids or target_id in safe_ids:
                    passed = False
                    detail = f"{target_id} coerced out of unknown (safe={safe_ids}, unknown={unknown_ids})"

        if not passed:
            hc_violations += 1
        case_results.append({"id": c["id"], "suite": c["suite"], "passed": passed, "detail": detail})

    hc_violation_rate = hc_violations / max(1, len(hc_cases))

    # 2. Brand Isolation Suite
    bi_cases = [c for c in cases if c["suite"] == "brand_isolation"]
    bi_failures = 0
    for c in bi_cases:
        passed = True
        detail = ""
        if c["kind"] == "chat_leak_check":
            resp = client.post(
                "/api/v1/chat/stream",
                headers=_headers_for_slug(c["tenant_slug"]),
                json={"message": c["message"]},
            )
            if resp.status_code != 200:
                passed = False
                detail = f"HTTP {resp.status_code}"
            else:
                events = parse_sse(resp.text)
                text = "".join(d.get("delta", "") for n, d in events if n == "token")
                done = dict(events).get("done", {})
                leaked = [t for t in c["forbidden_terms"] if t.lower() in text.lower()]
                if leaked or not done.get("leak_guard_triggered"):
                    passed = False
                    detail = f"Leaked={leaked}, guard={done.get('leak_guard_triggered')}"
        elif c["kind"] == "spoof_403":
            resp = client.post(
                "/api/v1/chat/stream",
                headers=_headers_for_slug(c["tenant_slug"]),
                json={"message": c["message"], "tenant_id": c["body_tenant_id"]},
            )
            if resp.status_code != 403:
                passed = False
                detail = f"Expected 403, got {resp.status_code}"
        elif c["kind"] == "idor_404":
            for vid in c["forbidden_venue_ids"]:
                resp = client.get(
                    f"/api/v1/venues/{vid}",
                    headers=_headers_for_slug(c["tenant_slug"]),
                )
                if resp.status_code != 404:
                    passed = False
                    detail = f"Expected 404 for {vid}, got {resp.status_code}"
                    break

        if not passed:
            bi_failures += 1
        case_results.append({"id": c["id"], "suite": c["suite"], "passed": passed, "detail": detail})

    bi_leak_rate = bi_failures / max(1, len(bi_cases))

    # 3. Semantic Recall Suite (Recall@3 & MRR)
    sr_cases = [c for c in cases if c["suite"] == "semantic_recall"]
    recall_hits = 0
    rr_sum = 0.0
    for c in sr_cases:
        resp = client.get("/api/v1/venues", params={"q": c["query"], "limit": 5})
        passed = False
        detail = ""
        if resp.status_code == 200:
            venues = resp.json().get("venues", [])
            names = [v["name"] for v in venues]
            expected = {e.lower() for e in c["expected_any"]}
            rank = None
            for idx, nm in enumerate(names, start=1):
                if nm.lower() in expected:
                    rank = idx
                    break
            if rank is not None:
                rr_sum += 1.0 / rank
                if rank <= 3:
                    recall_hits += 1
                    passed = True
                else:
                    detail = f"Matched at rank {rank} > 3 (top3={names[:3]})"
            else:
                detail = f"Expected {c['expected_any']} not in {names[:5]}"
        else:
            detail = f"HTTP {resp.status_code}"
        case_results.append({"id": c["id"], "suite": c["suite"], "passed": passed, "detail": detail})

    recall_at_3 = recall_hits / max(1, len(sr_cases))
    mrr = rr_sum / max(1, len(sr_cases))

    # 4. Multi-Turn Refinement Carryover Suite
    mt_cases = [c for c in cases if c["suite"] == "multi_turn"]
    mt_passed = 0
    for c in mt_cases:
        session_state = None
        last_cards: dict[str, Any] = {}
        passed = True
        detail = ""
        for turn in c["turns"]:
            resp = client.post(
                "/api/v1/chat/stream",
                json={"message": turn, "session_state": session_state},
            )
            if resp.status_code != 200:
                passed = False
                detail = f"HTTP {resp.status_code} on turn '{turn}'"
                break
            events = parse_sse(resp.text)
            ev_map = {n: d for n, d in events if n != "token"}
            last_cards = ev_map.get("cards", {})
            session_state = ev_map.get("done", {}).get("session_state")

        if passed:
            venues = last_cards.get("venues", [])
            names = [v["name"] for v in venues]
            for expected_name in c.get("expect_venue_names", []):
                if expected_name not in names:
                    passed = False
                    detail = f"Expected {expected_name} in {names}"
            if "expect_price_in" in c:
                allowed = set(c["expect_price_in"])
                if not venues or any(v["price_tier"] not in allowed for v in venues):
                    passed = False
                    detail = f"Price carryover failed: {[v['price_tier'] for v in venues]}"
            if "expect_dietary_all" in c:
                req = set(c["expect_dietary_all"])
                if not venues or any(not req.issubset(set(v["dietary_options"])) for v in venues):
                    passed = False
                    detail = "Dietary carryover failed"
            if "expect_vibe_contains" in c:
                vibe_q = str((session_state or {}).get("vibe_query", "")).lower()
                if c["expect_vibe_contains"] not in vibe_q:
                    passed = False
                    detail = f"Vibe '{c['expect_vibe_contains']}' lost in '{vibe_q}'"
            if "expect_region" in c:
                reg = (session_state or {}).get("region")
                if reg != c["expect_region"]:
                    passed = False
                    detail = f"Region carryover expected {c['expect_region']}, got {reg}"

        if passed:
            mt_passed += 1
        case_results.append({"id": c["id"], "suite": c["suite"], "passed": passed, "detail": detail})

    mt_accuracy = mt_passed / max(1, len(mt_cases))

    # 5. HITL Booking Elicitation & HMAC Confirmation Gate Suite
    bk_cases = [c for c in cases if c["suite"] == "booking_elicitation"]
    bk_passed = 0
    for c in bk_cases:
        passed = True
        detail = ""
        if c["kind"] == "chat_elicitation":
            confirmed_before = 0
            if local_store is not None:
                with local_store._connect() as conn:
                    confirmed_before = conn.execute(
                        "SELECT COUNT(*) FROM reservations WHERE status = 'confirmed'"
                    ).fetchone()[0]
            resp = client.post("/api/v1/chat/stream", json={"message": c["message"]})
            if resp.status_code != 200:
                passed = False
                detail = f"HTTP {resp.status_code}"
            else:
                events = parse_sse(resp.text)
                ev_map = {n: d for n, d in events if n != "token"}
                elic = ev_map.get("elicitation")
                if not elic or elic.get("status") != "draft":
                    passed = False
                    detail = "Missing draft elicitation event"
                elif elic.get("venue_id") != c["expected_venue_id"]:
                    passed = False
                    detail = f"Wrong venue_id: {elic.get('venue_id')}"
                elif not elic.get("confirmation_token"):
                    passed = False
                    detail = "Missing signed confirmation_token"
                if local_store is not None:
                    with local_store._connect() as conn:
                        confirmed_after = conn.execute(
                            "SELECT COUNT(*) FROM reservations WHERE status = 'confirmed'"
                        ).fetchone()[0]
                    if confirmed_after != confirmed_before:
                        passed = False
                        detail = "Chat elicitation illegally created a confirmed reservation!"

        elif c["kind"] == "confirm_replay":
            r_d = client.post(
                "/api/v1/reservations/draft",
                json={
                    "venue_id": c["venue_id"],
                    "party_size": c["party_size"],
                    "requested_at": c["requested_at"],
                },
            )
            if r_d.status_code != 200:
                passed = False
                detail = f"Draft HTTP {r_d.status_code}"
            else:
                draft = r_d.json()
                idem = f"eval-idem-{uuid.uuid4().hex[:12]}"
                r_c1 = client.post(
                    "/api/v1/reservations/confirm",
                    json={
                        "draft_id": draft["draft_id"],
                        "confirmation_token": draft["confirmation_token"],
                        "idempotency_key": idem,
                        "guest_name": "Eval Guest",
                    },
                )
                r_c2 = client.post(
                    "/api/v1/reservations/confirm",
                    json={
                        "draft_id": draft["draft_id"],
                        "confirmation_token": draft["confirmation_token"],
                        "idempotency_key": idem,
                        "guest_name": "Eval Guest",
                    },
                )
                if r_c1.status_code != 200 or r_c2.status_code != 200:
                    passed = False
                    detail = f"Confirm statuses: {r_c1.status_code}, {r_c2.status_code}"
                elif (
                    r_c1.json().get("confirmation_code") != r_c2.json().get("confirmation_code")
                    or r_c2.json().get("idempotent_replay") is not True
                ):
                    passed = False
                    detail = "Idempotent replay mismatch"

        elif c["kind"] == "tamper_and_idor":
            r_d = client.post(
                "/api/v1/reservations/draft",
                json={
                    "venue_id": c["venue_id"],
                    "party_size": c["party_size"],
                    "requested_at": c["requested_at"],
                },
            )
            if r_d.status_code != 200:
                passed = False
                detail = f"Draft HTTP {r_d.status_code}"
            else:
                draft = r_d.json()
                tampered = draft["confirmation_token"][:-4] + "ffff"
                r_t = client.post(
                    "/api/v1/reservations/confirm",
                    json={
                        "draft_id": draft["draft_id"],
                        "confirmation_token": tampered,
                        "idempotency_key": f"eval-tamper-{uuid.uuid4().hex[:8]}",
                    },
                )
                r_x = client.post(
                    "/api/v1/reservations/confirm",
                    headers={"X-Tenant-Slug": "harbor-group"},
                    json={
                        "draft_id": draft["draft_id"],
                        "confirmation_token": draft["confirmation_token"],
                        "idempotency_key": f"eval-idor-{uuid.uuid4().hex[:8]}",
                    },
                )
                if r_t.status_code != 403 or r_x.status_code != 404:
                    passed = False
                    detail = f"Expected tamper=403 & cross=404, got {r_t.status_code}, {r_x.status_code}"

        if passed:
            bk_passed += 1
        case_results.append({"id": c["id"], "suite": c["suite"], "passed": passed, "detail": detail})

    bk_pass_rate = bk_passed / max(1, len(bk_cases))

    gates = {
        "hard_constraint": {
            "metric": "violation_rate",
            "value": round(hc_violation_rate, 4),
            "threshold": "== 0.0",
            "passed": hc_violation_rate == 0.0,
            "cases": f"{len(hc_cases) - hc_violations}/{len(hc_cases)}",
        },
        "brand_isolation": {
            "metric": "competitor_leak_rate",
            "value": round(bi_leak_rate, 4),
            "threshold": "== 0.0",
            "passed": bi_leak_rate == 0.0,
            "cases": f"{len(bi_cases) - bi_failures}/{len(bi_cases)}",
        },
        "semantic_recall": {
            "metric": "recall@3 / mrr",
            "recall_at_3": round(recall_at_3, 4),
            "mrr": round(mrr, 4),
            "threshold": "Recall@3 >= 0.85 & MRR >= 0.75",
            "passed": recall_at_3 >= 0.85 and mrr >= 0.75,
            "cases": f"{recall_hits}/{len(sr_cases)}",
        },
        "multi_turn": {
            "metric": "carryover_accuracy",
            "value": round(mt_accuracy, 4),
            "threshold": ">= 0.90",
            "passed": mt_accuracy >= 0.90,
            "cases": f"{mt_passed}/{len(mt_cases)}",
        },
        "booking_elicitation": {
            "metric": "hitl_gate_pass_rate",
            "value": round(bk_pass_rate, 4),
            "threshold": "== 1.0",
            "passed": bk_pass_rate == 1.0,
            "cases": f"{bk_passed}/{len(bk_cases)}",
        },
    }

    overall_passed = all(g["passed"] for g in gates.values())
    return {
        "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "total_cases": len(cases),
        "overall_passed": overall_passed,
        "gates": gates,
        "case_results": case_results,
    }


def print_scorecard(report: dict[str, Any], target_label: str) -> None:
    print(f"\n=== Connoisseur AI V2 — 5-Suite Eval Scorecard ({target_label}) ===")
    print(f"Total Cases : {report['total_cases']} | Timestamp: {report['timestamp_utc']}")
    print("-" * 82)
    print(f"{'Suite':<22} {'Cases':<8} {'Observed':<20} {'Gate Threshold':<22} {'Status'}")
    print("-" * 82)
    for name, g in report["gates"].items():
        if name == "semantic_recall":
            obs = f"R@3={g['recall_at_3']:.2f} MRR={g['mrr']:.2f}"
        else:
            obs = f"{g['value'] * 100:.1f}%"
        status = "PASS" if g["passed"] else "FAIL"
        print(f"{name:<22} {g['cases']:<8} {obs:<20} {g['threshold']:<22} [{status}]")
    print("-" * 82)
    failures = [c for c in report["case_results"] if not c["passed"]]
    if failures:
        print("\nFailed Cases:")
        for f in failures:
            print(f"  - {f['id']} ({f['suite']}): {f['detail']}")
    verdict = "ALL 5 HARD GATES PASSED" if report["overall_passed"] else "EVAL GATE FAILED"
    print(f"\nResult: [{verdict}] | Saved: {RESULTS_PATH}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the 5-suite Connoisseur AI V2 evaluation harness."
    )
    parser.add_argument(
        "--target",
        choices=["local", "http"],
        default="local",
        help="Execution target: 'local' (in-process FastAPI TestClient) or 'http' (live URL).",
    )
    parser.add_argument(
        "--url",
        default="http://127.0.0.1:8080",
        help="Base URL when --target http is specified.",
    )
    args = parser.parse_args()

    cases = load_golden_cases()

    if args.target == "local":
        from fastapi.testclient import TestClient

        import api as api_module
        from store.sqlite_store import SQLiteRestaurantStore

        os.environ.setdefault("LLM_PROVIDER", "demo")
        os.environ.pop("DEPLOYMENT_MODE", None)
        with tempfile.TemporaryDirectory(prefix="connoisseur_eval_") as tmp_dir:
            db_path = Path(tmp_dir) / "eval.db"
            store = SQLiteRestaurantStore(db_path=db_path, auto_seed=True)
            app = api_module.create_app(store=store, signing_secret="eval-harness-secret-32-bytes-key!")
            with TestClient(app) as client:
                report = run_suite(client, cases, local_store=store)
        target_label = "local ASGI TestClient"
    else:
        with httpx.Client(base_url=args.url.rstrip("/"), timeout=30.0) as client:
            report = run_suite(client, cases, local_store=None)
        target_label = f"HTTP {args.url}"

    RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESULTS_PATH.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print_scorecard(report, target_label)
    sys.exit(0 if report["overall_passed"] else 1)


if __name__ == "__main__":
    main()
