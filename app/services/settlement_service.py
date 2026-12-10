import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional, List, Tuple
from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.settlement_model import Settlement, SettlementStatus
from app.models.disbursement_model import Disbursement, DisbursementStatus
from app.models.farmer_model import Farmer
from app.models.package_model import Package, PackageFarmer, PackageStatus
from app.models.cooperative_investment_model import Investment, InvestmentStatus
from app.models.user_model import User, UserRole
from app.models.wallet_model import (
    Transaction,
    TransactionStatus,
    TransactionType,
    Wallet,
)
from app.utils.settlement_dates import package_settlement_date
from app.schemas.settlement_schema import (
    SettlementMetricsResponse,
    SettlementDetailResponse,
    SettlementListItemResponse,
    FarmerSummarySchema,
    FarmerTrancheSettlementItem,
    SettlementFarmerBreakdownSchema,
    PackageSummarySchema,
    PackageSettlementSummarySchema,
    InvestorToSettleSchema,
    InvestorSettlementSchema,
    InvestorPayoutItemSchema,
    PackageInvestorPayoutResponse,
    SettlementInvestorPayoutResponse,
    SettlementReturnReportSchema,
    SettlementReceiptReviewSchema,
    InvestmentSettlementListItem,
    InvestmentSettlementDetailResponse,
    InvestmentSettlementReturnResponse,
    InvestmentSettlementReceiptReviewResponse,
    InvestmentInvestorPayoutResponse,
)
from app.services.notification_service import add_notification
from app.services.audit_log_service import add_audit_log


