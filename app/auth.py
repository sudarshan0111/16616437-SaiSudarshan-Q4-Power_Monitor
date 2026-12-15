"""Authentication (PIN -> bearer session token) and role checks."""
from __future__ import annotations

from fastapi import Depends, HTTPException, Request, status

from . import config
from .db import get_conn
from .timeutil import fmt_utc, now_utc

ROLE_LABELS = {
    "supervisor": "Production Supervisor",
    "maintenance": "Electrical & Maintenance",
    "manager": "Plant Manager",
    "it_admin": "Plant IT Admin",
}

# Who may acknowledge alerts with an RCA note
ACK_ROLES = ("supervisor", "maintenance", "it_admin")
# Who may append adjustments or change meter mappings
MAINT_ROLES = ("maintenance", "it_admin")


def _token_from_request(request: Request) -> str | None:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if token:
            return token
    cookie = request.cookies.get("session")
    return cookie or None


def user_public(row) -> dict:
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"],
        "role": row["role"],
        "role_label": ROLE_LABELS.get(row["role"], row["role"]),
    }


def get_current_user(request: Request) -> dict:
    token = _token_from_request(request)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated. POST /api/login and send Authorization: Bearer <token>.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    conn = get_conn()
    try:
        row = conn.execute(
            """SELECT u.*, s.expires_at AS session_expires_at
               FROM sessions s JOIN users u ON u.id = s.user_id
               WHERE s.token = ?""",
            (token,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=401, detail="Invalid or expired session")
        if row["session_expires_at"] < fmt_utc(now_utc()):
            raise HTTPException(status_code=401, detail="Session expired; please log in again")
        user = user_public(row)
        user["_token"] = token
        return user
    finally:
        conn.close()


def require_roles(*roles: str):
    def _dep(user: dict = Depends(get_current_user)) -> dict:
        if user["role"] not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Role '{user['role']}' is not allowed to perform this action. "
                    f"Allowed roles: {', '.join(roles)}."
                ),
            )
        return user

    return _dep


def check_ingest_key(request: Request) -> None:
    expected = config.ingest_api_key()
    if not expected:
        return
    provided = request.headers.get("x-ingest-key") or ""
    import hmac

    if not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Missing or invalid X-Ingest-Key")
