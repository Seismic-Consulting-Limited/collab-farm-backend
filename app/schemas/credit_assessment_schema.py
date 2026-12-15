import uuid
from typing import Dict, List, Optional
from pydantic import BaseModel, Field


class AssessmentComponentRead(BaseModel):
    points: Optional[float] = None
    maximum: int
    status: str
    explanation: str


class CompletenessCheckRead(BaseModel):
    key: str
    label: str
    passed: Optional[bool] = None


class CooperativeCreditAssessmentRead(BaseModel):
    cooperative_id: uuid.UUID
    cooperative_name: str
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


class CooperativeCreditAssessmentListResponse(BaseModel):
    total: int
    items: List[CooperativeCreditAssessmentRead]
