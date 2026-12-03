
import uuid
from datetime import date, datetime
from typing import List, Optional

from pydantic import BaseModel, ConfigDict


class InvestorDashboardMetrics(BaseModel):
    available_balance: float
    locked_funds: float
    disbursed_funds: float
    overdue_returns_count: int
    total_invested_amount: float
    total_expected_returns: float
    active_investments_count: int
    overdue_investments_count: int


class InvestorCooperativeItem(BaseModel):
    id: uuid.UUID
    cooperative_name: str
    year_established: int
    registration_number: str
    phone_number: str
    address: str
    lga: str
    state: str

    model_config = ConfigDict(from_attributes=True)


class InvestorCooperativesResponse(BaseModel):
    items: List[InvestorCooperativeItem]
    total: int
    page: int
    page_size: int
    total_pages: int


class OverdueReturnItem(BaseModel):
    investment_id: uuid.UUID
    package_name: str
    cooperative_name: str
    amount: float
    due_date: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class FarmingCategoryAllocationItem(BaseModel):
    farming_category: str
    amount: float
    percentage: float


class PortfolioAllocation(BaseModel):
    total_portfolio_value: float
    breakdown: List[FarmingCategoryAllocationItem]


class RecentInvestmentItem(BaseModel):
    id: uuid.UUID
    package_name: str
    cooperative_name: str
    farming_category: str
    amount_invested: float
    expected_returns: float
    roi_percentage: float
    due_date: Optional[datetime] = None
    status: str

    model_config = ConfigDict(from_attributes=True)


class RecentActivityItem(BaseModel):
    id: uuid.UUID
    title: str
    description: Optional[str] = None
    timestamp: datetime
    activity_type: str

    model_config = ConfigDict(from_attributes=True)


class InvestorDashboardResponse(BaseModel):
    investor_name: str
    first_name: str
    metrics: InvestorDashboardMetrics
    overdue_returns: List[OverdueReturnItem]
    portfolio_allocation: PortfolioAllocation
    recent_investments: List[RecentInvestmentItem]
    recent_activities: List[RecentActivityItem]


# =========================================================
# INVESTOR REPORT SCHEMAS
# =========================================================

class InvestorReportResponse(BaseModel):
    generated_at: datetime
    start_date: Optional[date] = None
    end_date: Optional[date] = None

    total_investments: int
    total_invested_amount: float

    pending_investments: int
    active_investments: int
    repaid_investments: int
    overdue_investments: int

    pending_amount: float
    active_amount: float
    repaid_amount: float
    overdue_amount: float

    model_config = ConfigDict(from_attributes=True)


# =========================================================
# INVESTOR AUDIT LOG SCHEMAS
# =========================================================

class InvestorAuditLogItem(BaseModel):
    id: uuid.UUID
    actor_email: str
    actor_name: Optional[str] = None
    action: str
    description: str
    category: str
    entity_type: Optional[str] = None
    entity_id: Optional[uuid.UUID] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class InvestorAuditLogResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[InvestorAuditLogItem]

    model_config = ConfigDict(from_attributes=True)
