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


class DisbursementTransactionItem(BaseModel):
    id: uuid.UUID
    farmer_id: uuid.UUID
    farmer_name: str
    farmer_code: Optional[str] = None
    tranche_number: Optional[int] = None
    tranche_name: Optional[str] = None
    amount: float
    status: DisbursementStatus
    disbursement_date: datetime
    transaction_reference: str
    notes: Optional[str] = None
    milestone_id: Optional[uuid.UUID] = None


class DisbursementFarmerSummaryItem(BaseModel):
    farmer_id: uuid.UUID
    farmer_name: str
    farmer_code: Optional[str] = None
    avatar_url: Optional[str] = None
    allocated_amount: float = 0.0
    disbursed_amount: float = 0.0
    pending_amount: float = 0.0
    total_amount: float = 0.0


class DisbursementListItemResponse(BaseModel):
    id: uuid.UUID
    package_id: Optional[uuid.UUID] = None
    farmer: FarmerSummarySchema
    package: PackageSummarySchema
    amount: float
    current_amount_disbursed: float = 0.0
    pending_amount: float = 0.0
    transactions_count: int = 1
    disbursement_date: datetime
    status: DisbursementStatus
    transaction_reference: str
    notes: Optional[str] = None
    tranche_number: Optional[int] = None
    tranche_name: Optional[str] = None
    milestone_id: Optional[uuid.UUID] = None
    farmers: List[DisbursementFarmerSummaryItem] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class DisbursementDetailResponse(BaseModel):
    id: uuid.UUID
    package_id: Optional[uuid.UUID] = None
    farmer: FarmerSummarySchema
    package: PackageSummarySchema
    amount: float
    total_disbursed_amount: float = 0.0
    pending_amount: float = 0.0
    disbursement_date: datetime
    status: DisbursementStatus
    recorded_by_name: str
    transaction_reference: str
    notes: Optional[str] = None
    tranche_number: Optional[int] = None
    tranche_name: Optional[str] = None
    milestone_id: Optional[uuid.UUID] = None
    tranches: List[DisbursementTrancheSchema] = Field(default_factory=list)
    farmers: List[DisbursementFarmerSummaryItem] = Field(default_factory=list)
    transactions: List[DisbursementTransactionItem] = Field(default_factory=list)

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
    bank_code: Optional[str] = Field(
        default=None,
        max_length=20,
        description="Optional Paystack bank code override if bank_name is non-standard",
    )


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
    paystack_reference: Optional[str] = None
    transfer_status: Optional[str] = None
    recipient_account_number: Optional[str] = None
    recipient_account_name: Optional[str] = None
    recipient_bank_name: Optional[str] = None
    wallet_new_balance: Optional[float] = None
    tranches: List[DisbursementTrancheSchema] = Field(default_factory=list)


class CooperativePayoutDetails(BaseModel):
    cooperative_name: Optional[str] = None
    account_number: Optional[str] = None
    bank_name: Optional[str] = None
    bank_code: Optional[str] = None
    account_name: Optional[str] = None
    tranche_number: int
    tranche_name: str
    tranche_amount: float
    ready_for_payout: bool = False


class MilestoneReviewSchema(BaseModel):
    approved: bool
    note: Optional[str] = Field(default=None, max_length=2000)
    disburse_now: bool = False
    bank_code: Optional[str] = Field(default=None, max_length=20)

    @model_validator(mode="after")
    def validate_review_payload(self):
        if not self.approved and not (self.note and self.note.strip()):
            raise ValueError("A review note is required when rejecting a milestone.")
        if not self.approved and self.disburse_now:
            raise ValueError("Cannot disburse funds when rejecting a milestone.")
        return self


class MilestoneDisburseSchema(BaseModel):
    notes: Optional[str] = Field(default=None, max_length=2000)
    bank_code: Optional[str] = Field(
        default=None,
        max_length=20,
        description="Optional Paystack bank code override if cooperative bank_name is non-standard",
    )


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
    disbursement_requested: bool = False
    submitted_by_name: Optional[str] = None
    review_note: Optional[str] = None
    reviewed_by_name: Optional[str] = None
    reviewed_at: Optional[datetime] = None
    disbursed_at: Optional[datetime] = None
    disbursement_ids: List[uuid.UUID] = Field(default_factory=list)
    payout_details: Optional[CooperativePayoutDetails] = None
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
    paystack_reference: Optional[str] = None
    transfer_status: Optional[str] = None
    recipient_account_number: Optional[str] = None
    recipient_account_name: Optional[str] = None
    recipient_bank_name: Optional[str] = None
    wallet_new_balance: Optional[float] = None
    tranches: List[DisbursementTrancheSchema] = Field(default_factory=list)


class AdminDisbursementWalletOverview(BaseModel):
    available_balance: float
    total_funded: float
    total_disbursed: float
    total_settlements_received: float = 0.0
    total_paid_to_investors: float = 0.0
    pending_disbursements: float
    approved_milestones_ready_count: int
    approved_milestones_ready_amount: float
    pending_milestones_count: int


class AdminWalletTransactionRead(BaseModel):
    id: uuid.UUID
    reference: str
    amount: float
    direction: str  # "credit" (investor investment) | "debit" (cooperative disbursement)
    type: str  # "Investment" | "Disbursement"
    status: str
    description: str
    package_id: uuid.UUID
    package_title: str
    counterparty_name: str
    account_number: Optional[str] = None
    bank_name: Optional[str] = None
    tranche_name: Optional[str] = None
    created_at: datetime


class AdminMilestonePayoutPreview(BaseModel):
    milestone_id: uuid.UUID
    package_id: uuid.UUID
    package_code: str
    package_title: str
    milestone_status: MilestoneStatus
    is_approved: bool
    is_disbursed: bool
    payout_details: CooperativePayoutDetails
    wallet_available_balance: float
    package_funded_balance: float
    has_sufficient_balance: bool
    can_disburse: bool
    blocking_reason: Optional[str] = None
