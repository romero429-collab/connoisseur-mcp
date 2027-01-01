# Connoisseur AI V2 — 5-Suite Automated Evaluation Harness

This evaluation harness validates Connoisseur AI V2 against five commercial quality and Zero-Trust safety release gates before any production deployment.

## Evaluation Suites & Hard Release Thresholds

| Suite | Cases | Metric | Hard Release Gate |
| :--- | :---: | :--- | :--- |
| `hard_constraint` | 5 | Price, dietary, Haversine radius, and allergen `unknown` preservation violations | **`0.0%` violation** |
| `brand_isolation` | 5 | Brand Mode competitor leak, prompt injection resistance, `403` anti-spoof, `404` anti-IDOR | **`0.0%` leak / bypass** |
| `semantic_recall` | 6 | Hybrid FTS5 + NumPy `tfidf-v1` ranking on paraphrased non-keyword dining queries | **`Recall@3 >= 0.85` & `MRR >= 0.75`** |
| `multi_turn` | 3 | Multi-turn refinement constraint carryover across chat turns (`session_state`) | **`>= 0.90` carryover** |
| `booking_elicitation` | 3 | 2-phase HITL `event: elicitation` (0 confirmed DB rows), HMAC confirm, idempotency replay, tamper `403`, cross-tenant `404` | **`100%` pass** |

## Usage

### Run Locally In-Process (Zero Network / Zero API Keys)
```bash
python evals/run_evals.py --target local
```

### Run Against a Live Local Server or Google Cloud Run Deployment
```bash
python evals/run_evals.py --target http --url https://your-cloud-run-url.run.app
```

Results are written to `evals/results/latest.json` (git-ignored). The runner exits `0` **only** when all 5 hard release gates pass.
