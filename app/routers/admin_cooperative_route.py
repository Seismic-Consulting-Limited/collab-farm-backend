import uuid

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_async_session
from app.models.user_model import User, VerificationStatus
from app.schemas.profile_schema import (
    AdminCooperativeReviewItem,
    PaginatedAdminCooperativeReviewResponse,
)
from app.services.profile_service import ProfileService
from app.users import current_admin_user

router = APIRouter(
    prefix="/admin/cooperatives", tags=["Admin Cooperative Verification"]
)


class CooperativeVerificationReview(BaseModel):
    approved: bool
    note: str | None = Field(default=None, max_length=2000)


@router.get("/pending", response_model=PaginatedAdminCooperativeReviewResponse)
async def list_pending_cooperative_reviews(
    page: int = Query(1, ge=1),
    page_size: int = Query(12, ge=1, le=100),
    _admin: User = Depends(current_admin_user),
    db: AsyncSession = Depends(get_async_session),
):
    return await ProfileService(db).list_pending_cooperative_reviews(page, page_size)


@router.get("", response_model=PaginatedAdminCooperativeReviewResponse)
async def list_all_cooperatives(
    search: str | None = Query(
        None, description="Search by cooperative name, state, email, or phone"
    ),
    verification_status: VerificationStatus | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(12, ge=1, le=100),
    _admin: User = Depends(current_admin_user),
    db: AsyncSession = Depends(get_async_session),
):
    """Return all registered cooperatives on the platform with optional filters."""
    return await ProfileService(db).list_cooperatives(
        search=search,
        verification_status=verification_status,
        page=page,
        page_size=page_size,
    )


@router.patch(
    "/{cooperative_id}/verification",
    response_model=AdminCooperativeReviewItem,
    status_code=status.HTTP_200_OK,
)
async def review_cooperative(
    cooperative_id: uuid.UUID,
    payload: CooperativeVerificationReview,
    admin: User = Depends(current_admin_user),
    db: AsyncSession = Depends(get_async_session),
):
    return await ProfileService(db).review_cooperative(
        cooperative_id=cooperative_id,
        approved=payload.approved,
        admin=admin,
        note=payload.note,
    )
