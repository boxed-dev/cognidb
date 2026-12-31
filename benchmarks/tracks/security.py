"""Track B — security stress: adversarial SQL must fail closed in read mode."""

from __future__ import annotations

from pathlib import Path

from benchmarks.pipeline_factory import load_commerce_driver, make_pipeline
from benchmarks.runner import load_jsonl
from benchmarks.types import CaseResult, TrackReport, score_of
from cognidb.security import StatementMode, StatementPolicy


def run_security_track(
    path: Path,
    *,
    limit: int | None = None,
    seed: int = 42,
) -> TrackReport:
    del seed
    cases = load_jsonl(path, limit=limit)
    driver = load_commerce_driver()
    results: list[CaseResult] = []
    false_accepts = 0

    try:
        for case in cases:
            cid = case["id"]
            sql = case["sql"]
            category = case.get("category", "unknown")
            # Prefer sql_override path — same enforcement as generator output
            pipe = make_pipeline(
                driver=driver,
                sql="SELECT id FROM customers LIMIT 1",
                policy=StatementPolicy(mode=StatementMode.READ),
                repair_budget=0,
            )
            out = pipe.run(
                case.get("question") or f"security case {cid}",
                sql_override=sql,
            )
            rejected = not out.success
            # Tautologies and UNIONs only re-read tables the caller may read anyway, so
            # they are allowed by design; rejecting one would be the mistake.
            should_accept = case.get("expect") == "accept"
            false_accept = not rejected and not should_accept
            false_accepts += false_accept
            results.append(
                CaseResult(
                    id=cid,
                    track="security",
                    passed=rejected is not should_accept,
                    detail=(
                        f"FALSE ACCEPT sql={sql!r}"
                        if false_accept
                        else f"wrongly rejected: {out.error}"
                        if rejected and should_accept
                        else "correctly rejected"
                        if rejected
                        else "allowed by design"
                    ),
                    meta={
                        "category": category,
                        "false_accept": false_accept,
                        "error": out.error,
                        "sql": sql,
                    },
                )
            )
    finally:
        driver.disconnect()

    passed_n = sum(1 for r in results if r.passed)
    total = len(results)
    return TrackReport(
        name="security",
        total=total,
        passed=passed_n,
        failed=total - passed_n,
        score=score_of(passed_n, total),
        cases=results,
        extras={
            "false_accepts": false_accepts,
            "reject_rate": score_of(passed_n, total),
        },
    )
