"""
Authentication router — register, login, profile, mode switching, settings.
"""
import logging
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, status, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel, Field
from typing import Optional, Any, Dict

from backend.database import get_db, safe_db_str
from backend.security import (
    hash_password,
    verify_password,
    create_access_token,
    decode_access_token,
    revoke_token,
    is_token_revoked,
)
from backend.models.user import User
from backend.models.audit import AuditLog

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])


# ── Schemas ──────────────────────────────────────────────────────────────────

class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=255)
    username: str = Field(..., min_length=3, max_length=100)
    password: str = Field(..., min_length=8, max_length=128)
    full_name: Optional[str] = ""
    name: Optional[str] = ""  # Frontend alias support


class LoginRequest(BaseModel):
    email: str
    password: str


class ModeRequest(BaseModel):
    mode: Optional[str] = None
    operating_mode: Optional[str] = None  # Frontend alias support


class SettingsUpdateRequest(BaseModel):
    operating_mode: Optional[str] = None
    mode: Optional[str] = None
    preferences: Optional[Dict[str, Any]] = None


class TokenResponse(BaseModel):
    access_token: str
    token: str  # Frontend alias
    token_type: str = "bearer"
    user: dict


# ── Helpers ──────────────────────────────────────────────────────────────────

def _extract_bearer_or_cookie_token(request: Request) -> Optional[str]:
    """Extract JWT token from Authorization Bearer header or HttpOnly session cookie."""
    auth = request.headers.get("Authorization")
    if auth is not None and auth != "":
        if auth.startswith("Bearer "):
            token = auth.split(" ", 1)[1].strip()
            return token or None
        return None
    cookie_token = request.cookies.get("p2p_access_token")
    if cookie_token:
        return cookie_token.strip()
    return None


def _set_auth_cookie(response: Response, token: str) -> None:
    """Persist JWT in an HttpOnly SameSite=Lax cookie to mitigate XSS token theft."""
    from backend.config import settings
    response.set_cookie(
        key="p2p_access_token",
        value=token,
        httponly=True,
        secure=settings.COOKIE_SECURE or (settings.APP_ENV.lower() == "production"),
        samesite="lax",
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        path="/",
    )


async def get_user_from_token(request: Request, db: AsyncSession = Depends(get_db)) -> User:
    """Extract and authenticate user from Authorization header or HttpOnly cookie with revocation check."""
    token = _extract_bearer_or_cookie_token(request)
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")

    payload = decode_access_token(token)

    # Check token revocation after signature and expiry validation
    if await is_token_revoked(token, db):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token has been revoked")

    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is deactivated")
    return user


async def get_optional_user(request: Request, db: AsyncSession = Depends(get_db)) -> Optional[User]:
    """Extract user from Authorization header or cookie if present and valid; return None otherwise without 401."""
    token = _extract_bearer_or_cookie_token(request)
    if not token:
        return None
    try:
        if await is_token_revoked(token, db):
            return None
        payload = decode_access_token(token)
        user_id = payload.get("sub")
        if not user_id:
            return None
        result = await db.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
        if user and not user.is_active:
            return None
        return user
    except Exception:
        return None


get_optional_user_from_token = get_optional_user


async def get_admin_user(user: User = Depends(get_user_from_token)) -> User:
    """Dependency: enforce that authenticated user has administrator privileges."""
    if not getattr(user, "is_admin", False) and getattr(user, "role", "user") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: Administrator privileges required.",
        )
    return user


# ── Routes ───────────────────────────────────────────────────────────────────

@router.post("/register", response_model=TokenResponse, status_code=201)
async def register(body: RegisterRequest, response: Response, db: AsyncSession = Depends(get_db)):
    # Basic email format check
    clean_email = body.email.strip().lower()
    if "@" not in clean_email or "." not in clean_email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Invalid email format")

    # Check existing
    existing = await db.execute(
        select(User).where((User.email == clean_email) | (User.username == body.username.strip()))
    )
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Email or username already registered")

    display_name = safe_db_str((body.full_name or body.name or body.username).strip(), 255)
    clean_username = safe_db_str(body.username.strip(), 100)
    clean_email_db = safe_db_str(clean_email, 255)

    import uuid
    user_id = str(uuid.uuid4())
    user = User(
        id=user_id,
        email=clean_email_db,
        username=clean_username,
        hashed_password=hash_password(body.password),
        full_name=display_name,
        operating_mode="hybrid",
    )
    db.add(user)

    try:
        # Flush User before AuditLog so PostgreSQL/Neon FK on audit_logs.user_id sees the parent row first
        await db.flush()
        log = AuditLog(
            user_id=user_id,
            action="register",
            category="auth",
            description=safe_db_str(f"User registered: {clean_username}"),
        )
        db.add(log)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        err_msg = str(getattr(exc, "orig", exc)).lower()
        if "unique" in err_msg or "duplicate" in err_msg:
            raise HTTPException(status_code=409, detail="Email or username already registered")
        raise
    await db.refresh(user)

    token = create_access_token({"sub": user.id})
    _set_auth_cookie(response, token)
    return TokenResponse(
        access_token=token,
        token=token,
        user=user.to_dict(),
    )


