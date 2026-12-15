import uuid
from typing import Dict, List, Optional
from pydantic import BaseModel, ConfigDict, Field


class AssessmentComponentRead(BaseModel):
    points: Optional[float] = None
    maximum: int
    status: str
    explanation: str


# Backward-compatible alias
CreditAssessmentComponent = AssessmentComponentRead


class CompletenessCheckRead(BaseModel):
    key: str
    label: str
    passed: Optional[bool] = None


class CooperativeCreditAssessmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    cooperative_id: uuid.UUID
    cooperative_name: Optional[str] = None
    package_id: Optional[uuid.UUID] = None
    package_code: Optional[str] = None
    package_title: Optional[str] = None
    score: Optional[float] = None
    maximum_score: int = 100
    rating: Optional[str] = None
    assessment_status: str
    components: Dict[str, AssessmentComponentRead]
    completeness_checks: List[CompletenessCheckRead] = Field(default_factory=list)
    decision_note: str
    harvest_coverage_note: str = (
        "Uses package expected-return estimates as a proxy. "
        "This is not verified harvest revenue."
    )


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


class CooperativeCreditAssessmentListResponse(BaseModel):
    total: int
    items: List[CooperativeCreditAssessmentRead]
