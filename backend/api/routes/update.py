from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from services import update_contract as contract
from services import updater

router = APIRouter()


def _error(status: int, code: str, message: str, **extra) -> JSONResponse:
    # STANDARD B9 error format.
    return JSONResponse({"error": code, "message": message, **extra}, status_code=status)


def _unauthorized() -> JSONResponse:
    return JSONResponse(
        {"error": "unauthorized", "message": "Missing or wrong update token."},
        status_code=401,
        headers={"WWW-Authenticate": "Bearer"},
    )


@router.get("/update/check")
async def update_check():
    return await updater.check()


@router.get("/update/job")
async def update_job():
    """The legacy update job and its log (the Settings > Updates card polls this)."""
    return {"job": updater.get_job()}


@router.get("/update/status")
async def update_status(
    refresh: int = 0,
    authorization: str | None = Header(default=None),
    x_admin_token: str | None = Header(default=None),
):
    """STANDARD B1."""
    if not contract.check_token(authorization, x_admin_token):
        return _unauthorized()
    return await contract.status(refresh=bool(refresh))


@router.get("/update/history")
async def update_history(
    limit: int = 50,
    authorization: str | None = Header(default=None),
    x_admin_token: str | None = Header(default=None),
):
    """STANDARD B7: the latest history lines, oldest first."""
    if not contract.check_token(authorization, x_admin_token):
        return _unauthorized()
    return {"entries": contract.history(limit)}


@router.post("/update/apply", status_code=202)
async def update_apply(
    request: Request,
    authorization: str | None = Header(default=None),
    x_admin_token: str | None = Header(default=None),
):
    """STANDARD B2."""
    if not contract.check_token(authorization, x_admin_token):
        return _unauthorized()
    raw = await request.body()
    body: dict = {}
    if raw.strip():
        try:
            body = await request.json()
        except ValueError:
            return _error(400, "bad_request", "The body must be a JSON object.")
        if not isinstance(body, dict):
            return _error(400, "bad_request", "The body must be a JSON object.")
    dry_run = body.get("dry_run", False)
    target = body.get("target_version")
    if not isinstance(dry_run, bool) or not (target is None or isinstance(target, str)):
        return _error(400, "bad_request", "dry_run must be a boolean and target_version a string or null.")
    if body.get("skip_backup"):
        return _error(400, "bad_request", "skip_backup is not allowed: this service always backs up its data first.")
    try:
        out = await contract.start_apply(dry_run, target)
    except contract.ApplyError as e:
        extra = {"manual_reason": e.message} if e.code == "manual_only" else {}
        return _error(e.status, e.code, e.message, **extra)
    return JSONResponse(out, status_code=202, headers={"Location": "/api/update/status"})


@router.post("/update", status_code=202)
async def update_start(x_admin_token: str | None = Header(default=None)):
    # No login in this app: an admin token from the environment gates the
    # update. The custom header also makes a browser preflight other sites fail.
    if not updater.admin_token():
        raise HTTPException(403, "Updating is disabled: set UPDATE_ADMIN_TOKEN on the backend.")
    if not updater.check_admin(x_admin_token):
        raise HTTPException(403, "Wrong or missing admin token.")
    try:
        return {"job": await updater.start_update()}
    except RuntimeError as e:
        reason = str(e)
        if reason == "not_configured":
            raise HTTPException(409, "UPDATE_MODE is not set (docker or systemd).")
        if reason == "busy":
            raise HTTPException(409, "An update is already running.")
        raise HTTPException(409, "Already up to date.")
    except ConnectionError as e:
        raise HTTPException(502, str(e))
