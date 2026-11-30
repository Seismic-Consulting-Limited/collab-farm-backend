import os
import traceback
import uuid
from typing import Optional

from dotenv import load_dotenv
from fastapi import Depends, HTTPException, Request, status
from fastapi_users import BaseUserManager, FastAPIUsers, UUIDIDMixin, schemas
from fastapi_users.authentication import (
    AuthenticationBackend,
    BearerTransport,
    JWTStrategy,
)
from fastapi_users_db_sqlalchemy import SQLAlchemyUserDatabase
from httpx_oauth.clients.google import GoogleOAuth2
from app.db import get_user_db
from app.models.user_model import User, UserRole, VerificationStatus
from app.utils.emails import send_welcome_email
from pwdlib import PasswordHash
load_dotenv()

SECRET = os.getenv("SECRET", "SUPER_SECRET_KEY")

google_oauth_client = GoogleOAuth2(
    os.getenv("GOOGLE_OAUTH_CLIENT_ID") or os.getenv("GOOGLE_CLIENT_ID", ""),
    os.getenv("GOOGLE_OAUTH_CLIENT_SECRET") or os.getenv("GOOGLE_CLIENT_SECRET", ""),
)

password_hash = PasswordHash.recommended()

class UserManager(UUIDIDMixin, BaseUserManager[User, uuid.UUID]):
    reset_password_token_secret = SECRET
    verification_token_secret = SECRET

    def __init__(self, user_db):
        super().__init__(user_db)
        self.password_helper = password_hash

    async def create(
        self,
        user_create: schemas.UC,
        safe: bool = False,
        request: Optional[Request] = None,
    ) -> User:

        if getattr(user_create, "role", None) != UserRole.INVESTOR:
            user_create.investor_type = None

        if getattr(user_create, "role", None) == UserRole.ADMIN:
            user_create.verification_status = VerificationStatus.APPROVED

        return await super().create(user_create, safe=safe, request=request)

    async def on_after_register(self, user: User, request: Optional[Request] = None):
        print(f"User {user.id} has registered ({user.email}).")

        try:
            await send_welcome_email(
                email_to=user.email,
                first_name=user.first_name or "User",
            )
            print(f"Welcome email successfully sent to {user.email}")
        except Exception as e:
            print(f"CRITICAL: Failed to send email to {user.email}: {e}")
            traceback.print_exc()


async def get_user_manager(user_db: SQLAlchemyUserDatabase = Depends(get_user_db)):
    yield UserManager(user_db)


bearer_transport = BearerTransport(tokenUrl="/auth/login")


def get_jwt_strategy():
    return JWTStrategy(secret=SECRET, lifetime_seconds=3600)


auth_backend = AuthenticationBackend(
    name="jwt",
    transport=bearer_transport,
    get_strategy=get_jwt_strategy,
)

fastapi_users = FastAPIUsers[User, uuid.UUID](
    get_user_manager, auth_backends=[auth_backend]
)

current_active_user = fastapi_users.current_user(active=True)


async def current_admin_user(user: User = Depends(current_active_user)):
    if user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. Admin privileges required.",
        )
    return user


async def current_cooperative_user(user: User = Depends(current_active_user)):
    if user.role != UserRole.COOPERATIVE:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. Cooperative account required.",
        )
    return user


async def cooperative_write_access(
    request: Request,
    user: User = Depends(current_active_user),
):
    """Keep cooperative business actions disabled until verification is approved."""
    if (
        user.role == UserRole.COOPERATIVE
        and request.method not in {"GET", "HEAD", "OPTIONS"}
        and user.verification_status != VerificationStatus.APPROVED
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Cooperative verification is pending admin review. "
                f"Current status: '{user.verification_status.value}'."
            ),
        )
    return user


async def current_verified_investor(user: User = Depends(current_active_user)):
    if user.verification_status != VerificationStatus.APPROVED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access denied. Current status is '{user.verification_status.value}'. Verified account required.",
        )
    return user


async def current_unsubmitted_user(user: User = Depends(current_active_user)):
    if user.verification_status != VerificationStatus.NOT_SUBMITTED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"KYC already submitted. Current status: '{user.verification_status.value}'.",
        )
    return user
