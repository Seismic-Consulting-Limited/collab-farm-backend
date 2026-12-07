import uuid
from typing import Optional
from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_async_session
from app.models.user_model import User
from app.schemas.agreement_schema import (
    AgreementAcceptRequest,
    AgreementDetailResponse,
    AgreementPaginatedResponse,
    PackageAgreementStatusResponse,
)
from app.services.agreement_service import AgreementService
from app.users import current_active_user
from app.utils.dependencies import require_approved_investor

router = APIRouter(prefix="/agreements", tags=["Investment Agreements"])


def _extract_client_ip(request: Request) -> Optional[str]:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else None


@router.post(
    "",
    response_model=AgreementDetailResponse,
    status_code=status.HTTP_201_CREATED,
)
async def accept_investment_agreement(
    payload: AgreementAcceptRequest,
    request: Request,
    user: User = Depends(require_approved_investor),
    db: AsyncSession = Depends(get_async_session),
):
    """
    Record an investor's acceptance of investment terms and risk disclosures
    for a package prior to confirming their investment.
    """
    return await AgreementService(db).accept_agreement(
        user=user,
        payload=payload,
        ip_address=_extract_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


@router.get(
    "",
    response_model=AgreementPaginatedResponse,
    status_code=status.HTTP_200_OK,
)
async def list_investment_agreements(
    search: Optional[str] = Query(
        None, description="Search package title, package code, or agreement reference"
    ),
    package_id: Optional[uuid.UUID] = Query(None, description="Filter by package ID"),
    investor_id: Optional[uuid.UUID] = Query(
        None, description="Admin-only filter by investor ID"
    ),
    confirmed_only: Optional[bool] = Query(
        None,
        description="True = only agreements linked to confirmed investments; False = pending/pre-accepted only",
    ),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    user: User = Depends(current_active_user),
    db: AsyncSession = Depends(get_async_session),
):
    """
    History of all investment agreements accepted by the investor (or all investors for admins).
    Each item includes investment_id so the investor can navigate directly to individual investments.
    """
    items, total = await AgreementService(db).list_agreements(
        user=user,
        search=search,
        package_id=package_id,
        investor_id=investor_id,
        confirmed_only=confirmed_only,
        page=page,
        page_size=page_size,
    )
    return AgreementPaginatedResponse(
        total=total,
        page=page,
        page_size=page_size,
        items=items,
    )


@router.get(
    "/status/{package_id}",
    response_model=PackageAgreementStatusResponse,
    status_code=status.HTTP_200_OK,
)
async def get_package_agreement_status(
    package_id: uuid.UUID,
    user: User = Depends(require_approved_investor),
    db: AsyncSession = Depends(get_async_session),
):
    """Check whether the investor already has an unused accepted agreement for this package."""
    return await AgreementService(db).get_package_agreement_status(
        user=user, package_id=package_id
    )


@router.get(
    "/by-investment/{investment_id}",
    response_model=AgreementDetailResponse,
    status_code=status.HTTP_200_OK,
)
async def get_agreement_by_investment(
    investment_id: uuid.UUID,
    user: User = Depends(current_active_user),
    db: AsyncSession = Depends(get_async_session),
):
    """Fetch the accepted agreement record linked to a specific investment."""
    return await AgreementService(db).get_agreement_by_investment(
        investment_id=investment_id, user=user
    )


@router.get(
    "/{agreement_id}",
    response_model=AgreementDetailResponse,
    status_code=status.HTTP_200_OK,
)
async def get_investment_agreement_detail(
    agreement_id: uuid.UUID,
    user: User = Depends(current_active_user),
    db: AsyncSession = Depends(get_async_session),
):
    """Fetch full details of a single accepted agreement along with its linked investment summary."""
    return await AgreementService(db).get_agreement_detail(
        agreement_id=agreement_id, user=user
    )
