import uuid
from datetime import datetime
from typing import List, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.models.disbursement_model import DisbursementStatus, MilestoneStatus


class FarmerSummarySchema(BaseModel):
    id: uuid.UUID
    full_name: str
    farmer_code: Optional[str] = None
    avatar_url: Optional[str] = Field(None, validation_alias="photo")

    model_config = ConfigDict(from_attributes=True)


class DisbursementTrancheSchema(BaseModel):
    tranche: str
    share_percentage: float
    amount: float
    released_amount: float
    status: str
    passed: bool
    is_current: bool
    passed_at: Optional[datetime] = None
    description: str
    released_after: List[str]


class PackageSummarySchema(BaseModel):
    id: str = Field(validation_alias="package_code")
    title: str
    category: str
    package_total_amount: Optional[float] = None
    farmers_count: Optional[int] = None
    current_tranche: Optional[str] = None
    tranches: List[DisbursementTrancheSchema] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class DisbursementMetricsResponse(BaseModel):
    total_disbursed: float
    total_disbursed_growth_pct: float
    pending_disbursement_amount: float
    pending_disbursement_count: int
    this_month_amount: float
    this_month_growth_pct: float
    total_disbursements_count: int


class DisbursementListItemResponse(BaseModel):
    id: uuid.UUID
    farmer: FarmerSummarySchema
    package: PackageSummarySchema
    amount: float
    current_amount_disbursed: float = 0.0
    disbursement_date: datetime
    status: DisbursementStatus
    transaction_reference: str
    notes: Optional[str] = None
    tranche_number: Optional[int] = None
    tranche_name: Optional[str] = None
    milestone_id: Optional[uuid.UUID] = None

    model_config = ConfigDict(from_attributes=True)


class DisbursementDetailResponse(BaseModel):
    id: uuid.UUID
    farmer: FarmerSummarySchema
    package: PackageSummarySchema
    amount: float
    disbursement_date: datetime
    status: DisbursementStatus
    recorded_by_name: str
    transaction_reference: str
    notes: Optional[str] = None
    tranche_number: Optional[int] = None
    tranche_name: Optional[str] = None
    milestone_id: Optional[uuid.UUID] = None
    tranches: List[DisbursementTrancheSchema] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class DisbursementPaginatedResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[DisbursementListItemResponse]


class DisbursementStatusUpdateSchema(BaseModel):
    status: DisbursementStatus
    notes: Optional[str] = None


class MilestoneEvidenceItem(BaseModel):
    filename: str
    url: str
    public_id: Optional[str] = None
    content_type: Optional[str] = None


class DisbursementRequestSchema(BaseModel):
    package_id: uuid.UUID
    notes: Optional[str] = Field(default=None, max_length=2000)


class DisbursementRequestResponse(BaseModel):
    status: str
    message: str
    auto_disbursed: bool
    package_id: uuid.UUID
    tranche_number: int
    tranche_name: str
    tranche_amount: float
    disbursement_status: DisbursementStatus
    milestone_id: Optional[uuid.UUID] = None
    disbursement_ids: List[uuid.UUID] = Field(default_factory=list)
    tranches: List[DisbursementTrancheSchema] = Field(default_factory=list)


class MilestoneReviewSchema(BaseModel):
    approved: bool
    note: Optional[str] = Field(default=None, max_length=2000)
    disburse_now: bool = False

    @model_validator(mode="after")
    def validate_review_payload(self):
        if not self.approved and not (self.note and self.note.strip()):
            raise ValueError("A review note is required when rejecting a milestone.")
        if not self.approved and self.disburse_now:
            raise ValueError("Cannot disburse funds when rejecting a milestone.")
        return self


class MilestoneDisburseSchema(BaseModel):
    notes: Optional[str] = Field(default=None, max_length=2000)


class MilestoneRead(BaseModel):
    id: uuid.UUID
    package_id: uuid.UUID
    package_code: str
    package_title: str
    cooperative_id: uuid.UUID
    cooperative_name: Optional[str] = None
    tranche_number: int
    tranche_name: str
    tranche_amount: float
    required_conditions: List[str] = Field(default_factory=list)
    title: str
    description: str
    evidence: List[MilestoneEvidenceItem] = Field(default_factory=list)
    status: MilestoneStatus
    is_approved: bool = False
    is_disbursed: bool = False
    submitted_by_name: Optional[str] = None
    review_note: Optional[str] = None
    reviewed_by_name: Optional[str] = None
    reviewed_at: Optional[datetime] = None
    disbursed_at: Optional[datetime] = None
    disbursement_ids: List[uuid.UUID] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class MilestonePaginatedResponse(BaseModel):
    total: int
    page: int
    page_size: int
    total_pages: int = 0
    items: List[MilestoneRead]


class MilestoneDisburseResponse(BaseModel):
    status: str
    message: str
    milestone: MilestoneRead
    disbursement_ids: List[uuid.UUID] = Field(default_factory=list)
    total_disbursed_for_tranche: float
    tranches: List[DisbursementTrancheSchema] = Field(default_factory=list)
