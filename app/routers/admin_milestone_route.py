import math
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_async_session
from app.models.disbursement_model import MilestoneStatus
from app.models.user_model import User
from app.schemas.disbursement_schema import (
    MilestoneDisburseResponse,
    MilestoneDisburseSchema,
    MilestonePaginatedResponse,
    MilestoneRead,
    MilestoneReviewSchema,
)
from app.services.disbursement_service import DisbursementService
from app.users import current_admin_user

router = APIRouter(
    prefix="/admin/milestones",
    tags=["Admin Milestone Approval"],
)


@router.get(
    "/pending",
    response_model=MilestonePaginatedResponse,
    status_code=status.HTTP_200_OK,
)
async def list_pending_milestones(
    package_id: Optional[uuid.UUID] = Query(None),
    cooperative_id: Optional[uuid.UUID] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(12, ge=1, le=100),
    admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """List all cooperative tranche milestones awaiting admin review."""
    items, total = await DisbursementService(session).list_milestones(
        user=admin,
        package_id=package_id,
        cooperative_id=cooperative_id,
        status_filter=MilestoneStatus.PENDING,
        page=page,
        page_size=page_size,
    )
    return MilestonePaginatedResponse(
        total=total,
        page=page,
        page_size=page_size,
        total_pages=math.ceil(total / page_size) if total else 0,
        items=items,
    )


@router.get(
    "",
    response_model=MilestonePaginatedResponse,
    status_code=status.HTTP_200_OK,
)
async def list_all_milestones_for_admin(
    package_id: Optional[uuid.UUID] = Query(None),
    cooperative_id: Optional[uuid.UUID] = Query(None),
    status_filter: Optional[MilestoneStatus] = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(12, ge=1, le=100),
    admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """List all disbursement milestones across cooperatives with optional filters."""
    items, total = await DisbursementService(session).list_milestones(
        user=admin,
        package_id=package_id,
        cooperative_id=cooperative_id,
        status_filter=status_filter,
        page=page,
        page_size=page_size,
    )
    return MilestonePaginatedResponse(
        total=total,
        page=page,
        page_size=page_size,
        total_pages=math.ceil(total / page_size) if total else 0,
        items=items,
    )


@router.get(
    "/{milestone_id}",
    response_model=MilestoneRead,
    status_code=status.HTTP_200_OK,
)
async def get_milestone_for_admin(
    milestone_id: uuid.UUID,
    admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Inspect a cooperative's tranche milestone submission and evidence."""
    return await DisbursementService(session).get_milestone_detail(
        user=admin, milestone_id=milestone_id
    )


@router.patch(
    "/{milestone_id}/review",
    response_model=MilestoneRead,
    status_code=status.HTTP_200_OK,
)
async def review_milestone_as_admin(
    milestone_id: uuid.UUID,
    payload: MilestoneReviewSchema,
    admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Approve or reject a cooperative's tranche milestone submission (optionally disbursing immediately)."""
    return await DisbursementService(session).review_milestone(
        admin=admin, milestone_id=milestone_id, payload=payload
    )


@router.post(
    "/{milestone_id}/disburse",
    response_model=MilestoneDisburseResponse,
    status_code=status.HTTP_200_OK,
)
async def disburse_approved_milestone_as_admin(
    milestone_id: uuid.UUID,
    payload: Optional[MilestoneDisburseSchema] = None,
    admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Disburse the next tranche funds for an admin-approved milestone."""
    return await DisbursementService(session).disburse_approved_milestone(
        admin=admin,
        milestone_id=milestone_id,
        notes=payload.notes if payload else None,
        bank_code_override=payload.bank_code if payload else None,
    )
