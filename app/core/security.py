"""
Nobi Care Pro - Security & Cryptographic Utilities
Handles JWT token issuance, verification, password hashing, and role authorization.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Union, Dict, Any, Callable

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy import or_

from app.core.config import settings
from app.core.database import get_db
from app.models.domain import User

logger = logging.getLogger("nobicare.security")

# Cryptographic context for password hashing
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# OAuth2 scheme for Bearer token extraction
oauth2_scheme = OAuth2PasswordBearer(
    tokenUrl="/api/auth/login",
    auto_error=False
)

# JWT Parameters
SECRET_KEY = getattr(settings, "SECRET_KEY", "nobi_care_pro_super_secure_jwt_secret_key_2025")
ALGORITHM = getattr(settings, "ALGORITHM", "HS256")
ACCESS_TOKEN_EXPIRE_MINUTES = getattr(settings, "ACCESS_TOKEN_EXPIRE_MINUTES", 60 * 24)


# -------------------------------------------------------------
# Password Hashing
# -------------------------------------------------------------
def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verifies a plain password against a bcrypt hash."""
    if not plain_password or not hashed_password:
        return False
    try:
        return pwd_context.verify(plain_password, hashed_password)
    except Exception as exc:
        logger.warning(f"Password verification error: {exc}")
        return False


def get_password_hash(password: str) -> str:
    """Generates a secure bcrypt password hash."""
    return pwd_context.hash(password)


# -------------------------------------------------------------
# JWT Token Utilities
# -------------------------------------------------------------
def create_access_token(
    data: Dict[str, Any],
    expires_delta: Optional[timedelta] = None
) -> str:
    """
    Creates an encrypted JWT access token with expiration timestamp.
    """
    to_encode = data.copy()
    now = datetime.now(timezone.utc)
    if expires_delta:
        expire = now + expires_delta
    else:
        expire = now + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)

    to_encode.update({
        "exp": expire,
        "iat": now,
        "nbf": now
    })
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt


def decode_access_token(token: str) -> Optional[Dict[str, Any]]:
    """
    Decodes and validates a JWT token signature and expiration.
    Returns the payload dictionary or None if invalid.
    """
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return payload
    except JWTError as exc:
        logger.debug(f"JWT decoding failed: {exc}")
        return None
    except Exception as exc:
        logger.error(f"Unexpected token decode error: {exc}")
        return None


# -------------------------------------------------------------
# Authentication & RBAC Dependencies
# -------------------------------------------------------------
async def get_current_user(
    token: Optional[str] = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db)
) -> User:
    """
    FastAPI dependency to extract and verify the current authenticated user from Bearer token.
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials or session has expired.",
        headers={"WWW-Authenticate": "Bearer"},
    )

    if not token:
        raise credentials_exception

    payload = decode_access_token(token)
    if not payload:
        raise credentials_exception

    user_identifier = payload.get("sub") or payload.get("username")
    if not user_identifier:
        raise credentials_exception

    # Query user by integer ID, string ID, username, or staff/MRN code
    try:
        uid = int(user_identifier) if str(user_identifier).isdigit() else None
    except ValueError:
        uid = None

    query = select(User).where(User.id == uid) if uid else select(User).where(
        or_(
            User.username == str(user_identifier),
            User.staff_or_mrn_id == str(user_identifier)
        )
    )
    result = await db.execute(query)
    user = result.scalar_one_or_none()

    if not user:
        raise credentials_exception

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is inactive. Please contact the administrator.",
        )

    return user


async def get_current_active_user(
    current_user: User = Depends(get_current_user)
) -> User:
    """Verifies that the resolved user is active."""
    if not current_user.is_active:
        raise HTTPException(status_code=400, detail="Inactive user account.")
    return current_user


def require_roles(allowed_roles: List[str]) -> Callable:
    """
    Role-Based Access Control (RBAC) dependency factory.
    Example: Depends(require_roles(["doctor", "admin", "super_admin"]))
    """
    async def role_checker(current_user: User = Depends(get_current_user)) -> User:
        normalized_allowed = [r.lower().strip() for r in allowed_roles]
        user_role = (current_user.role or "").lower().strip()

        if user_role not in normalized_allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access forbidden. Requires one of roles: {allowed_roles}. Current role: '{current_user.role}'",
            )
        return current_user

    return role_checker