class SettlementService:
    def __init__(self, session: AsyncSession):
        self.session = session

    @staticmethod
    def _assert_settlement_role(user: User) -> None:
        if user.role not in {UserRole.ADMIN, UserRole.COOPERATIVE}:
            from fastapi import HTTPException, status

            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only admins and cooperatives can access settlements.",
            )

    @staticmethod
    def _net_settlement_percentage(package: Package) -> float:
        gross_roi = max(float(package.expected_roi or 0.0), 0.0)
        cooperative_share = min(max(float(package.cooperative_share or 0.0), 0.0), 100.0)
        # cooperative_share is a percentage of the profit, not percentage points
        # subtracted from the package ROI.
        return gross_roi * (1.0 - cooperative_share / 100.0)

    @classmethod
    def _amount_due(cls, settlement: Settlement) -> Decimal:
        net_rate = Decimal(str(cls._net_settlement_percentage(settlement.package)))
        principal = Decimal(str(settlement.amount_settled or 0))
        profit = principal * net_rate / Decimal("100")
        return (principal + profit).quantize(Decimal("0.01"))

    @staticmethod
    def _settlement_due_date(settlement: Settlement):
        disbursements = [settlement.disbursement] if settlement.disbursement else []
        return package_settlement_date(
            settlement.package,
            disbursements=disbursements,
            farmer_id=settlement.farmer_id,
        )

    @classmethod
    def _display_status(cls, settlement: Settlement) -> SettlementStatus:
        if settlement.status in {
            SettlementStatus.ONGOING,
            SettlementStatus.PENDING,
            SettlementStatus.DISBURSED,
        }:
            due_date = cls._settlement_due_date(settlement)
            if due_date and due_date < datetime.now(timezone.utc).date():
                return SettlementStatus.OVERDUE
            return SettlementStatus.ONGOING
        return settlement.status

    @staticmethod
    def _calculate_growth_pct(current: Decimal, previous: Decimal) -> float:
        curr_val = float(current or 0)
        prev_val = float(previous or 0)
        if prev_val > 0:
            return round(((curr_val - prev_val) / prev_val) * 100.0, 2)
        if curr_val > 0:
            return 100.0
        return 0.0

    @staticmethod
    def _cooperative_display_name(package: Package) -> Optional[str]:
        coop = getattr(package, "cooperative", None)
        if not coop:
            return None
        profile = getattr(coop, "cooperative_profile", None)
        if profile and getattr(profile, "cooperative_name", None):
            return profile.cooperative_name
        first = getattr(coop, "first_name", "") or ""
        last = getattr(coop, "last_name", "") or ""
        full = f"{first} {last}".strip()
        return full or getattr(coop, "email", None)

    @staticmethod
    def _coop_share_amount(principal: Decimal, package: Package) -> Decimal:
        gross_roi = Decimal(str(max(float(package.expected_roi or 0.0), 0.0)))
        coop_rate = Decimal(
            str(min(max(float(package.cooperative_share or 0.0), 0.0), 100.0))
        )
        gross_profit = principal * gross_roi / Decimal("100")
        return (gross_profit * coop_rate / Decimal("100")).quantize(Decimal("0.01"))

    @classmethod
    def _interest_amount(cls, principal: Decimal, package: Package) -> Decimal:
        net_rate = Decimal(str(cls._net_settlement_percentage(package)))
        return (principal * net_rate / Decimal("100")).quantize(Decimal("0.01"))

    @staticmethod
    def _payout_tx_ref(settlement_id: uuid.UUID, investment_id: uuid.UUID) -> str:
        return f"STL-PAY-{str(settlement_id)[:6].upper()}-{str(investment_id)[:6].upper()}"

    @staticmethod
    def _investment_payout_tx_ref(investment_id: uuid.UUID) -> str:
        return f"STL-PAY-INV-{str(investment_id)[:8].upper()}-{uuid.uuid4().hex[:6].upper()}"

    async def _investment_already_paid_total(
        self, investment_id: uuid.UUID
    ) -> Decimal:
        inv_prefix = f"STL-PAY-INV-{str(investment_id)[:8].upper()}-%"
        legacy_suffix = f"STL-PAY-%-{str(investment_id)[:6].upper()}"
        total = (
            await self.session.execute(
                select(func.coalesce(func.sum(Transaction.amount), 0.0)).where(
                    Transaction.type == TransactionType.RETURN,
                    Transaction.status == TransactionStatus.COMPLETED,
                    or_(
                        Transaction.reference.like(inv_prefix),
                        Transaction.reference.like(legacy_suffix),
                    ),
                )
            )
        ).scalar_one()
        return Decimal(str(total or 0)).quantize(Decimal("0.01"))

    async def _load_paid_totals_by_investment(
        self, investment_ids: List[uuid.UUID]
    ) -> dict[uuid.UUID, Decimal]:
        if not investment_ids:
            return {}
        rows = (
            await self.session.execute(
                select(Transaction.reference, Transaction.amount).where(
                    Transaction.type == TransactionType.RETURN,
                    Transaction.status == TransactionStatus.COMPLETED,
                    Transaction.reference.like("STL-PAY-%"),
                )
            )
        ).all()
        by_inv8 = {str(iid)[:8].upper(): iid for iid in investment_ids}
        by_inv6 = {str(iid)[:6].upper(): iid for iid in investment_ids}
        totals: dict[uuid.UUID, Decimal] = {iid: Decimal("0.00") for iid in investment_ids}
        for ref, amt in rows:
            parts = (ref or "").split("-")
            matched_iid: Optional[uuid.UUID] = None
            if len(parts) >= 4 and parts[2] == "INV":
                matched_iid = by_inv8.get(parts[3])
            elif len(parts) >= 4:
                matched_iid = by_inv6.get(parts[3])
            if matched_iid is not None:
                totals[matched_iid] = (
                    totals[matched_iid] + Decimal(str(amt or 0))
                ).quantize(Decimal("0.01"))
        return totals

    async def _get_admin_wallet_available_balance(self) -> float:
        from app.services.disbursement_service import DisbursementService

        balances = await DisbursementService(self.session)._get_wallet_balances()
        return balances["available_balance"]

    async def _load_paid_tx_refs(self, references: List[str]) -> set[str]:
        if not references:
            return set()
        rows = (
            await self.session.execute(
                select(Transaction.reference).where(
                    Transaction.reference.in_(references),
                    Transaction.type == TransactionType.RETURN,
                    Transaction.status == TransactionStatus.COMPLETED,
                )
            )
        ).scalars().all()
        return set(rows)

    @classmethod
    def _list_item(cls, settlement: Settlement) -> SettlementListItemResponse:
        package = settlement.package
        principal = Decimal(str(settlement.amount_settled or 0)).quantize(Decimal("0.01"))
        amount_due = cls._amount_due(settlement)
        interest_amt = (amount_due - principal).quantize(Decimal("0.01"))
        coop_share_pct = float(package.cooperative_share or 0.0)
        coop_share_amt = cls._coop_share_amount(principal, package)
        farmers_count = len(getattr(package, "package_farmers", None) or [])
        return SettlementListItemResponse(
            id=settlement.id,
            farmer=FarmerSummarySchema(
                id=settlement.farmer.id,
                full_name=settlement.farmer.full_name,
                farmer_code=settlement.farmer.farmer_code,
                avatar_url=settlement.farmer.photo,
            ),
            package=PackageSummarySchema(
                id=package.id,
                title=package.title,
                category=str(getattr(package.category, "value", package.category)),
                package_total_amount=float(package.fund_amount or 0),
            ),
            cooperative_name=cls._cooperative_display_name(package),
            farmers_count=farmers_count,
            principal_amount=principal,
            cooperative_share_percentage=coop_share_pct,
            cooperative_share_amount=coop_share_amt,
            interest_amount=interest_amt,
            amount_to_be_settled=amount_due,
            category=str(getattr(package.category, "value", package.category)),
            settlement_due_date=cls._settlement_due_date(settlement),
            date_settled=settlement.date_settled,
            status=cls._display_status(settlement),
            reference=settlement.reference,
            return_reported_at=settlement.return_reported_at,
            cooperative_returned=settlement.status
            in {SettlementStatus.REVIEWING, SettlementStatus.SETTLED},
            receipt_verified=(
                settlement.status == SettlementStatus.SETTLED
                and settlement.receipt_verified_by_id is not None
            ),
            investors_paid=settlement.investors_paid_at is not None,
            investors_paid_at=settlement.investors_paid_at,
            investors=cls._investor_settlements(settlement),
        )

    @classmethod
    def _investor_settlements(
        cls, settlement: Settlement, paid_refs: Optional[set[str]] = None
    ) -> list[InvestorSettlementSchema]:
        package = settlement.package
        package_amount = Decimal(str(package.fund_amount or 0))
        if package_amount <= 0:
            return []
        farmer_share = Decimal(str(settlement.amount_settled or 0)) / package_amount
        net_roi_rate = Decimal(str(cls._net_settlement_percentage(package))) / Decimal("100")
        due_date = cls._settlement_due_date(settlement)
        investors = []
        include_repaid = settlement.status == SettlementStatus.SETTLED
        for investment in package.investments:
            if not include_repaid and investment.status == InvestmentStatus.REPAID:
                continue
            inv_amount = Decimal(str(investment.amount or 0)).quantize(Decimal("0.01"))
            principal_share = (inv_amount * farmer_share).quantize(Decimal("0.01"))
            interest_share = (principal_share * net_roi_rate).quantize(Decimal("0.01"))
            amount_due = (principal_share + interest_share).quantize(Decimal("0.01"))
            investor = investment.investor
            name = f"{investor.first_name or ''} {investor.last_name or ''}".strip()
            tx_ref = cls._payout_tx_ref(settlement.id, investment.id)
            is_paid = (
                settlement.investors_paid_at is not None
                or (paid_refs is not None and tx_ref in paid_refs)
            )
            investors.append(
                InvestorSettlementSchema(
                    investor_id=investment.investor_id,
                    investment_id=investment.id,
                    investor_name=name or investor.email,
                    amount_invested=inv_amount,
                    interest_amount=interest_share,
                    amount_to_be_settled=amount_due,
                    expected_settlement_date=due_date,
                    is_paid=is_paid,
                )
            )
        return investors

    @classmethod
    def _build_package_farmers_breakdown(
        cls, package: Package, settlements: List[Settlement]
    ) -> List[SettlementFarmerBreakdownSchema]:
        settlements_by_farmer: dict[uuid.UUID, List[Settlement]] = {}
        for stl in settlements:
            settlements_by_farmer.setdefault(stl.farmer_id, []).append(stl)

        farmers_map: dict[uuid.UUID, dict] = {}
        for pf in getattr(package, "package_farmers", None) or []:
            farmer = getattr(pf, "farmer", None)
            farmers_map[pf.farmer_id] = {
                "farmer_id": pf.farmer_id,
                "farmer_name": getattr(farmer, "full_name", None) or "Farmer",
                "farmer_code": getattr(farmer, "farmer_code", None),
                "avatar_url": getattr(farmer, "photo", None),
                "allocated_amount": Decimal(str(pf.allocated_amount or 0)).quantize(
                    Decimal("0.01")
                ),
            }
        for stl in settlements:
            if stl.farmer_id not in farmers_map:
                farmer = getattr(stl, "farmer", None)
                farmers_map[stl.farmer_id] = {
                    "farmer_id": stl.farmer_id,
                    "farmer_name": getattr(farmer, "full_name", None) or "Farmer",
                    "farmer_code": getattr(farmer, "farmer_code", None),
                    "avatar_url": getattr(farmer, "photo", None),
                    "allocated_amount": Decimal("0.00"),
                }

        results: List[SettlementFarmerBreakdownSchema] = []
        for fid, info in farmers_map.items():
            farmer_stls = sorted(
                settlements_by_farmer.get(fid, []),
                key=lambda s: (
                    getattr(s.disbursement, "tranche_number", None) or 0,
                    s.created_at,
                ),
            )
            disbursed_total = sum(
                (Decimal(str(s.amount_settled or 0)) for s in farmer_stls),
                Decimal("0.00"),
            ).quantize(Decimal("0.01"))
            base_amount = (
                disbursed_total if disbursed_total > 0 else info["allocated_amount"]
            )
            coop_share_amt = cls._coop_share_amount(base_amount, package)
            interest_amt = cls._interest_amount(base_amount, package)
            total_to_settle = (base_amount + interest_amt).quantize(Decimal("0.01"))

            tranche_items: List[FarmerTrancheSettlementItem] = []
            for s in farmer_stls:
                s_principal = Decimal(str(s.amount_settled or 0)).quantize(Decimal("0.01"))
                s_due = cls._amount_due(s)
                s_interest = (s_due - s_principal).quantize(Decimal("0.01"))
                tranche_items.append(
                    FarmerTrancheSettlementItem(
                        settlement_id=s.id,
                        farmer_id=s.farmer_id,
                        farmer_name=info["farmer_name"],
                        reference=s.reference,
                        tranche_number=getattr(s.disbursement, "tranche_number", None),
                        tranche_name=getattr(s.disbursement, "tranche_name", None),
                        principal_amount=s_principal,
                        cooperative_share_amount=cls._coop_share_amount(
                            s_principal, package
                        ),
                        interest_amount=s_interest,
                        amount_to_be_settled=s_due,
                        status=cls._display_status(s),
                        settlement_due_date=cls._settlement_due_date(s),
                        return_reported_at=s.return_reported_at,
                        receipt_verified=(
                            s.status == SettlementStatus.SETTLED
                            and s.receipt_verified_by_id is not None
                        ),
                        date_settled=s.date_settled,
                        investors_paid=s.investors_paid_at is not None,
                        investors_paid_at=s.investors_paid_at,
                    )
                )

            if not farmer_stls:
                farmer_status = "PENDING_DISBURSEMENT"
            elif all(
                s.status == SettlementStatus.SETTLED and s.investors_paid_at is not None
                for s in farmer_stls
            ):
                farmer_status = "PAID_TO_INVESTOR"
            elif all(s.status == SettlementStatus.SETTLED for s in farmer_stls):
                farmer_status = "SETTLED"
            elif any(s.status == SettlementStatus.REVIEWING for s in farmer_stls):
                farmer_status = "REVIEWING"
            elif any(s.status == SettlementStatus.REJECTED for s in farmer_stls):
                farmer_status = "REJECTED"
            elif any(
                cls._display_status(s) == SettlementStatus.OVERDUE for s in farmer_stls
            ):
                farmer_status = "OVERDUE"
            else:
                farmer_status = "ONGOING"

            results.append(
                SettlementFarmerBreakdownSchema(
                    farmer_id=fid,
                    farmer_name=info["farmer_name"],
                    farmer_code=info["farmer_code"],
                    avatar_url=info["avatar_url"],
                    allocated_amount=info["allocated_amount"],
                    disbursed_amount=disbursed_total,
                    cooperative_share_amount=coop_share_amt,
                    interest_amount=interest_amt,
                    amount_to_be_settled=total_to_settle,
                    status=farmer_status,
                    settlements=tranche_items,
                )
            )
        return results

    @classmethod
    def _package_settlement_summary(cls, package: Package) -> dict:
        pending_investments = [
            investment
            for investment in package.investments
            if investment.status != InvestmentStatus.REPAID
        ]
        investor_roi_pct = cls._net_settlement_percentage(package)
        expected_return_amount = sum(
            float(investment.amount or 0.0) * investor_roi_pct / 100
            for investment in pending_investments
        )
        expected_settlement_amount = sum(
            float(investment.amount or 0.0)
            + float(investment.amount or 0.0) * investor_roi_pct / 100
            for investment in pending_investments
        )
        statuses = {investment.status for investment in pending_investments}
        if InvestmentStatus.PENDING in statuses:
            status = "Pending"
        elif InvestmentStatus.OVERDUE in statuses:
            status = "Overdue"
        elif pending_investments:
            status = "Active"
        else:
            status = "Settled"
        return {
            "package_total_amount": float(package.fund_amount or 0.0),
            "expected_return_percentage": investor_roi_pct,
            "expected_return_amount": round(expected_return_amount, 2),
            "expected_settlement_amount": round(expected_settlement_amount, 2),
            "investors_to_be_settled": len(
                {investment.investor_id for investment in pending_investments}
            ),
            "status": status,
        }

    @classmethod
    def _package_investors_to_settle(
        cls, package: Package
    ) -> list[InvestorToSettleSchema]:
        investor_roi_pct = cls._net_settlement_percentage(package)
        investors = []
        for investment in package.investments:
            if investment.status == InvestmentStatus.REPAID:
                continue
            amount = float(investment.amount or 0.0)
            investor = investment.investor
            investor_name = f"{investor.first_name or ''} {investor.last_name or ''}".strip()
            investors.append(
                InvestorToSettleSchema(
                    investor_id=investment.investor_id,
                    investor_name=investor_name or investor.email,
                    amount_invested=amount,
                    expected_return_amount=round(amount * investor_roi_pct / 100, 2),
                    expected_settlement_amount=round(
                        amount + (amount * investor_roi_pct / 100), 2
                    ),
                    status=str(getattr(investment.status, "value", investment.status)),
                )
            )
        return investors

    @staticmethod
    async def auto_create_settlement_on_disbursement(
        session: AsyncSession,
        farmer_id: uuid.UUID,
        package_id: uuid.UUID,
        disbursement_id: uuid.UUID,
        amount: Decimal,
        admin_user_id: Optional[uuid.UUID] = None,
    ) -> Settlement:
        """Automated trigger: Creates a Settlement tracking entry when funds are disbursed to a farmer."""
        reference = f"TX-{uuid.uuid4().hex[:10].upper()}"

        settlement = Settlement(
            farmer_id=farmer_id,
            package_id=package_id,
            disbursement_id=disbursement_id,
            recorded_by_id=admin_user_id,
            amount_settled=amount,
            reference=reference,
            status=SettlementStatus.ONGOING,
            date_settled=None,
        )
        session.add(settlement)
        await session.commit()
        await session.refresh(settlement)
        return settlement

    @staticmethod
    def _get_user_display_name(user: Optional[User]) -> str:
        if not user:
            return "System Automated"

        first = getattr(user, "first_name", "") or ""
        last = getattr(user, "last_name", "") or ""
        full_name = f"{first} {last}".strip()

        return full_name if full_name else getattr(user, "email", "Admin User")

    @staticmethod
    def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def _settlement_query(self, user: User):
        self._assert_settlement_role(user)
        query = (
            select(Settlement)
            .join(Package, Package.id == Settlement.package_id)
            .options(
                selectinload(Settlement.farmer),
                selectinload(Settlement.package)
                .selectinload(Package.investments)
                .selectinload(Investment.investor),
                selectinload(Settlement.package).selectinload(Package.package_farmers),
                selectinload(Settlement.package)
                .selectinload(Package.cooperative)
                .selectinload(User.cooperative_profile),
                selectinload(Settlement.disbursement),
            )
        )
        if user.role == UserRole.COOPERATIVE:
            query = query.where(Package.cooperative_id == user.id)
        return query

    @classmethod
    def _aggregate_settlement_status(
        cls, rows: List[Settlement]
    ) -> SettlementStatus:
        display_statuses = [cls._display_status(r) for r in rows]
        status_set = set(display_statuses)
        if SettlementStatus.REVIEWING in status_set:
            return SettlementStatus.REVIEWING
        if status_set == {SettlementStatus.SETTLED}:
            return SettlementStatus.SETTLED
        if SettlementStatus.REJECTED in status_set:
            return SettlementStatus.REJECTED
        if SettlementStatus.OVERDUE in status_set:
            return SettlementStatus.OVERDUE
        if SettlementStatus.ONGOING in status_set:
            return SettlementStatus.ONGOING
        return display_statuses[0]

    @classmethod
    def _grouped_list_item(
        cls,
        rows: List[Settlement],
        *,
        viewer: Optional[User] = None,
        paid_totals: Optional[dict[uuid.UUID, Decimal]] = None,
    ) -> SettlementListItemResponse:
        rep = rows[0]
        package = rep.package
        principal = sum(
            (Decimal(str(r.amount_settled or 0)) for r in rows), Decimal("0.00")
        ).quantize(Decimal("0.01"))
        amount_due = sum(
            (cls._amount_due(r) for r in rows), Decimal("0.00")
        ).quantize(Decimal("0.01"))
        interest_amt = (amount_due - principal).quantize(Decimal("0.01"))
        coop_share_pct = float(package.cooperative_share or 0.0)
        coop_share_amt = cls._coop_share_amount(principal, package)

        farmers_set = {pf.farmer_id for pf in (getattr(package, "package_farmers", None) or [])}
        for r in rows:
            farmers_set.add(r.farmer_id)
        farmers_count = len(farmers_set)

        pkg_investments = list(getattr(package, "investments", None) or [])
        amount_invested = sum(
            (Decimal(str(inv.amount or 0)) for inv in pkg_investments), Decimal("0.00")
        ).quantize(Decimal("0.01"))
        investor_names = [
            cls._get_user_display_name(inv.investor)
            for inv in pkg_investments
            if inv.investor
        ]
        investor_display = ", ".join(dict.fromkeys(investor_names)) if investor_names else None
        primary_inv_id = pkg_investments[0].id if pkg_investments else None

        due_dates = [d for r in rows if (d := cls._settlement_due_date(r)) is not None]
        due_date = max(due_dates) if due_dates else None
        settled_dates = [r.date_settled for r in rows if r.date_settled is not None]
        latest_date_settled = max(settled_dates) if settled_dates else None
        reported_dates = [
            r.return_reported_at for r in rows if r.return_reported_at is not None
        ]
        latest_reported = max(reported_dates) if reported_dates else None
        paid_dates = [
            r.investors_paid_at for r in rows if r.investors_paid_at is not None
        ]
        latest_paid_at = max(paid_dates) if paid_dates else None

        agg_status = cls._aggregate_settlement_status(rows)
        has_reportable = any(
            r.status
            in {
                SettlementStatus.ONGOING,
                SettlementStatus.PENDING,
                SettlementStatus.DISBURSED,
                SettlementStatus.REJECTED,
            }
            for r in rows
        )
        has_reviewing = any(r.status == SettlementStatus.REVIEWING for r in rows)
        verified_rows = [
            r
            for r in rows
            if r.status == SettlementStatus.SETTLED
            and r.receipt_verified_by_id is not None
        ]
        receipt_verified = bool(verified_rows) and len(verified_rows) == len(rows)
        cooperative_returned = any(
            r.status in {SettlementStatus.REVIEWING, SettlementStatus.SETTLED}
            for r in rows
        )
        investors_paid = bool(rows) and all(r.investors_paid_at is not None for r in rows)
        has_verified_unpaid = any(r.investors_paid_at is None for r in verified_rows)

        # Build aggregated investor list across the package
        package_amount = Decimal(str(package.fund_amount or 0))
        net_roi_rate = Decimal(str(cls._net_settlement_percentage(package))) / Decimal("100")
        investors_list: List[InvestorSettlementSchema] = []
        for inv in pkg_investments:
            inv_amt = Decimal(str(inv.amount or 0)).quantize(Decimal("0.01"))
            if package_amount > 0:
                share = principal / package_amount
                inv_principal = (inv_amt * share).quantize(Decimal("0.01"))
                inv_interest = (inv_principal * net_roi_rate).quantize(Decimal("0.01"))
                inv_due = (inv_principal + inv_interest).quantize(Decimal("0.01"))
            else:
                inv_interest = Decimal("0.00")
                inv_due = Decimal("0.00")
            paid_amt = (paid_totals or {}).get(inv.id, Decimal("0.00"))
            inv_is_paid = investors_paid or (inv_due > 0 and paid_amt >= inv_due - Decimal("0.01"))
            investors_list.append(
                InvestorSettlementSchema(
                    investor_id=inv.investor_id,
                    investment_id=inv.id,
                    investor_name=(
                        cls._get_user_display_name(inv.investor)
                        if inv.investor
                        else str(inv.investor_id)
                    ),
                    amount_invested=inv_amt,
                    interest_amount=inv_interest,
                    amount_to_be_settled=inv_due,
                    expected_settlement_date=due_date,
                    is_paid=inv_is_paid,
                )
            )

        return SettlementListItemResponse(
            id=rep.id,
            farmer=FarmerSummarySchema(
                id=rep.farmer.id,
                full_name=rep.farmer.full_name,
                farmer_code=rep.farmer.farmer_code,
                avatar_url=rep.farmer.photo,
            ),
            package=PackageSummarySchema(
                id=package.id,
                title=package.title,
                category=str(getattr(package.category, "value", package.category)),
                package_total_amount=float(package.fund_amount or 0),
            ),
            cooperative_name=cls._cooperative_display_name(package),
            investor_name=investor_display,
            investment_id=primary_inv_id,
            amount_invested=amount_invested,
            farmers_count=farmers_count,
            transactions_count=len(rows),
            settlement_ids=[r.id for r in rows],
            principal_amount=principal,
            cooperative_share_percentage=coop_share_pct,
            cooperative_share_amount=coop_share_amt,
            interest_amount=interest_amt,
            amount_to_be_settled=amount_due,
            category=str(getattr(package.category, "value", package.category)),
            settlement_due_date=due_date,
            date_settled=latest_date_settled,
            status=agg_status,
            reference=rep.reference,
            return_reported_at=latest_reported,
            cooperative_returned=cooperative_returned,
            receipt_verified=receipt_verified,
            investors_paid=investors_paid,
            investors_paid_at=latest_paid_at,
            can_report_return=(
                viewer is not None
                and viewer.role == UserRole.COOPERATIVE
                and has_reportable
            ),
            can_verify_receipt=(
                viewer is not None
                and viewer.role == UserRole.ADMIN
                and has_reviewing
            ),
            can_pay_investors=(
                viewer is not None
                and viewer.role == UserRole.ADMIN
                and has_verified_unpaid
            ),
            investors=investors_list,
        )

    async def get_metrics(self, user: User) -> SettlementMetricsResponse:
        now = datetime.now(timezone.utc)
        first_day_this_month = now.replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        if first_day_this_month.month == 1:
            first_day_last_month = first_day_this_month.replace(
                year=first_day_this_month.year - 1, month=12
            )
        else:
            first_day_last_month = first_day_this_month.replace(
                month=first_day_this_month.month - 1
            )

        settlements = (await self.session.execute(
            self._settlement_query(user)
        )).scalars().unique().all()
        settled = [row for row in settlements if row.status == SettlementStatus.SETTLED]
        pending = [row for row in settlements if row.status != SettlementStatus.SETTLED]
        total_settled = sum((self._amount_due(row) for row in settled), Decimal("0.00"))
        prior_total_settled = sum(
            (
                self._amount_due(row)
                for row in settled
                if (dt := self._as_utc(row.date_settled)) and dt < first_day_this_month
            ),
            Decimal("0.00"),
        )
        pending_amount = sum((self._amount_due(row) for row in pending), Decimal("0.00"))
        pending_count = len({row.package_id for row in pending})
        this_month_amount = sum(
            (
                self._amount_due(row)
                for row in settled
                if (dt := self._as_utc(row.date_settled)) and dt >= first_day_this_month
            ),
            Decimal("0.00"),
        )
        last_month_amount = sum(
            (
                self._amount_due(row)
                for row in settled
                if (dt := self._as_utc(row.date_settled))
                and first_day_last_month <= dt < first_day_this_month
            ),
            Decimal("0.00"),
        )
        total_count = len({row.package_id for row in settlements})

        return SettlementMetricsResponse(
            total_settled=total_settled,
            total_settled_growth_pct=self._calculate_growth_pct(
                total_settled, prior_total_settled
            ),
            pending_settlement_amount=pending_amount,
            pending_settlement_count=pending_count,
            this_month_amount=this_month_amount,
            this_month_growth_pct=self._calculate_growth_pct(
                this_month_amount, last_month_amount
            ),
            total_settlements_count=total_count,
        )

    async def get_settlements(
        self,
        user: User,
        search: Optional[str] = None,
        category: Optional[str] = None,
        status: Optional[SettlementStatus] = None,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        page: int = 1,
        page_size: int = 10,
    ) -> Tuple[List[SettlementListItemResponse], int]:
        """Return settlements grouped by package (total settlement amount per package; view detail for individual tranche transactions)."""
        query = self._settlement_query(user).join(
            Farmer, Settlement.farmer_id == Farmer.id
        )

        if search and search.strip():
            term = f"%{search.strip()}%"
            query = query.where(
                or_(
                    Farmer.full_name.ilike(term),
                    Package.title.ilike(term),
                    Settlement.reference.ilike(term),
                )
            )

        if category and category.strip():
            query = query.where(Package.category.ilike(f"%{category.strip()}%"))

        if start_date:
            query = query.where(Settlement.created_at >= start_date)
        if end_date:
            query = query.where(Settlement.created_at <= end_date)

        all_rows = (
            await self.session.execute(query.order_by(Settlement.created_at.desc()))
        ).scalars().unique().all()

        grouped: dict[uuid.UUID, List[Settlement]] = {}
        for row in all_rows:
            grouped.setdefault(row.package_id, []).append(row)

        all_inv_ids = [
            inv.id
            for rows in grouped.values()
            for inv in (getattr(rows[0].package, "investments", None) or [])
        ]
        paid_totals = await self._load_paid_totals_by_investment(list(set(all_inv_ids)))

        desired_status = (
            SettlementStatus.ONGOING if status == SettlementStatus.PENDING else status
        )
        items: List[SettlementListItemResponse] = []
        for _pkg_id, rows in grouped.items():
            if desired_status:
                matching = [
                    r for r in rows if self._display_status(r) == desired_status
                ]
                if not matching:
                    continue
                rows_to_show = matching
            else:
                rows_to_show = rows
            items.append(
                self._grouped_list_item(
                    rows_to_show, viewer=user, paid_totals=paid_totals
                )
            )

        total = len(items)
        offset = (page - 1) * page_size
        return items[offset : offset + page_size], total

    async def get_package_settlements(
        self,
        user: User,
        search: Optional[str] = None,
        page: int = 1,
        page_size: int = 10,
    ) -> Tuple[List[PackageSettlementSummarySchema], int]:
        self._assert_settlement_role(user)
        query = (
            select(Package)
            .join(Investment, Investment.package_id == Package.id)
            .join(User, User.id == Investment.investor_id)
            .where(Investment.status != InvestmentStatus.REPAID)
        )
        if user.role == UserRole.COOPERATIVE:
            query = query.where(Package.cooperative_id == user.id)
        if search and search.strip():
            term = f"%{search.strip()}%"
            query = query.where(
                or_(
                    Package.title.ilike(term),
                    Package.category.ilike(term),
                    User.first_name.ilike(term),
                    User.last_name.ilike(term),
                    User.email.ilike(term),
                )
            )

        count_query = select(func.count()).select_from(
            query.with_only_columns(Package.id).distinct().subquery()
        )
        total = (await self.session.execute(count_query)).scalar_one()
        query = (
            query.options(
                selectinload(Package.investments).selectinload(Investment.investor)
            )
            .distinct()
            .order_by(Package.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        packages = (await self.session.execute(query)).unique().scalars().all()

        items = []
        for package in packages:
            summary = self._package_settlement_summary(package)
            investors = self._package_investors_to_settle(package)
            items.append(
                PackageSettlementSummarySchema(
                    package_id=package.id,
                    package_name=package.title,
                    package_category=str(
                        getattr(package.category, "value", package.category)
                    ),
                    investors=investors,
                    **summary,
                )
            )
        return items, total

    async def get_settlement_detail(
        self, settlement_id: uuid.UUID, user: User
    ) -> SettlementDetailResponse:
        self._assert_settlement_role(user)
        query = (
            select(Settlement)
            .options(
                selectinload(Settlement.farmer),
                selectinload(Settlement.package)
                .selectinload(Package.investments)
                .selectinload(Investment.investor),
                selectinload(Settlement.package)
                .selectinload(Package.package_farmers)
                .selectinload(PackageFarmer.farmer),
                selectinload(Settlement.package)
                .selectinload(Package.cooperative)
                .selectinload(User.cooperative_profile),
                selectinload(Settlement.recorded_by),
                selectinload(Settlement.returned_by),
                selectinload(Settlement.receipt_verified_by),
                selectinload(Settlement.investors_paid_by),
                selectinload(Settlement.disbursement),
            )
            .where(Settlement.id == settlement_id)
        )
        result = await self.session.execute(query)
        settlement = result.scalars().first()

        if not settlement:
            raise ValueError("Settlement record not found.")
        if (
            user.role == UserRole.COOPERATIVE
            and settlement.package.cooperative_id != user.id
        ):
            from fastapi import HTTPException, status

            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You can only view settlements for your cooperative.",
            )
        package = settlement.package
        net_percentage = self._net_settlement_percentage(package)
        coop_share_pct = float(package.cooperative_share or 0.0)

        pkg_settlements = (
            await self.session.execute(
                select(Settlement)
                .options(
                    selectinload(Settlement.farmer),
                    selectinload(Settlement.disbursement),
                    selectinload(Settlement.package),
                )
                .where(Settlement.package_id == package.id)
                .order_by(Settlement.created_at.asc())
            )
        ).scalars().unique().all()

        rows = list(pkg_settlements) or [settlement]
        inv_ids = [inv.id for inv in (package.investments or [])]
        paid_totals = await self._load_paid_totals_by_investment(inv_ids)
        grouped = self._grouped_list_item(rows, viewer=user, paid_totals=paid_totals)

        farmers_breakdown = self._build_package_farmers_breakdown(package, rows)
        transactions: List[FarmerTrancheSettlementItem] = []
        for s in sorted(
            rows,
            key=lambda r: (
                getattr(r.disbursement, "tranche_number", None) or 0,
                r.created_at,
            ),
        ):
            s_principal = Decimal(str(s.amount_settled or 0)).quantize(Decimal("0.01"))
            s_due = self._amount_due(s)
            s_interest = (s_due - s_principal).quantize(Decimal("0.01"))
            transactions.append(
                FarmerTrancheSettlementItem(
                    settlement_id=s.id,
                    farmer_id=s.farmer_id,
                    farmer_name=s.farmer.full_name if s.farmer else "Farmer",
                    reference=s.reference,
                    tranche_number=getattr(s.disbursement, "tranche_number", None),
                    tranche_name=getattr(s.disbursement, "tranche_name", None),
                    principal_amount=s_principal,
                    cooperative_share_amount=self._coop_share_amount(s_principal, package),
                    interest_amount=s_interest,
                    amount_to_be_settled=s_due,
                    status=self._display_status(s),
                    settlement_due_date=self._settlement_due_date(s),
                    return_reported_at=s.return_reported_at,
                    receipt_verified=(
                        s.status == SettlementStatus.SETTLED
                        and s.receipt_verified_by_id is not None
                    ),
                    date_settled=s.date_settled,
                    investors_paid=s.investors_paid_at is not None,
                    investors_paid_at=s.investors_paid_at,
                )
            )

        return SettlementDetailResponse(
            id=settlement.id,
            farmer={
                "id": settlement.farmer.id,
                "full_name": settlement.farmer.full_name,
                "farmer_code": settlement.farmer.farmer_code,
                "avatar_url": settlement.farmer.photo,
            },
            package=grouped.package,
            cooperative_name=grouped.cooperative_name,
            investor_name=grouped.investor_name,
            investment_id=grouped.investment_id,
            amount_invested=grouped.amount_invested,
            farmers_count=grouped.farmers_count,
            transactions_count=len(rows),
            settlement_ids=[r.id for r in rows],
            principal_amount=grouped.principal_amount,
            expected_roi_percentage=float(package.expected_roi or 0.0),
            cooperative_share_percentage=coop_share_pct,
            cooperative_share_amount=grouped.cooperative_share_amount,
            amount_to_be_settled=grouped.amount_to_be_settled,
            settlement_percentage=net_percentage,
            return_amount=grouped.interest_amount,
            settlement_due_date=grouped.settlement_due_date,
            date_settled=grouped.date_settled,
            status=grouped.status,
            reference=settlement.reference,
            transaction_reference=settlement.reference,
            investors=grouped.investors,
            farmers=farmers_breakdown,
            transactions=transactions,
            return_reported_at=grouped.return_reported_at,
            return_note=settlement.return_note,
            returned_by_name=(
                self._get_user_display_name(settlement.returned_by)
                if settlement.returned_by
                else None
            ),
            review_note=settlement.review_note,
            cooperative_returned=grouped.cooperative_returned,
            receipt_verified=grouped.receipt_verified,
            receipt_verified_by_name=(
                self._get_user_display_name(settlement.receipt_verified_by)
                if settlement.receipt_verified_by
                else None
            ),
            investors_paid=grouped.investors_paid,
            investors_paid_at=grouped.investors_paid_at,
            investors_paid_by_name=(
                self._get_user_display_name(settlement.investors_paid_by)
                if settlement.investors_paid_by
                else None
            ),
            can_report_return=grouped.can_report_return,
            can_verify_receipt=grouped.can_verify_receipt,
            can_pay_investors=grouped.can_pay_investors,
        )

    async def report_return(
        self,
        settlement_id: uuid.UUID,
        payload: SettlementReturnReportSchema,
        actor: User,
    ) -> Settlement:
        self._assert_settlement_role(actor)
        if actor.role != UserRole.COOPERATIVE:
            from fastapi import HTTPException, status

            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only cooperatives can report returned funds.")
        query = select(Settlement).options(selectinload(Settlement.package)).where(
            Settlement.id == settlement_id
        )
        result = await self.session.execute(query)
        settlement = result.scalars().first()

        if not settlement:
            raise ValueError("Settlement record not found.")

        if settlement.package.cooperative_id != actor.id:
            from fastapi import HTTPException, status

            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You cannot report funds for this cooperative.")
        pkg_settlements = (
            await self.session.execute(
                select(Settlement).where(Settlement.package_id == settlement.package_id)
            )
        ).scalars().all()
        reportable = [
            s
            for s in pkg_settlements
            if s.status
            in {
                SettlementStatus.ONGOING,
                SettlementStatus.PENDING,
                SettlementStatus.DISBURSED,
                SettlementStatus.REJECTED,
            }
        ]
        if not reportable:
            if settlement.status == SettlementStatus.SETTLED:
                from fastapi import HTTPException, status

                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This settlement is already settled.")
            from fastapi import HTTPException, status

            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This return is already awaiting admin verification.")

        now = datetime.now(timezone.utc)
        for s in reportable:
            s.status = SettlementStatus.REVIEWING
            s.return_reported_at = now
            s.returned_by_id = actor.id
            s.return_note = payload.note
            s.review_note = None
        admin_ids = (await self.session.execute(
            select(User.id).where(User.role == UserRole.ADMIN)
        )).scalars().all()
        for admin_id in admin_ids:
            add_notification(
                self.session,
                admin_id,
                "Cooperative reported settlement return",
                f"{actor.full_name} reported funds returned for package '{settlement.package.title}'. Verify receipt.",
                "SETTLEMENT_RETURN_REPORTED",
                actor_id=actor.id,
                entity_type="settlement",
                entity_id=settlement.id,
                link=f"/settlements/{settlement.id}",
            )
        add_audit_log(
            self.session,
            actor=actor,
            action="Settlement return reported",
            description=f"Cooperative reported return ({settlement.reference}) for package '{settlement.package.title}'.",
            category="Settlement",
            entity_type="settlement",
            entity_id=settlement.id,
            metadata_json={"reference": settlement.reference, "package_id": str(settlement.package_id)},
        )

        await self.session.commit()
        await self.session.refresh(settlement)
        return settlement

    async def review_return_receipt(
        self,
        settlement_id: uuid.UUID,
        payload: SettlementReceiptReviewSchema,
        actor: User,
    ) -> Settlement:
        self._assert_settlement_role(actor)
        if actor.role != UserRole.ADMIN:
            from fastapi import HTTPException, status

            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only admins can verify receipt.")
        query = select(Settlement).options(
            selectinload(Settlement.package).selectinload(Package.disbursements),
            selectinload(Settlement.package)
            .selectinload(Package.investments)
            .selectinload(Investment.investor),
            selectinload(Settlement.disbursement),
        ).where(
            Settlement.id == settlement_id
        )
        settlement = (await self.session.execute(query)).scalars().first()
        if not settlement:
            raise ValueError("Settlement record not found.")
        pkg_reviewing = (
            await self.session.execute(
                select(Settlement)
                .options(
                    selectinload(Settlement.package).selectinload(Package.disbursements),
                    selectinload(Settlement.package)
                    .selectinload(Package.investments)
                    .selectinload(Investment.investor),
                    selectinload(Settlement.disbursement),
                )
                .where(
                    Settlement.package_id == settlement.package_id,
                    Settlement.status == SettlementStatus.REVIEWING,
                )
            )
        ).scalars().unique().all()
        if not pkg_reviewing:
            from fastapi import HTTPException, status

            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This settlement has not been reported for receipt verification.")

        now = datetime.now(timezone.utc)
        for s in pkg_reviewing:
            s.review_note = payload.note
            if payload.received:
                s.status = SettlementStatus.SETTLED
                s.date_settled = now
                s.receipt_verified_by_id = actor.id
                s.recorded_by_id = actor.id
                if s.disbursement and s.disbursement.status == DisbursementStatus.DISBURSED:
                    s.disbursement.status = DisbursementStatus.COMPLETED
            else:
                s.status = SettlementStatus.REJECTED
                s.date_settled = None
                s.receipt_verified_by_id = None

        if payload.received and payload.pay_investors_now:
            await self._credit_package_investors_single_tx(
                package=settlement.package,
                settlements=list(pkg_reviewing),
                admin=actor,
            )

        recipients = {settlement.package.cooperative_id}
        recipients.update((await self.session.execute(
            select(Investment.investor_id)
            .where(Investment.package_id == settlement.package_id)
            .distinct()
        )).scalars().all())
        recipients.discard(actor.id)
        for recipient_id in recipients:
            add_notification(
                self.session,
                recipient_id,
                "Settlement receipt reviewed",
                f"Admin {'confirmed receipt' if payload.received else 'could not confirm receipt'} for '{settlement.package.title}'.",
                "SETTLEMENT_RECEIPT_REVIEWED",
                actor_id=actor.id,
                entity_type="settlement",
                entity_id=settlement.id,
                link=f"/settlements/{settlement.id}",
            )
        add_audit_log(
            self.session,
            actor=actor,
            action=(
                "Settlement receipt verified"
                if payload.received
                else "Settlement receipt rejected"
            ),
            description=f"Settlement {settlement.reference} for '{settlement.package.title}'",
            category="Settlement",
            entity_type="settlement",
            entity_id=settlement.id,
        )

        await self.session.commit()
        await self.session.refresh(settlement)
        return settlement

    async def _get_or_create_investor_wallet(self, investor_id: uuid.UUID) -> Wallet:
        wallet = (
            await self.session.execute(
                select(Wallet).where(Wallet.user_id == investor_id)
            )
        ).scalars().first()
        if not wallet:
            wallet = Wallet(
                user_id=investor_id,
                available_balance=Decimal("0.00"),
                locked_funds=Decimal("0.00"),
                actively_distributed=Decimal("0.00"),
            )
            self.session.add(wallet)
            await self.session.flush()
        return wallet

    async def _credit_investors_for_settlement(
        self, settlement: Settlement, admin: User
    ) -> List[InvestorPayoutItemSchema]:
        from fastapi import HTTPException, status

        if (
            settlement.status != SettlementStatus.SETTLED
            or settlement.receipt_verified_by_id is None
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Settlement receipt must be verified by an admin before paying investors.",
            )
        if settlement.investors_paid_at is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Investors have already been paid for this settlement.",
            )

        package = settlement.package
        package_amount = Decimal(str(package.fund_amount or 0))
        if package_amount <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Package fund amount is invalid for settlement payout calculation.",
            )

        farmer_share = Decimal(str(settlement.amount_settled or 0)) / package_amount
        net_roi_rate = Decimal(str(self._net_settlement_percentage(package))) / Decimal("100")

        eligible_investments = [
            inv for inv in (package.investments or []) if inv.status != InvestmentStatus.REPAID
        ]
        if not eligible_investments:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No active investor positions found to settle for this package.",
            )

        payout_items: List[InvestorPayoutItemSchema] = []
        now = datetime.now(timezone.utc)

        for investment in eligible_investments:
            inv_amount = Decimal(str(investment.amount or 0))
            principal_share = (inv_amount * farmer_share).quantize(Decimal("0.01"))
            interest_share = (principal_share * net_roi_rate).quantize(Decimal("0.01"))
            total_credit = (principal_share + interest_share).quantize(Decimal("0.01"))

            tx_ref = f"STL-PAY-{str(settlement.id)[:6].upper()}-{str(investment.id)[:6].upper()}"
            existing_tx = (
                await self.session.execute(
                    select(Transaction).where(Transaction.reference == tx_ref)
                )
            ).scalars().first()
            if existing_tx:
                continue

            wallet = await self._get_or_create_investor_wallet(investment.investor_id)
            current_available = Decimal(str(wallet.available_balance or 0))
            current_locked = Decimal(str(wallet.locked_funds or 0))

            new_available = (current_available + total_credit).quantize(Decimal("0.01"))
            new_locked = max(current_locked - principal_share, Decimal("0.00")).quantize(
                Decimal("0.01")
            )
            wallet.available_balance = new_available
            wallet.locked_funds = new_locked

            tx = Transaction(
                wallet_id=wallet.id,
                reference=tx_ref,
                amount=total_credit,
                description=(
                    f"Settled funds (Principal ₦{principal_share:,.2f} + "
                    f"Interest ₦{interest_share:,.2f}) from '{package.title}'"
                ),
                type=TransactionType.RETURN,
                status=TransactionStatus.COMPLETED,
            )
            self.session.add(tx)
            await self.session.flush()

            add_notification(
                self.session,
                investment.investor_id,
                "Settled funds credited to wallet",
                (
                    f"₦{total_credit:,.2f} (Principal ₦{principal_share:,.2f} + "
                    f"Interest ₦{interest_share:,.2f}) from '{package.title}' has been "
                    f"credited to your wallet and is ready for withdrawal."
                ),
                "SETTLEMENT_PAYOUT_CREDITED",
                actor_id=admin.id,
                entity_type="transaction",
                entity_id=tx.id,
                link="/wallet/overview",
            )

            investor = investment.investor
            investor_name = (
                self._get_user_display_name(investor)
                if investor
                else str(investment.investor_id)
            )
            payout_items.append(
                InvestorPayoutItemSchema(
                    investor_id=investment.investor_id,
                    investor_name=investor_name,
                    principal_amount=principal_share,
                    interest_amount=interest_share,
                    total_credited=total_credit,
                    new_available_balance=new_available,
                    transaction_reference=tx_ref,
                )
            )

        settlement.investors_paid_at = now
        settlement.investors_paid_by_id = admin.id
        await self.session.flush()

        # Once full package funds are disbursed AND every settlement is verified & paid to investors,
        # close out the package as COMPLETED and mark investments as REPAID.
        released_total = sum(
            float(d.amount or 0.0)
            for d in (package.disbursements or [])
            if d.status in {DisbursementStatus.DISBURSED, DisbursementStatus.COMPLETED}
        )
        package_settlements = (
            await self.session.execute(
                select(Settlement).where(Settlement.package_id == package.id)
            )
        ).scalars().all()
        if (
            package_settlements
            and released_total + 0.01 >= float(package.fund_amount or 0.0)
            and all(
                s.status == SettlementStatus.SETTLED and s.investors_paid_at is not None
                for s in package_settlements
            )
        ):
            package.status = PackageStatus.COMPLETED
            for inv in package.investments or []:
                if inv.status != InvestmentStatus.REPAID:
                    inv.status = InvestmentStatus.REPAID

        return payout_items

    async def _credit_package_investors_single_tx(
        self,
        *,
        package: Package,
        settlements: List[Settlement],
        admin: User,
        target_investment_id: Optional[uuid.UUID] = None,
    ) -> List[InvestorPayoutItemSchema]:
        """
        Consolidate all verified unpaid settlements on a package into ONE SINGLE
        wallet transaction per investor (principal + net investor interest),
        instead of creating one tiny payout transaction per tranche/farmer.
        """
        from fastapi import HTTPException, status

        verified = [
            s
            for s in settlements
            if s.status == SettlementStatus.SETTLED
            and s.receipt_verified_by_id is not None
        ]
        if not verified:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Settlement receipt must be verified by an admin before paying investors.",
            )

        package_amount = Decimal(str(package.fund_amount or 0))
        if package_amount <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Package fund amount is invalid for settlement payout calculation.",
            )

        all_investments = [
            inv
            for inv in (package.investments or [])
            if inv.status != InvestmentStatus.REPAID
            or (target_investment_id is not None and inv.id == target_investment_id)
        ]
        if not all_investments:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No active investor positions found to settle for this package.",
            )

        target_investments = (
            [inv for inv in all_investments if inv.id == target_investment_id]
            if target_investment_id is not None
            else all_investments
        )
        if not target_investments:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Investment not found on this package.",
            )

        # Load ALL verified settlements for this package to compute exact total owed vs already paid
        all_pkg_settlements = (
            await self.session.execute(
                select(Settlement).where(Settlement.package_id == package.id)
            )
        ).scalars().all()
        all_verified_pkg = [
            s
            for s in all_pkg_settlements
            if s.status == SettlementStatus.SETTLED
            and s.receipt_verified_by_id is not None
        ]
        verified_principal_total = sum(
            (Decimal(str(s.amount_settled or 0)) for s in all_verified_pkg),
            Decimal("0.00"),
        )
        net_roi_rate = Decimal(str(self._net_settlement_percentage(package))) / Decimal("100")
        net_multiplier = Decimal("1") + net_roi_rate

        paid_totals = await self._load_paid_totals_by_investment(
            [inv.id for inv in all_investments]
        )

        payout_items: List[InvestorPayoutItemSchema] = []
        now = datetime.now(timezone.utc)

        for investment in target_investments:
            inv_amount = Decimal(str(investment.amount or 0))
            share_ratio = verified_principal_total / package_amount
            owed_principal = (inv_amount * share_ratio).quantize(Decimal("0.01"))
            owed_interest = (owed_principal * net_roi_rate).quantize(Decimal("0.01"))
            owed_total = (owed_principal + owed_interest).quantize(Decimal("0.01"))

            already_paid = paid_totals.get(investment.id, Decimal("0.00"))
            payable_total = (owed_total - already_paid).quantize(Decimal("0.01"))
            if payable_total <= Decimal("0.00"):
                continue

            if net_multiplier > 0:
                principal_share = (payable_total / net_multiplier).quantize(Decimal("0.01"))
            else:
                principal_share = payable_total
            interest_share = (payable_total - principal_share).quantize(Decimal("0.01"))

            tx_ref = self._investment_payout_tx_ref(investment.id)
            wallet = await self._get_or_create_investor_wallet(investment.investor_id)
            current_available = Decimal(str(wallet.available_balance or 0))
            current_locked = Decimal(str(wallet.locked_funds or 0))

            new_available = (current_available + payable_total).quantize(Decimal("0.01"))
            new_locked = max(
                current_locked - principal_share, Decimal("0.00")
            ).quantize(Decimal("0.01"))
            wallet.available_balance = new_available
            wallet.locked_funds = new_locked

            tx = Transaction(
                wallet_id=wallet.id,
                reference=tx_ref,
                amount=payable_total,
                description=(
                    f"Settled investment payout (Principal ₦{principal_share:,.2f} + "
                    f"Interest ₦{interest_share:,.2f}) from '{package.title}'"
                ),
                type=TransactionType.RETURN,
                status=TransactionStatus.COMPLETED,
            )
            self.session.add(tx)
            await self.session.flush()
            paid_totals[investment.id] = (already_paid + payable_total).quantize(Decimal("0.01"))

            add_notification(
                self.session,
                investment.investor_id,
                "Settled funds credited to wallet",
                (
                    f"₦{payable_total:,.2f} (Principal ₦{principal_share:,.2f} + "
                    f"Interest ₦{interest_share:,.2f}) from '{package.title}' has been "
                    f"credited to your wallet and is ready for withdrawal."
                ),
                "SETTLEMENT_PAYOUT_CREDITED",
                actor_id=admin.id,
                entity_type="transaction",
                entity_id=tx.id,
                link="/wallet/overview",
            )
            add_audit_log(
                self.session,
                actor=admin,
                action="Investor settlement paid to wallet",
                description=(
                    f"Paid ₦{payable_total:,.2f} (Principal ₦{principal_share:,.2f} + "
                    f"Interest ₦{interest_share:,.2f}) to investor for '{package.title}'"
                ),
                category="Settlement",
                entity_type="investment",
                entity_id=investment.id,
            )

            investor = investment.investor
            investor_name = (
                self._get_user_display_name(investor)
                if investor
                else str(investment.investor_id)
            )
            payout_items.append(
                InvestorPayoutItemSchema(
                    investor_id=investment.investor_id,
                    investor_name=investor_name,
                    principal_amount=principal_share,
                    interest_amount=interest_share,
                    total_credited=payable_total,
                    new_available_balance=new_available,
                    transaction_reference=tx_ref,
                )
            )

        if not payout_items:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Investors have already been paid for all verified settlements on this package.",
            )

        # Stamp investors_paid_at on verified settlements once EVERY active investor on the package has been paid
        all_investors_covered = True
        for inv in all_investments:
            inv_amt = Decimal(str(inv.amount or 0))
            inv_owed = (
                (inv_amt * (verified_principal_total / package_amount)).quantize(Decimal("0.01"))
                * net_multiplier
            ).quantize(Decimal("0.01"))
            if paid_totals.get(inv.id, Decimal("0.00")) + Decimal("0.01") < inv_owed:
                all_investors_covered = False
                break

        if all_investors_covered:
            for s in all_verified_pkg:
                if s.investors_paid_at is None:
                    s.investors_paid_at = now
                    s.investors_paid_by_id = admin.id

        await self.session.flush()

        # Close out package & investments if 100% disbursed and all settlements verified & paid
        released_total = sum(
            float(d.amount or 0.0)
            for d in (package.disbursements or [])
            if d.tranche_number is not None
            and d.status in {DisbursementStatus.DISBURSED, DisbursementStatus.COMPLETED}
        )
        if (
            all_pkg_settlements
            and released_total + 0.01 >= float(package.fund_amount or 0.0)
            and all(
                s.status == SettlementStatus.SETTLED and s.investors_paid_at is not None
                for s in all_pkg_settlements
            )
        ):
            package.status = PackageStatus.COMPLETED
            for inv in package.investments or []:
                if inv.status != InvestmentStatus.REPAID:
                    inv.status = InvestmentStatus.REPAID

        return payout_items

    async def get_settlements_ready_for_investor_payout(
        self,
        admin: User,
        search: Optional[str] = None,
        page: int = 1,
        page_size: int = 10,
    ) -> Tuple[List[SettlementListItemResponse], int]:
        from fastapi import HTTPException, status

        if admin.role != UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Admin privileges required.",
            )
        query = (
            self._settlement_query(admin)
            .join(Farmer, Settlement.farmer_id == Farmer.id)
            .where(
                Settlement.status == SettlementStatus.SETTLED,
                Settlement.receipt_verified_by_id.is_not(None),
                Settlement.investors_paid_at.is_(None),
            )
        )
        if search and search.strip():
            term = f"%{search.strip()}%"
            query = query.where(
                or_(
                    Farmer.full_name.ilike(term),
                    Package.title.ilike(term),
                    Settlement.reference.ilike(term),
                )
            )
        all_rows = (
            await self.session.execute(query.order_by(Settlement.date_settled.desc()))
        ).scalars().unique().all()

        grouped: dict[uuid.UUID, List[Settlement]] = {}
        for row in all_rows:
            grouped.setdefault(row.package_id, []).append(row)

        all_inv_ids = [
            inv.id
            for rows in grouped.values()
            for inv in (getattr(rows[0].package, "investments", None) or [])
        ]
        paid_totals = await self._load_paid_totals_by_investment(list(set(all_inv_ids)))

        items = [
            self._grouped_list_item(rows, viewer=admin, paid_totals=paid_totals)
            for rows in grouped.values()
        ]
        total = len(items)
        offset = (page - 1) * page_size
        return items[offset : offset + page_size], total

    async def pay_investors_for_settlement(
        self, settlement_id: uuid.UUID, admin: User
    ) -> SettlementInvestorPayoutResponse:
        from fastapi import HTTPException, status

        if admin.role != UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only admins can release settlement payouts to investors.",
            )
        query = (
            select(Settlement)
            .options(
                selectinload(Settlement.package).selectinload(Package.disbursements),
                selectinload(Settlement.package)
                .selectinload(Package.investments)
                .selectinload(Investment.investor),
                selectinload(Settlement.disbursement),
            )
            .where(Settlement.id == settlement_id)
        )
        settlement = (await self.session.execute(query)).scalars().first()
        if not settlement:
            raise ValueError("Settlement record not found.")

        pkg_verified = (
            await self.session.execute(
                select(Settlement).where(
                    Settlement.package_id == settlement.package_id,
                    Settlement.status == SettlementStatus.SETTLED,
                    Settlement.receipt_verified_by_id.is_not(None),
                )
            )
        ).scalars().all()
        payouts = await self._credit_package_investors_single_tx(
            package=settlement.package,
            settlements=list(pkg_verified),
            admin=admin,
        )
        await self.session.commit()
        await self.session.refresh(settlement)

        total_principal = sum((p.principal_amount for p in payouts), Decimal("0.00"))
        total_interest = sum((p.interest_amount for p in payouts), Decimal("0.00"))
        total_paid = sum((p.total_credited for p in payouts), Decimal("0.00"))
        admin_wallet_balance = await self._get_admin_wallet_available_balance()

        return SettlementInvestorPayoutResponse(
            status="success",
            message=(
                f"Credited ₦{total_paid:,.2f} (including ₦{total_interest:,.2f} interest) "
                f"to {len(payouts)} investor wallet(s) in a single settled payout."
            ),
            settlement_id=settlement.id,
            package_id=settlement.package_id,
            package_title=settlement.package.title,
            total_principal_paid=total_principal,
            total_interest_paid=total_interest,
            total_paid_to_investors=total_paid,
            investors_paid_count=len(payouts),
            investors_paid_at=settlement.investors_paid_at or datetime.now(timezone.utc),
            admin_wallet_new_balance=admin_wallet_balance,
            payouts=payouts,
        )

    async def pay_investors_for_package(
        self, package_id: uuid.UUID, admin: User
    ) -> PackageInvestorPayoutResponse:
        from fastapi import HTTPException, status

        if admin.role != UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only admins can release settlement payouts to investors.",
            )
        settlements = (
            await self.session.execute(
                select(Settlement)
                .options(
                    selectinload(Settlement.package).selectinload(Package.disbursements),
                    selectinload(Settlement.package)
                    .selectinload(Package.investments)
                    .selectinload(Investment.investor),
                    selectinload(Settlement.disbursement),
                )
                .where(
                    Settlement.package_id == package_id,
                    Settlement.status == SettlementStatus.SETTLED,
                    Settlement.receipt_verified_by_id.is_not(None),
                    Settlement.investors_paid_at.is_(None),
                )
                .order_by(Settlement.created_at.asc())
            )
        ).scalars().unique().all()

        if not settlements:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No verified unpaid settlements found for this package.",
            )

        package = settlements[0].package
        all_payouts = await self._credit_package_investors_single_tx(
            package=package,
            settlements=list(settlements),
            admin=admin,
        )

        await self.session.commit()

        total_principal = sum((p.principal_amount for p in all_payouts), Decimal("0.00"))
        total_interest = sum((p.interest_amount for p in all_payouts), Decimal("0.00"))
        total_paid = sum((p.total_credited for p in all_payouts), Decimal("0.00"))
        admin_wallet_balance = await self._get_admin_wallet_available_balance()

        return PackageInvestorPayoutResponse(
            status="success",
            message=(
                f"Credited ₦{total_paid:,.2f} across {len(settlements)} verified settlement(s) "
                f"to investor wallets in a single payout per investor."
            ),
            package_id=package_id,
            package_title=package.title,
            settlements_paid_count=len(settlements),
            total_principal_paid=total_principal,
            total_interest_paid=total_interest,
            total_paid_to_investors=total_paid,
            admin_wallet_new_balance=admin_wallet_balance,
            payouts=all_payouts,
        )

    # ------------------------------------------------------------------
    # Investment-level Settlement Views & Actions (Admin & Cooperative)
    # ------------------------------------------------------------------

    def _build_investment_settlement_item(
        self,
        *,
        investment: Investment,
        pkg_settlements: List[Settlement],
        paid_total: Decimal,
        viewer: User,
    ) -> InvestmentSettlementListItem:
        package = investment.package
        investor = investment.investor
        inv_amount = Decimal(str(investment.amount or 0)).quantize(Decimal("0.01"))
        pkg_fund = Decimal(str(package.fund_amount or 0))
        expected_roi_pct = float(package.expected_roi or 0.0)
        coop_share_pct = float(package.cooperative_share or 0.0)
        investor_roi_pct = self._net_settlement_percentage(package)
        coop_share_amt = self._coop_share_amount(inv_amount, package)
        interest_amt = self._interest_amount(inv_amount, package)
        amount_to_be_settled = (inv_amount + interest_amt).quantize(Decimal("0.01"))

        tranche_disbursements = [
            d
            for d in (getattr(package, "disbursements", None) or [])
            if d.tranche_number is not None
        ]
        expected_date = package_settlement_date(
            package, disbursements=tranche_disbursements
        )

        farmers_set = {pf.farmer_id for pf in (getattr(package, "package_farmers", None) or [])}
        for s in pkg_settlements:
            farmers_set.add(s.farmer_id)
        farmers_count = len(farmers_set)

        net_roi_rate = Decimal(str(investor_roi_pct)) / Decimal("100")
        verified_settlements: List[Settlement] = []
        has_reportable = False
        has_reviewing = False
        has_rejected = False
        latest_date_settled: Optional[datetime] = None
        verified_principal_total = Decimal("0.00")

        for s in pkg_settlements:
            if s.status in {
                SettlementStatus.ONGOING,
                SettlementStatus.PENDING,
                SettlementStatus.DISBURSED,
                SettlementStatus.REJECTED,
            }:
                has_reportable = True
            if s.status == SettlementStatus.REVIEWING:
                has_reviewing = True
            if s.status == SettlementStatus.REJECTED:
                has_rejected = True
            if s.status == SettlementStatus.SETTLED and s.receipt_verified_by_id is not None:
                verified_settlements.append(s)
                verified_principal_total += Decimal(str(s.amount_settled or 0))
                if s.date_settled and (
                    latest_date_settled is None or s.date_settled > latest_date_settled
                ):
                    latest_date_settled = s.date_settled

        if pkg_fund > 0 and verified_principal_total > 0:
            share_ratio = verified_principal_total / pkg_fund
            owed_p = (inv_amount * share_ratio).quantize(Decimal("0.01"))
            owed_i = (owed_p * net_roi_rate).quantize(Decimal("0.01"))
            total_verified_owed = (owed_p + owed_i).quantize(Decimal("0.01"))
        else:
            total_verified_owed = Decimal("0.00")

        already_paid = paid_total.quantize(Decimal("0.01"))
        if already_paid == Decimal("0.00") and verified_settlements and all(
            s.investors_paid_at is not None for s in verified_settlements
        ):
            already_paid = total_verified_owed
        verified_payable = max(
            total_verified_owed - already_paid, Decimal("0.00")
        ).quantize(Decimal("0.01"))

        cooperative_returned = bool(pkg_settlements) and (
            has_reviewing or bool(verified_settlements)
        )
        cooperative_return_verified = (
            bool(verified_settlements) and not has_reviewing
        )
        investors_paid = (
            already_paid > Decimal("0.00")
            and verified_payable == Decimal("0.00")
            and (
                investment.status == InvestmentStatus.REPAID
                or (
                    bool(pkg_settlements)
                    and len(verified_settlements) == len(pkg_settlements)
                )
            )
        )

        if investors_paid:
            display_status = "PAID_TO_INVESTOR"
        elif verified_payable > Decimal("0.00"):
            display_status = "SETTLED"
        elif has_reviewing:
            display_status = "REVIEWING"
        elif has_rejected:
            display_status = "REJECTED"
        elif expected_date and expected_date < date.today():
            display_status = "OVERDUE"
        else:
            display_status = "ONGOING"

        ref = (
            pkg_settlements[0].reference
            if pkg_settlements
            else (investment.transaction_reference or f"INV-{str(investment.id)[:8].upper()}")
        )
        investor_name = (
            self._get_user_display_name(investor)
            if investor
            else str(investment.investor_id)
        )

        return InvestmentSettlementListItem(
            investment_id=investment.id,
            reference=ref,
            investor_id=investment.investor_id,
            investor_name=investor_name,
            investor_email=getattr(investor, "email", None),
            package=PackageSummarySchema(
                id=package.id,
                title=package.title,
                category=str(getattr(package.category, "value", package.category)),
                package_total_amount=float(package.fund_amount or 0),
            ),
            cooperative_id=package.cooperative_id,
            cooperative_name=self._cooperative_display_name(package),
            farmers_count=farmers_count,
            amount_invested=inv_amount,
            expected_roi_percentage=expected_roi_pct,
            cooperative_share_percentage=coop_share_pct,
            cooperative_share_amount=coop_share_amt,
            investor_roi_percentage=investor_roi_pct,
            interest_amount=interest_amt,
            amount_to_be_settled=amount_to_be_settled,
            verified_payable_amount=verified_payable,
            amount_already_paid_to_investor=already_paid,
            expected_settlement_date=expected_date,
            date_settled=latest_date_settled,
            status=display_status,
            cooperative_returned=cooperative_returned,
            cooperative_return_verified=cooperative_return_verified,
            investors_paid=investors_paid,
            can_report_return=(
                viewer.role == UserRole.COOPERATIVE and has_reportable
            ),
            can_verify_receipt=(
                viewer.role == UserRole.ADMIN and has_reviewing
            ),
            can_pay_investor=(
                viewer.role == UserRole.ADMIN and verified_payable > Decimal("0.00")
            ),
            settlement_ids=[s.id for s in pkg_settlements],
        )

    async def get_investment_settlements(
        self,
        *,
        user: User,
        search: Optional[str] = None,
        status_filter: Optional[str] = None,
        page: int = 1,
        page_size: int = 10,
    ) -> Tuple[List[InvestmentSettlementListItem], int]:
        self._assert_settlement_role(user)
        query = (
            select(Investment)
            .join(Package, Package.id == Investment.package_id)
            .join(User, User.id == Investment.investor_id)
            .options(
                selectinload(Investment.investor),
                selectinload(Investment.package)
                .selectinload(Package.package_farmers)
                .selectinload(PackageFarmer.farmer),
                selectinload(Investment.package).selectinload(Package.disbursements),
                selectinload(Investment.package)
                .selectinload(Package.cooperative)
                .selectinload(User.cooperative_profile),
            )
            .order_by(Investment.created_at.desc())
        )
        if user.role == UserRole.COOPERATIVE:
            query = query.where(Package.cooperative_id == user.id)
        if search and search.strip():
            term = f"%{search.strip()}%"
            query = query.where(
                or_(
                    Package.title.ilike(term),
                    User.first_name.ilike(term),
                    User.last_name.ilike(term),
                    User.email.ilike(term),
                    Investment.transaction_reference.ilike(term),
                )
            )

        investments = (await self.session.execute(query)).scalars().unique().all()
        if not investments:
            return [], 0

        package_ids = list({inv.package_id for inv in investments})
        all_settlements = (
            await self.session.execute(
                select(Settlement)
                .options(
                    selectinload(Settlement.farmer),
                    selectinload(Settlement.disbursement),
                    selectinload(Settlement.package),
                )
                .where(Settlement.package_id.in_(package_ids))
                .order_by(Settlement.created_at.asc())
            )
        ).scalars().unique().all()

        settlements_by_pkg: dict[uuid.UUID, List[Settlement]] = {}
        for s in all_settlements:
            settlements_by_pkg.setdefault(s.package_id, []).append(s)

        paid_totals = await self._load_paid_totals_by_investment(
            [inv.id for inv in investments]
        )

        items = [
            self._build_investment_settlement_item(
                investment=inv,
                pkg_settlements=settlements_by_pkg.get(inv.package_id, []),
                paid_total=paid_totals.get(inv.id, Decimal("0.00")),
                viewer=user,
            )
            for inv in investments
        ]

        if status_filter and status_filter.strip():
            wanted = status_filter.strip().upper()
            items = [item for item in items if item.status.upper() == wanted]

        total = len(items)
        offset = (page - 1) * page_size
        return items[offset : offset + page_size], total

    async def _load_investment_for_settlement(
        self, investment_id: uuid.UUID, user: User
    ) -> Tuple[Investment, List[Settlement]]:
        from fastapi import HTTPException, status

        self._assert_settlement_role(user)
        investment = (
            await self.session.execute(
                select(Investment)
                .options(
                    selectinload(Investment.investor),
                    selectinload(Investment.package)
                    .selectinload(Package.package_farmers)
                    .selectinload(PackageFarmer.farmer),
                    selectinload(Investment.package).selectinload(Package.disbursements),
                    selectinload(Investment.package)
                    .selectinload(Package.investments)
                    .selectinload(Investment.investor),
                    selectinload(Investment.package)
                    .selectinload(Package.cooperative)
                    .selectinload(User.cooperative_profile),
                )
                .where(Investment.id == investment_id)
            )
        ).scalars().first()
        if not investment:
            raise ValueError("Investment settlement record not found.")
        if (
            user.role == UserRole.COOPERATIVE
            and investment.package.cooperative_id != user.id
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You can only access settlements for your own cooperative.",
            )
        pkg_settlements = (
            await self.session.execute(
                select(Settlement)
                .options(
                    selectinload(Settlement.farmer),
                    selectinload(Settlement.disbursement),
                    selectinload(Settlement.package)
                    .selectinload(Package.disbursements),
                    selectinload(Settlement.package)
                    .selectinload(Package.investments)
                    .selectinload(Investment.investor),
                )
                .where(Settlement.package_id == investment.package_id)
                .order_by(Settlement.created_at.asc())
            )
        ).scalars().unique().all()
        return investment, list(pkg_settlements)

    async def get_investment_settlement_detail(
        self, investment_id: uuid.UUID, user: User
    ) -> InvestmentSettlementDetailResponse:
        investment, pkg_settlements = await self._load_investment_for_settlement(
            investment_id, user
        )
        paid_total = await self._investment_already_paid_total(investment.id)
        base = self._build_investment_settlement_item(
            investment=investment,
            pkg_settlements=pkg_settlements,
            paid_total=paid_total,
            viewer=user,
        )
        farmers = self._build_package_farmers_breakdown(
            investment.package, pkg_settlements
        )
        return_notes = [s.return_note for s in pkg_settlements if s.return_note]
        review_notes = [s.review_note for s in pkg_settlements if s.review_note]
        admin_balance = (
            await self._get_admin_wallet_available_balance()
            if user.role == UserRole.ADMIN
            else None
        )
        return InvestmentSettlementDetailResponse(
            **base.model_dump(),
            farmers=farmers,
            return_notes=return_notes,
            review_notes=review_notes,
            admin_wallet_available_balance=admin_balance,
        )

    async def report_investment_return(
        self,
        investment_id: uuid.UUID,
        payload: SettlementReturnReportSchema,
        actor: User,
    ) -> InvestmentSettlementReturnResponse:
        from fastapi import HTTPException, status

        if actor.role != UserRole.COOPERATIVE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only cooperatives can report returned settlement funds.",
            )
        investment, pkg_settlements = await self._load_investment_for_settlement(
            investment_id, actor
        )
        reportable = [
            s
            for s in pkg_settlements
            if s.status
            in {
                SettlementStatus.ONGOING,
                SettlementStatus.PENDING,
                SettlementStatus.DISBURSED,
                SettlementStatus.REJECTED,
            }
        ]
        if not reportable:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="No ongoing or rejected settlements are available to report for this investment.",
            )

        package = investment.package
        now = datetime.now(timezone.utc)
        principal_total = Decimal("0.00")
        coop_retained_total = Decimal("0.00")
        interest_total = Decimal("0.00")
        due_total = Decimal("0.00")

        for s in reportable:
            s.status = SettlementStatus.REVIEWING
            s.return_reported_at = now
            s.returned_by_id = actor.id
            s.return_note = payload.note
            s.review_note = None
            p = Decimal(str(s.amount_settled or 0)).quantize(Decimal("0.01"))
            due = self._amount_due(s)
            principal_total += p
            coop_retained_total += self._coop_share_amount(p, package)
            interest_total += (due - p).quantize(Decimal("0.01"))
            due_total += due

        admin_ids = (
            await self.session.execute(
                select(User.id).where(User.role == UserRole.ADMIN)
            )
        ).scalars().all()
        for admin_id in admin_ids:
            add_notification(
                self.session,
                admin_id,
                "Cooperative reported settlement return",
                (
                    f"{actor.full_name} reported ₦{due_total:,.2f} (cooperative share "
                    f"₦{coop_retained_total:,.2f} removed) returned for '{package.title}'. "
                    f"Verify receipt."
                ),
                "SETTLEMENT_RETURN_REPORTED",
                actor_id=actor.id,
                entity_type="settlement",
                entity_id=reportable[0].id,
                link=f"/settlements/investments/{investment.id}",
            )
        add_audit_log(
            self.session,
            actor=actor,
            action="Cooperative reported settlement return",
            description=(
                f"Reported ₦{due_total:,.2f} (net of ₦{coop_retained_total:,.2f} coop share) "
                f"across {len(reportable)} settlement(s) for '{package.title}'"
            ),
            category="Settlement",
            entity_type="investment",
            entity_id=investment.id,
        )
        await self.session.commit()

        return InvestmentSettlementReturnResponse(
            status="success",
            message=(
                f"Reported return of ₦{due_total:,.2f} (cooperative share of "
                f"₦{coop_retained_total:,.2f} removed). Awaiting admin verification."
            ),
            investment_id=investment.id,
            package_id=package.id,
            package_title=package.title,
            settlements_reported_count=len(reportable),
            principal_returned=principal_total.quantize(Decimal("0.01")),
            cooperative_share_percentage=float(package.cooperative_share or 0.0),
            cooperative_share_retained=coop_retained_total.quantize(Decimal("0.01")),
            investor_roi_percentage=self._net_settlement_percentage(package),
            investor_interest_returned=interest_total.quantize(Decimal("0.01")),
            total_returned_to_admin=due_total.quantize(Decimal("0.01")),
            settlement_ids=[s.id for s in reportable],
        )

    async def review_investment_return_receipt(
        self,
        investment_id: uuid.UUID,
        payload: SettlementReceiptReviewSchema,
        actor: User,
    ) -> InvestmentSettlementReceiptReviewResponse:
        from fastapi import HTTPException, status

        if actor.role != UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only admins can verify settlement receipts.",
            )
        investment, pkg_settlements = await self._load_investment_for_settlement(
            investment_id, actor
        )
        reviewing = [
            s for s in pkg_settlements if s.status == SettlementStatus.REVIEWING
        ]
        if not reviewing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="No cooperative-reported settlements are awaiting receipt verification for this investment.",
            )

        package = investment.package
        now = datetime.now(timezone.utc)
        credited_to_admin = Decimal("0.00")

        for s in reviewing:
            s.review_note = payload.note
            if payload.received:
                s.status = SettlementStatus.SETTLED
                s.date_settled = now
                s.receipt_verified_by_id = actor.id
                s.recorded_by_id = actor.id
                if (
                    s.disbursement
                    and s.disbursement.status == DisbursementStatus.DISBURSED
                ):
                    s.disbursement.status = DisbursementStatus.COMPLETED
                credited_to_admin += self._amount_due(s)
            else:
                s.status = SettlementStatus.REJECTED
                s.date_settled = None
                s.receipt_verified_by_id = None

        if payload.received and payload.pay_investors_now:
            await self._credit_package_investors_single_tx(
                package=package,
                settlements=reviewing,
                admin=actor,
            )

        recipients = {package.cooperative_id}
        recipients.update(inv.investor_id for inv in (package.investments or []))
        recipients.discard(actor.id)
        for recipient_id in recipients:
            add_notification(
                self.session,
                recipient_id,
                "Settlement receipt reviewed",
                (
                    f"Admin {'confirmed receipt' if payload.received else 'could not confirm receipt'} "
                    f"for '{package.title}'."
                ),
                "SETTLEMENT_RECEIPT_REVIEWED",
                actor_id=actor.id,
                entity_type="settlement",
                entity_id=reviewing[0].id,
                link=f"/settlements/investments/{investment.id}",
            )
        add_audit_log(
            self.session,
            actor=actor,
            action=(
                "Settlement receipt verified"
                if payload.received
                else "Settlement receipt rejected"
            ),
            description=(
                f"{'Verified' if payload.received else 'Rejected'} {len(reviewing)} "
                f"settlement(s) totaling ₦{credited_to_admin:,.2f} for '{package.title}'"
            ),
            category="Settlement",
            entity_type="investment",
            entity_id=investment.id,
        )

        await self.session.commit()
        admin_balance = await self._get_admin_wallet_available_balance()

        return InvestmentSettlementReceiptReviewResponse(
            status="success",
            message=(
                f"Verified receipt of ₦{credited_to_admin:,.2f} across {len(reviewing)} settlement(s). "
                f"Admin balance updated to ₦{admin_balance:,.2f}."
                if payload.received
                else "Settlement receipt rejected. Cooperative has been notified."
            ),
            investment_id=investment.id,
            package_id=package.id,
            package_title=package.title,
            receipt_verified=payload.received,
            settlements_reviewed_count=len(reviewing),
            amount_credited_to_admin_wallet=credited_to_admin.quantize(Decimal("0.01")),
            admin_wallet_new_balance=admin_balance,
            investors_paid=bool(payload.received and payload.pay_investors_now),
            settlement_ids=[s.id for s in reviewing],
        )

    async def pay_investor_for_investment(
        self, investment_id: uuid.UUID, admin: User
    ) -> InvestmentInvestorPayoutResponse:
        from fastapi import HTTPException, status

        if admin.role != UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only admins can pay out settled funds to investor wallets.",
            )
        investment, pkg_settlements = await self._load_investment_for_settlement(
            investment_id, admin
        )
        verified_settlements = [
            s
            for s in pkg_settlements
            if s.status == SettlementStatus.SETTLED
            and s.receipt_verified_by_id is not None
        ]
        if not verified_settlements:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cooperative settlement return must be verified by an admin before paying the investor.",
            )

        package = investment.package
        payouts = await self._credit_package_investors_single_tx(
            package=package,
            settlements=verified_settlements,
            admin=admin,
            target_investment_id=investment.id,
        )
        payout = payouts[0]

        await self.session.commit()
        admin_balance = await self._get_admin_wallet_available_balance()

        return InvestmentInvestorPayoutResponse(
            status="success",
            message=(
                f"Moved ₦{payout.total_credited:,.2f} (Principal ₦{payout.principal_amount:,.2f} + "
                f"Interest ₦{payout.interest_amount:,.2f}) to {payout.investor_name}'s wallet."
            ),
            investment_id=investment.id,
            investor_id=investment.investor_id,
            investor_name=payout.investor_name,
            package_id=package.id,
            package_title=package.title,
            settlements_paid_count=len(verified_settlements),
            principal_paid=payout.principal_amount,
            interest_paid=payout.interest_amount,
            total_credited=payout.total_credited,
            investor_new_available_balance=payout.new_available_balance,
            admin_wallet_new_balance=admin_balance,
            transaction_references=[payout.transaction_reference],
        )
