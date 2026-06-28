"""FastAPI backend for the AI Cloud Cost Detective.

Exposes a small HTTP API that the Vite/React frontend (served at
``http://localhost:5173``) calls to:

  * list the Azure resource groups available to the logged-in account, and
  * analyze a chosen resource group by enumerating its resources.

The heavy lifting (shelling out to the Azure CLI) lives in ``azure_scanner``,
the AI cost assessment lives in ``ai_analyzer``, and persistence lives in
``db``. This module is responsible for the HTTP surface, request validation,
CORS, live progress over WebSockets, and mapping domain errors onto sensible
HTTP responses.

Run locally with:

    uvicorn main:app --reload --port 8000
"""

from __future__ import annotations

from dotenv import load_dotenv

# Load environment variables from a local .env (model/host/DB config) before the
# dependent modules read them.
load_dotenv()

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any
from uuid import uuid4

from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

import ai_analyzer
import auth
import azure_scanner
import db
from ai_analyzer import AIAnalysisError
from auth import AuthError
from azure_scanner import AzureCLIError


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize the database (schema + pool) on startup, close on shutdown."""
    await db.init_db()
    try:
        yield
    finally:
        await db.close_db()


app = FastAPI(
    title="AI Cloud Cost Detective API",
    description="Scans Azure resource groups via the Azure CLI.",
    version="1.0.0",
    lifespan=lifespan,
)

# The Vite dev server runs on 5173; allow it to call this API from the browser.
ALLOWED_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class ProgressManager:
    """Tracks WebSocket connections keyed by a client-supplied analysis id.

    The frontend opens ``ws://.../ws/progress/{analysis_id}`` (where
    ``analysis_id`` is a correlation id it generates) and then POSTs to
    ``/api/analyze`` with the same id. Progress messages emitted during the
    analyze flow are broadcast to every socket registered under that id.
    """

    def __init__(self) -> None:
        self._connections: dict[str, set[WebSocket]] = {}
        self._lock = asyncio.Lock()

    async def connect(self, analysis_id: str, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self._connections.setdefault(analysis_id, set()).add(websocket)

    async def disconnect(self, analysis_id: str, websocket: WebSocket) -> None:
        async with self._lock:
            sockets = self._connections.get(analysis_id)
            if sockets:
                sockets.discard(websocket)
                if not sockets:
                    self._connections.pop(analysis_id, None)

    async def send(
        self, analysis_id: str, message: str, **extra: Any
    ) -> None:
        """Broadcast a progress message to all sockets for ``analysis_id``."""
        async with self._lock:
            sockets = list(self._connections.get(analysis_id, set()))

        payload = {
            "analysis_id": analysis_id,
            "message": message,
            "timestamp": datetime.utcnow().isoformat() + "Z",
            **extra,
        }
        for websocket in sockets:
            try:
                await websocket.send_json(payload)
            except Exception:  # noqa: BLE001 - drop broken sockets silently.
                await self.disconnect(analysis_id, websocket)


progress_manager = ProgressManager()

bearer_scheme = HTTPBearer(auto_error=False)


async def get_current_user_id(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> int:
    """Resolve the authenticated user's id from the Bearer JWT.

    Raises:
        HTTPException(401): If the token is missing, expired, or invalid.
    """
    if credentials is None or not credentials.credentials:
        raise HTTPException(status_code=401, detail="Not authenticated.")

    try:
        payload = auth.decode_access_token(credentials.credentials)
    except AuthError as error:
        raise HTTPException(status_code=401, detail=error.message) from error

    try:
        return int(payload["sub"])
    except (KeyError, ValueError, TypeError) as error:
        raise HTTPException(
            status_code=401, detail="Malformed authentication token."
        ) from error


class AnalyzeRequest(BaseModel):
    """Payload for POST /api/analyze."""

    resource_group: str = Field(
        ...,
        min_length=1,
        description="Name of the Azure resource group to analyze.",
    )
    analysis_id: str | None = Field(
        default=None,
        description=(
            "Optional client-generated correlation id. Open a WebSocket at "
            "/ws/progress/{analysis_id} with the same value to receive live "
            "progress updates for this run."
        ),
    )


class ResourceGroup(BaseModel):
    name: str
    location: str | None = None
    tags: dict[str, str] = {}


class Resource(BaseModel):
    name: str | None = None
    type: str | None = None
    location: str | None = None
    sku: str | None = None
    size_gb: float | None = None
    used_capacity_gb: float | None = None
    access_tier: str | None = None
    redis_family: str | None = None
    redis_capacity: int | None = None
    cpu_avg_pct: float | None = None
    cpu_max_pct: float | None = None
    power_state: str | None = None
    attached: bool | None = None
    tags: dict[str, str] = {}


class Issue(BaseModel):
    resource_name: str = "N/A"
    resource_type: str = "N/A"
    category: str = "other"
    severity: str = "medium"
    action: str = "investigate"
    recommended_sku: str = ""
    description: str = ""
    recommendation: str = ""
    estimated_monthly_savings_usd: float = 0.0
    fix_command: str = ""


class ResourceCost(BaseModel):
    name: str | None = None
    type: str | None = None
    sku: str | None = None
    monthly_cost_usd: float | None = None


class AdvisorRecommendation(BaseModel):
    resource_name: str = "N/A"
    impacted_field: str | None = None
    problem: str = ""
    solution: str = ""
    recommended_sku: str = ""
    savings_usd: float | None = None
    currency: str = "USD"
    impact: str = "medium"


class Analysis(BaseModel):
    summary: str
    estimated_monthly_savings_usd: float = 0.0
    real_monthly_cost_usd: float = 0.0
    resource_costs: list[ResourceCost] = []
    advisor_recommendations: list[AdvisorRecommendation] = []
    issues: list[Issue] = []
    fix_commands: list[str] = []


class AnalyzeResponse(BaseModel):
    analysis_id: str
    record_id: int | None = None
    resource_group: str
    resource_count: int
    resources: list[Resource]
    analysis: Analysis


class HistoryItem(BaseModel):
    id: int
    user_id: int | None = None
    resource_group: str
    resources_scanned: int
    issues_found: int
    estimated_savings: str | None = None
    analysis_result: Analysis | None = None
    status: str
    created_at: datetime


class AuthRequest(BaseModel):
    """Payload for signup/login."""

    email: str = Field(..., min_length=3, description="User email address.")
    password: str = Field(..., min_length=6, description="Plaintext password.")


class UserOut(BaseModel):
    id: int
    email: str


class AuthResponse(BaseModel):
    token: str
    user: UserOut


def _handle_cli_error(error: AzureCLIError) -> HTTPException:
    """Convert a domain-level Azure CLI error into an HTTP error response."""
    return HTTPException(status_code=error.status_code, detail=error.message)


@app.get("/api/health", tags=["meta"])
def health() -> dict[str, str]:
    """Lightweight liveness probe."""
    return {"status": "ok"}


def _require_db() -> None:
    """Reject auth requests when the database is not configured."""
    if not db.is_enabled():
        raise HTTPException(
            status_code=503,
            detail="Authentication is unavailable: DATABASE_URL is not configured.",
        )


@app.post("/api/auth/signup", response_model=AuthResponse, tags=["auth"])
async def signup(request: AuthRequest) -> AuthResponse:
    """Register a new user, store a bcrypt password hash, and return a JWT."""
    _require_db()
    email = request.email.strip().lower()

    if await db.get_user_by_email(email) is not None:
        raise HTTPException(
            status_code=409, detail="An account with that email already exists."
        )

    password_hash = auth.hash_password(request.password)
    try:
        user = await db.create_user(email, password_hash)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error

    token = auth.create_access_token(user["id"], user["email"])
    return AuthResponse(token=token, user=UserOut(id=user["id"], email=user["email"]))


@app.post("/api/auth/login", response_model=AuthResponse, tags=["auth"])
async def login(request: AuthRequest) -> AuthResponse:
    """Validate credentials and return a JWT on success."""
    _require_db()
    email = request.email.strip().lower()

    user = await db.get_user_by_email(email)
    if user is None or not auth.verify_password(
        request.password, user["password_hash"]
    ):
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    token = auth.create_access_token(user["id"], user["email"])
    return AuthResponse(token=token, user=UserOut(id=user["id"], email=user["email"]))


@app.get("/api/resource-groups", response_model=list[ResourceGroup], tags=["azure"])
def get_resource_groups(
    _user_id: int = Depends(get_current_user_id),
) -> list[ResourceGroup]:
    """Return all Azure resource groups for the active subscription.

    Requires a valid Bearer JWT (enforced by ``get_current_user_id``).
    """
    try:
        groups = azure_scanner.list_resource_groups()
    except AzureCLIError as error:
        raise _handle_cli_error(error) from error

    return [ResourceGroup(**group) for group in groups]


@app.post("/api/analyze", response_model=AnalyzeResponse, tags=["azure"])
async def analyze(
    request: AnalyzeRequest,
    user_id: int = Depends(get_current_user_id),
) -> AnalyzeResponse:
    """Scan a resource group, run an AI cost analysis, store it, with progress.

    Emits live progress over the ``/ws/progress/{analysis_id}`` WebSocket at each
    stage. Blocking work (Azure CLI, AI call) runs in a threadpool so progress
    messages can be delivered concurrently.
    """
    resource_group = request.resource_group.strip()
    if not resource_group:
        raise HTTPException(
            status_code=422, detail="resource_group must not be empty."
        )

    analysis_id = request.analysis_id or str(uuid4())

    await progress_manager.send(analysis_id, "Fetching resource groups...")

    # Step 1: enumerate resources via the Azure CLI (blocking -> threadpool).
    await progress_manager.send(
        analysis_id, f"Scanning resources in {resource_group}..."
    )
    try:
        resources = await run_in_threadpool(
            azure_scanner.list_resources, resource_group
        )
    except AzureCLIError as error:
        await progress_manager.send(
            analysis_id, f"Error: {error.message}", status="error"
        )
        raise _handle_cli_error(error) from error

    # Step 2: hand the resources to the AI analyzer (blocking -> threadpool).
    await progress_manager.send(analysis_id, "Analyzing costs with AI...")
    try:
        analysis = await run_in_threadpool(
            ai_analyzer.analyze_resources, resource_group, resources
        )
    except AIAnalysisError as error:
        await progress_manager.send(
            analysis_id, f"Error: {error.message}", status="error"
        )
        raise HTTPException(
            status_code=error.status_code, detail=error.message
        ) from error

    # Step 3: persist the result (best-effort; skipped if DB is disabled).
    await progress_manager.send(analysis_id, "Storing results...")
    record_id: int | None = None
    try:
        record_id = await db.save_analysis(
            user_id=user_id,
            resource_group=resource_group,
            resources_scanned=len(resources),
            issues_found=len(analysis.get("issues", [])),
            estimated_savings=str(
                analysis.get("estimated_monthly_savings_usd", 0)
            ),
            analysis_result=analysis,
            status="completed",
        )
    except Exception as exc:  # noqa: BLE001 - never fail the request on storage.
        print(f"[main] Failed to store analysis: {exc}")

    await progress_manager.send(
        analysis_id, "Analysis complete", status="complete", record_id=record_id
    )

    return AnalyzeResponse(
        analysis_id=analysis_id,
        record_id=record_id,
        resource_group=resource_group,
        resource_count=len(resources),
        resources=[Resource(**resource) for resource in resources],
        analysis=Analysis(**analysis),
    )


@app.get("/api/history", response_model=list[HistoryItem], tags=["history"])
async def history(
    user_id: int = Depends(get_current_user_id),
    limit: int = 50,
) -> list[HistoryItem]:
    """Return past analyses for the current user, newest first."""
    if not db.is_enabled():
        raise HTTPException(
            status_code=503,
            detail="History is unavailable: DATABASE_URL is not configured.",
        )

    rows = await db.get_history(user_id, limit=limit)
    return [HistoryItem(**row) for row in rows]


@app.websocket("/ws/progress/{analysis_id}")
async def ws_progress(websocket: WebSocket, analysis_id: str) -> None:
    """Stream live progress messages for a given analysis run.

    The client connects before calling POST /api/analyze (using the same
    ``analysis_id``) and simply listens for JSON progress messages.
    """
    await progress_manager.connect(analysis_id, websocket)
    try:
        while True:
            # We don't expect inbound messages; this keeps the socket open and
            # lets us detect disconnects.
            await websocket.receive_text()
    except WebSocketDisconnect:
        await progress_manager.disconnect(analysis_id, websocket)
    except Exception:  # noqa: BLE001 - ensure cleanup on any socket error.
        await progress_manager.disconnect(analysis_id, websocket)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
