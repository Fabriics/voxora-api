"""
Concurrency load test — Retell /v1/retell/tool reserve_slot.

Goal: verify that under N concurrent reserve_slot requests for the SAME
(tenant, slot_start) tuple, at most ONE request creates a reservation.
The PostgreSQL advisory lock (`pg_advisory_xact_lock`) inside
`_handle_reserve_slot` is the guard being exercised.

Requires a running API + Postgres + Redis:
    docker compose up -d
    uv run uvicorn app.main:app --host 0.0.0.0 --port 8080

Usage:
    .venv/bin/python scripts/load_test_retell.py \
        --url http://localhost:8080 \
        --to-number +393000000001 \
        --service-slug visita_generica \
        --concurrency 20 \
        --slot 2026-06-15T09:00:00+02:00

Auth:
    Reads VOXORA_CHAT_SECRET from env to bypass HMAC (uses the chat-secret
    auth path supported by verify_retell_webhook).

Exit code 0 if exactly one reservation succeeded, 1 otherwise.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import statistics
import sys
import time
import uuid

import httpx


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return float("nan")
    s = sorted(values)
    k = (len(s) - 1) * pct
    f = int(k)
    c = min(f + 1, len(s) - 1)
    if f == c:
        return s[f]
    return s[f] + (s[c] - s[f]) * (k - f)


async def _fire_one(
    client: httpx.AsyncClient,
    *,
    url: str,
    to_number: str,
    service_slug: str,
    slot: str,
    chat_secret: str,
    call_id: str,
) -> tuple[int, str, float]:
    payload = {
        "name": "reserve_slot",
        "args": {"slot_start": slot, "service_slug": service_slug},
        "call": {
            "call_id": call_id,
            "to_number": to_number,
            "from_number": "+393000000099",
        },
    }
    t0 = time.perf_counter()
    r = await client.post(
        f"{url}/v1/retell/tool",
        json=payload,
        headers={"X-Voxora-Chat-Secret": chat_secret},
        timeout=30.0,
    )
    dt = (time.perf_counter() - t0) * 1000.0
    body = ""
    try:
        body = (r.json() or {}).get("result", "")
    except Exception:
        body = r.text[:200]
    return r.status_code, body, dt


def _classify(body: str) -> str:
    """Map the agent's Italian response to a coarse category for tallying."""
    low = body.lower()
    if "non è più disponibile" in low or "non e' piu' disponibile" in low:
        return "conflict"
    if "prenotato provvisoriamente" in low or "prenotazione provvisoria" in low or "ho riservato" in low:
        return "reserved"
    if "troppe richieste" in low:
        return "rate_limited"
    if "non ho trovato il servizio" in low:
        return "bad_service"
    if "non ho capito" in low:
        return "bad_input"
    if "configurazione mancante" in low or "tenant" in low:
        return "config_error"
    return "other"


async def main_async(args: argparse.Namespace) -> int:
    chat_secret = os.environ.get("VOXORA_CHAT_SECRET", "")
    if not chat_secret:
        print("ERROR: set VOXORA_CHAT_SECRET in env to authenticate.", file=sys.stderr)
        return 2

    print(
        f"Load test → {args.url}/v1/retell/tool\n"
        f"  to_number    = {args.to_number}\n"
        f"  service      = {args.service_slug}\n"
        f"  slot         = {args.slot}\n"
        f"  concurrency  = {args.concurrency}"
    )

    async with httpx.AsyncClient() as client:
        # Warm: confirm tenant resolves before stampede.
        warm_status, warm_body, _ = await _fire_one(
            client,
            url=args.url,
            to_number=args.to_number,
            service_slug=args.service_slug,
            slot=args.slot,
            chat_secret=chat_secret,
            call_id=f"warm-{uuid.uuid4()}",
        )
        warm_cat = _classify(warm_body)
        print(f"\nWarm-up: status={warm_status} category={warm_cat}\n  body={warm_body[:120]!r}")
        if warm_cat in {"config_error", "bad_service"}:
            print("Aborting — tenant or service not configured.", file=sys.stderr)
            return 2

        # Concurrent stampede — each request uses a UNIQUE call_id so the
        # per-call rate limiter does not interfere with the test.
        tasks = [
            _fire_one(
                client,
                url=args.url,
                to_number=args.to_number,
                service_slug=args.service_slug,
                slot=args.slot,
                chat_secret=chat_secret,
                call_id=f"load-{uuid.uuid4()}",
            )
            for _ in range(args.concurrency)
        ]
        t0 = time.perf_counter()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        wall_ms = (time.perf_counter() - t0) * 1000.0

    samples: list[float] = []
    tally: dict[str, int] = {}
    errors = 0
    sample_bodies: dict[str, str] = {}

    for r in results:
        if isinstance(r, BaseException):
            errors += 1
            continue
        status, body, dt = r
        samples.append(dt)
        cat = _classify(body) if status == 200 else f"http_{status}"
        tally[cat] = tally.get(cat, 0) + 1
        sample_bodies.setdefault(cat, body[:180])

    print(f"\nWall time: {wall_ms:.1f}ms across {args.concurrency} requests")
    if samples:
        print(
            f"Latency  : mean={statistics.mean(samples):.1f}ms "
            f"p50={_percentile(samples, 0.5):.1f}ms "
            f"p95={_percentile(samples, 0.95):.1f}ms "
            f"p99={_percentile(samples, 0.99):.1f}ms "
            f"max={max(samples):.1f}ms"
        )
    if errors:
        print(f"Transport errors: {errors}")

    print("\nResponse tally:")
    for cat, n in sorted(tally.items(), key=lambda kv: -kv[1]):
        print(f"  {cat:>14} = {n:>3}   sample: {sample_bodies.get(cat, '')!r}")

    reserved = tally.get("reserved", 0)
    conflicts = tally.get("conflict", 0)

    # PASS criteria:
    #   reservations created == 1
    #   reservations + conflicts == concurrency (i.e. every request resolved
    #   to a valid lock outcome, not a 500 or other error)
    ok = reserved == 1 and (reserved + conflicts) == args.concurrency
    verdict = "PASS" if ok else "FAIL"
    print(
        f"\nVerdict: {verdict}  (reserved={reserved} conflicts={conflicts} "
        f"other={args.concurrency - reserved - conflicts})"
    )
    if not ok:
        print(
            "Expected exactly 1 'reserved' and the rest 'conflict'. "
            "If reserved>1 the advisory lock is leaking.",
            file=sys.stderr,
        )
    return 0 if ok else 1


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--url", default="http://localhost:8080")
    p.add_argument("--to-number", required=True, help="Tenant voxora_phone in E.164")
    p.add_argument("--service-slug", required=True)
    p.add_argument(
        "--slot",
        required=True,
        help="ISO datetime with timezone, e.g. 2026-06-15T09:00:00+02:00",
    )
    p.add_argument("--concurrency", type=int, default=20)
    args = p.parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
