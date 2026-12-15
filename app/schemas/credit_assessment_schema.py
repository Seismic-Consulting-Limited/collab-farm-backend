from typing import Optional
from pydantic import BaseModel, ConfigDict


class CreditAssessmentComponent(BaseModel):
    points: Optional[float]
    maximum: int
    status: str
    explanation: str


class CreditAssessmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    cooperative_id: str
    cooperative_name: Optional[str]
    score: Optional[float]
    maximum_score: int
    rating: Optional[str]
    assessment_status: str
    components: dict[str, CreditAssessmentComponent]
    decision_note: str
    harvest_coverage_note: str