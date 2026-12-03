
import uuid
from datetime import date, datetime
from typing import List, Optional

from pydantic import BaseModel, ConfigDict


class KpiCard(BaseModel):
    value: str
    badge_value: Optional[str] = None
    subtext: str


class DashboardKpis(BaseModel):
    total_farmers: KpiCard
    verified_farmers: KpiCard
    total_packages_created: KpiCard
    total_farm_area: KpiCard
    total_funding_received: KpiCard


class FarmingCategoryBreakdown(BaseModel):
    farming_category: str
    count: int
    percentage: float


class MonthlyRoiPoint(BaseModel):
    month: str
    roi_percentage: float


class RecentFarmerItem(BaseModel):
    id: uuid.UUID
    name: str
    farming_category: str
    added_at: datetime
    status: str


class InvestmentStatusSummary(BaseModel):
    active: int
    repaid: int
    overdue: int
    pending: int


class CooperativeDashboardResponse(BaseModel):
    greeting_name: str
    cooperative_name: str
    kpis: DashboardKpis
    accumulative_roi: List[MonthlyRoiPoint]
    farmers_by_farming_category: List[FarmingCategoryBreakdown]
    recent_farmers: List[RecentFarmerItem]
    investment_summary: InvestmentStatusSummary

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------
# COOPERATIVE REPORT SCHEMAS
# ---------------------------------------------------------

class CooperativeReportResponse(BaseModel):
    generated_at: datetime
    start_date: Optional[date] = None
    end_date: Optional[date] = None

    total_farmers: int
    verified_farmers: int
    total_packages: int

    total_investments: int
    total_funding: float

    pending_investments: int
    active_investments: int
    repaid_investments: int
    overdue_investments: int

    total_settlements: int
    total_settled_amount: float

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------
# COOPERATIVE AUDIT LOG SCHEMAS
# ---------------------------------------------------------

class CooperativeAuditLogItem(BaseModel):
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


class CooperativeAuditLogResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[CooperativeAuditLogItem]

    model_config = ConfigDict(from_attributes=True)
