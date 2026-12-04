"""
ProblemPilot AI — Security utilities (JWT + password hashing)
"""
from datetime import datetime, timedelta, timezone
from typing import Optional
from jose import JWTError, jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from backend.config import settings
from backend.database import get_db

import bcrypt
import base64
import hashlib
import hmac
import secrets
import logging
from cryptography.fernet import Fernet

logger = logging.getLogger(__name__)

security_scheme = HTTPBearer(auto_error=False)


def _derive_domain_key(purpose: str, explicit_key: Optional[str]) -> bytes:
    """
    Derive an isolated 32-byte key separated by domain context.
    Never reuses the raw JWT SECRET_KEY directly for encryption or OAuth HMAC.
    """
    if explicit_key and explicit_key.strip():
        material = f"{purpose}:{explicit_key.strip()}"
    else:
        if settings.APP_ENV.lower() == "production":
            raise RuntimeError(f"Security Error: Missing dedicated key for '{purpose}' in production mode.")
        material = f"dev-domain-sep:{purpose}:{settings.SECRET_KEY}"
    return hashlib.sha256(material.encode("utf-8")).digest()


def get_encryption_fernet() -> Fernet:
    """Derive 32-byte Fernet key strictly from GITHUB_TOKEN_ENCRYPTION_KEY (domain-separated)."""
    derived_32 = _derive_domain_key("credential_encryption_v1", settings.GITHUB_TOKEN_ENCRYPTION_KEY)
    b64_key = base64.urlsafe_b64encode(derived_32)
    return Fernet(b64_key)


def encrypt_credential(plain_text: str) -> str:
    """Encrypt a sensitive token or credential for secure storage at rest. Fails closed on error."""
    if not plain_text:
        return ""
    try:
        f = get_encryption_fernet()
        encrypted = f.encrypt(plain_text.encode("utf-8")).decode("utf-8")
        return f"enc:v1:{encrypted}"
    except Exception as e:
        logger.error(f"Credential encryption failed (fail-closed): {type(e).__name__}")
        raise RuntimeError("Failed to encrypt credential securely") from e


def decrypt_credential(cipher_text: str) -> str:
    """Decrypt a stored credential strictly requiring enc:v1 prefix (fail-closed)."""
    if not cipher_text:
        return ""
    if not cipher_text.startswith("enc:v1:"):
        logger.error("Rejected unencrypted or malformed stored credential lacking enc:v1 prefix.")
        return ""
    raw_cipher = cipher_text[len("enc:v1:"):]
    try:
        f = get_encryption_fernet()
        return f.decrypt(raw_cipher.encode("utf-8")).decode("utf-8")
    except Exception as e:
        logger.error(f"Failed to decrypt credential: {type(e).__name__}")
        return ""


def generate_oauth_state(user_id: str) -> str:
    """Generate tamper-proof CSRF state token bound to user_id with dedicated HMAC key."""
    state_secret = _derive_domain_key("github_oauth_state_v1", settings.GITHUB_OAUTH_STATE_SECRET)
    nonce = secrets.token_hex(16)
    timestamp = str(int(datetime.now(timezone.utc).timestamp()))
    payload = f"{user_id}:{timestamp}:{nonce}"
    sig = hmac.new(state_secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return f"{payload}:{sig}"


def verify_oauth_state(state_token: str, max_age_seconds: int = 600) -> Optional[str]:
    """Verify HMAC signature and age of state token. Returns user_id if valid, None if invalid or expired."""
    try:
        parts = state_token.split(":")
        if len(parts) != 4:
            return None
        user_id, timestamp_str, nonce, sig = parts
        state_secret = _derive_domain_key("github_oauth_state_v1", settings.GITHUB_OAUTH_STATE_SECRET)
        payload = f"{user_id}:{timestamp_str}:{nonce}"
        expected_sig = hmac.new(state_secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, expected_sig):
            return None
        # Check expiry (reject future timestamps > 60s skew or expired > max_age_seconds)
        ts = int(timestamp_str)
        now = int(datetime.now(timezone.utc).timestamp())
        if ts > now + 60 or (now - ts) > max_age_seconds:
            return None
        return user_id
    except Exception:
        return None


def hash_password(password: str) -> str:
    pwd_bytes = password.encode("utf-8")[:72]
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(pwd_bytes, salt).decode("utf-8")


get_password_hash = hash_password


def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        pwd_bytes = plain_password.encode("utf-8")[:72]
        hashed_bytes = hashed_password.encode("utf-8")
        return bcrypt.checkpw(pwd_bytes, hashed_bytes)
    except Exception:
        return False


import uuid

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    if "jti" not in to_encode:
        to_encode["jti"] = str(uuid.uuid4())
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def decode_access_token(token: str) -> dict:
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        return payload
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        )


async def revoke_token(token: str, db: AsyncSession) -> bool:
    """Revoke a JWT token by adding its unique jti/digest to the token blacklist."""
    try:
        payload = decode_access_token(token)
        jti = payload.get("jti") or hashlib.sha256(token.encode()).hexdigest()
        user_id = payload.get("sub", "")
        exp_ts = payload.get("exp")
        expires_at = datetime.fromtimestamp(exp_ts, timezone.utc) if exp_ts else datetime.now(timezone.utc) + timedelta(days=1)

        from backend.models.usage import TokenBlacklist
        bl = TokenBlacklist(
            jti=jti,
            user_id=user_id,
            revoked_at=datetime.now(timezone.utc),
            expires_at=expires_at,
        )
        db.add(bl)
        await db.commit()
        return True
    except Exception as e:
        logger.warning(f"Failed to revoke token: {e}")
        return False


async def is_token_revoked(token: str, db: AsyncSession) -> bool:
    """Check whether a token jti has been invalidated/revoked."""
    try:
        payload = decode_access_token(token)
        jti = payload.get("jti") or hashlib.sha256(token.encode()).hexdigest()
        from backend.models.usage import TokenBlacklist
        res = await db.execute(select(TokenBlacklist).where(TokenBlacklist.jti == jti))
        return res.scalar_one_or_none() is not None
    except Exception:
        return True


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_scheme),
    db: AsyncSession = Depends(get_db),
):
    """Dependency: extract current user from JWT token."""
    if not credentials:
        raise HTTPException(status_code=401, detail="Not authenticated")

    payload = decode_access_token(credentials.credentials)
    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token payload")

    from backend.models.user import User
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    return user
