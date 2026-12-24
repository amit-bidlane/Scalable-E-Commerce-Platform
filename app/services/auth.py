from datetime import UTC, datetime
from urllib.parse import urlencode
from uuid import uuid4

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    get_password_hash,
    verify_password,
)
from app.models.refresh_token import RefreshToken
from app.models.user import User, UserRole
from app.schemas.auth import TokenPair, UserRegistrationRequest


async def register_user(payload: UserRegistrationRequest, session: AsyncSession) -> User:
    """Create a customer and flush it, so it has an id and the unique email index has been checked.

    This does not commit. issue_token_pair commits the new user together with its first refresh token, so a
    registration stores both or neither."""
    existing = await session.execute(select(User).where(User.email == payload.email))
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email is already registered.")

    user = User(
        email=payload.email,
        hashed_password=get_password_hash(payload.password),
        full_name=payload.full_name,
        role=UserRole.CUSTOMER,
    )
    session.add(user)
    try:
        await session.flush()
    except IntegrityError as exc:
        # Another request registered this email between the lookup above and this insert.
        await session.rollback()
        if "ix_users_email" not in str(exc.orig):
            raise
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email is already registered.") from exc
    return user


async def authenticate_user(email: str, password: str, session: AsyncSession) -> User:
    result = await session.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()

    if user is None or not verify_password(password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return user


async def issue_token_pair(user: User, session: AsyncSession) -> TokenPair:
    """Issue an access token and a refresh token, store a refresh_tokens row for the refresh token, and commit.

    The commit ends the whole transaction of the session. After register_user it also commits the new user."""
    subject = str(user.id)
    access_token = create_access_token(subject=subject, extra_claims={"role": user.role.value})
    refresh_token = create_refresh_token(subject=subject)
    claims = decode_token(refresh_token, settings.jwt_refresh_secret_key)
    session.add(
        RefreshToken(user_id=user.id, jti=claims["jti"], expires_at=datetime.fromtimestamp(claims["exp"], UTC))
    )
    await session.commit()
    return TokenPair(access_token=access_token, refresh_token=refresh_token)


def _read_refresh_claims(refresh_token: str) -> tuple[int, str]:
    """Check a refresh token without the database and return its user id and jti.

    Used by refresh and logout, so both refuse a bad token with the same status and message."""
    try:
        payload = decode_token(refresh_token, settings.jwt_refresh_secret_key)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token.") from exc

    if payload.get("type") != "refresh":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token type.")

    subject = payload.get("sub")
    if subject is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token subject is missing.")
    try:
        user_id = int(subject)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token.") from exc

    jti = payload.get("jti")
    if jti is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token.")
    return user_id, jti


async def refresh_access_token(refresh_token: str, session: AsyncSession) -> TokenPair:
    """Exchange a refresh token for a new token pair. A refresh token works once.

    One UPDATE revokes the token's row, and it matches only a row that is not revoked, not expired and owned
    by the user in the token, so of two requests with the same token only one gets a row. The new pair is
    stored and committed in the same transaction, so a failure while issuing leaves the old token usable."""
    user_id, jti = _read_refresh_claims(refresh_token)

    revoked = await session.execute(
        update(RefreshToken)
        .where(
            RefreshToken.jti == jti,
            RefreshToken.user_id == user_id,
            RefreshToken.revoked_at.is_(None),
            RefreshToken.expires_at > func.now(),
        )
        .values(revoked_at=func.now())
        .returning(RefreshToken.id)
    )
    if revoked.scalar_one_or_none() is None:
        # Only the message depends on this lookup: a token that was used before says so, any other is just invalid.
        revoked_at = await session.scalar(select(RefreshToken.revoked_at).where(RefreshToken.jti == jti))
        if revoked_at is not None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token was already used.")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token.")

    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token.")
    return await issue_token_pair(user, session)


async def revoke_refresh_token(refresh_token: str, session: AsyncSession) -> None:
    """Log out: revoke a refresh token. A token that is already revoked is accepted and keeps its first time.

    Only the refresh token ends. Access tokens are not stored, so they stay valid until they expire."""
    user_id, jti = _read_refresh_claims(refresh_token)

    revoked = await session.execute(
        update(RefreshToken)
        .where(RefreshToken.jti == jti, RefreshToken.user_id == user_id)
        .values(revoked_at=func.coalesce(RefreshToken.revoked_at, func.now()))
        .returning(RefreshToken.id)
    )
    if revoked.scalar_one_or_none() is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token.")
    await session.commit()


async def revoke_all_refresh_tokens(user_id: int, session: AsyncSession) -> None:
    """Log out everywhere: revoke every refresh token of the user that is not revoked yet, in one UPDATE.

    A token that is already revoked does not match, so it keeps its first revocation time. A user with no live
    token is not an error. Only refresh tokens are revoked: access tokens are not stored, so they stay valid until
    they expire. A refresh that is running at the same moment can commit one new token after this UPDATE has read
    the rows, and that token survives."""
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=func.now())
    )
    await session.commit()


async def delete_expired_refresh_tokens(maker) -> int:
    """Delete the refresh_tokens rows whose expires_at is in the past, revoked or not, and return the count.

    A row that is revoked but not expired yet stays, so its token still gets the already used answer until
    it expires."""
    async with maker() as session:
        result = await session.execute(delete(RefreshToken).where(RefreshToken.expires_at < func.now()))
        await session.commit()
    return result.rowcount


def build_google_authorization_url() -> tuple[str, str]:
    if not settings.google_client_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google OAuth is not configured yet.",
        )

    state = uuid4().hex
    query = urlencode(
        {
            "client_id": settings.google_client_id,
            "redirect_uri": settings.google_redirect_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
        }
    )
    return f"https://accounts.google.com/o/oauth2/v2/auth?{query}", state


def exchange_google_code(code: str, state: str) -> dict[str, str]:
    if not settings.google_client_id or not settings.google_client_secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google OAuth is not configured yet.",
        )

    return {
        "message": "Google OAuth scaffolding is ready. Token exchange and account linking can be completed next.",
        "code": code,
        "state": state,
    }
