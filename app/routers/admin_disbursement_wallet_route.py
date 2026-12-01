import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_async_session
from app.models.user_model import User
from app.schemas.disbursement_schema import (
    AdminDisbursementWalletOverview,
    AdminMilestonePayoutPreview,
    AdminWalletTransactionRead,
    MilestoneDisburseResponse,
    MilestoneDisburseSchema,
)
from app.services.disbursement_service import DisbursementService
from app.users import current_admin_user

router = APIRouter(
    prefix="/admin/disbursements/wallet",
    tags=["Admin Disbursement Wallet"],
    dependencies=[Depends(current_admin_user)],
)


@router.get(
    "/overview",
    response_model=AdminDisbursementWalletOverview,
    status_code=status.HTTP_200_OK,
)
async def get_admin_disbursement_wallet_overview(
    _admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """
    Admin disbursement wallet summary.
    Funded automatically when investors invest in packages (no manual admin funding).
    """
    return await DisbursementService(session).get_admin_wallet_overview()


@router.get(
    "/transactions",
    response_model=List[AdminWalletTransactionRead],
    status_code=status.HTTP_200_OK,
)
async def get_admin_disbursement_wallet_transactions(
    tx_type: Optional[str] = Query(
        None, description="Filter by type: Investment or Disbursement"
    ),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    _admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Ledger of investor investment inflows and cooperative Paystack disbursement outflows."""
    return await DisbursementService(session).get_admin_wallet_transactions(
        tx_type=tx_type, limit=limit, offset=offset
    )


@router.get(
    "/payout-preview/{milestone_id}",
    response_model=AdminMilestonePayoutPreview,
    status_code=status.HTTP_200_OK,
)
async def get_milestone_payout_preview(
    milestone_id: uuid.UUID,
    _admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """
    Auto-loads the cooperative's onboarding bank account details and the current
    tranche payout amount alongside admin disbursement wallet balance availability.
    """
    return await DisbursementService(session).get_milestone_payout_preview(
        milestone_id=milestone_id
    )


@router.post(
    "/disburse/{milestone_id}",
    response_model=MilestoneDisburseResponse,
    status_code=status.HTTP_200_OK,
)
async def disburse_milestone_from_admin_wallet(
    milestone_id: uuid.UUID,
    payload: Optional[MilestoneDisburseSchema] = None,
    admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """
    Disburse funds for an approved milestone to the cooperative's onboarding bank
    account via Paystack transfer (reusing the Paystack withdrawal flow).
    """
    return await DisbursementService(session).disburse_approved_milestone(
        admin=admin,
        milestone_id=milestone_id,
        notes=payload.notes if payload else None,
        bank_code_override=payload.bank_code if payload else None,
    )
