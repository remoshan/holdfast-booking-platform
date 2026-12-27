"""Accounts and tokens: register, verify the email address, log in, refresh, log out, change the
password and log out everywhere."""

from typing import Annotated, Literal, Self

from fastapi import APIRouter, Query, Request, status
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, StringConstraints

from holdfast.bookings.api import rate_limits
from holdfast.bookings.api.dependencies import (
    AppRateLimiter,
    AppSettings,
    CurrentUserId,
    DatabaseSession,
)
from holdfast.bookings.api.schemas import Email, RequestSchema
from holdfast.bookings.api.users import UserResponse
from holdfast.bookings.services import auth as service
from holdfast.bookings.services.auth import IssuedTokens

router = APIRouter(prefix="/auth", tags=["auth"])

# OWASP ASVS 4.0 V2.1: at least 12 characters, and at least 64 allowed. The cap bounds hashing work.
NewPassword = Annotated[str, StringConstraints(min_length=12, max_length=128)]


class RegistrationRequest(RequestSchema):
    email: Email
    password: NewPassword


class LoginRequest(RequestSchema):
    email: Email
    password: Annotated[str, StringConstraints(max_length=128)]


# What new_random_token makes: 43 URL-safe characters.
RefreshToken = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{43}$")]


class RefreshTokenRequest(RequestSchema):
    refresh_token: RefreshToken


class PasswordChangeRequest(RequestSchema):
    current_password: Annotated[str, StringConstraints(max_length=128)]
    new_password: NewPassword


class TokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105 - the OAuth 2.0 scheme name, not a secret
    expires_in: int = Field(description="Seconds until the access token expires.")
    refresh_token: str = Field(description="Exchange once at POST /auth/refresh for new tokens.")

    @classmethod
    def from_tokens(cls, tokens: IssuedTokens) -> Self:
        return cls(
            access_token=tokens.access_token,
            expires_in=int(tokens.access_token_lifetime.total_seconds()),
            refresh_token=tokens.refresh_token,
        )


@router.post("/register", status_code=status.HTTP_201_CREATED)
async def register(
    body: RegistrationRequest,
    session: DatabaseSession,
    settings: AppSettings,
    rate_limiter: AppRateLimiter,
    request: Request,
) -> UserResponse:
    """Create an account, and email its address a link to verify it: the account can book only
    once the link is opened. Too many registrations from one client are refused with 429 until
    the seconds in Retry-After have passed."""
    await rate_limits.stay_within(
        rate_limiter, rate_limits.REGISTRATION_PER_CLIENT, rate_limits.client_address(request)
    )
    user = await service.register(session, body.email, body.password, str(settings.public_url))
    return UserResponse.model_validate(user)


@router.get(
    "/verify-email",
    response_class=PlainTextResponse,
    responses={200: {"description": "The address is verified."}},
)
async def verify_email(
    token: Annotated[str, Query(max_length=64)], session: DatabaseSession
) -> str:
    """Verify your email address: the link emailed to you opens this. A link works for 48 hours,
    and only the latest one sent; opening it again does no harm. An invalid or expired link is
    refused with 401."""
    await service.verify_email(session, token)
    return "Your email address is verified. You can close this page."


@router.post("/verification-email", status_code=status.HTTP_204_NO_CONTENT)
async def send_verification_email(
    actor_id: CurrentUserId,
    session: DatabaseSession,
    settings: AppSettings,
    rate_limiter: AppRateLimiter,
) -> None:
    """Email yourself a new link to verify your address, in place of any earlier one. An address
    verified already is refused with 409. Too many requests for one account are refused with
    429 until the seconds in Retry-After have passed."""
    await rate_limits.stay_within(
        rate_limiter, rate_limits.VERIFICATION_EMAIL_PER_USER, str(actor_id)
    )
    await service.send_verification_email(session, actor_id, str(settings.public_url))


@router.post("/login")
async def log_in(
    body: LoginRequest,
    session: DatabaseSession,
    settings: AppSettings,
    rate_limiter: AppRateLimiter,
    request: Request,
) -> TokenResponse:
    """Exchange an email and password for tokens. Too many attempts, for one email address or
    from one client, are refused with 429 until the seconds in Retry-After have passed."""
    await rate_limits.stay_within(
        rate_limiter, rate_limits.LOGIN_PER_CLIENT, rate_limits.client_address(request)
    )
    await rate_limits.stay_within(rate_limiter, rate_limits.LOGIN_PER_EMAIL, body.email)
    tokens = await service.log_in(
        session, body.email, body.password, settings.jwt_secret.get_secret_value()
    )
    return TokenResponse.from_tokens(tokens)


@router.post("/refresh")
async def refresh(
    body: RefreshTokenRequest,
    session: DatabaseSession,
    settings: AppSettings,
    rate_limiter: AppRateLimiter,
) -> TokenResponse:
    """Exchange a refresh token for new tokens. Sending a used one again logs that sign-in out.
    Too many refreshes of one sign-in are refused with 429 until the seconds in Retry-After have
    passed."""
    # A token no sign-in has goes on to be refused, without counting against anyone.
    sign_in = await service.sign_in_of(session, body.refresh_token)
    if sign_in is not None:
        await rate_limits.stay_within(rate_limiter, rate_limits.REFRESH_PER_SIGN_IN, str(sign_in))
    tokens = await service.refresh(
        session, body.refresh_token, settings.jwt_secret.get_secret_value()
    )
    return TokenResponse.from_tokens(tokens)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def log_out(body: RefreshTokenRequest, session: DatabaseSession) -> None:
    """End the sign-in this refresh token belongs to. Issued access tokens expire on their own."""
    await service.log_out(session, body.refresh_token)


@router.post("/password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    body: PasswordChangeRequest,
    actor_id: CurrentUserId,
    session: DatabaseSession,
    rate_limiter: AppRateLimiter,
) -> None:
    """Change your password, given the current one. Every sign-in of yours ends, this one too, so
    each client logs in again; access tokens already issued last out their 15 minutes. Too many
    attempts for one account are refused with 429 until the seconds in Retry-After have passed."""
    await rate_limits.stay_within(rate_limiter, rate_limits.PASSWORD_CHANGE_PER_USER, str(actor_id))
    await service.change_password(session, actor_id, body.current_password, body.new_password)


@router.post("/logout-all", status_code=status.HTTP_204_NO_CONTENT)
async def log_out_everywhere(actor_id: CurrentUserId, session: DatabaseSession) -> None:
    """End every sign-in of yours, on every device. Access tokens already issued last out their 15
    minutes."""
    await service.log_out_everywhere(session, actor_id)
