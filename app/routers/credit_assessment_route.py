from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_async_session
from app.models.user_model import User, UserRole
from app.schemas.credit_assessment_schema import CreditAssessmentResponse
from app.services.credit_assessment_service import CreditAssessmentService
from app.users import current_active_user


router = APIRouter(
    prefix="/credit-assessment",
    tags=["Cooperative Credit Assessment"],
)


@router.get(
    "/me",
    response_model=CreditAssessmentResponse,
    status_code=status.HTTP_200_OK,
)
async def get_my_credit_assessment(
    user: User = Depends(current_active_user),
    db: AsyncSession = Depends(get_async_session),
):
    if user.role != UserRole.COOPERATIVE:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only cooperative accounts can access this assessment.",
        )

    assessment = await CreditAssessmentService(db).assess(user.id)

    if assessment is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Cooperative account not found.",
        )

    return assessment