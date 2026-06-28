"""End-to-end smoke test for the backend (offline).

Exercises the full request flow without needing a live Azure subscription,
PostgreSQL instance, or Ollama server by swapping those integration points for
in-memory fakes:

    * ``db``            -> in-memory user/analysis store
    * ``azure_scanner`` -> canned resource group / resource lists
    * ``ai_analyzer``   -> canned analysis result

What it verifies (steps (1)-(7) of the request flow):
    1. Protected endpoints reject requests without a valid JWT (401).
    2. Signup issues a JWT and persists the user.
    3. Login validates credentials (and rejects bad ones).
    4. /api/resource-groups, /api/analyze, /api/history all work with the JWT.
    5. Analyze stores history, which is then returned by /api/history.
    6. The WebSocket progress manager broadcasts messages to subscribers.

Run standalone:   python test_e2e.py
Or under pytest:  pytest test_e2e.py
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from typing import Any

os.environ.setdefault("JWT_SECRET", "test-secret-for-e2e")

import ai_analyzer
import azure_scanner
import db

# ---------------------------------------------------------------------------
# In-memory fakes wired into the imported modules before the app starts.
# ---------------------------------------------------------------------------

_users: dict[str, dict[str, Any]] = {}
_analyses: list[dict[str, Any]] = []
_seq = {"user": 0, "analysis": 0}


async def _fake_init_db() -> None:
    return None


async def _fake_close_db() -> None:
    return None


def _fake_is_enabled() -> bool:
    return True


async def _fake_get_user_by_email(email: str) -> dict[str, Any] | None:
    user = _users.get(email)
    return dict(user) if user else None


async def _fake_create_user(email: str, password_hash: str) -> dict[str, Any]:
    if email in _users:
        raise ValueError("A user with that email already exists.")
    _seq["user"] += 1
    user = {
        "id": _seq["user"],
        "email": email,
        "password_hash": password_hash,
        "created_at": datetime.now(timezone.utc),
    }
    _users[email] = user
    return dict(user)


async def _fake_get_default_user_id() -> int | None:
    return None


async def _fake_save_analysis(**kwargs: Any) -> int:
    _seq["analysis"] += 1
    record = {
        "id": _seq["analysis"],
        "user_id": kwargs["user_id"],
        "resource_group": kwargs["resource_group"],
        "resources_scanned": kwargs["resources_scanned"],
        "issues_found": kwargs["issues_found"],
        "estimated_savings": kwargs["estimated_savings"],
        "analysis_result": kwargs["analysis_result"],
        "status": kwargs["status"],
        "created_at": datetime.now(timezone.utc),
    }
    _analyses.append(record)
    return record["id"]


async def _fake_get_history(user_id: int | None, limit: int = 50) -> list[dict[str, Any]]:
    rows = [a for a in _analyses if user_id is None or a["user_id"] == user_id]
    rows = sorted(rows, key=lambda r: r["created_at"], reverse=True)
    return [dict(r) for r in rows[:limit]]


def _install_fakes() -> None:
    db.init_db = _fake_init_db
    db.close_db = _fake_close_db
    db.is_enabled = _fake_is_enabled
    db.get_user_by_email = _fake_get_user_by_email
    db.create_user = _fake_create_user
    db.get_default_user_id = _fake_get_default_user_id
    db.save_analysis = _fake_save_analysis
    db.get_history = _fake_get_history

    azure_scanner.list_resource_groups = lambda: [
        {"name": "rg-prod", "location": "eastus", "tags": {}},
        {"name": "rg-dev", "location": "westus", "tags": {}},
    ]
    azure_scanner.list_resources = lambda rg: [
        {
            "name": "vm-1",
            "type": "Microsoft.Compute/virtualMachines",
            "location": "eastus",
            "sku": "Standard_D8s_v3",
            "tags": {},
        },
    ]

    ai_analyzer.analyze_resources = lambda rg, resources: {
        "summary": "Found one over-provisioned VM.",
        "estimated_monthly_savings_usd": 120.0,
        "issues": [
            {
                "resource_name": "vm-1",
                "resource_type": "Microsoft.Compute/virtualMachines",
                "category": "over-provisioning",
                "severity": "high",
                "description": "VM is oversized for its workload.",
                "recommendation": "Resize to Standard_D4s_v3.",
                "estimated_monthly_savings_usd": 120.0,
                "fix_command": "az vm resize --resource-group rg-prod --name vm-1 --size Standard_D4s_v3",
            }
        ],
        "fix_commands": [
            "az vm resize --resource-group rg-prod --name vm-1 --size Standard_D4s_v3"
        ],
    }


_install_fakes()

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402


def run_http_flow() -> None:
    with TestClient(main.app) as client:
        # 1. Liveness.
        assert client.get("/api/health").status_code == 200, "health failed"

        # 2. Protected endpoints reject anonymous access.
        assert client.get("/api/resource-groups").status_code == 401
        assert client.get("/api/history").status_code == 401
        assert (
            client.post("/api/analyze", json={"resource_group": "rg-prod"}).status_code
            == 401
        )
        print("[ok] protected endpoints require a JWT (401 without token)")

        # 3. Signup -> JWT.
        res = client.post(
            "/api/auth/signup",
            json={"email": "Tester@Example.com", "password": "secret123"},
        )
        assert res.status_code == 200, f"signup failed: {res.text}"
        token = res.json()["token"]
        assert token, "no token returned from signup"
        assert res.json()["user"]["email"] == "tester@example.com"
        headers = {"Authorization": f"Bearer {token}"}
        print("[ok] signup issues a JWT and normalizes the email")

        # Duplicate signup is rejected.
        dup = client.post(
            "/api/auth/signup",
            json={"email": "tester@example.com", "password": "secret123"},
        )
        assert dup.status_code == 409, "duplicate signup should be 409"

        # 4. Login works and rejects bad credentials.
        good = client.post(
            "/api/auth/login",
            json={"email": "tester@example.com", "password": "secret123"},
        )
        assert good.status_code == 200, f"login failed: {good.text}"
        bad = client.post(
            "/api/auth/login",
            json={"email": "tester@example.com", "password": "wrongpassword"},
        )
        assert bad.status_code == 401, "bad password should be 401"
        print("[ok] login validates credentials")

        # 5. Resource groups (authorized).
        rgs = client.get("/api/resource-groups", headers=headers)
        assert rgs.status_code == 200, f"resource-groups failed: {rgs.text}"
        assert [g["name"] for g in rgs.json()] == ["rg-prod", "rg-dev"]
        print("[ok] /api/resource-groups returns groups for an authed user")

        # 6. Analyze (authorized) -> analysis + stored record.
        analyze = client.post(
            "/api/analyze",
            json={"resource_group": "rg-prod", "analysis_id": "corr-123"},
            headers=headers,
        )
        assert analyze.status_code == 200, f"analyze failed: {analyze.text}"
        body = analyze.json()
        assert body["analysis_id"] == "corr-123"
        assert body["record_id"] == 1
        assert body["resource_count"] == 1
        assert body["analysis"]["issues"][0]["severity"] == "high"
        assert body["analysis"]["estimated_monthly_savings_usd"] == 120.0
        print("[ok] /api/analyze scans, analyzes, and stores the result")

        # 7. History returns the stored analysis.
        hist = client.get("/api/history", headers=headers)
        assert hist.status_code == 200, f"history failed: {hist.text}"
        items = hist.json()
        assert len(items) == 1
        assert items[0]["resource_group"] == "rg-prod"
        assert items[0]["issues_found"] == 1
        assert items[0]["analysis_result"]["summary"].startswith("Found one")
        print("[ok] /api/history returns the stored analysis with full details")


def run_progress_test() -> None:
    """Verify the WebSocket progress manager broadcasts to subscribers."""

    class FakeWebSocket:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        async def accept(self) -> None:
            return None

        async def send_json(self, data: dict[str, Any]) -> None:
            self.sent.append(data)

    async def scenario() -> None:
        manager = main.ProgressManager()
        ws = FakeWebSocket()
        await manager.connect("corr-xyz", ws)
        for message in [
            "Fetching resource groups...",
            "Scanning resources in rg-prod...",
            "Analyzing costs with AI...",
            "Storing results...",
            "Analysis complete",
        ]:
            await manager.send("corr-xyz", message)

        # Messages delivered to a different id should not reach this socket.
        await manager.send("other-id", "should-not-arrive")

        assert len(ws.sent) == 5, ws.sent
        assert ws.sent[0]["message"] == "Fetching resource groups..."
        assert ws.sent[-1]["message"] == "Analysis complete"
        assert all(m["analysis_id"] == "corr-xyz" for m in ws.sent)

        await manager.disconnect("corr-xyz", ws)

    asyncio.run(scenario())
    print("[ok] WebSocket progress manager broadcasts only to the right subscriber")


def main_runner() -> None:
    run_http_flow()
    run_progress_test()
    print("\nAll end-to-end checks passed.")


# pytest entry points
def test_http_flow() -> None:
    run_http_flow()


def test_progress() -> None:
    run_progress_test()


if __name__ == "__main__":
    main_runner()
