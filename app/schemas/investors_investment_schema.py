import uuid
from datetime import date, datetime
from typing import Optional, List
from pydantic import BaseModel, ConfigDict, Field


class InvestmentCreateRequest(BaseModel):
    amount: float = Field(..., gt=0, description="Amount to invest; must meet the package minimum.")
    agreement_id: Optional[uuid.UUID] = Field(
        default=None,
        description="ID of a pre-accepted agreement from POST /agreements (two-step flow).",
    )
    accepted_terms: bool = Field(
        default=False,
        description="Set to true when accepting investment terms inline during confirmation.",
    )
    accepted_risk_disclosure: bool = Field(
        default=False,
        description="Set to true when accepting risk disclosures inline during confirmation.",
    )
    agreement_version: str = Field(
        default="1.0",
        min_length=1,
        max_length=40,
        description="Agreement & risk disclosure version presented by the frontend.",
    )
    acknowledged_risks: List[str] = Field(
        default_factory=list,
        description="Optional list of specific risk disclosures acknowledged by the investor.",
    )
    agreement_summary: Optional[str] = Field(
        default=None,
        max_length=2000,
        description="Optional summary/snapshot text from frontend.",
    )


class InvestmentResponse(BaseModel):
    id: uuid.UUID
    package_id: uuid.UUID
    package_title: str
    farming_category: str
    amount: float
    roi_percentage: float
    expected_returns: float
    due_date: Optional[datetime] = None
    status: str
    agreement_id: Optional[uuid.UUID] = None
    agreement_reference: Optional[str] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)

class InvestmentSummaryMetrics(BaseModel):
    total_invested: float
    active_investments: int
    packages_funded: int
    pending_settlement: float


class InvestorInvestmentListItem(BaseModel):
    id: uuid.UUID
    package_id: uuid.UUID
    package_title: str
    category: str
    package_type: str
    amount_invested: float
    expected_settlement: float
    expected_settlement_date: Optional[date] = None
    date_invested: datetime
    status: str
    current_stage: str

    model_config = ConfigDict(from_attributes=True)


class InvestorInvestmentsOverviewResponse(BaseModel):
    summary: InvestmentSummaryMetrics
    investments: List[InvestorInvestmentListItem]
    total_count: int


class YourInvestmentDetails(BaseModel):
    amount_invested: float
    investment_id_code: str
    date_invested: datetime
    transaction_reference: str
    status: str


class PackageFundingProgress(BaseModel):
    progress_percentage: float
    amount_raised: float
    target_amount: float
    farmers_supported: int
    total_farm_size_ha: float
    locations_count: int
    farm_locations: List[str] = Field(default_factory=list)


class SettlementInformation(BaseModel):
    expected_settlement_date: Optional[datetime]
    expected_settlement_amount: float


class InvestmentProgressResponse(BaseModel):
    investment_id: uuid.UUID
    package_id: uuid.UUID
    package_title: str
    amount_invested: float
    expected_settlement_amount: float
    expected_profit: float
    disbursement_date: Optional[date] = None
    expected_settlement_date: Optional[date] = None
    tenure_days: int
    elapsed_days: int
    remaining_days: int
    daily_expected_payout: float
    daily_expected_profit: float
    expected_payout_to_date: float
    expected_profit_to_date: float
    progress_percentage: float
    status: str


class InvestorInvestmentDetailResponse(BaseModel):
    investment_id: uuid.UUID
    package_id: uuid.UUID
    package_title: str
    package_code: str
    category: str
    current_stage: str
    invested_date_str: str
    investment_details: YourInvestmentDetails
    investment_progress: Optional[InvestmentProgressResponse] = None
    package_progress: PackageFundingProgress
    settlement_info: SettlementInformation
    agreement_id: Optional[uuid.UUID] = None
    agreement_reference: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)
