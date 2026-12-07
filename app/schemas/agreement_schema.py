import uuid
from datetime import date, datetime
from typing import List, Optional
from pydantic import BaseModel, ConfigDict, Field


class AgreementAcceptRequest(BaseModel):
    package_id: uuid.UUID
    amount: Optional[float] = Field(
        default=None,
        gt=0,
        description="Optional intended investment amount in NGN",
    )
    accepted_terms: bool = Field(
        ...,
        description="Must be true to confirm investor agreed to investment terms",
    )
    accepted_risk_disclosure: bool = Field(
        ...,
        description="Must be true to confirm investor agreed to all risk disclosures",
    )
    agreement_version: str = Field(
        default="1.0",
        min_length=1,
        max_length=40,
        description="Version label of the frontend agreement & risk disclosure document",
    )
    acknowledged_risks: List[str] = Field(
        default_factory=list,
        description="Optional list of specific risk items acknowledged by the investor",
    )
    agreement_summary: Optional[str] = Field(
        default=None,
        max_length=2000,
        description="Optional summary/snapshot note from frontend",
    )


class AgreementPackageSummary(BaseModel):
    id: uuid.UUID
    package_code: str
    title: str
    category: str
    package_type: str
    cooperative_name: Optional[str] = None
    fund_amount: float
    expected_roi: float
    cooperative_share: float
    investor_roi_percentage: float
    tenure_months: int
    start_date: Optional[date] = None
    end_date: Optional[date] = None


class AgreementInvestmentSummary(BaseModel):
    investment_id: uuid.UUID
    transaction_reference: Optional[str] = None
    amount: float
    expected_returns: float
    roi_percentage: float
    status: str
    payment_method: Optional[str] = None
    due_date: Optional[date] = None
    created_at: datetime


class AgreementListItem(BaseModel):
    id: uuid.UUID
    reference: str
    investor_id: uuid.UUID
    investor_name: Optional[str] = None
    package_id: uuid.UUID
    package_code: str
    package_title: str
    package_category: str
    cooperative_name: Optional[str] = None
    investment_id: Optional[uuid.UUID] = None
    investment_reference: Optional[str] = None
    investment_status: Optional[str] = None
    amount: Optional[float] = None
    agreement_version: str
    accepted_terms: bool
    accepted_risk_disclosure: bool
    acknowledged_risks: List[str] = Field(default_factory=list)
    is_invested: bool = False
    accepted_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AgreementPaginatedResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[AgreementListItem]


class AgreementDetailResponse(BaseModel):
    id: uuid.UUID
    reference: str
    investor_id: uuid.UUID
    investor_name: Optional[str] = None
    investor_email: Optional[str] = None
    package: AgreementPackageSummary
    investment_id: Optional[uuid.UUID] = None
    investment: Optional[AgreementInvestmentSummary] = None
    amount: Optional[float] = None
    agreement_version: str
    accepted_terms: bool
    accepted_risk_disclosure: bool
    acknowledged_risks: List[str] = Field(default_factory=list)
    agreement_summary: Optional[str] = None
    is_invested: bool = False
    ip_address: Optional[str] = None
    user_agent: Optional[str] = None
    accepted_at: datetime

    model_config = ConfigDict(from_attributes=True)


class PackageAgreementStatusResponse(BaseModel):
    package_id: uuid.UUID
    has_active_agreement: bool
    agreement_id: Optional[uuid.UUID] = None
    reference: Optional[str] = None
    agreement_version: Optional[str] = None
    accepted_at: Optional[datetime] = None
