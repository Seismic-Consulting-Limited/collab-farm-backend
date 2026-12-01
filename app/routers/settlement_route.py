import uuid
from datetime import datetime
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_async_session
from app.models.settlement_model import SettlementStatus
from app.models.user_model import User
from app.schemas.settlement_schema import (
    PackageInvestorPayoutResponse,
    SettlementDetailResponse,
    SettlementInvestorPayoutResponse,
    SettlementMetricsResponse,
    SettlementPaginatedResponse,
    PackageSettlementPaginatedResponse,
    SettlementReceiptReviewSchema,
    SettlementReturnReportSchema,
    LegacySettlementStatusUpdateSchema,
)
from app.services.settlement_service import SettlementService
from app.users import cooperative_write_access, current_active_user, current_admin_user

router = APIRouter(prefix="/settlements", tags=["Settlements Management"])


@router.get(
    "/metrics",
    response_model=SettlementMetricsResponse,
    status_code=status.HTTP_200_OK,
)
async def get_settlement_metrics(
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    return await SettlementService(session).get_metrics(user=user)


@router.get(
    "",
    response_model=SettlementPaginatedResponse,
    status_code=status.HTTP_200_OK,
)
async def list_settlements(
    search: Optional[str] = Query(
        None, description="Search farmer, package title, or reference"),
    category: Optional[str] = Query(None, description="Filter by package category"),
    status: Optional[SettlementStatus] = Query(
        None, description="Filter by settlement status"),
    start_date: Optional[datetime] = Query(
        None, description="Filter start date"),
    end_date: Optional[datetime] = Query(None, description="Filter end date"),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    items, total = await SettlementService(session).get_settlements(
        search=search,
        user=user,
        category=category,
        status=status,
        start_date=start_date,
        end_date=end_date,
        page=page,
        page_size=page_size,
    )
    return SettlementPaginatedResponse(
        total=total,
        page=page,
        page_size=page_size,
        items=items,
    )


@router.get(
    "/packages",
    response_model=PackageSettlementPaginatedResponse,
    status_code=status.HTTP_200_OK,
)
async def list_package_settlements(
    search: Optional[str] = Query(None, description="Search package or investor"),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    items, total = await SettlementService(session).get_package_settlements(
        search=search,
        user=user,
        page=page,
        page_size=page_size,
    )
    return PackageSettlementPaginatedResponse(
        total=total,
        page=page,
        page_size=page_size,
        items=items,
    )


@router.get(
    "/pending-verification",
    response_model=SettlementPaginatedResponse,
    status_code=status.HTTP_200_OK,
)
async def list_settlements_pending_verification(
    search: Optional[str] = Query(
        None, description="Search farmer, package title, or reference"
    ),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Admin queue of cooperative-reported settlements awaiting receipt approval & verification."""
    items, total = await SettlementService(session).get_settlements(
        search=search,
        user=admin,
        status=SettlementStatus.REVIEWING,
        page=page,
        page_size=page_size,
    )
    return SettlementPaginatedResponse(
        total=total,
        page=page,
        page_size=page_size,
        items=items,
    )


@router.get(
    "/ready-for-investor-payout",
    response_model=SettlementPaginatedResponse,
    status_code=status.HTTP_200_OK,
)
async def list_settlements_ready_for_investor_payout(
    search: Optional[str] = Query(
        None, description="Search farmer, package title, or reference"
    ),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Admin queue of verified settlements ready to be credited back to investors' wallets."""
    items, total = await SettlementService(
        session
    ).get_settlements_ready_for_investor_payout(
        admin=admin,
        search=search,
        page=page,
        page_size=page_size,
    )
    return SettlementPaginatedResponse(
        total=total,
        page=page,
        page_size=page_size,
        items=items,
    )


@router.post(
    "/packages/{package_id}/pay-investors",
    response_model=PackageInvestorPayoutResponse,
    status_code=status.HTTP_200_OK,
)
async def pay_investors_for_package_settlements(
    package_id: uuid.UUID,
    admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Credit investors' wallets (principal + interest) for all verified unpaid settlements on a package."""
    return await SettlementService(session).pay_investors_for_package(
        package_id=package_id, admin=admin
    )


@router.get(
    "/{settlement_id}",
    response_model=SettlementDetailResponse,
    status_code=status.HTTP_200_OK,
)
async def get_settlement_detail(
    settlement_id: uuid.UUID,
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        return await SettlementService(session).get_settlement_detail(
            settlement_id, user=user
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(e))


@router.patch(
    "/{settlement_id}/return",
    status_code=status.HTTP_200_OK,
)
async def report_settlement_return(
    settlement_id: uuid.UUID,
    payload: SettlementReturnReportSchema,
    user: User = Depends(cooperative_write_access),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        updated = await SettlementService(session).report_return(
            settlement_id, payload, actor=user
        )
        return {
            "status": "success",
            "message": "Settlement return reported. Awaiting admin receipt confirmation and verification.",
            "new_status": updated.status,
            "receipt_verified": False,
        }
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(e))


@router.patch(
    "/{settlement_id}/confirm-receipt",
    status_code=status.HTTP_200_OK,
)
async def confirm_settlement_receipt(
    settlement_id: uuid.UUID,
    payload: SettlementReceiptReviewSchema,
    admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        updated = await SettlementService(session).review_return_receipt(
            settlement_id, payload, actor=admin
        )
        verified = updated.status == SettlementStatus.SETTLED
        return {
            "status": "success",
            "message": (
                "Receipt approved and settlement verified as SETTLED."
                if verified
                else "Settlement receipt rejected. Cooperative has been notified."
            ),
            "new_status": updated.status,
            "receipt_verified": verified,
            "investors_paid": updated.investors_paid_at is not None,
            "date_settled": updated.date_settled,
        }
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(e)
        )


@router.post(
    "/{settlement_id}/pay-investors",
    response_model=SettlementInvestorPayoutResponse,
    status_code=status.HTTP_200_OK,
)
async def pay_investors_from_verified_settlement(
    settlement_id: uuid.UUID,
    admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """
    Send verified settlement funds (principal + net investor interest) back into
    investors' wallets as withdrawable settled funds.
    """
    try:
        return await SettlementService(session).pay_investors_for_settlement(
            settlement_id=settlement_id, admin=admin
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(e)
        )


@router.patch("/{settlement_id}/status", status_code=status.HTTP_200_OK)
async def update_settlement_status_compat(
    settlement_id: uuid.UUID,
    payload: LegacySettlementStatusUpdateSchema,
    user: User = Depends(cooperative_write_access),
    session: AsyncSession = Depends(get_async_session),
):
    """Compatibility endpoint that preserves the receipt-verification workflow."""
    service = SettlementService(session)
    try:
        if user.role.value == "COOPERATIVE":
            if payload.status not in {
                SettlementStatus.SETTLED,
                SettlementStatus.REVIEWING,
            }:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Cooperatives can only report returned funds. Use /return.",
                )
            updated = await service.report_return(
                settlement_id,
                SettlementReturnReportSchema(note=payload.note),
                actor=user,
            )
        elif user.role.value == "ADMIN":
            if payload.status not in {
                SettlementStatus.SETTLED,
                SettlementStatus.REJECTED,
            }:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Admins can only confirm or reject receipt. Use /confirm-receipt.",
                )
            updated = await service.review_return_receipt(
                settlement_id,
                SettlementReceiptReviewSchema(
                    received=payload.status == SettlementStatus.SETTLED,
                    note=payload.note,
                ),
                actor=user,
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only admins and cooperatives can update settlements.",
            )
        return {"status": "success", "new_status": updated.status}
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(e)
        )
