"""HTTP API. Every POST needs an Idempotency-Key header. Amounts are integer paise."""
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import accounts, db, explain_flags, idempotency, ledger, qa, reconciliation
from .errors import ApiError, not_found
from .llm import get_llm
from .migrate import migrate

MAX_AMOUNT = 10_000_000_000  # ₹10 crore in paise; a sanity cap


@asynccontextmanager
async def lifespan(_app):
    migrate()
    db.get_pool()
    yield
    db.close_pool()


app = FastAPI(title="Payments-Grade Wallet Ledger", lifespan=lifespan)


# ---------------------------------------------------------------------------
# request ids and the single error shape
# ---------------------------------------------------------------------------
@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    request.state.request_id = request.headers.get("X-Request-Id") or str(uuid.uuid4())
    response = await call_next(request)
    response.headers["X-Request-Id"] = request.state.request_id
    return response


def rid(request: Request) -> str:
    return getattr(request.state, "request_id", None) or str(uuid.uuid4())


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError):
    return JSONResponse(status_code=exc.status, content=exc.body(rid(request)))


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError):
    first = exc.errors()[0] if exc.errors() else {}
    where = ".".join(str(p) for p in first.get("loc", []))
    return JSONResponse(status_code=400, content={
        "code": "VALIDATION_ERROR", "message": f"{where}: {first.get('msg', 'invalid request')}",
        "request_id": rid(request)})


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException):
    code = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}.get(exc.status_code, "HTTP_ERROR")
    return JSONResponse(status_code=exc.status_code,
                        content={"code": code, "message": str(exc.detail), "request_id": rid(request)})


@app.exception_handler(Exception)
async def unhandled_handler(request: Request, exc: Exception):
    return JSONResponse(status_code=500, content={
        "code": "INTERNAL_ERROR", "message": "unexpected error; no money moved", "request_id": rid(request)})


def respond(result: tuple[int, dict]) -> JSONResponse:
    status, body = result
    return JSONResponse(status_code=status, content=body)


def lookup(fn, *args):
    """Run a read-only lookup in its own short transaction."""
    with db.connection() as conn, conn.transaction():
        return fn(conn.cursor(), *args)


# ---------------------------------------------------------------------------
# request bodies
# ---------------------------------------------------------------------------
class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


Amount = Field(gt=0, le=MAX_AMOUNT, description="integer paise")
Note = Field(default=None, max_length=280)


class CreateUser(Strict):
    name: str = Field(min_length=1, max_length=200)
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+$", max_length=254)
    phone: str = Field(pattern=r"^\+?[0-9]{7,15}$")
    kyc_status: str = Field(default="pending", pattern="^(pending|verified|rejected)$")


class CreateWallet(Strict):
    name: str = Field(default="main", min_length=1, max_length=100)


class TopUp(Strict):
    wallet_id: StrictInt
    amount: StrictInt = Amount
    note: str | None = Note


class PeerTransfer(Strict):
    from_wallet_id: StrictInt
    to_wallet_id: StrictInt
    amount: StrictInt = Amount
    note: str | None = Note


class Withdraw(Strict):
    wallet_id: StrictInt
    amount: StrictInt = Amount
    note: str | None = Note


class Reason(Strict):
    reason: str | None = Field(default=None, max_length=280)


class Question(Strict):
    question: str = Field(min_length=1, max_length=500)


KeyHeader = Header(default=None, alias="Idempotency-Key")


# ---------------------------------------------------------------------------
# users and wallets
# ---------------------------------------------------------------------------
@app.post("/users", status_code=201)
def create_user(body: CreateUser, request: Request, idempotency_key: str | None = KeyHeader):
    key = idempotency.parse_key(idempotency_key)
    return respond(idempotency.run(
        scope_user_id=None, key=key, endpoint="POST /users", body=body.model_dump(),
        actor="anonymous", request_id=rid(request),
        work=lambda cur: accounts.create_user(cur, **body.model_dump())))


@app.post("/users/{user_id}/wallets", status_code=201)
def create_wallet(user_id: int, body: CreateWallet, request: Request, idempotency_key: str | None = KeyHeader):
    key = idempotency.parse_key(idempotency_key)
    if not lookup(accounts.user_exists, user_id):
        raise not_found("user", user_id)
    return respond(idempotency.run(
        scope_user_id=user_id, key=key, endpoint=f"POST /users/{user_id}/wallets", body=body.model_dump(),
        actor=f"user:{user_id}", request_id=rid(request),
        work=lambda cur: accounts.create_wallet(cur, user_id=user_id, name=body.name)))


@app.get("/wallets/{wallet_id}/balance")
def balance(wallet_id: int):
    return lookup(accounts.get_balance, wallet_id)


@app.get("/wallets/{wallet_id}/statement")
def statement(wallet_id: int, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
              cursor: str | None = None):
    with db.connection() as conn, conn.transaction():
        return accounts.get_statement(conn.cursor(), wallet_id, limit=limit, offset=offset, cursor=cursor)


# ---------------------------------------------------------------------------
# money movement
# ---------------------------------------------------------------------------
@app.post("/transfers/topup", status_code=201)
def topup(body: TopUp, request: Request, idempotency_key: str | None = KeyHeader):
    key = idempotency.parse_key(idempotency_key)
    owner = lookup(accounts.wallet_owner, body.wallet_id)
    return respond(idempotency.run(
        scope_user_id=owner, key=key, endpoint="POST /transfers/topup", body=body.model_dump(),
        actor=f"user:{owner}", request_id=rid(request),
        work=lambda cur: ledger.topup(cur, wallet_id=body.wallet_id, amount=body.amount, note=body.note)))


