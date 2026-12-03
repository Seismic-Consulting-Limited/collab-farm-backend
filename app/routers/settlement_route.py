import uuid
from datetime import datetime
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_async_session
from app.models.settlement_model import SettlementStatus
from app.models.user_model import User
from app.schemas.settlement_schema import (
    InvestmentInvestorPayoutResponse,
    InvestmentSettlementDetailResponse,
    InvestmentSettlementPaginatedResponse,
    InvestmentSettlementReceiptReviewResponse,
    InvestmentSettlementReturnResponse,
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
    "/investments",
    response_model=InvestmentSettlementPaginatedResponse,
    status_code=status.HTTP_200_OK,
)
async def list_investment_settlements(
    search: Optional[str] = Query(
        None, description="Search investor, package title, or reference"
    ),
    status_filter: Optional[str] = Query(
        None,
        alias="status",
        description="Filter by status: ONGOING, REVIEWING, SETTLED, PAID_TO_INVESTOR, OVERDUE, REJECTED",
    ),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    """
    Investment-level settlements list (role-scoped for Admin & Cooperative).
    Shows investor amount invested, net amount to be settled (cooperative share removed),
    expected settlement date, farmers count, cooperative return/verification status,
    investor payout status, and UI action flags.
    """
    items, total = await SettlementService(session).get_investment_settlements(
        user=user,
        search=search,
        status_filter=status_filter,
        page=page,
        page_size=page_size,
    )
    return InvestmentSettlementPaginatedResponse(
        total=total,
        page=page,
        page_size=page_size,
        items=items,
    )


@router.get(
    "/investments/{investment_id}",
    response_model=InvestmentSettlementDetailResponse,
    status_code=status.HTTP_200_OK,
)
async def get_investment_settlement_detail(
    investment_id: uuid.UUID,
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    """
    Investment settlement detail (role-scoped for Admin & Cooperative).
    Includes investor payout totals (net of cooperative share), expected date,
    per-farmer breakdown showing how much each farmer is to settle, and action flags.
    """
    try:
        return await SettlementService(session).get_investment_settlement_detail(
            investment_id=investment_id, user=user
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(e)
        )


@router.patch(
    "/investments/{investment_id}/return",
    response_model=InvestmentSettlementReturnResponse,
    status_code=status.HTTP_200_OK,
)
async def report_investment_settlement_return(
    investment_id: uuid.UUID,
    payload: SettlementReturnReportSchema,
    user: User = Depends(cooperative_write_access),
    session: AsyncSession = Depends(get_async_session),
):
    """
    Cooperative reports returning settlement funds (with cooperative share removed
    and net investor interest included) for admin verification.
    """
    try:
        return await SettlementService(session).report_investment_return(
            investment_id=investment_id, payload=payload, actor=user
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(e)
        )


@router.patch(
    "/investments/{investment_id}/confirm-receipt",
    response_model=InvestmentSettlementReceiptReviewResponse,
    status_code=status.HTTP_200_OK,
)
async def confirm_investment_settlement_receipt(
    investment_id: uuid.UUID,
    payload: SettlementReceiptReviewSchema,
    admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """
    Admin verifies (or rejects) cooperative's reported settlement return.
    On verification, automatically updates the admin wallet balance with the net returned amount.
    """
    try:
        return await SettlementService(session).review_investment_return_receipt(
            investment_id=investment_id, payload=payload, actor=admin
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(e)
        )


@router.post(
    "/investments/{investment_id}/pay-investor",
    response_model=InvestmentInvestorPayoutResponse,
    status_code=status.HTTP_200_OK,
)
async def pay_investor_from_investment_settlement(
    investment_id: uuid.UUID,
    admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """
    Admin pays out verified settlement funds (principal + net investor interest)
    from the admin wallet into this specific investor's wallet.
    """
    try:
        return await SettlementService(session).pay_investor_for_investment(
            investment_id=investment_id, admin=admin
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(e)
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
        service = SettlementService(session)
        updated = await service.review_return_receipt(
            settlement_id, payload, actor=admin
        )
        verified = updated.status == SettlementStatus.SETTLED
        if verified:
            from sqlalchemy import select as sa_select
            from sqlalchemy.orm import selectinload as sa_selectinload
            from app.models.settlement_model import Settlement as SettlementModel

            verified_rows = (
                await session.execute(
                    sa_select(SettlementModel)
                    .options(sa_selectinload(SettlementModel.package))
                    .where(
                        SettlementModel.package_id == updated.package_id,
                        SettlementModel.status == SettlementStatus.SETTLED,
                        SettlementModel.receipt_verified_by_id.is_not(None),
                    )
                )
            ).scalars().all()
            credited_amt = sum(float(service._amount_due(r)) for r in verified_rows)
        else:
            credited_amt = 0.0
        admin_balance = await service._get_admin_wallet_available_balance()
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
            "amount_credited_to_admin_wallet": float(credited_amt),
            "admin_wallet_new_balance": admin_balance,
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
