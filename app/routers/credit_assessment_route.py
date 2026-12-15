import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_async_session
from app.models.user_model import User, UserRole
from app.schemas.credit_assessment_schema import (
    CooperativeCreditAssessmentListResponse,
    CooperativeCreditAssessmentRead,
)
from app.services.credit_assessment_service import CreditAssessmentService
from app.users import current_active_user

router = APIRouter(
    prefix="/credit-assessments",
    tags=["Credit Assessment"],
)


@router.get(
    "/me",
    response_model=CooperativeCreditAssessmentRead,
    status_code=status.HTTP_200_OK,
)
async def get_my_cooperative_credit_assessment(
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Return the authenticated cooperative's own advisory credit assessment."""
    if user.role != UserRole.COOPERATIVE:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only cooperative accounts have a personal credit assessment.",
        )
    return await CreditAssessmentService(session).get_cooperative_assessment(
        cooperative_id=user.id,
        viewer=user,
    )


@router.get(
    "/cooperatives",
    response_model=CooperativeCreditAssessmentListResponse,
    status_code=status.HTTP_200_OK,
)
async def list_cooperative_credit_assessments(
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    """
    List cooperative credit assessments.
    - Admins: all cooperatives.
    - Investors: all approved cooperatives.
    - Cooperatives: their own assessment only.
    """
    return await CreditAssessmentService(session).list_cooperative_assessments(
        viewer=user
    )


@router.get(
    "/cooperatives/{cooperative_id}",
    response_model=CooperativeCreditAssessmentRead,
    status_code=status.HTTP_200_OK,
)
@router.get(
    "/cooperative/{cooperative_id}",
    response_model=CooperativeCreditAssessmentRead,
    status_code=status.HTTP_200_OK,
    include_in_schema=False,
)
async def get_cooperative_credit_assessment(
    cooperative_id: uuid.UUID,
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    """
    View a cooperative's advisory credit assessment.
    Accessible to Admins, Investors, and the Cooperative itself.
    """
    return await CreditAssessmentService(session).get_cooperative_assessment(
        cooperative_id=cooperative_id,
        viewer=user,
    )


@router.get(
    "/packages/{package_id}",
    response_model=CooperativeCreditAssessmentRead,
    status_code=status.HTTP_200_OK,
)
@router.get(
    "/package/{package_id}",
    response_model=CooperativeCreditAssessmentRead,
    status_code=status.HTTP_200_OK,
    include_in_schema=False,
)
async def get_package_credit_assessment(
    package_id: uuid.UUID,
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    """
    View a package-scoped cooperative credit assessment.
    Accessible to Admins, Investors (for approved packages), and the owning Cooperative.
    """
    return await CreditAssessmentService(session).get_package_assessment(
        package_id=package_id,
        viewer=user,
    )
