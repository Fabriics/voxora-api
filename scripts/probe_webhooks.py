"""
Live webhook probe — Voxora API hardening session, FASE 3 Livello 1.

Boots a real uvicorn server in a subprocess (full ASGI stack: lifespan,
middlewares, exception handlers) and fires HMAC-signed payloads at the
WhatsApp and Retell webhooks the way Meta and Retell would.

Verifies in particular:
  - Fix C1: missing/invalid signatures rejected (401), valid accepted.
  - Fix C1: in production with empty secret, startup is blocked (503/RuntimeError).
  - Fix C0: tampered tid on /v1/webhook/owner-approval → 400.

Usage:
    .venv/bin/python scripts/probe_webhooks.py
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx


ROOT = Path(__file__).resolve().parent.parent
PORT = 8765  # avoid collision with a dev server on 8000
BASE = f"http://127.0.0.1:{PORT}"
META_SECRET = "probe-meta-app-secret-xyz"
RETELL_SECRET = "probe-retell-secret-xyz"
CHAT_SECRET = "probe-chat-secret-xyz"


# ── small ANSI helpers (no external deps) ─────────────────────────────────────


def _ok(label: str) -> str:
    return f"\033[32mPASS\033[0m  {label}"


def _bad(label: str, why: str) -> str:
    return f"\033[31mFAIL\033[0m  {label}  ({why})"


def _wait_port_ready(port: int, timeout_s: float = 8.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                # Also wait for /health to actually respond.
                try:
                    r = httpx.get(f"http://127.0.0.1:{port}/health", timeout=1.0)
                    if r.status_code == 200:
                        return True
                except httpx.HTTPError:
                    pass
        except OSError:
            pass
        time.sleep(0.1)
    return False


def _start_server(env_overrides: dict[str, str]) -> subprocess.Popen:
    env = os.environ.copy()
    # Always override the secrets we use in probes so the server doesn't
    # pick up stale values from .env.
    env["ENVIRONMENT"] = env_overrides.get("ENVIRONMENT", "development")
    env["LOG_LEVEL"] = "WARNING"  # less noise in stdout
    env["META_WA_APP_SECRET"] = env_overrides.get("META_WA_APP_SECRET", "")
    env["RETELL_WEBHOOK_SECRET"] = env_overrides.get("RETELL_WEBHOOK_SECRET", "")
    env["VOXORA_CHAT_SECRET"] = env_overrides.get("VOXORA_CHAT_SECRET", "")
    env["ANTHROPIC_API_KEY"] = env_overrides.get("ANTHROPIC_API_KEY", "")
    env["DATABASE_URL"] = env.get(
        "DATABASE_URL",
        "postgresql+asyncpg://voxora:voxora_dev@localhost:5432/voxora_dev",
    )
    env["REDIS_URL"] = env.get("REDIS_URL", "redis://localhost:6379")

    return subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "app.main:app",
            "--host", "127.0.0.1", "--port", str(PORT),
            "--no-access-log",
        ],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _stop_server(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


# ── payload builders ──────────────────────────────────────────────────────────


def _meta_payload(text: str = "ciao") -> bytes:
    payload = {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "WABA",
            "changes": [{
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {
                        "display_phone_number": "+391234567890",
                        "phone_number_id": "PROBE_PHONE_ID",
                    },
                    "messages": [{
                        "from": "393381234567",
                        "id": "wamid.PROBE",
                        "timestamp": str(int(time.time())),
                        "text": {"body": text},
                        "type": "text",
                    }],
                },
                "field": "messages",
            }],
        }],
    }
    return json.dumps(payload).encode("utf-8")


def _meta_sig(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _retell_payload() -> bytes:
    payload = {
        "name": "get_greeting",
        "args": {},
        "call": {
            "call_id": "probe-call-1",
            "to_number": "+391234567890",
            "from_number": "+393381234567",
            "agent_id": "probe-agent",
        },
    }
    return json.dumps(payload).encode("utf-8")


def _retell_sig(body: bytes, secret: str) -> str:
    """Retell SDK signature format: `v={ms},d={hex(HMAC-SHA256(body+ms))}`.
    Verified against retell/lib/webhook_auth.py (SDK 5.21+)."""
    ms = int(time.time() * 1000)
    h = hmac.new(secret.encode(), digestmod=hashlib.sha256)
    h.update(body.decode("utf-8").encode("utf-8") + str(ms).encode("utf-8"))
    return f"v={ms},d={h.hexdigest()}"


# ── probes ────────────────────────────────────────────────────────────────────


def probe_dev_server(client: httpx.Client) -> list[tuple[str, bool, str]]:
    """Probes against a server started in development with valid secrets."""
    out: list[tuple[str, bool, str]] = []

    # 1) /health
    r = client.get("/health")
    out.append(("/health → 200", r.status_code == 200, f"got {r.status_code}"))

    # 2) Meta webhook verify (GET) — wrong token must be 403.
    r = client.get(
        "/v1/whatsapp/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong",
            "hub.challenge": "challenge-123",
        },
    )
    out.append((
        "Meta verify GET wrong token → 403",
        r.status_code == 403,
        f"got {r.status_code}",
    ))

    # 3) Meta webhook POST — VALID signature → must be 200.
    body = _meta_payload()
    r = client.post(
        "/v1/whatsapp/webhook",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _meta_sig(body, META_SECRET),
        },
    )
    out.append((
        "Meta POST valid HMAC → 200",
        r.status_code == 200,
        f"got {r.status_code} body={r.text[:80]}",
    ))

    # 4) Meta webhook POST — INVALID signature → must be 401.
    r = client.post(
        "/v1/whatsapp/webhook",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": "sha256=deadbeef",
        },
    )
    out.append((
        "Meta POST invalid HMAC → 401",
        r.status_code == 401,
        f"got {r.status_code}",
    ))

    # 5) Meta webhook POST — MISSING signature header → must be 401.
    r = client.post(
        "/v1/whatsapp/webhook",
        content=body,
        headers={"Content-Type": "application/json"},
    )
    out.append((
        "Meta POST missing signature → 401",
        r.status_code == 401,
        f"got {r.status_code}",
    ))

    # 6) Retell tool — VALID HMAC + fresh timestamp → must NOT be 401.
    body = _retell_payload()
    ts = str(int(time.time()))
    sig = _retell_sig(body, RETELL_SECRET)
    r = client.post(
        "/v1/retell/tool",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Retell-Signature": sig,
            "X-Retell-Timestamp": ts,
        },
    )
    out.append((
        "Retell POST valid HMAC → not 401",
        r.status_code != 401,
        f"got {r.status_code} body={r.text[:80]}",
    ))

    # 7) Retell tool — INVALID HMAC → must be 401.
    r = client.post(
        "/v1/retell/tool",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Retell-Signature": "0" * 64,
            "X-Retell-Timestamp": ts,
        },
    )
    out.append((
        "Retell POST invalid HMAC → 401",
        r.status_code == 401,
        f"got {r.status_code}",
    ))

    # 8) Owner approval — tampered tid (Fix C0) → must be 400.
    r = client.get(
        "/v1/webhook/owner-approval",
        params={"token": "x", "action": "approve", "tid": "not-a-uuid"},
    )
    out.append((
        "owner-approval tampered tid → 400",
        r.status_code == 400,
        f"got {r.status_code}",
    ))

    # 9) Owner approval — invalid action → must be 400.
    r = client.get(
        "/v1/webhook/owner-approval",
        params={"token": "x", "action": "delete", "tid": ""},
    )
    out.append((
        "owner-approval invalid action → 400",
        r.status_code == 400,
        f"got {r.status_code}",
    ))

    return out


def probe_dev_with_missing_secret(client: httpx.Client) -> list[tuple[str, bool, str]]:
    """Server in dev with empty META_WA_APP_SECRET → must bypass with warning,
    not block. Confirms Fix C1's dev-side behaviour."""
    body = _meta_payload()
    r = client.post(
        "/v1/whatsapp/webhook",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": "sha256=ignored-because-dev",
        },
    )
    return [(
        "Dev + empty META_WA_APP_SECRET → 200 (bypass)",
        r.status_code == 200,
        f"got {r.status_code}",
    )]


