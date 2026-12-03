import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import List, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.models.settlement_model import SettlementStatus


class SettlementMetricsResponse(BaseModel):
    total_settled: Decimal
    total_settled_growth_pct: float
    pending_settlement_amount: Decimal
    pending_settlement_count: int
    this_month_amount: Decimal
    this_month_growth_pct: float
    total_settlements_count: int


class FarmerSummarySchema(BaseModel):
    id: uuid.UUID
    full_name: str
    farmer_code: str
    avatar_url: Optional[str] = Field(None, validation_alias="photo")

    model_config = ConfigDict(from_attributes=True)


class PackageSummarySchema(BaseModel):
    id: uuid.UUID
    title: str
    category: str
    package_total_amount: float

    model_config = ConfigDict(from_attributes=True)


class InvestorSettlementSchema(BaseModel):
    investor_id: uuid.UUID
    investment_id: Optional[uuid.UUID] = None
    investor_name: str
    amount_invested: Decimal = Decimal("0.00")
    interest_amount: Decimal = Decimal("0.00")
    amount_to_be_settled: Decimal
    expected_settlement_date: Optional[date] = None
    is_paid: bool = False


class FarmerTrancheSettlementItem(BaseModel):
    settlement_id: uuid.UUID
    farmer_id: Optional[uuid.UUID] = None
    farmer_name: Optional[str] = None
    reference: str
    tranche_number: Optional[int] = None
    tranche_name: Optional[str] = None
    principal_amount: Decimal
    cooperative_share_amount: Decimal = Decimal("0.00")
    interest_amount: Decimal
    amount_to_be_settled: Decimal
    status: SettlementStatus
    settlement_due_date: Optional[date] = None
    return_reported_at: Optional[datetime] = None
    receipt_verified: bool = False
    date_settled: Optional[datetime] = None
    investors_paid: bool = False
    investors_paid_at: Optional[datetime] = None


class SettlementFarmerBreakdownSchema(BaseModel):
    farmer_id: uuid.UUID
    farmer_name: str
    farmer_code: Optional[str] = None
    avatar_url: Optional[str] = None
    allocated_amount: Decimal = Decimal("0.00")
    disbursed_amount: Decimal = Decimal("0.00")
    cooperative_share_amount: Decimal = Decimal("0.00")
    interest_amount: Decimal = Decimal("0.00")
    amount_to_be_settled: Decimal = Decimal("0.00")
    status: str = "ONGOING"
    settlements: List[FarmerTrancheSettlementItem] = Field(default_factory=list)


class SettlementListItemResponse(BaseModel):
    id: uuid.UUID
    farmer: FarmerSummarySchema
    package: PackageSummarySchema
    cooperative_name: Optional[str] = None
    investor_name: Optional[str] = None
    investment_id: Optional[uuid.UUID] = None
    amount_invested: Decimal = Decimal("0.00")
    farmers_count: int = 0
    transactions_count: int = 1
    settlement_ids: List[uuid.UUID] = Field(default_factory=list)
    principal_amount: Decimal = Decimal("0.00")
    cooperative_share_percentage: float = 0.0
    cooperative_share_amount: Decimal = Decimal("0.00")
    interest_amount: Decimal = Decimal("0.00")
    amount_to_be_settled: Decimal
    category: str
    settlement_due_date: Optional[date]
    date_settled: Optional[datetime] = None
    status: SettlementStatus
    reference: str
    return_reported_at: Optional[datetime] = None
    cooperative_returned: bool = False
    receipt_verified: bool = False
    investors_paid: bool = False
    investors_paid_at: Optional[datetime] = None
    can_report_return: bool = False
    can_verify_receipt: bool = False
    can_pay_investors: bool = False
    investors: List[InvestorSettlementSchema] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class SettlementDetailResponse(BaseModel):
    id: uuid.UUID
    farmer: FarmerSummarySchema
    package: PackageSummarySchema
    cooperative_name: Optional[str] = None
    investor_name: Optional[str] = None
    investment_id: Optional[uuid.UUID] = None
    amount_invested: Decimal = Decimal("0.00")
    farmers_count: int = 0
    transactions_count: int = 1
    settlement_ids: List[uuid.UUID] = Field(default_factory=list)
    principal_amount: Decimal = Decimal("0.00")
    expected_roi_percentage: float = 0.0
    cooperative_share_percentage: float = 0.0
    cooperative_share_amount: Decimal = Decimal("0.00")
    amount_to_be_settled: Decimal
    settlement_percentage: float
    return_amount: Decimal
    settlement_due_date: Optional[date]
    date_settled: Optional[datetime]
    status: SettlementStatus
    reference: str
    transaction_reference: str
    investors: List[InvestorSettlementSchema]
    farmers: List[SettlementFarmerBreakdownSchema] = Field(default_factory=list)
    transactions: List[FarmerTrancheSettlementItem] = Field(default_factory=list)
    return_reported_at: Optional[datetime] = None
    return_note: Optional[str] = None
    returned_by_name: Optional[str] = None
    review_note: Optional[str] = None
    cooperative_returned: bool = False
    receipt_verified: bool = False
    receipt_verified_by_name: Optional[str] = None
    investors_paid: bool = False
    investors_paid_at: Optional[datetime] = None
    investors_paid_by_name: Optional[str] = None
    can_report_return: bool = False
    can_verify_receipt: bool = False
    can_pay_investors: bool = False

    model_config = ConfigDict(from_attributes=True)


class SettlementPaginatedResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[SettlementListItemResponse]


class InvestorToSettleSchema(BaseModel):
    investor_id: uuid.UUID
    investor_name: str
    amount_invested: float
    expected_return_amount: float
    expected_settlement_amount: float
    status: str


class PackageSettlementSummarySchema(BaseModel):
    package_id: uuid.UUID
    package_name: str
    package_category: str
    package_total_amount: float
    expected_return_percentage: float
    expected_return_amount: float
    expected_settlement_amount: float
    investors_to_be_settled: int
    status: str
    investors: List[InvestorToSettleSchema]


class PackageSettlementPaginatedResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[PackageSettlementSummarySchema]


class SettlementReceiptReviewSchema(BaseModel):
    received: bool
    note: Optional[str] = None
    pay_investors_now: bool = False

    @model_validator(mode="after")
    def require_note_when_receipt_not_confirmed(self):
        if not self.received and not (self.note and self.note.strip()):
            raise ValueError("A note is required when receipt is not confirmed.")
        if not self.received and self.pay_investors_now:
            raise ValueError("Cannot pay investors when receipt is not confirmed.")
        return self


class SettlementReturnReportSchema(BaseModel):
    note: Optional[str] = None


class LegacySettlementStatusUpdateSchema(BaseModel):
    status: SettlementStatus
    note: Optional[str] = None


class InvestorPayoutItemSchema(BaseModel):
    investor_id: uuid.UUID
    investor_name: str
    principal_amount: Decimal
    interest_amount: Decimal
    total_credited: Decimal
    new_available_balance: Decimal
    transaction_reference: str


class SettlementInvestorPayoutResponse(BaseModel):
    status: str
    message: str
    settlement_id: uuid.UUID
    package_id: uuid.UUID
    package_title: str
    total_principal_paid: Decimal
    total_interest_paid: Decimal
    total_paid_to_investors: Decimal
    investors_paid_count: int
    investors_paid_at: datetime
    admin_wallet_new_balance: Optional[float] = None
    payouts: List[InvestorPayoutItemSchema] = Field(default_factory=list)


class PackageInvestorPayoutResponse(BaseModel):
    status: str
    message: str
    package_id: uuid.UUID
    package_title: str
    settlements_paid_count: int
    total_principal_paid: Decimal
    total_interest_paid: Decimal
    total_paid_to_investors: Decimal
    admin_wallet_new_balance: Optional[float] = None
    payouts: List[InvestorPayoutItemSchema] = Field(default_factory=list)


class InvestmentSettlementListItem(BaseModel):
    investment_id: uuid.UUID
    reference: str
    investor_id: uuid.UUID
    investor_name: str
    investor_email: Optional[str] = None
    package: PackageSummarySchema
    cooperative_id: uuid.UUID
    cooperative_name: Optional[str] = None
    farmers_count: int = 0
    amount_invested: Decimal
    expected_roi_percentage: float
    cooperative_share_percentage: float
    cooperative_share_amount: Decimal
    investor_roi_percentage: float
    interest_amount: Decimal
    amount_to_be_settled: Decimal
    verified_payable_amount: Decimal = Decimal("0.00")
    amount_already_paid_to_investor: Decimal = Decimal("0.00")
    expected_settlement_date: Optional[date] = None
    date_settled: Optional[datetime] = None
    status: str
    cooperative_returned: bool = False
    cooperative_return_verified: bool = False
    investors_paid: bool = False
    can_report_return: bool = False
    can_verify_receipt: bool = False
    can_pay_investor: bool = False
    settlement_ids: List[uuid.UUID] = Field(default_factory=list)


class InvestmentSettlementPaginatedResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[InvestmentSettlementListItem]


class InvestmentSettlementDetailResponse(InvestmentSettlementListItem):
    farmers: List[SettlementFarmerBreakdownSchema] = Field(default_factory=list)
    return_notes: List[str] = Field(default_factory=list)
    review_notes: List[str] = Field(default_factory=list)
    admin_wallet_available_balance: Optional[float] = None


class InvestmentSettlementReturnResponse(BaseModel):
    status: str
    message: str
    investment_id: uuid.UUID
    package_id: uuid.UUID
    package_title: str
    settlements_reported_count: int
    principal_returned: Decimal
    cooperative_share_percentage: float
    cooperative_share_retained: Decimal
    investor_roi_percentage: float
    investor_interest_returned: Decimal
    total_returned_to_admin: Decimal
    settlement_ids: List[uuid.UUID] = Field(default_factory=list)


class InvestmentSettlementReceiptReviewResponse(BaseModel):
    status: str
    message: str
    investment_id: uuid.UUID
    package_id: uuid.UUID
    package_title: str
    receipt_verified: bool
    settlements_reviewed_count: int
    amount_credited_to_admin_wallet: Decimal = Decimal("0.00")
    admin_wallet_new_balance: Optional[float] = None
    investors_paid: bool = False
    settlement_ids: List[uuid.UUID] = Field(default_factory=list)


class InvestmentInvestorPayoutResponse(BaseModel):
    status: str
    message: str
    investment_id: uuid.UUID
    investor_id: uuid.UUID
    investor_name: str
    package_id: uuid.UUID
    package_title: str
    settlements_paid_count: int
    principal_paid: Decimal
    interest_paid: Decimal
    total_credited: Decimal
    investor_new_available_balance: Decimal
    admin_wallet_new_balance: float
    transaction_references: List[str] = Field(default_factory=list)
