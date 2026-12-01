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
from app.models.package_model import Package, PackageStatus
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
    PackageSummarySchema,
    PackageSettlementSummarySchema,
    InvestorToSettleSchema,
    InvestorSettlementSchema,
    InvestorPayoutItemSchema,
    PackageInvestorPayoutResponse,
    SettlementInvestorPayoutResponse,
    SettlementReturnReportSchema,
    SettlementReceiptReviewSchema,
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
        return max(
            float(package.expected_roi or 0.0)
            - float(package.cooperative_share or 0.0),
            0.0,
        )

    @classmethod
    def _amount_due(cls, settlement: Settlement) -> Decimal:
        net_rate = Decimal(str(cls._net_settlement_percentage(settlement.package)))
        principal = Decimal(str(settlement.amount_settled or 0))
        return (principal * (Decimal("1") + net_rate / Decimal("100"))).quantize(
            Decimal("0.01")
        )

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

    @classmethod
    def _list_item(cls, settlement: Settlement) -> SettlementListItemResponse:
        package = settlement.package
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
            amount_to_be_settled=cls._amount_due(settlement),
            category=str(getattr(package.category, "value", package.category)),
            settlement_due_date=cls._settlement_due_date(settlement),
            date_settled=settlement.date_settled,
            status=cls._display_status(settlement),
            reference=settlement.reference,
            return_reported_at=settlement.return_reported_at,
            receipt_verified=(
                settlement.status == SettlementStatus.SETTLED
                and settlement.receipt_verified_by_id is not None
            ),
            investors_paid=settlement.investors_paid_at is not None,
            investors_paid_at=settlement.investors_paid_at,
        )

    @classmethod
    def _investor_settlements(
        cls, settlement: Settlement
    ) -> list[InvestorSettlementSchema]:
        package = settlement.package
        package_amount = Decimal(str(package.fund_amount or 0))
        if package_amount <= 0:
            return []
        farmer_share = Decimal(str(settlement.amount_settled or 0)) / package_amount
        net_multiplier = Decimal("1") + Decimal(
            str(cls._net_settlement_percentage(package))
        ) / Decimal("100")
        investors = []
        include_repaid = settlement.status == SettlementStatus.SETTLED
        for investment in package.investments:
            if not include_repaid and investment.status == InvestmentStatus.REPAID:
                continue
            amount_due = (
                Decimal(str(investment.amount or 0)) * farmer_share * net_multiplier
            ).quantize(Decimal("0.01"))
            investor = investment.investor
            name = f"{investor.first_name or ''} {investor.last_name or ''}".strip()
            investors.append(
                InvestorSettlementSchema(
                    investor_id=investment.investor_id,
                    investor_name=name or investor.email,
                    amount_to_be_settled=amount_due,
                )
            )
        return investors

    @staticmethod
    def _package_settlement_summary(package: Package) -> dict:
        pending_investments = [
            investment
            for investment in package.investments
            if investment.status != InvestmentStatus.REPAID
        ]
        expected_roi_pct = float(package.expected_roi or 0.0)
        cooperative_share_pct = float(package.cooperative_share or 0.0)
        investor_roi_pct = max(expected_roi_pct - cooperative_share_pct, 0.0)
        expected_return_amount = sum(
            float(investment.amount or 0.0) * investor_roi_pct / 100
            for investment in pending_investments
        )
        expected_settlement_amount = sum(
            float(investment.amount or 0.0) * (1 + investor_roi_pct / 100)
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

    @staticmethod
    def _package_investors_to_settle(package: Package) -> list[InvestorToSettleSchema]:
        expected_roi_pct = float(package.expected_roi or 0.0)
        cooperative_share_pct = float(package.cooperative_share or 0.0)
        investor_roi_pct = max(expected_roi_pct - cooperative_share_pct, 0.0)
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
                        amount * (1 + investor_roi_pct / 100), 2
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
                selectinload(Settlement.disbursement),
            )
        )
        if user.role == UserRole.COOPERATIVE:
            query = query.where(Package.cooperative_id == user.id)
        return query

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
        pending_count = len(pending)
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
        total_count = len(settlements)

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

        if status in {
            SettlementStatus.ONGOING,
            SettlementStatus.PENDING,
            SettlementStatus.OVERDUE,
        }:
            query = query.where(
                Settlement.status.in_(
                    [SettlementStatus.ONGOING, SettlementStatus.PENDING, SettlementStatus.DISBURSED]
                )
            )
            all_rows = (await self.session.execute(
                query.order_by(Settlement.created_at.desc())
            )).scalars().unique().all()
            desired_status = (
                SettlementStatus.ONGOING
                if status == SettlementStatus.PENDING
                else status
            )
            matched_rows = [
                row
                for row in all_rows
                if self._display_status(row) == desired_status
            ]
            total = len(matched_rows)
            offset = (page - 1) * page_size
            return [
                self._list_item(row)
                for row in matched_rows[offset : offset + page_size]
            ], total
        elif status:
            query = query.where(Settlement.status == status)

        # Count total matches without eager-load options.
        count_stmt = select(func.count()).select_from(query.order_by(None).subquery())
        total = (await self.session.execute(count_stmt)).scalar_one()

        # Paginate results
        offset = (page - 1) * page_size
        query = query.order_by(Settlement.created_at.desc()).offset(
            offset).limit(page_size)

        result = await self.session.execute(query)
        settlements = result.scalars().unique().all()
        return [self._list_item(row) for row in settlements], total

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
        amount_due = self._amount_due(settlement)
        return_amount = (amount_due - Decimal(str(settlement.amount_settled))).quantize(
            Decimal("0.01")
        )
        package_summary = PackageSummarySchema(
            id=package.id,
            title=package.title,
            category=str(getattr(package.category, "value", package.category)),
            package_total_amount=float(package.fund_amount or 0),
        )

        return SettlementDetailResponse(
            id=settlement.id,
            farmer={
                "id": settlement.farmer.id,
                "full_name": settlement.farmer.full_name,
                "farmer_code": settlement.farmer.farmer_code,
                "avatar_url": settlement.farmer.photo,
            },
            package=package_summary,
            amount_to_be_settled=amount_due,
            settlement_percentage=net_percentage,
            return_amount=return_amount,
            settlement_due_date=self._settlement_due_date(settlement),
            date_settled=settlement.date_settled,
            status=self._display_status(settlement),
            reference=settlement.reference,
            transaction_reference=settlement.reference,
            investors=self._investor_settlements(settlement),
            return_reported_at=settlement.return_reported_at,
            return_note=settlement.return_note,
            returned_by_name=(
                self._get_user_display_name(settlement.returned_by)
                if settlement.returned_by
                else None
            ),
            review_note=settlement.review_note,
            receipt_verified=(
                settlement.status == SettlementStatus.SETTLED
                and settlement.receipt_verified_by_id is not None
            ),
            receipt_verified_by_name=(
                self._get_user_display_name(settlement.receipt_verified_by)
                if settlement.receipt_verified_by
                else None
            ),
            investors_paid=settlement.investors_paid_at is not None,
            investors_paid_at=settlement.investors_paid_at,
            investors_paid_by_name=(
                self._get_user_display_name(settlement.investors_paid_by)
                if settlement.investors_paid_by
                else None
            ),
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
        if settlement.status == SettlementStatus.SETTLED:
            from fastapi import HTTPException, status

            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This settlement is already settled.")
        if settlement.status == SettlementStatus.REVIEWING:
            from fastapi import HTTPException, status

            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This return is already awaiting admin verification.")

        settlement.status = SettlementStatus.REVIEWING
        settlement.return_reported_at = datetime.now(timezone.utc)
        settlement.returned_by_id = actor.id
        settlement.return_note = payload.note
        settlement.review_note = None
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
        if settlement.status != SettlementStatus.REVIEWING:
            from fastapi import HTTPException, status

            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This settlement has not been reported for receipt verification.")

        settlement.review_note = payload.note
        if payload.received:
            settlement.status = SettlementStatus.SETTLED
            settlement.date_settled = datetime.now(timezone.utc)
            settlement.receipt_verified_by_id = actor.id
            settlement.recorded_by_id = actor.id

            # Mark the linked disbursement as COMPLETED once its repayment is verified.
            if settlement.disbursement and settlement.disbursement.status == DisbursementStatus.DISBURSED:
                settlement.disbursement.status = DisbursementStatus.COMPLETED

            if payload.pay_investors_now:
                await self._credit_investors_for_settlement(settlement, actor)
        else:
            settlement.status = SettlementStatus.REJECTED
            settlement.date_settled = None
            settlement.receipt_verified_by_id = None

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
        count_stmt = select(func.count()).select_from(query.order_by(None).subquery())
        total = int((await self.session.execute(count_stmt)).scalar_one())
        offset = (page - 1) * page_size
        rows = (
            await self.session.execute(
                query.order_by(Settlement.date_settled.desc())
                .offset(offset)
                .limit(page_size)
            )
        ).scalars().unique().all()
        return [self._list_item(row) for row in rows], total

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

        payouts = await self._credit_investors_for_settlement(settlement, admin)
        await self.session.commit()
        await self.session.refresh(settlement)

        total_principal = sum((p.principal_amount for p in payouts), Decimal("0.00"))
        total_interest = sum((p.interest_amount for p in payouts), Decimal("0.00"))
        total_paid = sum((p.total_credited for p in payouts), Decimal("0.00"))

        return SettlementInvestorPayoutResponse(
            status="success",
            message=(
                f"Credited ₦{total_paid:,.2f} (including ₦{total_interest:,.2f} interest) "
                f"to {len(payouts)} investor wallet(s) as settled funds."
            ),
            settlement_id=settlement.id,
            package_id=settlement.package_id,
            package_title=settlement.package.title,
            total_principal_paid=total_principal,
            total_interest_paid=total_interest,
            total_paid_to_investors=total_paid,
            investors_paid_count=len(payouts),
            investors_paid_at=settlement.investors_paid_at,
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

        all_payouts: List[InvestorPayoutItemSchema] = []
        package_title = settlements[0].package.title
        for settlement in settlements:
            payouts = await self._credit_investors_for_settlement(settlement, admin)
            all_payouts.extend(payouts)

        await self.session.commit()

        total_principal = sum((p.principal_amount for p in all_payouts), Decimal("0.00"))
        total_interest = sum((p.interest_amount for p in all_payouts), Decimal("0.00"))
        total_paid = sum((p.total_credited for p in all_payouts), Decimal("0.00"))

        return PackageInvestorPayoutResponse(
            status="success",
            message=(
                f"Credited ₦{total_paid:,.2f} across {len(settlements)} verified settlement(s) "
                f"to investor wallets as settled funds."
            ),
            package_id=package_id,
            package_title=package_title,
            settlements_paid_count=len(settlements),
            total_principal_paid=total_principal,
            total_interest_paid=total_interest,
            total_paid_to_investors=total_paid,
            payouts=all_payouts,
        )