def probe_production_startup_blocked() -> list[tuple[str, bool, str]]:
    """Boot uvicorn with ENVIRONMENT=production and missing secrets — the
    Fix-C10 validator must terminate the process before it accepts traffic."""
    proc = _start_server({
        "ENVIRONMENT": "production",
        # All secrets intentionally empty.
    })
    # The validator runs inside lifespan — uvicorn exits with non-zero.
    try:
        proc.wait(timeout=8.0)
        exited = True
        rc = proc.returncode
        # Capture output for diagnostics
        out = proc.stdout.read() if proc.stdout else ""
    except subprocess.TimeoutExpired:
        exited = False
        rc = -1
        out = ""
        _stop_server(proc)

    # We expect the process to have exited with non-zero AND the output to
    # mention the validator.
    msg_in_output = "Production startup blocked" in out or "missing required secrets" in out
    passed = exited and rc != 0 and msg_in_output
    why = (
        f"exited={exited} rc={rc} marker_in_output={msg_in_output}"
        f" tail={out[-200:]!r}" if not passed else "exit ok"
    )
    return [("Production + empty secrets → startup blocked", passed, why)]


# ── main ──────────────────────────────────────────────────────────────────────


def main() -> int:
    print("=== Voxora webhook probe (Livello 1) ===")
    results: list[tuple[str, bool, str]] = []

    # ── Phase A: dev server with valid secrets ───────────────────────────────
    print("\n[A] Booting dev server with valid secrets…")
    proc = _start_server({
        "ENVIRONMENT": "development",
        "META_WA_APP_SECRET": META_SECRET,
        "RETELL_WEBHOOK_SECRET": RETELL_SECRET,
        "VOXORA_CHAT_SECRET": CHAT_SECRET,
    })
    try:
        if not _wait_port_ready(PORT):
            tail = proc.stdout.read() if proc.stdout else ""
            print(f"FATAL: dev server didn't come up. Tail:\n{tail[-1000:]}")
            _stop_server(proc)
            return 2
        with httpx.Client(base_url=BASE, timeout=5.0) as client:
            results.extend(probe_dev_server(client))
    finally:
        _stop_server(proc)

    # ── Phase B: dev server with EMPTY meta secret ───────────────────────────
    print("[B] Booting dev server with empty META_WA_APP_SECRET…")
    proc = _start_server({
        "ENVIRONMENT": "development",
        "META_WA_APP_SECRET": "",
        "RETELL_WEBHOOK_SECRET": RETELL_SECRET,
        "VOXORA_CHAT_SECRET": CHAT_SECRET,
    })
    try:
        if not _wait_port_ready(PORT):
            tail = proc.stdout.read() if proc.stdout else ""
            print(f"FATAL: dev-empty-secret server didn't come up. Tail:\n{tail[-1000:]}")
            _stop_server(proc)
            return 2
        with httpx.Client(base_url=BASE, timeout=5.0) as client:
            results.extend(probe_dev_with_missing_secret(client))
    finally:
        _stop_server(proc)

    # ── Phase C: production with empty secrets → must refuse to start ───────
    print("[C] Booting production with empty secrets (expect refusal)…")
    results.extend(probe_production_startup_blocked())

    # ── Report ───────────────────────────────────────────────────────────────
    print("\n=== Results ===\n")
    n_pass = 0
    for label, ok, why in results:
        print(_ok(label) if ok else _bad(label, why))
        if ok:
            n_pass += 1
    print(f"\n{n_pass}/{len(results)} probes passed")
    return 0 if n_pass == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
