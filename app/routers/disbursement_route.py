import math
import uuid
from datetime import datetime
from typing import List, Optional
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_async_session
from app.models.disbursement_model import DisbursementStatus, MilestoneStatus
from app.models.user_model import User, UserRole
from app.schemas.disbursement_schema import (
    DisbursementDetailResponse,
    DisbursementMetricsResponse,
    DisbursementPaginatedResponse,
    DisbursementRequestResponse,
    DisbursementRequestSchema,
    DisbursementStatusUpdateSchema,
    MilestoneDisburseResponse,
    MilestoneDisburseSchema,
    MilestonePaginatedResponse,
    MilestoneRead,
    MilestoneReviewSchema,
)
from app.services.disbursement_service import DisbursementService
from app.users import cooperative_write_access, current_active_user, current_admin_user

router = APIRouter(prefix="/disbursements", tags=["Disbursements Management"])


@router.get(
    "/metrics",
    response_model=DisbursementMetricsResponse,
    status_code=status.HTTP_200_OK,
)
async def get_disbursement_metrics(
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    return await DisbursementService(session).get_metrics(cooperative_id=user.id)


@router.post(
    "/request",
    response_model=DisbursementRequestResponse,
    status_code=status.HTTP_201_CREATED,
)
async def request_tranche_disbursement(
    payload: DisbursementRequestSchema,
    user: User = Depends(cooperative_write_access),
    session: AsyncSession = Depends(get_async_session),
):
    """
    Request the next tranche disbursement for an approved package.
    Tranche 1 is disbursed automatically; subsequent tranches require an approved milestone.
    """
    return await DisbursementService(session).request_disbursement(
        cooperative=user, payload=payload
    )


@router.post(
    "/milestones",
    response_model=MilestoneRead,
    status_code=status.HTTP_201_CREATED,
)
async def submit_disbursement_milestone(
    package_id: uuid.UUID = Form(...),
    title: str = Form(..., min_length=3, max_length=200),
    description: str = Form(..., min_length=10, max_length=10000),
    tranche_number: Optional[int] = Form(None, ge=1, le=4),
    evidence: Optional[List[UploadFile]] = File(None),
    user: User = Depends(cooperative_write_access),
    session: AsyncSession = Depends(get_async_session),
):
    """
    Submit milestone proof for the next tranche (tranches 2-4) and automatically
    request the next tranche disbursement to admins for verification & release.
    """
    return await DisbursementService(session).submit_milestone(
        cooperative=user,
        package_id=package_id,
        title=title,
        description=description,
        tranche_number=tranche_number,
        evidence_files=evidence,
    )


@router.patch(
    "/milestones/{milestone_id}",
    response_model=MilestoneRead,
    status_code=status.HTTP_200_OK,
)
async def update_disbursement_milestone(
    milestone_id: uuid.UUID,
    title: Optional[str] = Form(None, min_length=3, max_length=200),
    description: Optional[str] = Form(None, min_length=10, max_length=10000),
    evidence: Optional[List[UploadFile]] = File(None),
    user: User = Depends(cooperative_write_access),
    session: AsyncSession = Depends(get_async_session),
):
    """
    Update a pending or rejected milestone (resubmitting if rejected) and
    automatically request the next tranche disbursement to admins.
    """
    return await DisbursementService(session).update_milestone(
        cooperative=user,
        milestone_id=milestone_id,
        title=title,
        description=description,
        evidence_files=evidence,
    )


@router.get(
    "/milestones",
    response_model=MilestonePaginatedResponse,
    status_code=status.HTTP_200_OK,
)
async def list_disbursement_milestones(
    package_id: Optional[uuid.UUID] = Query(None),
    cooperative_id: Optional[uuid.UUID] = Query(None),
    status_filter: Optional[MilestoneStatus] = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    items, total = await DisbursementService(session).list_milestones(
        user=user,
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
    "/milestones/{milestone_id}",
    response_model=MilestoneRead,
    status_code=status.HTTP_200_OK,
)
async def get_disbursement_milestone(
    milestone_id: uuid.UUID,
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    return await DisbursementService(session).get_milestone_detail(
        user=user, milestone_id=milestone_id
    )


@router.patch(
    "/milestones/{milestone_id}/review",
    response_model=MilestoneRead,
    status_code=status.HTTP_200_OK,
)
async def review_disbursement_milestone(
    milestone_id: uuid.UUID,
    payload: MilestoneReviewSchema,
    admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Admin approves or rejects a cooperative's milestone submission."""
    return await DisbursementService(session).review_milestone(
        admin=admin, milestone_id=milestone_id, payload=payload
    )


@router.post(
    "/milestones/{milestone_id}/disburse",
    response_model=MilestoneDisburseResponse,
    status_code=status.HTTP_200_OK,
)
async def disburse_milestone_tranche(
    milestone_id: uuid.UUID,
    payload: Optional[MilestoneDisburseSchema] = None,
    admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Admin disburses the next tranche funds for an approved milestone."""
    return await DisbursementService(session).disburse_approved_milestone(
        admin=admin,
        milestone_id=milestone_id,
        notes=payload.notes if payload else None,
        bank_code_override=payload.bank_code if payload else None,
    )


@router.get(
    "",
    response_model=DisbursementPaginatedResponse,
    status_code=status.HTTP_200_OK,
)
async def list_disbursements(
    search: Optional[str] = Query(
        None, description="Search farmer, package, or transaction reference"),
    package_type: Optional[str] = Query(
        None, description="Filter by package category"),
    status: Optional[DisbursementStatus] = Query(
        None, description="Filter by status"),
    start_date: Optional[datetime] = Query(
        None, description="Filter start date"),
    end_date: Optional[datetime] = Query(None, description="Filter end date"),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    scoped_coop_id = None if user.role == UserRole.ADMIN else user.id
    items, total = await DisbursementService(session).get_disbursements(
        cooperative_id=scoped_coop_id,
        search=search,
        package_type=package_type,
        status=status,
        start_date=start_date,
        end_date=end_date,
        page=page,
        page_size=page_size,
    )
    return DisbursementPaginatedResponse(
        total=total,
        page=page,
        page_size=page_size,
        items=items,
    )


@router.get(
    "/{disbursement_id}",
    response_model=DisbursementDetailResponse,
    status_code=status.HTTP_200_OK,
)
async def get_disbursement_detail(
    disbursement_id: uuid.UUID,
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    scoped_coop_id = None if user.role == UserRole.ADMIN else user.id
    try:
        return await DisbursementService(session).get_disbursement_detail(
            disbursement_id=disbursement_id, cooperative_id=scoped_coop_id
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(e))


@router.patch(
    "/{disbursement_id}/status",
    status_code=status.HTTP_200_OK,
)
async def update_disbursement_status(
    disbursement_id: uuid.UUID,
    payload: DisbursementStatusUpdateSchema,
    user: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):

    try:
        service = DisbursementService(session)
        updated = await service.update_status(
            disbursement_id=disbursement_id, payload=payload, admin_user=user
        )
        status_label = getattr(updated.status, "value", str(updated.status))
        return {
            "status": "success",
            "message": f"Disbursement status updated to {status_label}",
            "new_status": updated.status,
            "transaction_reference": getattr(updated, "transaction_reference", None),
        }
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
