from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limiter import auth_rate_limit, limiter, public_rate_limit, refresh_rate_limit
from app.db.session import get_db_session
from app.dependencies import get_current_user
from app.models.user import User
from app.schemas.auth import (
    GoogleAuthURLResponse,
    GoogleCallbackRequest,
    RefreshTokenRequest,
    TokenPair,
    UserRegistrationRequest,
)
from app.services.auth import (
    authenticate_user,
    build_google_authorization_url,
    exchange_google_code,
    issue_token_pair,
    refresh_access_token,
    register_user,
    revoke_all_refresh_tokens,
    revoke_refresh_token,
)

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/register",
    response_model=TokenPair,
    status_code=status.HTTP_201_CREATED,
    summary="Register a Customer Account",
    description="Creates a new user account and immediately issues access and refresh tokens for authenticated sessions.",
    response_description="JWT access and refresh token pair for the newly registered user.",
)
@limiter.limit(auth_rate_limit)
async def register(
    request: Request,
    payload: UserRegistrationRequest,
    session: AsyncSession = Depends(get_db_session),
) -> TokenPair:
    user = await register_user(payload, session)
    return await issue_token_pair(user, session)


@router.post(
    "/login",
    response_model=TokenPair,
    summary="Login with Email and Password",
    description="Authenticates a user via OAuth2 password flow and returns a fresh JWT token pair.",
    response_description="JWT access and refresh token pair for the authenticated user.",
)
@limiter.limit(auth_rate_limit)
async def login(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
    session: AsyncSession = Depends(get_db_session),
) -> TokenPair:
    user = await authenticate_user(form_data.username, form_data.password, session)
    return await issue_token_pair(user, session)


@router.post(
    "/refresh",
    response_model=TokenPair,
    summary="Refresh JWT Tokens",
    description=(
        "Validates a refresh token, revokes it and returns a new access and refresh token pair, so a refresh "
        "token works once. A token that was already used or has been revoked gets 401 "
        '"Refresh token was already used." Most other tokens it cannot accept get 401 "Invalid refresh token."; '
        "a token of the wrong type or without a subject gets its own 401 message."
    ),
    response_description="New JWT token pair after successful refresh validation.",
)
@limiter.limit(refresh_rate_limit)
async def refresh_token(
    request: Request,
    payload: RefreshTokenRequest,
    session: AsyncSession = Depends(get_db_session),
) -> TokenPair:
    return await refresh_access_token(payload.refresh_token, session)


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Log Out by Revoking a Refresh Token",
    description=(
        "Revokes the refresh token in the request body, so it can no longer be used to get new tokens. "
        "Revoking a token that is already revoked also returns 204. No Authorization header is needed. "
        "The access token is not stored, so it stays valid until it expires (up to 15 minutes)."
    ),
    response_description="Empty response when the refresh token is revoked.",
)
@limiter.limit(refresh_rate_limit)
async def logout(
    request: Request,
    payload: RefreshTokenRequest,
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    await revoke_refresh_token(payload.refresh_token, session)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/logout-all",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke All Refresh Tokens of the User",
    description=(
        "Revokes every refresh token of the user that is not revoked yet, so none of them can be used to get new "
        "tokens. A Bearer access token is needed. Only refresh tokens are revoked: the access token used for this "
        "call and all other access tokens stay valid until they expire (up to 15 minutes). "
        "A refresh that is running at the same moment can leave one new token that stays valid."
    ),
    response_description="Empty response when the refresh tokens are revoked.",
)
@limiter.limit(refresh_rate_limit)
async def logout_all(
    request: Request,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    await revoke_all_refresh_tokens(current_user.id, session)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/google/login",
    response_model=GoogleAuthURLResponse,
    summary="Start Google OAuth Login",
    description="Returns the Google authorization URL and anti-forgery state token for frontend redirect flow.",
    response_description="Google authorization URL and generated OAuth state value.",
)
@limiter.limit(public_rate_limit)
async def google_login(request: Request) -> GoogleAuthURLResponse:
    authorization_url, state = build_google_authorization_url()
    return GoogleAuthURLResponse(authorization_url=authorization_url, state=state)


@router.post(
    "/google/callback",
    summary="Handle Google OAuth Callback",
    description="Accepts the OAuth callback payload and exposes server-side scaffolding for token exchange and account linking.",
    response_description="Scaffolding acknowledgement for Google OAuth callback processing.",
)
@limiter.limit(public_rate_limit)
async def google_callback(request: Request, payload: GoogleCallbackRequest) -> dict[str, str]:
    return exchange_google_code(payload.code, payload.state)


@router.get(
    "/me",
    summary="Get Current User Profile",
    description="Returns the authenticated user's basic identity and role information from the access token context.",
    response_description="Authenticated user profile summary.",
)
async def read_current_user(current_user: User = Depends(get_current_user)) -> dict[str, str | int]:
    return {
        "id": current_user.id,
        "email": current_user.email,
        "role": current_user.role.value,
    }