@router.post("/login", response_model=TokenResponse)
async def login(body: LoginRequest, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    clean_email = body.email.strip().lower()
    result = await db.execute(select(User).where(User.email == clean_email))
    user = result.scalar_one_or_none()

    client_ip = safe_db_str(request.client.host if request.client else None, 50, default=None)

    if not user or not verify_password(body.password, user.hashed_password):
        # Audit failed login attempt without violating users.id FK when user does not exist
        if user:
            fail_log = AuditLog(
                user_id=user.id,
                action="auth.failure",
                category="auth",
                description=safe_db_str(f"Failed login attempt for email '{clean_email}'"),
                status="failure",
                ip_address=client_ip,
            )
            db.add(fail_log)
            await db.commit()
        else:
            logger.warning(f"Failed login attempt for unknown email '{clean_email}' from {client_ip}")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password")

    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is deactivated")

    # Audit successful login
    log = AuditLog(
        user_id=user.id,
        action="auth.login",
        category="auth",
        description=safe_db_str(f"User logged in: {user.username}"),
        status="success",
        ip_address=client_ip,
    )
    db.add(log)
    await db.commit()

    token = create_access_token({"sub": user.id})
    _set_auth_cookie(response, token)
    return TokenResponse(
        access_token=token,
        token=token,
        user=user.to_dict(),
    )


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    user: User = Depends(get_user_from_token),
    db: AsyncSession = Depends(get_db),
):
    """Securely invalidate active JWT session token and log logout event."""
    token = _extract_bearer_or_cookie_token(request) or ""

    revoked = await revoke_token(token, db)
    response.delete_cookie("p2p_access_token", path="/")

    db.add(AuditLog(
        user_id=user.id,
        action="auth.logout",
        category="auth",
        description=safe_db_str(f"User logged out: {user.username}"),
        status="success",
        ip_address=safe_db_str(request.client.host if request.client else None, 50, default=None),
    ))
    await db.commit()

    return {"success": True, "revoked": True, "message": "Successfully logged out. Session revoked."}


@router.get("/usage")
async def get_my_usage(
    user: User = Depends(get_user_from_token),
    db: AsyncSession = Depends(get_db),
):
    """Retrieve personal tier quotas, daily/monthly consumption, and remaining balances."""
    from backend.services.quota_service import quota_service
    return await quota_service.get_user_usage_summary(db, user)


@router.get("/me")
async def get_profile(user: User = Depends(get_user_from_token)):
    user_dict = user.to_dict()
    return {"user": user_dict, **user_dict}


@router.put("/mode")
async def set_mode(
    body: ModeRequest,
    user: User = Depends(get_user_from_token),
    db: AsyncSession = Depends(get_db),
):
    selected_mode = (body.mode or body.operating_mode or "").lower()
    if selected_mode not in ("autonomous", "guided", "hybrid"):
        raise HTTPException(status_code=400, detail="Invalid mode. Must be autonomous, guided, or hybrid")

    old_mode = user.operating_mode
    user.operating_mode = selected_mode
    log = AuditLog(
        user_id=user.id,
        action="switch_mode",
        category="settings",
        description=f"Mode changed: {old_mode} → {selected_mode}",
    )
    db.add(log)
    await db.commit()
    await db.refresh(user)
    return {"user": user.to_dict(), "operating_mode": selected_mode, "message": f"Operating mode set to {selected_mode}"}


@router.put("/settings")
async def update_settings(
    body: SettingsUpdateRequest,
    user: User = Depends(get_user_from_token),
    db: AsyncSession = Depends(get_db),
):
    """Handle settings updates from frontend."""
    selected_mode = body.operating_mode or body.mode
    if selected_mode:
        selected_mode = selected_mode.lower()
        if selected_mode in ("autonomous", "guided", "hybrid"):
            user.operating_mode = selected_mode

    if body.preferences is not None:
        current_prefs = user.preferences or {}
        current_prefs.update(body.preferences)
        user.preferences = current_prefs

    log = AuditLog(
        user_id=user.id,
        action="update_settings",
        category="settings",
        description="User settings updated",
    )
    db.add(log)
    await db.commit()
    await db.refresh(user)
    return {"user": user.to_dict(), "operating_mode": user.operating_mode, "message": "Settings updated"}


@router.get("/status")
async def auth_status():
    """Public endpoint to check if API is running."""
    return {"status": "ok", "service": "ProblemPilot AI"}
