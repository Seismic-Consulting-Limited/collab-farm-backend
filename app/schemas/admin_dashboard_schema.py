import uuid
from datetime import date, datetime
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field


class AdminAccountSummary(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str
    role: str


class PlatformOverviewMetrics(BaseModel):
    registered_users: int
    verified_cooperatives: int
    total_cooperatives: int
    verified_investors: int
    total_investors: int
    verified_packages: int
    total_packages: int
    verified_farmers: int
    total_farmers: int


class WorkQueueCardItem(BaseModel):
    key: str
    label: str
    count: int
    subtitle: str
    route: str


class AdminWorkQueueResponse(BaseModel):
    users_awaiting_verification: int
    pending_investors: int
    pending_farmers: int
    cooperatives_awaiting_review: int
    applications_to_review: int
    milestones_awaiting_approval: int
    disbursements_awaiting_approval: int
    reconciliations: int
    reconciliations_pending_receipt: int
    reconciliations_ready_for_payout: int
    open_risk_cases: int
    open_complaints: int
    total_pending_items: int
    cards: List[WorkQueueCardItem] = Field(default_factory=list)


class PackageStatusSlice(BaseModel):
    key: str
    label: str
    count: int


class FundingPipelineBar(BaseModel):
    key: str
    label: str
    amount: float
    percentage: float


class AdminFundingPipelineResponse(BaseModel):
    total_packages: int
    in_review: int
    approved_or_open: int
    closed: int
    ongoing: int
    completed: int
    rejected: int
    packages_by_status: List[PackageStatusSlice] = Field(default_factory=list)
    invested_amount: float
    disbursed_amount: float
    reconciled_amount: float
    paid_to_investors_amount: float
    invested_percentage: float
    disbursed_percentage: float
    reconciled_percentage: float
    bars: List[FundingPipelineBar] = Field(default_factory=list)


class AuditLogItem(BaseModel):
    id: uuid.UUID
    actor_id: Optional[uuid.UUID] = None
    actor_email: str
    actor_name: Optional[str] = None
    actor_initial: str
    action: str
    description: str
    category: str
    entity_type: Optional[str] = None
    entity_id: Optional[uuid.UUID] = None
    metadata_json: Optional[dict] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AuditLogDetailResponse(AuditLogItem):
    actor_role: Optional[str] = None
    related_entity: Optional[dict] = None


class AuditLogGenerateRequest(BaseModel):
    start_date: Optional[datetime] = Field(
        default=None,
        description="Optional lower bound timestamp to generate logs from",
    )
    end_date: Optional[datetime] = Field(
        default=None,
        description="Optional upper bound timestamp to generate logs up to",
    )
    categories: Optional[List[str]] = Field(
        default=None,
        description=(
            "Optional subset of categories to scan: User, Farmer, Package, Agreement, "
            "Investment, Wallet, Milestone, Disbursement, Settlement, Complaint"
        ),
    )


class AuditLogGenerateResponse(BaseModel):
    status: str
    message: str
    generated_count: int
    skipped_existing_count: int
    total_audit_logs: int
    breakdown_by_category: dict[str, int] = Field(default_factory=dict)
    generated_at: datetime


class AuditLogCategoryCount(BaseModel):
    category: str
    count: int


class AuditLogSummaryResponse(BaseModel):
    total_logs: int
    categories: List[AuditLogCategoryCount] = Field(default_factory=list)
    latest_log_at: Optional[datetime] = None


class PaginatedAuditLogResponse(BaseModel):
    items: List[AuditLogItem]
    total: int
    page: int
    page_size: int
    total_pages: int


class AdminDashboardOverviewResponse(BaseModel):
    admin: AdminAccountSummary
    metrics: PlatformOverviewMetrics
    work_queue: AdminWorkQueueResponse
    funding_pipeline: AdminFundingPipelineResponse
    recent_activity: List[AuditLogItem] = Field(default_factory=list)


class PendingVerificationItem(BaseModel):
    id: uuid.UUID
    entity_type: str  # "investor" | "cooperative" | "farmer"
    name: str
    email: Optional[str] = None
    role_or_type: str
    verification_status: str
    submitted_at: datetime
    review_route: str


class PaginatedPendingVerificationResponse(BaseModel):
    items: List[PendingVerificationItem]
    total: int
    page: int
    page_size: int
    total_pages: int


class RiskCaseItem(BaseModel):
    id: uuid.UUID
    case_type: str  # "overdue_settlement" | "escalated_complaint"
    severity: str  # "high" | "medium"
    reference: str
    title: str
    description: str
    package_id: Optional[uuid.UUID] = None
    package_title: Optional[str] = None
    amount_at_risk: Optional[float] = None
    due_date: Optional[date] = None
    status: str
    created_at: datetime
    route: str


class PaginatedRiskCasesResponse(BaseModel):
    items: List[RiskCaseItem]
    total: int
    page: int
    page_size: int
    total_pages: int


class AdminReportResponse(BaseModel):
    generated_at: datetime
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    users: dict
    packages: dict
    financials: dict
    settlements: dict
    governance: dict