@app.post("/transfers", status_code=201)
def transfer(body: PeerTransfer, request: Request, idempotency_key: str | None = KeyHeader):
    key = idempotency.parse_key(idempotency_key)
    owner = lookup(accounts.wallet_owner, body.from_wallet_id)
    return respond(idempotency.run(
        scope_user_id=owner, key=key, endpoint="POST /transfers", body=body.model_dump(),
        actor=f"user:{owner}", request_id=rid(request),
        work=lambda cur: ledger.p2p(cur, from_wallet_id=body.from_wallet_id, to_wallet_id=body.to_wallet_id,
                                    amount=body.amount, note=body.note)))


@app.post("/transfers/withdraw", status_code=201)
def withdraw(body: Withdraw, request: Request, idempotency_key: str | None = KeyHeader):
    key = idempotency.parse_key(idempotency_key)
    owner = lookup(accounts.wallet_owner, body.wallet_id)
    return respond(idempotency.run(
        scope_user_id=owner, key=key, endpoint="POST /transfers/withdraw", body=body.model_dump(),
        actor=f"user:{owner}", request_id=rid(request),
        work=lambda cur: ledger.withdraw(cur, wallet_id=body.wallet_id, amount=body.amount, note=body.note)))


@app.post("/transfers/{transfer_id}/reverse", status_code=201)
def reverse(transfer_id: int, request: Request, body: Reason | None = None,
            idempotency_key: str | None = KeyHeader, x_admin_id: str | None = Header(default=None)):
    key = idempotency.parse_key(idempotency_key)
    body = body or Reason()
    return respond(idempotency.run(
        scope_user_id=None, key=key, endpoint=f"POST /transfers/{transfer_id}/reverse", body=body.model_dump(),
        actor=f"admin:{x_admin_id or 'admin'}", request_id=rid(request),
        work=lambda cur: ledger.reverse(cur, transfer_id=transfer_id, reason=body.reason)))


@app.get("/transfers/{transfer_id}")
def get_transfer(transfer_id: int):
    return lookup(accounts.get_transfer, transfer_id)


# ---------------------------------------------------------------------------
# admin: held transfers, flags, reconciliation
# ---------------------------------------------------------------------------
@app.post("/admin/transfers/{transfer_id}/release")
def release(transfer_id: int, request: Request, body: Reason | None = None,
            idempotency_key: str | None = KeyHeader, x_admin_id: str | None = Header(default=None)):
    key = idempotency.parse_key(idempotency_key)
    body = body or Reason()
    return respond(idempotency.run(
        scope_user_id=None, key=key, endpoint=f"POST /admin/transfers/{transfer_id}/release",
        body=body.model_dump(), actor=f"admin:{x_admin_id or 'admin'}", request_id=rid(request),
        work=lambda cur: ledger.release(cur, transfer_id=transfer_id, reason=body.reason)))


@app.post("/admin/transfers/{transfer_id}/reject")
def reject(transfer_id: int, request: Request, body: Reason | None = None,
           idempotency_key: str | None = KeyHeader, x_admin_id: str | None = Header(default=None)):
    key = idempotency.parse_key(idempotency_key)
    body = body or Reason()
    return respond(idempotency.run(
        scope_user_id=None, key=key, endpoint=f"POST /admin/transfers/{transfer_id}/reject",
        body=body.model_dump(), actor=f"admin:{x_admin_id or 'admin'}", request_id=rid(request),
        work=lambda cur: ledger.reject(cur, transfer_id=transfer_id, reason=body.reason)))


@app.get("/admin/risk-flags")
def risk_flags(limit: int = Query(100, ge=1, le=500)):
    return {"flags": lookup(explain_flags.list_flags, limit)}


@app.post("/admin/risk-flags/explain")
def explain(idempotency_key: str | None = KeyHeader):
    # Read-mostly job trigger: the key is required by the contract; repeats are harmless.
    idempotency.parse_key(idempotency_key)
    return explain_flags.explain_pending_flags(get_llm())


@app.post("/admin/reconciliation/run", status_code=201)
def run_reconciliation(idempotency_key: str | None = KeyHeader):
    # Only reads the ledger and writes a report; the job lock stops overlapping runs.
    idempotency.parse_key(idempotency_key)
    try:
        r = reconciliation.run_reconciliation(triggered_by="api")
    except reconciliation.AlreadyRunning:
        raise ApiError(409, "RECONCILIATION_RUNNING", "another reconciliation run is in progress") from None
    return r


@app.get("/admin/reconciliation/runs/{run_id}")
def get_run(run_id: int):
    run = lookup(reconciliation.get_run, run_id)
    if run is None:
        raise not_found("reconciliation_run", run_id)
    return run


# ---------------------------------------------------------------------------
# statement Q&A
# ---------------------------------------------------------------------------
@app.post("/users/{user_id}/statement/ask")
def ask(user_id: int, body: Question, idempotency_key: str | None = KeyHeader):
    # Read-only: the key is required by the contract but nothing is written.
    idempotency.parse_key(idempotency_key)
    if not lookup(accounts.user_exists, user_id):
        raise not_found("user", user_id)
    return qa.ask(user_id=user_id, question=body.question, llm=get_llm())


@app.get("/health")
def health():
    with db.connection() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok"}
