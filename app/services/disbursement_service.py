import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional, List, Tuple
from fastapi import HTTPException, UploadFile, status as http_status
from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.disbursement_model import (
    Disbursement,
    DisbursementMilestone,
    DisbursementStatus,
    MilestoneStatus,
)
from app.models.settlement_model import Settlement, SettlementStatus
from app.models.farmer_model import Farmer
from app.models.package_model import Package, PackageFarmer, PackageReviewStatus
from app.models.cooperative_investment_model import Investment
from app.models.user_model import User, UserRole
from app.models.wallet_model import Transaction, TransactionStatus, TransactionType, Wallet
from app.schemas.disbursement_schema import (
    AdminDisbursementWalletOverview,
    AdminMilestonePayoutPreview,
    AdminWalletTransactionRead,
    CooperativePayoutDetails,
    DisbursementFarmerSummaryItem,
    DisbursementMetricsResponse,
    DisbursementDetailResponse,
    DisbursementListItemResponse,
    DisbursementRequestResponse,
    DisbursementRequestSchema,
    DisbursementTrancheSchema,
    DisbursementTransactionItem,
    FarmerSummarySchema,
    MilestoneDisburseResponse,
    MilestoneEvidenceItem,
    MilestoneRead,
    MilestoneReviewSchema,
    PackageSummarySchema,
    DisbursementStatusUpdateSchema,
)
from app.utils.cloudinary import upload_kyc_document
from app.utils.funding_plan import build_funding_plan, calculate_funding_progress
from app.utils.paystack import execute_paystack_payout, resolve_bank_code
from app.services.notification_service import add_notification
from app.services.audit_log_service import add_audit_log


MAX_MILESTONE_EVIDENCE_SIZE = 5 * 1024 * 1024
ALLOWED_MILESTONE_EVIDENCE_TYPES = {
    "application/pdf",
    "image/jpeg",
    "image/png",
    "image/webp",
}


def _calculate_growth_pct(current: float, previous: float) -> float:
    if previous > 0:
        return round(((current - previous) / previous) * 100.0, 2)
    if current > 0:
        return 100.0
    return 0.0


def _get_user_display_name(user: Optional[User]) -> str:
    if not user:
        return "System Automated"

    first = getattr(user, "first_name", "") or ""
    last = getattr(user, "last_name", "") or ""
    full_name = f"{first} {last}".strip()

    return full_name if full_name else getattr(user, "email", "Admin User")


def _get_cooperative_display_name(user: Optional[User]) -> Optional[str]:
    if not user:
        return None
    profile = getattr(user, "cooperative_profile", None)
    if profile and getattr(profile, "cooperative_name", None):
        return profile.cooperative_name
    return _get_user_display_name(user)


class DisbursementService:
    def __init__(self, session: AsyncSession):
        self.session = session

    @staticmethod
    def _package_funding_progress(package: Package) -> dict:
        released_statuses = {
            DisbursementStatus.DISBURSED,
            DisbursementStatus.COMPLETED,
        }
        released_disbursements = [
            disbursement
            for disbursement in package.disbursements
            if disbursement.tranche_number is not None
            and disbursement.status in released_statuses
        ]
        total_released = sum(
            float(disbursement.amount or 0) for disbursement in released_disbursements
        )
        return calculate_funding_progress(
            float(package.fund_amount or 0),
            total_released,
            [
                {
                    "amount": disbursement.amount,
                    "released_at": disbursement.disbursement_date,
                }
                for disbursement in released_disbursements
            ],
            category=package.category,
        )

    @staticmethod
    def _next_unreleased_tranche(progress: dict) -> Optional[Tuple[int, dict]]:
        for index, tranche in enumerate(progress["tranches"], start=1):
            if not tranche["passed"]:
                return index, tranche
        return None

    @staticmethod
    def _allocate_tranche_across_farmers(
        package: Package, tranche_amount: float
    ) -> List[Tuple[uuid.UUID, float]]:
        assignments = list(package.package_farmers or [])
        if not assignments:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail="This package has no assigned farmers to disburse funds to.",
            )
        total_allocated = sum(float(pf.allocated_amount or 0.0) for pf in assignments)
        allocations: List[Tuple[uuid.UUID, float]] = []
        running_total = 0.0
        for idx, pf in enumerate(assignments):
            if idx == len(assignments) - 1:
                share = round(tranche_amount - running_total, 2)
            elif total_allocated > 0:
                share = round(
                    tranche_amount * (float(pf.allocated_amount or 0.0) / total_allocated),
                    2,
                )
            else:
                share = round(tranche_amount / len(assignments), 2)
            running_total = round(running_total + share, 2)
            allocations.append((pf.farmer_id, share))
        return allocations

    @staticmethod
    def _current_tranche_disbursed_amount(progress: dict) -> float:
        current_tranche = next(
            (tranche for tranche in progress["tranches"] if tranche["is_current"]),
            None,
        )
        return float(current_tranche["released_amount"]) if current_tranche else 0.0

    @staticmethod
    def _most_recent_disbursement_date(package: Package, fallback: datetime) -> datetime:
        released_statuses = {
            DisbursementStatus.DISBURSED,
            DisbursementStatus.COMPLETED,
        }
        dates = [
            disbursement.disbursement_date
            for disbursement in package.disbursements
            if disbursement.status in released_statuses
            and disbursement.disbursement_date is not None
        ]
        return max(dates) if dates else fallback

    async def _load_package_for_tranche_ops(self, package_id: uuid.UUID) -> Package:
        query = (
            select(Package)
            .options(
                selectinload(Package.disbursements),
                selectinload(Package.package_farmers),
                selectinload(Package.cooperative).selectinload(User.cooperative_profile),
            )
            .where(Package.id == package_id)
            .execution_options(populate_existing=True)
        )
        package = (await self.session.execute(query)).scalars().first()
        if not package:
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail="Package not found.",
            )
        return package

    async def _load_milestone(self, milestone_id: uuid.UUID) -> DisbursementMilestone:
        query = (
            select(DisbursementMilestone)
            .options(
                selectinload(DisbursementMilestone.package).selectinload(
                    Package.disbursements
                ),
                selectinload(DisbursementMilestone.package).selectinload(
                    Package.package_farmers
                ),
                selectinload(DisbursementMilestone.cooperative).selectinload(
                    User.cooperative_profile
                ),
                selectinload(DisbursementMilestone.submitted_by),
                selectinload(DisbursementMilestone.reviewed_by),
                selectinload(DisbursementMilestone.disbursements),
            )
            .where(DisbursementMilestone.id == milestone_id)
            .execution_options(populate_existing=True)
        )
        milestone = (await self.session.execute(query)).scalars().first()
        if not milestone:
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail="Disbursement milestone not found.",
            )
        return milestone

    async def _upload_milestone_evidence(
        self, package_id: uuid.UUID, files: Optional[List[UploadFile]]
    ) -> list[dict]:
        uploaded: list[dict] = []
        for file in files or []:
            if not file or not file.filename:
                continue
            if file.content_type not in ALLOWED_MILESTONE_EVIDENCE_TYPES:
                raise HTTPException(
                    status_code=http_status.HTTP_400_BAD_REQUEST,
                    detail="Evidence files must be PDF, JPEG, PNG, or WEBP.",
                )
            content = await file.read()
            if len(content) > MAX_MILESTONE_EVIDENCE_SIZE:
                raise HTTPException(
                    status_code=http_status.HTTP_400_BAD_REQUEST,
                    detail="Each evidence file must be 5MB or smaller.",
                )
            await file.seek(0)
            result = await upload_kyc_document(
                file, folder_path=f"milestones/{package_id}"
            )
            uploaded.append(
                {
                    "filename": file.filename,
                    "url": result.get("secure_url") or "",
                    "public_id": result.get("public_id"),
                    "content_type": file.content_type,
                }
            )
        return uploaded

    async def _ensure_settlement_for_disbursement(
        self, disbursement: Disbursement, recorded_by_id: Optional[uuid.UUID]
    ) -> None:
        settlement_stmt = select(Settlement).where(
            Settlement.disbursement_id == disbursement.id
        )
        existing = (await self.session.execute(settlement_stmt)).scalars().first()
        if not existing:
            self.session.add(
                Settlement(
                    farmer_id=disbursement.farmer_id,
                    package_id=disbursement.package_id,
                    disbursement_id=disbursement.id,
                    recorded_by_id=recorded_by_id,
                    amount_settled=Decimal(str(disbursement.amount)),
                    reference=f"STL-{uuid.uuid4().hex[:10].upper()}",
                    status=SettlementStatus.ONGOING,
                    date_settled=None,
                )
            )

    async def _notify_package_stakeholders_disbursement(
        self,
        package_id: uuid.UUID,
        package_title: str,
        cooperative_id: uuid.UUID,
        actor_id: uuid.UUID,
        title: str,
        message: str,
        entity_id: uuid.UUID,
        include_admins: bool = False,
    ) -> None:
        investor_ids = (
            await self.session.execute(
                select(Investment.investor_id)
                .where(Investment.package_id == package_id)
                .distinct()
            )
        ).scalars().all()
        recipients = set(investor_ids)
        recipients.add(cooperative_id)
        if include_admins:
            admin_ids = (
                await self.session.execute(
                    select(User.id).where(User.role == UserRole.ADMIN)
                )
            ).scalars().all()
            recipients.update(admin_ids)
        recipients.discard(actor_id)
        for recipient_id in recipients:
            add_notification(
                self.session,
                recipient_id,
                title,
                message,
                "DISBURSEMENT_STATUS",
                actor_id=actor_id,
                entity_type="disbursement",
                entity_id=entity_id,
                link=f"/disbursements/{entity_id}",
            )

    @staticmethod
    def _build_payout_details(
        cooperative: Optional[User],
        *,
        tranche_number: int,
        tranche_name: str,
        tranche_amount: float,
        is_approved: bool,
        is_disbursed: bool,
    ) -> CooperativePayoutDetails:
        profile = getattr(cooperative, "cooperative_profile", None) if cooperative else None
        account_number = getattr(profile, "account_number", None) if profile else None
        bank_name = getattr(profile, "bank_name", None) if profile else None
        account_name = getattr(profile, "account_name", None) if profile else None
        bank_code = resolve_bank_code(bank_name)
        ready = bool(
            is_approved
            and not is_disbursed
            and account_number
            and bank_name
            # and bank_code  # Bypassed during mock transfers for personal Paystack account
            and tranche_amount > 0
        )
        return CooperativePayoutDetails(
            cooperative_name=_get_cooperative_display_name(cooperative),
            account_number=account_number,
            bank_name=bank_name,
            bank_code=bank_code,
            account_name=account_name,
            tranche_number=tranche_number,
            tranche_name=tranche_name,
            tranche_amount=round(float(tranche_amount), 2),
            ready_for_payout=ready,
        )

    @staticmethod
    def _resolve_payout_account_or_raise(
        cooperative: Optional[User], bank_code_override: Optional[str] = None
    ) -> dict[str, str]:
        profile = getattr(cooperative, "cooperative_profile", None) if cooperative else None
        account_number = (getattr(profile, "account_number", None) or "").strip()
        bank_name = (getattr(profile, "bank_name", None) or "").strip()
        account_name = (getattr(profile, "account_name", None) or "").strip()
        if not account_number or not bank_name:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Cooperative onboarding bank details are incomplete. "
                    "Account number and bank name are required for disbursement."
                ),
            )
        bank_code = (bank_code_override or "").strip() or resolve_bank_code(bank_name)
        # NOTE: Strict Paystack bank_code check bypassed while using mock transfers on a personal Paystack account.
        # Uncomment below when re-enabling live Paystack payouts:
        # if not bank_code:
        #     raise HTTPException(
        #         status_code=http_status.HTTP_400_BAD_REQUEST,
        #         detail=(
        #             f"Could not resolve Paystack bank code for cooperative bank "
        #             f"'{bank_name}'. Provide a valid bank_code."
        #         ),
        #     )
        return {
            "account_number": account_number,
            "bank_name": bank_name,
            "bank_code": bank_code or "MOCK",
            "account_name": account_name or _get_cooperative_display_name(cooperative) or "Cooperative",
        }

    @staticmethod
    def _mock_disbursement_transfer(
        *,
        account_number: str,
        bank_code: str,
        account_name: str,
    ) -> dict[str, str]:
        """Mock transfer used for Tranche 1 & Admin milestone disbursements (bypasses Paystack resolve_account_number & transfer APIs)."""
        mock_reference = f"TRF_MOCK_{uuid.uuid4().hex[:10].upper()}"
        return {
            "verified_account_name": account_name or account_number,
            "recipient_code": f"RCP_MOCK_{account_number}_{bank_code}",
            "transfer_code": mock_reference,
            "reference": mock_reference,
            "status": "success",
        }

    async def _get_wallet_balances(self) -> dict[str, float]:
        total_funded = float(
            (
                await self.session.execute(
                    select(func.coalesce(func.sum(Investment.amount), 0.0))
                )
            ).scalar_one()
        )
        total_disbursed = float(
            (
                await self.session.execute(
                    select(func.coalesce(func.sum(Disbursement.amount), 0.0)).where(
                        Disbursement.tranche_number.is_not(None),
                        Disbursement.status.in_(
                            (DisbursementStatus.DISBURSED, DisbursementStatus.COMPLETED)
                        ),
                    )
                )
            ).scalar_one()
        )
        pending_disbursements = float(
            (
                await self.session.execute(
                    select(func.coalesce(func.sum(Disbursement.amount), 0.0)).where(
                        Disbursement.tranche_number.is_not(None),
                        Disbursement.status.in_(
                            (DisbursementStatus.PENDING, DisbursementStatus.REVIEWING)
                        ),
                    )
                )
            ).scalar_one()
        )
        verified_settlements = (
            await self.session.execute(
                select(Settlement)
                .options(selectinload(Settlement.package))
                .where(
                    Settlement.status == SettlementStatus.SETTLED,
                    Settlement.receipt_verified_by_id.is_not(None),
                )
            )
        ).scalars().all()
        total_settlements_received = 0.0
        for stl in verified_settlements:
            pkg = stl.package
            gross_roi = max(float(getattr(pkg, "expected_roi", 0.0) or 0.0), 0.0)
            coop_share = min(
                max(float(getattr(pkg, "cooperative_share", 0.0) or 0.0), 0.0),
                100.0,
            )
            net_roi = gross_roi * (1.0 - coop_share / 100.0)
            principal = float(stl.amount_settled or 0.0)
            total_settlements_received += round(principal * (1.0 + net_roi / 100.0), 2)

        total_paid_to_investors = float(
            (
                await self.session.execute(
                    select(func.coalesce(func.sum(Transaction.amount), 0.0)).where(
                        Transaction.type == TransactionType.RETURN,
                        Transaction.status == TransactionStatus.COMPLETED,
                        Transaction.reference.like("STL-PAY-%"),
                    )
                )
            ).scalar_one()
        )

        # Keep investment principal and settlement cash as separate pools. An
        # unmatched/legacy investor payout must not consume principal funded for
        # package disbursements; investor payouts are funded by verified
        # cooperative settlements. Flooring each pool independently also keeps
        # the wallet consistent with the investment and settlement ledger.
        available_investment_funds = max(total_funded - total_disbursed, 0.0)
        available_settlement_funds = max(
            total_settlements_received - total_paid_to_investors, 0.0
        )
        available_balance = round(
            available_investment_funds + available_settlement_funds, 2
        )
        return {
            "total_funded": round(total_funded, 2),
            "total_disbursed": round(total_disbursed, 2),
            "total_settlements_received": round(total_settlements_received, 2),
            "total_paid_to_investors": round(total_paid_to_investors, 2),
            "pending_disbursements": round(pending_disbursements, 2),
            "available_balance": available_balance,
        }

    async def _get_package_funded_balance(self, package_id: uuid.UUID) -> float:
        pkg_invested = float(
            (
                await self.session.execute(
                    select(func.coalesce(func.sum(Investment.amount), 0.0)).where(
                        Investment.package_id == package_id
                    )
                )
            ).scalar_one()
        )
        pkg_disbursed = float(
            (
                await self.session.execute(
                    select(func.coalesce(func.sum(Disbursement.amount), 0.0)).where(
                        Disbursement.package_id == package_id,
                        Disbursement.tranche_number.is_not(None),
                        Disbursement.status.in_(
                            (DisbursementStatus.DISBURSED, DisbursementStatus.COMPLETED)
                        ),
                    )
                )
            ).scalar_one()
        )
        return round(max(pkg_invested - pkg_disbursed, 0.0), 2)

    @staticmethod
    def _is_milestone_fully_disbursed(milestone: DisbursementMilestone) -> bool:
        has_unreleased_rows = any(
            d.status in {DisbursementStatus.PENDING, DisbursementStatus.REVIEWING}
            for d in (getattr(milestone, "disbursements", None) or [])
        )
        return milestone.disbursed_at is not None and not has_unreleased_rows

    @staticmethod
    def _milestone_unreleased_amount(milestone: DisbursementMilestone) -> float:
        unreleased = [
            d
            for d in (getattr(milestone, "disbursements", None) or [])
            if d.status in {DisbursementStatus.PENDING, DisbursementStatus.REVIEWING}
        ]
        if unreleased:
            return round(sum(float(d.amount or 0.0) for d in unreleased), 2)
        return round(float(milestone.tranche_amount or 0.0), 2)

    async def get_admin_wallet_overview(self) -> AdminDisbursementWalletOverview:
        balances = await self._get_wallet_balances()
        approved_milestones = (
            await self.session.execute(
                select(DisbursementMilestone)
                .options(selectinload(DisbursementMilestone.disbursements))
                .where(DisbursementMilestone.status == MilestoneStatus.APPROVED)
            )
        ).scalars().unique().all()
        ready_milestones = [
            m for m in approved_milestones if not self._is_milestone_fully_disbursed(m)
        ]
        ready_count = len(ready_milestones)
        ready_amount = round(
            sum(self._milestone_unreleased_amount(m) for m in ready_milestones), 2
        )
        pending_ms_count = int(
            (
                await self.session.execute(
                    select(func.count(DisbursementMilestone.id)).where(
                        DisbursementMilestone.status == MilestoneStatus.PENDING
                    )
                )
            ).scalar_one()
        )
        return AdminDisbursementWalletOverview(
            available_balance=balances["available_balance"],
            total_funded=balances["total_funded"],
            total_disbursed=balances["total_disbursed"],
            total_settlements_received=balances["total_settlements_received"],
            total_paid_to_investors=balances["total_paid_to_investors"],
            pending_disbursements=balances["pending_disbursements"],
            approved_milestones_ready_count=ready_count,
            approved_milestones_ready_amount=ready_amount,
            pending_milestones_count=pending_ms_count,
        )

    async def get_admin_wallet_transactions(
        self,
        *,
        tx_type: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
    ) -> List[AdminWalletTransactionRead]:
        tx_filter = (tx_type or "").strip().lower()
        entries: List[AdminWalletTransactionRead] = []

        if not tx_filter or tx_filter == "investment":
            investments = (
                await self.session.execute(
                    select(Investment)
                    .options(
                        selectinload(Investment.investor),
                        selectinload(Investment.package),
                    )
                    .order_by(Investment.created_at.desc())
                )
            ).scalars().all()
            for inv in investments:
                pkg = inv.package
                entries.append(
                    AdminWalletTransactionRead(
                        id=inv.id,
                        reference=inv.transaction_reference or f"INV-{str(inv.id)[:8].upper()}",
                        amount=round(float(inv.amount or 0.0), 2),
                        direction="credit",
                        type="Investment",
                        status=str(getattr(inv.status, "value", inv.status)).title(),
                        description=(
                            f"Investor funding for '{pkg.title if pkg else 'Package'}'"
                        ),
                        package_id=inv.package_id,
                        package_title=pkg.title if pkg else "Package",
                        counterparty_name=_get_user_display_name(inv.investor),
                        created_at=inv.created_at,
                    )
                )

        if not tx_filter or tx_filter == "disbursement":
            disbursements = (
                await self.session.execute(
                    select(Disbursement)
                    .options(
                        selectinload(Disbursement.package),
                        selectinload(Disbursement.cooperative).selectinload(
                            User.cooperative_profile
                        ),
                    )
                    .where(
                        Disbursement.tranche_number.is_not(None),
                        Disbursement.status.in_(
                            (
                                DisbursementStatus.DISBURSED,
                                DisbursementStatus.COMPLETED,
                                DisbursementStatus.FAILED,
                            )
                        ),
                    )
                    .order_by(Disbursement.disbursement_date.desc())
                )
            ).scalars().all()
            disb_groups: dict[tuple, list[Disbursement]] = {}
            for disb in disbursements:
                key = (disb.package_id, disb.tranche_number or 0)
                disb_groups.setdefault(key, []).append(disb)
            for _key, group_rows in disb_groups.items():
                rep = group_rows[0]
                pkg = rep.package
                profile = (
                    getattr(rep.cooperative, "cooperative_profile", None)
                    if rep.cooperative
                    else None
                )
                coop_name = _get_cooperative_display_name(rep.cooperative) or "Cooperative"
                acct_num = getattr(profile, "account_number", None) if profile else None
                bank_name = getattr(profile, "bank_name", None) if profile else None
                tranche_label = rep.tranche_name or "Tranche disbursement"
                group_total = round(sum(float(r.amount or 0.0) for r in group_rows), 2)
                base_ref = (rep.transaction_reference or "").rsplit("-", 1)[0] if len(group_rows) > 1 and "-" in (rep.transaction_reference or "") else rep.transaction_reference
                entries.append(
                    AdminWalletTransactionRead(
                        id=rep.id,
                        reference=base_ref,
                        amount=group_total,
                        direction="debit",
                        type="Disbursement",
                        status=str(getattr(rep.status, "value", rep.status)).title(),
                        description=(
                            f"{tranche_label} payout to {coop_name}"
                            + (f" ({acct_num})" if acct_num else "")
                        ),
                        package_id=rep.package_id,
                        package_title=pkg.title if pkg else "Package",
                        counterparty_name=coop_name,
                        account_number=acct_num,
                        bank_name=bank_name,
                        tranche_name=rep.tranche_name,
                        created_at=rep.disbursement_date or rep.created_at,
                    )
                )

        if not tx_filter or tx_filter in {"settlement_return", "settlement"}:
            verified_stls = (
                await self.session.execute(
                    select(Settlement)
                    .options(
                        selectinload(Settlement.package)
                        .selectinload(Package.cooperative)
                        .selectinload(User.cooperative_profile),
                    )
                    .where(
                        Settlement.status == SettlementStatus.SETTLED,
                        Settlement.receipt_verified_by_id.is_not(None),
                    )
                    .order_by(Settlement.date_settled.desc())
                )
            ).scalars().all()
            stl_groups: dict[tuple, list[Settlement]] = {}
            for stl in verified_stls:
                ts = stl.date_settled or stl.updated_at or stl.created_at
                bucket = ts.strftime("%Y-%m-%d %H:%M") if ts else ""
                stl_groups.setdefault((stl.package_id, bucket), []).append(stl)
            for _key, group_rows in stl_groups.items():
                rep = group_rows[0]
                pkg = rep.package
                coop = getattr(pkg, "cooperative", None) if pkg else None
                coop_name = _get_cooperative_display_name(coop) or "Cooperative"
                gross_roi = max(float(getattr(pkg, "expected_roi", 0.0) or 0.0), 0.0)
                coop_share = min(
                    max(float(getattr(pkg, "cooperative_share", 0.0) or 0.0), 0.0),
                    100.0,
                )
                net_roi = gross_roi * (1.0 - coop_share / 100.0)
                principal = sum(float(r.amount_settled or 0.0) for r in group_rows)
                net_amount = round(principal * (1.0 + net_roi / 100.0), 2)
                entries.append(
                    AdminWalletTransactionRead(
                        id=rep.id,
                        reference=rep.reference,
                        amount=net_amount,
                        direction="credit",
                        type="Settlement Return",
                        status="Verified",
                        description=(
                            f"Verified cooperative return (net of cooperative share) for "
                            f"'{pkg.title if pkg else 'Package'}'"
                        ),
                        package_id=rep.package_id,
                        package_title=pkg.title if pkg else "Package",
                        counterparty_name=coop_name,
                        created_at=rep.date_settled or rep.updated_at or rep.created_at,
                    )
                )

        if not tx_filter or tx_filter in {"investor_payout", "payout"}:
            payout_rows = (
                await self.session.execute(
                    select(Transaction, Wallet, User)
                    .join(Wallet, Wallet.id == Transaction.wallet_id)
                    .join(User, User.id == Wallet.user_id)
                    .where(
                        Transaction.type == TransactionType.RETURN,
                        Transaction.status == TransactionStatus.COMPLETED,
                        Transaction.reference.like("STL-PAY-%"),
                    )
                    .order_by(Transaction.created_at.desc())
                )
            ).unique().all()
            # Map short settlement/investment prefix -> package_id/title for clean ledger display
            all_stls = (
                await self.session.execute(
                    select(Settlement).options(selectinload(Settlement.package))
                )
            ).scalars().all()
            stl_by_prefix = {str(s.id)[:6].upper(): s for s in all_stls}
            all_invs = (
                await self.session.execute(
                    select(Investment).options(selectinload(Investment.package))
                )
            ).scalars().all()
            inv_by_prefix = {str(i.id)[:8].upper(): i for i in all_invs}
            for tx, _wallet, investor_user in payout_rows:
                parts = (tx.reference or "").split("-")
                pkg = None
                pkg_id = uuid.UUID(int=0)
                if len(parts) >= 4 and parts[2] == "INV":
                    matched_inv = inv_by_prefix.get(parts[3])
                    if matched_inv:
                        pkg = matched_inv.package
                        pkg_id = matched_inv.package_id
                elif len(parts) >= 3:
                    matched_stl = stl_by_prefix.get(parts[2])
                    if matched_stl:
                        pkg = matched_stl.package
                        pkg_id = matched_stl.package_id
                entries.append(
                    AdminWalletTransactionRead(
                        id=tx.id,
                        reference=tx.reference,
                        amount=round(float(tx.amount or 0.0), 2),
                        direction="debit",
                        type="Investor Payout",
                        status="Completed",
                        description=tx.description,
                        package_id=pkg_id,
                        package_title=pkg.title if pkg else "Package",
                        counterparty_name=_get_user_display_name(investor_user),
                        created_at=tx.created_at,
                    )
                )

        def _sort_key(item: AdminWalletTransactionRead) -> float:
            dt = item.created_at
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()

        entries.sort(key=_sort_key, reverse=True)
        return entries[offset : offset + limit]

    async def get_milestone_payout_preview(
        self, milestone_id: uuid.UUID
    ) -> AdminMilestonePayoutPreview:
        milestone = await self._load_milestone(milestone_id)
        is_approved = milestone.status == MilestoneStatus.APPROVED
        is_disbursed = self._is_milestone_fully_disbursed(milestone)
        payable_amount = (
            float(milestone.tranche_amount)
            if is_disbursed
            else self._milestone_unreleased_amount(milestone)
        )
        payout_details = self._build_payout_details(
            milestone.cooperative,
            tranche_number=milestone.tranche_number,
            tranche_name=milestone.tranche_name,
            tranche_amount=payable_amount,
            is_approved=is_approved,
            is_disbursed=is_disbursed,
        )
        balances = await self._get_wallet_balances()
        pkg_balance = await self._get_package_funded_balance(milestone.package_id)
        has_sufficient = balances["available_balance"] + 0.01 >= payable_amount

        blocking_reason: Optional[str] = None
        if is_disbursed:
            blocking_reason = "Funds for this milestone tranche have already been disbursed."
        elif not is_approved:
            blocking_reason = "Milestone must be approved by an admin before disbursing funds."
        elif not payout_details.account_number or not payout_details.bank_name:
            blocking_reason = "Cooperative onboarding bank account details are missing."
        # NOTE: Strict Paystack bank_code blocker bypassed while using mock transfers.
        # elif not payout_details.bank_code:
        #     blocking_reason = (
        #         f"Could not resolve Paystack bank code for '{payout_details.bank_name}'."
        #     )
        elif not has_sufficient:
            blocking_reason = (
                f"Insufficient disbursement wallet balance. "
                f"Available: ₦{balances['available_balance']:,.2f}, "
                f"Required: ₦{payable_amount:,.2f}."
            )

        return AdminMilestonePayoutPreview(
            milestone_id=milestone.id,
            package_id=milestone.package_id,
            package_code=milestone.package.package_code,
            package_title=milestone.package.title,
            milestone_status=milestone.status,
            is_approved=is_approved,
            is_disbursed=is_disbursed,
            payout_details=payout_details,
            wallet_available_balance=balances["available_balance"],
            package_funded_balance=pkg_balance,
            has_sufficient_balance=has_sufficient,
            can_disburse=blocking_reason is None,
            blocking_reason=blocking_reason,
        )

    @staticmethod
    def _serialize_milestone(milestone: DisbursementMilestone) -> MilestoneRead:
        package = milestone.package
        plan = build_funding_plan(float(package.fund_amount or 0.0), package.category)
        required_conditions: List[str] = []
        if 1 <= milestone.tranche_number <= len(plan):
            required_conditions = list(
                plan[milestone.tranche_number - 1].get("released_after", [])
            )
        evidence_items = [
            MilestoneEvidenceItem(**item)
            for item in (milestone.evidence or [])
            if isinstance(item, dict) and item.get("filename") and item.get("url") is not None
        ]
        is_approved = milestone.status == MilestoneStatus.APPROVED
        is_disbursed = DisbursementService._is_milestone_fully_disbursed(milestone)
        payout_amount = (
            float(milestone.tranche_amount)
            if is_disbursed
            else DisbursementService._milestone_unreleased_amount(milestone)
        )
        payout_details = DisbursementService._build_payout_details(
            milestone.cooperative,
            tranche_number=milestone.tranche_number,
            tranche_name=milestone.tranche_name,
            tranche_amount=payout_amount,
            is_approved=is_approved,
            is_disbursed=is_disbursed,
        )
        return MilestoneRead(
            id=milestone.id,
            package_id=milestone.package_id,
            package_code=package.package_code,
            package_title=package.title,
            cooperative_id=milestone.cooperative_id,
            cooperative_name=_get_cooperative_display_name(milestone.cooperative),
            tranche_number=milestone.tranche_number,
            tranche_name=milestone.tranche_name,
            tranche_amount=float(milestone.tranche_amount),
            required_conditions=required_conditions,
            title=milestone.title,
            description=milestone.description,
            evidence=evidence_items,
            status=milestone.status,
            is_approved=is_approved,
            is_disbursed=is_disbursed,
            disbursement_requested=any(
                d.status
                in {
                    DisbursementStatus.PENDING,
                    DisbursementStatus.REVIEWING,
                    DisbursementStatus.DISBURSED,
                    DisbursementStatus.COMPLETED,
                }
                for d in (milestone.disbursements or [])
            ),
            submitted_by_name=(
                _get_user_display_name(milestone.submitted_by)
                if milestone.submitted_by
                else None
            ),
            review_note=milestone.review_note,
            reviewed_by_name=(
                _get_user_display_name(milestone.reviewed_by)
                if milestone.reviewed_by
                else None
            ),
            reviewed_at=milestone.reviewed_at,
            disbursed_at=milestone.disbursed_at,
            disbursement_ids=[d.id for d in (milestone.disbursements or [])],
            payout_details=payout_details,
            created_at=milestone.created_at,
            updated_at=milestone.updated_at,
        )

    @staticmethod
    async def create_auto_disbursement_on_assignment(
        session: AsyncSession,
        farmer_id: uuid.UUID,
        package_id: uuid.UUID,
        cooperative_id: uuid.UUID,
        amount: float,
        admin_user_id: Optional[uuid.UUID] = None,
    ) -> Disbursement:
        reference = f"DSB-{uuid.uuid4().hex[:10].upper()}"

        disbursement = Disbursement(
            farmer_id=farmer_id,
            package_id=package_id,
            cooperative_id=cooperative_id,
            recorded_by_id=admin_user_id,
            amount=amount,
            transaction_reference=reference,
            status=DisbursementStatus.PENDING,
        )
        session.add(disbursement)
        await session.commit()
        await session.refresh(disbursement)
        return disbursement

    async def request_disbursement(
        self, cooperative: User, payload: DisbursementRequestSchema
    ) -> DisbursementRequestResponse:
        if cooperative.role != UserRole.COOPERATIVE:
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail="Only cooperatives can request disbursements.",
            )

        package = await self._load_package_for_tranche_ops(payload.package_id)
        if package.cooperative_id != cooperative.id:
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail="You can only request disbursements for your own packages.",
            )
        if package.review_status != PackageReviewStatus.APPROVED:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail="Package must be approved before requesting disbursements.",
            )

        progress = self._package_funding_progress(package)
        next_info = self._next_unreleased_tranche(progress)
        if not next_info:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail="All tranches for this package have already been disbursed.",
            )

        tranche_number, tranche = next_info
        tranche_name = tranche["tranche"]
        tranche_amount = round(
            float(tranche["amount"]) - float(tranche["released_amount"]), 2
        )
        allocations = self._allocate_tranche_across_farmers(package, tranche_amount)
        now = datetime.now(timezone.utc)

        # Tranche 1 is released automatically without requiring a milestone submission.
        if tranche_number == 1:
            balances = await self._get_wallet_balances()
            if balances["available_balance"] + 0.01 < tranche_amount:
                raise HTTPException(
                    status_code=http_status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Insufficient disbursement wallet balance. "
                        f"Available: ₦{balances['available_balance']:,.2f}, "
                        f"Required: ₦{tranche_amount:,.2f}. "
                        f"Wallet is funded when investors invest in packages."
                    ),
                )

            payout_account = self._resolve_payout_account_or_raise(
                package.cooperative, bank_code_override=payload.bank_code
            )
            # NOTE: Live Paystack payout commented out while using a personal/starter Paystack account.
            # Uncomment this block (and remove _mock_disbursement_transfer below) once upgraded to a Registered Business account.
            # payout = await execute_paystack_payout(
            #     amount_naira=tranche_amount,
            #     account_number=payout_account["account_number"],
            #     bank_code=payout_account["bank_code"],
            #     account_name=payout_account["account_name"],
            #     reason=f"CollabFarm Disbursement: {tranche_name} - {package.title}",
            # )
            # Bypass Paystack resolve_account_number & live transfer using mock transfer
            payout = self._mock_disbursement_transfer(
                account_number=payout_account["account_number"],
                bank_code=payout_account["bank_code"],
                account_name=payout_account["account_name"],
            )
            base_ref = (
                payout.get("transfer_code")
                or payout.get("reference")
                or f"DSB-T1-{uuid.uuid4().hex[:10].upper()}"
            )

            created: List[Disbursement] = []
            for idx, (farmer_id, farmer_share) in enumerate(allocations, start=1):
                tx_ref = base_ref if len(allocations) == 1 else f"{base_ref}-{idx}"
                disb = Disbursement(
                    package_id=package.id,
                    cooperative_id=cooperative.id,
                    farmer_id=farmer_id,
                    recorded_by_id=cooperative.id,
                    tranche_number=1,
                    tranche_name=tranche_name,
                    amount=farmer_share,
                    disbursement_date=now,
                    transaction_reference=tx_ref,
                    status=DisbursementStatus.DISBURSED,
                    notes=payload.notes or f"Automatic first tranche disbursement ({tranche_name}) [Mock]",
                )
                self.session.add(disb)
                created.append(disb)

            await self.session.flush()
            for disb in created:
                await self._ensure_settlement_for_disbursement(disb, cooperative.id)

            await self._notify_package_stakeholders_disbursement(
                package_id=package.id,
                package_title=package.title,
                cooperative_id=cooperative.id,
                actor_id=cooperative.id,
                title="First tranche automatically disbursed",
                message=(
                    f"{tranche_name} (₦{tranche_amount:,.2f}) was automatically disbursed "
                    f"to {payout_account['account_number']} ({payout_account['bank_name']}) "
                    f"for package '{package.title}' (mock)."
                ),
                entity_id=created[0].id,
                include_admins=True,
            )
            add_audit_log(
                self.session,
                actor=cooperative,
                action="First tranche disbursed",
                description=(
                    f"{tranche_name} (₦{tranche_amount:,.2f}) automatically disbursed "
                    f"for package '{package.title}' ({base_ref})."
                ),
                category="Disbursement",
                entity_type="disbursement",
                entity_id=created[0].id,
                metadata_json={
                    "package_id": str(package.id),
                    "tranche_number": 1,
                    "amount": tranche_amount,
                    "reference": base_ref,
                },
            )

            await self.session.commit()
            refreshed_package = await self._load_package_for_tranche_ops(package.id)
            updated_progress = self._package_funding_progress(refreshed_package)
            updated_balances = await self._get_wallet_balances()

            return DisbursementRequestResponse(
                status="success",
                message=f"First tranche ({tranche_name}) disbursed automatically (mock).",
                auto_disbursed=True,
                package_id=package.id,
                tranche_number=1,
                tranche_name=tranche_name,
                tranche_amount=tranche_amount,
                disbursement_status=DisbursementStatus.DISBURSED,
                milestone_id=None,
                disbursement_ids=[d.id for d in created],
                paystack_reference=base_ref,
                transfer_status=payout.get("status"),
                recipient_account_number=payout_account["account_number"],
                recipient_account_name=payout.get("verified_account_name") or payout_account["account_name"],
                recipient_bank_name=payout_account["bank_name"],
                wallet_new_balance=updated_balances["available_balance"],
                tranches=[
                    DisbursementTrancheSchema(**t) for t in updated_progress["tranches"]
                ],
            )

        # Tranches 2..4 require an admin-approved milestone for this tranche.
        milestone_stmt = (
            select(DisbursementMilestone)
            .where(
                DisbursementMilestone.package_id == package.id,
                DisbursementMilestone.tranche_number == tranche_number,
            )
            .order_by(DisbursementMilestone.created_at.desc())
        )
        latest_milestone = (
            await self.session.execute(milestone_stmt)
        ).scalars().first()

        if not latest_milestone or latest_milestone.status == MilestoneStatus.REJECTED:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"You must submit and obtain admin approval for the milestone of "
                    f"'{tranche_name}' before requesting this disbursement."
                ),
            )
        if latest_milestone.status == MilestoneStatus.PENDING:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Your milestone for '{tranche_name}' is currently pending admin review."
                ),
            )

        existing_rows = (
            await self.session.execute(
                select(Disbursement).where(
                    Disbursement.milestone_id == latest_milestone.id,
                    Disbursement.status.in_(
                        [DisbursementStatus.PENDING, DisbursementStatus.REVIEWING]
                    ),
                )
            )
        ).scalars().all()
        if existing_rows:
            return DisbursementRequestResponse(
                status="success",
                message=f"Disbursement request for {tranche_name} is already awaiting admin release.",
                auto_disbursed=False,
                package_id=package.id,
                tranche_number=tranche_number,
                tranche_name=tranche_name,
                tranche_amount=tranche_amount,
                disbursement_status=DisbursementStatus.REVIEWING,
                milestone_id=latest_milestone.id,
                disbursement_ids=[d.id for d in existing_rows],
                tranches=[DisbursementTrancheSchema(**t) for t in progress["tranches"]],
            )

        requested: List[Disbursement] = []
        for farmer_id, farmer_share in allocations:
            disb = Disbursement(
                package_id=package.id,
                cooperative_id=cooperative.id,
                farmer_id=farmer_id,
                recorded_by_id=cooperative.id,
                milestone_id=latest_milestone.id,
                tranche_number=tranche_number,
                tranche_name=tranche_name,
                amount=farmer_share,
                disbursement_date=now,
                transaction_reference=f"DSB-T{tranche_number}-{uuid.uuid4().hex[:10].upper()}",
                status=DisbursementStatus.REVIEWING,
                notes=payload.notes or f"Tranche {tranche_number} disbursement request ({tranche_name})",
            )
            self.session.add(disb)
            requested.append(disb)

        await self.session.flush()
        admin_ids = (
            await self.session.execute(
                select(User.id).where(User.role == UserRole.ADMIN)
            )
        ).scalars().all()
        for admin_id in admin_ids:
            add_notification(
                self.session,
                admin_id,
                "Cooperative requested tranche disbursement",
                (
                    f"{_get_cooperative_display_name(cooperative)} requested "
                    f"{tranche_name} (₦{tranche_amount:,.2f}) for '{package.title}'."
                ),
                "DISBURSEMENT_REQUESTED",
                actor_id=cooperative.id,
                entity_type="milestone",
                entity_id=latest_milestone.id,
                link=f"/admin/milestones/{latest_milestone.id}",
            )

        await self.session.commit()
        return DisbursementRequestResponse(
            status="success",
            message=f"Disbursement request for {tranche_name} submitted for admin release.",
            auto_disbursed=False,
            package_id=package.id,
            tranche_number=tranche_number,
            tranche_name=tranche_name,
            tranche_amount=tranche_amount,
            disbursement_status=DisbursementStatus.REVIEWING,
            milestone_id=latest_milestone.id,
            disbursement_ids=[d.id for d in requested],
            tranches=[DisbursementTrancheSchema(**t) for t in progress["tranches"]],
        )

    async def _ensure_auto_disbursement_request_for_milestone(
        self,
        package: Package,
        milestone: DisbursementMilestone,
        cooperative: User,
    ) -> List[Disbursement]:
        """Automatically create (or reactivate) REVIEWING disbursement rows for the milestone's tranche."""
        existing_active = (
            await self.session.execute(
                select(Disbursement).where(
                    Disbursement.milestone_id == milestone.id,
                    Disbursement.status.in_(
                        [DisbursementStatus.PENDING, DisbursementStatus.REVIEWING]
                    ),
                )
            )
        ).scalars().all()
        if existing_active:
            return list(existing_active)

        now = datetime.now(timezone.utc)
        existing_rejected = (
            await self.session.execute(
                select(Disbursement).where(
                    Disbursement.milestone_id == milestone.id,
                    Disbursement.status == DisbursementStatus.REJECTED,
                )
            )
        ).scalars().all()
        if existing_rejected:
            for row in existing_rejected:
                row.status = DisbursementStatus.REVIEWING
                row.disbursement_date = now
                row.notes = (
                    f"Auto-requested upon milestone update ({milestone.tranche_name})"
                )
            await self.session.flush()
            return list(existing_rejected)

        allocations = self._allocate_tranche_across_farmers(
            package, float(milestone.tranche_amount)
        )
        created: List[Disbursement] = []
        for farmer_id, farmer_share in allocations:
            row = Disbursement(
                package_id=package.id,
                cooperative_id=cooperative.id,
                farmer_id=farmer_id,
                recorded_by_id=cooperative.id,
                milestone_id=milestone.id,
                tranche_number=milestone.tranche_number,
                tranche_name=milestone.tranche_name,
                amount=farmer_share,
                disbursement_date=now,
                transaction_reference=(
                    f"DSB-T{milestone.tranche_number}-{uuid.uuid4().hex[:10].upper()}"
                ),
                status=DisbursementStatus.REVIEWING,
                notes=(
                    f"Auto-requested upon milestone submission ({milestone.tranche_name})"
                ),
            )
            self.session.add(row)
            created.append(row)

        await self.session.flush()
        return created

    async def submit_milestone(
        self,
        cooperative: User,
        *,
        package_id: uuid.UUID,
        title: str,
        description: str,
        tranche_number: Optional[int] = None,
        evidence_files: Optional[List[UploadFile]] = None,
    ) -> MilestoneRead:
        if cooperative.role != UserRole.COOPERATIVE:
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail="Only cooperatives can submit disbursement milestones.",
            )

        package = await self._load_package_for_tranche_ops(package_id)
        if package.cooperative_id != cooperative.id:
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail="You can only submit milestones for your own packages.",
            )
        if package.review_status != PackageReviewStatus.APPROVED:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail="Package must be approved before submitting milestones.",
            )

        progress = self._package_funding_progress(package)
        next_info = self._next_unreleased_tranche(progress)
        if not next_info:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail="All tranches for this package have already been disbursed.",
            )

        next_tranche_number, next_tranche = next_info
        target_tranche = tranche_number if tranche_number is not None else next_tranche_number

        if target_tranche == 1:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=(
                    "The first tranche is disbursed automatically and does not require "
                    "a milestone submission."
                ),
            )
        if next_tranche_number == 1:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Request and receive the first tranche disbursement before submitting "
                    "milestones for subsequent tranches."
                ),
            )
        if target_tranche != next_tranche_number:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Milestones must be submitted in order. The next eligible tranche is "
                    f"tranche {next_tranche_number} ({next_tranche['tranche']})."
                ),
            )

        active_existing = (
            await self.session.execute(
                select(DisbursementMilestone).where(
                    DisbursementMilestone.package_id == package.id,
                    DisbursementMilestone.tranche_number == target_tranche,
                    DisbursementMilestone.status.in_(
                        [MilestoneStatus.PENDING, MilestoneStatus.APPROVED]
                    ),
                )
            )
        ).scalars().first()
        if active_existing:
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail=(
                    f"A {active_existing.status.value.lower()} milestone already exists "
                    f"for tranche {target_tranche} ({next_tranche['tranche']})."
                ),
            )

        evidence = await self._upload_milestone_evidence(package.id, evidence_files)
        tranche_amount = round(
            float(next_tranche["amount"]) - float(next_tranche["released_amount"]), 2
        )

        milestone = DisbursementMilestone(
            package_id=package.id,
            cooperative_id=cooperative.id,
            submitted_by_id=cooperative.id,
            tranche_number=target_tranche,
            tranche_name=next_tranche["tranche"],
            tranche_amount=tranche_amount,
            title=title.strip(),
            description=description.strip(),
            evidence=evidence,
            status=MilestoneStatus.PENDING,
        )
        self.session.add(milestone)
        await self.session.flush()

        # Automatically request the next tranche disbursement to admins upon milestone submission
        await self._ensure_auto_disbursement_request_for_milestone(
            package, milestone, cooperative
        )

        admin_ids = (
            await self.session.execute(
                select(User.id).where(User.role == UserRole.ADMIN)
            )
        ).scalars().all()
        for admin_id in admin_ids:
            add_notification(
                self.session,
                admin_id,
                "Milestone submitted & disbursement requested",
                (
                    f"{_get_cooperative_display_name(cooperative)} submitted milestone "
                    f"'{milestone.title}' for {milestone.tranche_name} "
                    f"(₦{tranche_amount:,.2f}) on '{package.title}'. Verify to disburse."
                ),
                "MILESTONE_SUBMITTED",
                actor_id=cooperative.id,
                entity_type="milestone",
                entity_id=milestone.id,
                link=f"/admin/milestones/{milestone.id}",
            )
        add_audit_log(
            self.session,
            actor=cooperative,
            action="Milestone submitted & disbursement requested",
            description=(
                f"{milestone.tranche_name} (₦{tranche_amount:,.2f}) on '{package.title}': "
                f"{milestone.title}"
            ),
            category="Milestone",
            entity_type="milestone",
            entity_id=milestone.id,
        )

        await self.session.commit()
        loaded = await self._load_milestone(milestone.id)
        return self._serialize_milestone(loaded)

    async def update_milestone(
        self,
        cooperative: User,
        *,
        milestone_id: uuid.UUID,
        title: Optional[str] = None,
        description: Optional[str] = None,
        evidence_files: Optional[List[UploadFile]] = None,
    ) -> MilestoneRead:
        if cooperative.role != UserRole.COOPERATIVE:
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail="Only cooperatives can update disbursement milestones.",
            )

        milestone = await self._load_milestone(milestone_id)
        if milestone.cooperative_id != cooperative.id:
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail="You can only update milestones for your own cooperative.",
            )
        if milestone.status == MilestoneStatus.APPROVED or milestone.disbursed_at is not None:
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail="Approved or already-disbursed milestones cannot be modified.",
            )

        if title is not None and title.strip():
            milestone.title = title.strip()
        if description is not None and description.strip():
            milestone.description = description.strip()

        new_evidence = await self._upload_milestone_evidence(
            milestone.package_id, evidence_files
        )
        if new_evidence:
            milestone.evidence = [*(milestone.evidence or []), *new_evidence]

        # Re-open rejected milestones back into PENDING review and auto-request disbursement
        if milestone.status == MilestoneStatus.REJECTED:
            milestone.status = MilestoneStatus.PENDING
            milestone.review_note = None
            milestone.reviewed_by_id = None
            milestone.reviewed_at = None

        package = await self._load_package_for_tranche_ops(milestone.package_id)
        await self._ensure_auto_disbursement_request_for_milestone(
            package, milestone, cooperative
        )

        admin_ids = (
            await self.session.execute(
                select(User.id).where(User.role == UserRole.ADMIN)
            )
        ).scalars().all()
        for admin_id in admin_ids:
            add_notification(
                self.session,
                admin_id,
                "Milestone updated & disbursement requested",
                (
                    f"{_get_cooperative_display_name(cooperative)} updated milestone "
                    f"'{milestone.title}' for {milestone.tranche_name} "
                    f"(₦{float(milestone.tranche_amount):,.2f}) on '{package.title}'. Verify to disburse."
                ),
                "MILESTONE_UPDATED",
                actor_id=cooperative.id,
                entity_type="milestone",
                entity_id=milestone.id,
                link=f"/admin/milestones/{milestone.id}",
            )
        add_audit_log(
            self.session,
            actor=cooperative,
            action="Milestone updated & disbursement requested",
            description=(
                f"{milestone.tranche_name} (₦{float(milestone.tranche_amount):,.2f}) "
                f"on '{package.title}': {milestone.title}"
            ),
            category="Milestone",
            entity_type="milestone",
            entity_id=milestone.id,
        )

        await self.session.commit()
        loaded = await self._load_milestone(milestone.id)
        return self._serialize_milestone(loaded)

    async def list_milestones(
        self,
        user: User,
        *,
        package_id: Optional[uuid.UUID] = None,
        cooperative_id: Optional[uuid.UUID] = None,
        status_filter: Optional[MilestoneStatus] = None,
        page: int = 1,
        page_size: int = 10,
    ) -> Tuple[List[MilestoneRead], int]:
        if user.role not in {UserRole.ADMIN, UserRole.COOPERATIVE}:
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail="Only cooperatives and admins can view disbursement milestones.",
            )

        query = select(DisbursementMilestone).options(
            selectinload(DisbursementMilestone.package),
            selectinload(DisbursementMilestone.cooperative).selectinload(
                User.cooperative_profile
            ),
            selectinload(DisbursementMilestone.submitted_by),
            selectinload(DisbursementMilestone.reviewed_by),
            selectinload(DisbursementMilestone.disbursements),
        )
        if user.role == UserRole.COOPERATIVE:
            query = query.where(DisbursementMilestone.cooperative_id == user.id)
        elif cooperative_id:
            query = query.where(DisbursementMilestone.cooperative_id == cooperative_id)

        if package_id:
            query = query.where(DisbursementMilestone.package_id == package_id)
        if status_filter:
            query = query.where(DisbursementMilestone.status == status_filter)

        count_stmt = select(func.count()).select_from(query.subquery())
        total = int((await self.session.execute(count_stmt)).scalar_one())

        offset = (page - 1) * page_size
        rows = (
            await self.session.execute(
                query.order_by(DisbursementMilestone.created_at.desc())
                .offset(offset)
                .limit(page_size)
            )
        ).scalars().all()

        return [self._serialize_milestone(row) for row in rows], total

    async def get_milestone_detail(
        self, user: User, milestone_id: uuid.UUID
    ) -> MilestoneRead:
        if user.role not in {UserRole.ADMIN, UserRole.COOPERATIVE}:
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail="Only cooperatives and admins can view disbursement milestones.",
            )
        milestone = await self._load_milestone(milestone_id)
        if user.role == UserRole.COOPERATIVE and milestone.cooperative_id != user.id:
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail="You can only view milestones for your own cooperative.",
            )
        return self._serialize_milestone(milestone)

    async def _release_milestone_funds(
        self,
        milestone: DisbursementMilestone,
        admin: User,
        notes: Optional[str] = None,
        bank_code_override: Optional[str] = None,
    ) -> Tuple[List[Disbursement], float, dict]:
        if milestone.status != MilestoneStatus.APPROVED:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail="Milestone must be approved by an admin before disbursing funds.",
            )

        existing_rows = (
            await self.session.execute(
                select(Disbursement).where(
                    Disbursement.milestone_id == milestone.id,
                    Disbursement.status.in_(
                        [DisbursementStatus.PENDING, DisbursementStatus.REVIEWING]
                    ),
                )
            )
        ).scalars().all()

        if milestone.disbursed_at is not None and not existing_rows:
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail="Funds for this milestone tranche have already been disbursed.",
            )

        package = await self._load_package_for_tranche_ops(milestone.package_id)
        progress = self._package_funding_progress(package)
        next_info = self._next_unreleased_tranche(progress)
        if not next_info:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail="All tranches for this package have already been disbursed.",
            )

        next_tranche_number, next_tranche = next_info
        if milestone.tranche_number != next_tranche_number:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Cannot disburse tranche {milestone.tranche_number} out of order. "
                    f"Next eligible tranche is tranche {next_tranche_number} "
                    f"({next_tranche['tranche']})."
                ),
            )

        tranche_amount = (
            round(sum(float(row.amount or 0.0) for row in existing_rows), 2)
            if existing_rows
            else round(
                float(next_tranche["amount"]) - float(next_tranche["released_amount"]),
                2,
            )
        )

        # Ensure Admin Disbursement Wallet (funded by investor investments) has enough balance
        balances = await self._get_wallet_balances()
        if balances["available_balance"] + 0.01 < tranche_amount:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Insufficient disbursement wallet balance. "
                    f"Available: ₦{balances['available_balance']:,.2f}, "
                    f"Required: ₦{tranche_amount:,.2f}. "
                    f"Wallet is funded when investors invest in packages."
                ),
            )

        # Resolve cooperative's onboarding bank account & execute mock disbursement transfer
        payout_account = self._resolve_payout_account_or_raise(
            milestone.cooperative or package.cooperative,
            bank_code_override=bank_code_override,
        )
        # NOTE: Live Paystack payout commented out while using a personal/starter Paystack account.
        # Uncomment this block (and remove _mock_disbursement_transfer below) once upgraded to a Registered Business account.
        # payout = await execute_paystack_payout(
        #     amount_naira=tranche_amount,
        #     account_number=payout_account["account_number"],
        #     bank_code=payout_account["bank_code"],
        #     account_name=payout_account["account_name"],
        #     reason=f"CollabFarm Disbursement: {milestone.tranche_name} - {package.title}",
        # )
        # Bypass Paystack resolve_account_number & live transfer using mock withdrawal/transfer
        payout = self._mock_disbursement_transfer(
            account_number=payout_account["account_number"],
            bank_code=payout_account["bank_code"],
            account_name=payout_account["account_name"],
        )
        base_ref = (
            payout.get("transfer_code")
            or payout.get("reference")
            or f"DSB-T{milestone.tranche_number}-{uuid.uuid4().hex[:10].upper()}"
        )

        now = datetime.now(timezone.utc)
        disbursed_rows: List[Disbursement] = []
        if existing_rows:
            for idx, row in enumerate(existing_rows, start=1):
                row.status = DisbursementStatus.DISBURSED
                row.disbursement_date = now
                row.recorded_by_id = admin.id
                row.transaction_reference = (
                    base_ref if len(existing_rows) == 1 else f"{base_ref}-{idx}"
                )
                if notes:
                    row.notes = notes
                disbursed_rows.append(row)
        else:
            allocations = self._allocate_tranche_across_farmers(package, tranche_amount)
            for idx, (farmer_id, farmer_share) in enumerate(allocations, start=1):
                tx_ref = base_ref if len(allocations) == 1 else f"{base_ref}-{idx}"
                row = Disbursement(
                    package_id=package.id,
                    cooperative_id=milestone.cooperative_id,
                    farmer_id=farmer_id,
                    recorded_by_id=admin.id,
                    milestone_id=milestone.id,
                    tranche_number=milestone.tranche_number,
                    tranche_name=milestone.tranche_name,
                    amount=farmer_share,
                    disbursement_date=now,
                    transaction_reference=tx_ref,
                    status=DisbursementStatus.DISBURSED,
                    notes=notes or f"Disbursed after milestone approval ({milestone.tranche_name}) [Mock]",
                )
                self.session.add(row)
                disbursed_rows.append(row)

        await self.session.flush()
        for row in disbursed_rows:
            await self._ensure_settlement_for_disbursement(row, admin.id)

        milestone.disbursed_at = now
        total_for_tranche = round(
            sum(float(row.amount or 0.0) for row in disbursed_rows), 2
        )

        await self._notify_package_stakeholders_disbursement(
            package_id=package.id,
            package_title=package.title,
            cooperative_id=milestone.cooperative_id,
            actor_id=admin.id,
            title="Tranche disbursement released",
            message=(
                f"{milestone.tranche_name} (₦{total_for_tranche:,.2f}) was disbursed "
                f"to {payout_account['account_number']} ({payout_account['bank_name']}) "
                f"for package '{package.title}' (mock)."
            ),
            entity_id=disbursed_rows[0].id,
        )
        add_audit_log(
            self.session,
            actor=admin,
            action="Disbursement released",
            description=(
                f"{milestone.tranche_name} (₦{total_for_tranche:,.2f}) disbursed "
                f"for package '{package.title}' ({base_ref})."
            ),
            category="Disbursement",
            entity_type="disbursement",
            entity_id=disbursed_rows[0].id,
            metadata_json={
                "package_id": str(package.id),
                "milestone_id": str(milestone.id),
                "tranche_number": milestone.tranche_number,
                "amount": total_for_tranche,
                "reference": base_ref,
            },
        )

        payout_summary = {
            "paystack_reference": base_ref,
            "transfer_status": payout.get("status"),
            "recipient_account_number": payout_account["account_number"],
            "recipient_account_name": payout.get("verified_account_name") or payout_account["account_name"],
            "recipient_bank_name": payout_account["bank_name"],
        }
        return disbursed_rows, total_for_tranche, payout_summary

    async def review_milestone(
        self,
        admin: User,
        milestone_id: uuid.UUID,
        payload: MilestoneReviewSchema,
    ) -> MilestoneRead:
        if admin.role != UserRole.ADMIN:
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail="Admin privileges required.",
            )
        milestone = await self._load_milestone(milestone_id)
        if milestone.status != MilestoneStatus.PENDING:
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail=f"Milestone has already been {milestone.status.value.lower()}.",
            )

        now = datetime.now(timezone.utc)
        milestone.status = (
            MilestoneStatus.APPROVED if payload.approved else MilestoneStatus.REJECTED
        )
        milestone.review_note = payload.note
        milestone.reviewed_by_id = admin.id
        milestone.reviewed_at = now

        if not payload.approved:
            for disb in milestone.disbursements or []:
                if disb.status in {
                    DisbursementStatus.PENDING,
                    DisbursementStatus.REVIEWING,
                }:
                    disb.status = DisbursementStatus.REJECTED
                    disb.recorded_by_id = admin.id
                    if payload.note:
                        disb.notes = payload.note

        decision = "approved" if payload.approved else "rejected"
        add_notification(
            self.session,
            milestone.cooperative_id,
            f"Disbursement milestone {decision}",
            (
                f"Your milestone '{milestone.title}' for {milestone.tranche_name} on "
                f"'{milestone.package.title}' was {decision}."
                + (f" Note: {payload.note}" if payload.note else "")
            ),
            "MILESTONE_REVIEWED",
            actor_id=admin.id,
            entity_type="milestone",
            entity_id=milestone.id,
            link=f"/disbursements/milestones/{milestone.id}",
        )
        add_audit_log(
            self.session,
            actor=admin,
            action=f"Milestone {decision}",
            description=f"{milestone.tranche_name} on '{milestone.package.title}': {decision.title()}",
            category="Milestone",
            entity_type="milestone",
            entity_id=milestone.id,
        )

        if payload.approved and payload.disburse_now:
            await self._release_milestone_funds(
                milestone,
                admin,
                notes=payload.note,
                bank_code_override=payload.bank_code,
            )

        await self.session.commit()
        refreshed = await self._load_milestone(milestone.id)
        return self._serialize_milestone(refreshed)

    async def disburse_approved_milestone(
        self,
        admin: User,
        milestone_id: uuid.UUID,
        notes: Optional[str] = None,
        bank_code_override: Optional[str] = None,
    ) -> MilestoneDisburseResponse:
        if admin.role != UserRole.ADMIN:
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail="Admin privileges required.",
            )
        milestone = await self._load_milestone(milestone_id)
        disbursed_rows, total_for_tranche, payout_summary = (
            await self._release_milestone_funds(
                milestone,
                admin,
                notes=notes,
                bank_code_override=bank_code_override,
            )
        )
        await self.session.commit()

        refreshed_milestone = await self._load_milestone(milestone.id)
        refreshed_package = await self._load_package_for_tranche_ops(
            milestone.package_id
        )
        updated_progress = self._package_funding_progress(refreshed_package)
        updated_balances = await self._get_wallet_balances()

        return MilestoneDisburseResponse(
            status="success",
            message=(
                f"Disbursed {milestone.tranche_name} "
                f"(₦{total_for_tranche:,.2f}) to "
                f"{payout_summary['recipient_account_number']} "
                f"({payout_summary['recipient_bank_name']}) (mock)."
            ),
            milestone=self._serialize_milestone(refreshed_milestone),
            disbursement_ids=[row.id for row in disbursed_rows],
            total_disbursed_for_tranche=total_for_tranche,
            paystack_reference=payout_summary["paystack_reference"],
            transfer_status=payout_summary["transfer_status"],
            recipient_account_number=payout_summary["recipient_account_number"],
            recipient_account_name=payout_summary["recipient_account_name"],
            recipient_bank_name=payout_summary["recipient_bank_name"],
            wallet_new_balance=updated_balances["available_balance"],
            tranches=[
                DisbursementTrancheSchema(**t) for t in updated_progress["tranches"]
            ],
        )

    async def get_metrics(self, cooperative_id: uuid.UUID) -> DisbursementMetricsResponse:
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

        released_statuses = (
            DisbursementStatus.DISBURSED,
            DisbursementStatus.COMPLETED,
        )

        # 1. Total Disbursed (all-time) & cumulative disbursed prior to this month (tranche disbursements only)
        total_query = select(
            func.coalesce(func.sum(Disbursement.amount), 0.0)
        ).where(
            Disbursement.cooperative_id == cooperative_id,
            Disbursement.tranche_number.is_not(None),
            Disbursement.status.in_(released_statuses),
        )
        total_disbursed = float((await self.session.execute(total_query)).scalar_one())

        prior_total_query = select(
            func.coalesce(func.sum(Disbursement.amount), 0.0)
        ).where(
            Disbursement.cooperative_id == cooperative_id,
            Disbursement.tranche_number.is_not(None),
            Disbursement.status.in_(released_statuses),
            Disbursement.disbursement_date < first_day_this_month,
        )
        prior_total_disbursed = float(
            (await self.session.execute(prior_total_query)).scalar_one()
        )

        # 2. Pending / Reviewing Tranche Disbursements (grouped by package)
        pending_query = select(
            func.coalesce(func.sum(Disbursement.amount), 0.0),
            func.count(func.distinct(Disbursement.package_id)),
        ).where(
            Disbursement.cooperative_id == cooperative_id,
            Disbursement.tranche_number.is_not(None),
            Disbursement.status.in_(
                (DisbursementStatus.PENDING, DisbursementStatus.REVIEWING)
            ),
        )
        pending_res = (await self.session.execute(pending_query)).one()
        pending_amount, pending_count = float(pending_res[0]), int(pending_res[1])

        # 3. This Month & Last Month Disbursed Totals
        this_month_query = select(
            func.coalesce(func.sum(Disbursement.amount), 0.0)
        ).where(
            Disbursement.cooperative_id == cooperative_id,
            Disbursement.tranche_number.is_not(None),
            Disbursement.disbursement_date >= first_day_this_month,
            Disbursement.status.in_(released_statuses),
        )
        this_month_amount = float(
            (await self.session.execute(this_month_query)).scalar_one()
        )

        last_month_query = select(
            func.coalesce(func.sum(Disbursement.amount), 0.0)
        ).where(
            Disbursement.cooperative_id == cooperative_id,
            Disbursement.tranche_number.is_not(None),
            Disbursement.disbursement_date >= first_day_last_month,
            Disbursement.disbursement_date < first_day_this_month,
            Disbursement.status.in_(released_statuses),
        )
        last_month_amount = float(
            (await self.session.execute(last_month_query)).scalar_one()
        )

        # 4. Total Disbursed Packages Count (matches grouped GET /disbursements list)
        total_count_query = select(func.count(func.distinct(Disbursement.package_id))).where(
            Disbursement.cooperative_id == cooperative_id,
            Disbursement.tranche_number.is_not(None),
        )
        total_count = int((await self.session.execute(total_count_query)).scalar_one())

        return DisbursementMetricsResponse(
            total_disbursed=total_disbursed,
            total_disbursed_growth_pct=_calculate_growth_pct(
                total_disbursed, prior_total_disbursed
            ),
            pending_disbursement_amount=pending_amount,
            pending_disbursement_count=pending_count,
            this_month_amount=this_month_amount,
            this_month_growth_pct=_calculate_growth_pct(
                this_month_amount, last_month_amount
            ),
            total_disbursements_count=total_count,
        )

    @staticmethod
    def _aggregate_disbursement_status(
        rows: List[Disbursement],
    ) -> DisbursementStatus:
        statuses = {row.status for row in rows}
        if DisbursementStatus.REVIEWING in statuses:
            return DisbursementStatus.REVIEWING
        if DisbursementStatus.PENDING in statuses:
            return DisbursementStatus.PENDING
        if DisbursementStatus.DISBURSED in statuses:
            return DisbursementStatus.DISBURSED
        if statuses == {DisbursementStatus.COMPLETED}:
            return DisbursementStatus.COMPLETED
        if DisbursementStatus.COMPLETED in statuses:
            return DisbursementStatus.COMPLETED
        return rows[0].status

    @staticmethod
    def _build_disbursement_farmers_summary(
        package: Package, rows: List[Disbursement]
    ) -> List[DisbursementFarmerSummaryItem]:
        released_statuses = {
            DisbursementStatus.DISBURSED,
            DisbursementStatus.COMPLETED,
        }
        pending_statuses = {
            DisbursementStatus.PENDING,
            DisbursementStatus.REVIEWING,
        }
        alloc_by_farmer: dict[uuid.UUID, float] = {
            pf.farmer_id: round(float(pf.allocated_amount or 0.0), 2)
            for pf in (getattr(package, "package_farmers", None) or [])
        }
        by_farmer: dict[uuid.UUID, dict] = {}
        for row in rows:
            farmer = row.farmer
            entry = by_farmer.setdefault(
                row.farmer_id,
                {
                    "farmer_id": row.farmer_id,
                    "farmer_name": farmer.full_name if farmer else "Farmer",
                    "farmer_code": getattr(farmer, "farmer_code", None) if farmer else None,
                    "avatar_url": getattr(farmer, "photo", None) if farmer else None,
                    "allocated_amount": alloc_by_farmer.get(row.farmer_id, 0.0),
                    "disbursed_amount": 0.0,
                    "pending_amount": 0.0,
                    "total_amount": 0.0,
                },
            )
            amt = float(row.amount or 0.0)
            if row.status in released_statuses:
                entry["disbursed_amount"] = round(entry["disbursed_amount"] + amt, 2)
                entry["total_amount"] = round(entry["total_amount"] + amt, 2)
            elif row.status in pending_statuses:
                entry["pending_amount"] = round(entry["pending_amount"] + amt, 2)
                entry["total_amount"] = round(entry["total_amount"] + amt, 2)
        return [DisbursementFarmerSummaryItem(**v) for v in by_farmer.values()]

    async def get_disbursements(
        self,
        cooperative_id: Optional[uuid.UUID],
        search: Optional[str] = None,
        package_type: Optional[str] = None,
        status: Optional[DisbursementStatus] = None,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        page: int = 1,
        page_size: int = 10,
    ) -> Tuple[List[DisbursementListItemResponse], int]:
        """Return disbursements grouped by package (total tranche amount per package; view detail for individual tranche transactions)."""
        query = (
            select(Disbursement)
            .options(
                selectinload(Disbursement.farmer),
                selectinload(Disbursement.package).selectinload(Package.disbursements),
                selectinload(Disbursement.package)
                .selectinload(Package.package_farmers)
                .selectinload(PackageFarmer.farmer),
            )
            .join(Farmer, Disbursement.farmer_id == Farmer.id)
            .join(Package, Disbursement.package_id == Package.id)
            .where(Disbursement.tranche_number.is_not(None))
            .order_by(Disbursement.created_at.desc())
        )
        if cooperative_id is not None:
            query = query.where(Disbursement.cooperative_id == cooperative_id)

        if search and search.strip():
            term = f"%{search.strip()}%"
            query = query.where(
                or_(
                    Farmer.full_name.ilike(term),
                    Package.title.ilike(term),
                    Disbursement.transaction_reference.ilike(term),
                )
            )

        if package_type and package_type.strip():
            query = query.where(Package.category.ilike(f"%{package_type.strip()}%"))

        if start_date:
            query = query.where(Disbursement.created_at >= start_date)
        if end_date:
            query = query.where(Disbursement.created_at <= end_date)

        all_rows = (await self.session.execute(query)).scalars().unique().all()

        # Group tranche disbursement transactions by package_id (preserving newest-first package order)
        grouped: dict[uuid.UUID, List[Disbursement]] = {}
        for row in all_rows:
            grouped.setdefault(row.package_id, []).append(row)

        released_statuses = {
            DisbursementStatus.DISBURSED,
            DisbursementStatus.COMPLETED,
        }
        pending_statuses = {
            DisbursementStatus.PENDING,
            DisbursementStatus.REVIEWING,
        }

        all_items: List[DisbursementListItemResponse] = []
        for pkg_id, rows in grouped.items():
            # Prefer an active PENDING/REVIEWING row as representative so grouped actions target it directly
            rep = next((r for r in rows if r.status in pending_statuses), rows[0])
            package = rep.package
            agg_status = self._aggregate_disbursement_status(rows)
            if status and agg_status != status and not any(r.status == status for r in rows):
                continue

            progress = self._package_funding_progress(package)
            disbursed_total = round(
                sum(float(r.amount or 0.0) for r in rows if r.status in released_statuses),
                2,
            )
            pending_total = round(
                sum(float(r.amount or 0.0) for r in rows if r.status in pending_statuses),
                2,
            )
            active_total = round(disbursed_total + pending_total, 2)
            if active_total == 0.0:
                active_total = round(sum(float(r.amount or 0.0) for r in rows), 2)

            all_items.append(
                DisbursementListItemResponse(
                    id=rep.id,
                    package_id=package.id,
                    farmer=FarmerSummarySchema(
                        id=rep.farmer.id,
                        full_name=rep.farmer.full_name,
                        farmer_code=getattr(rep.farmer, "farmer_code", None),
                        avatar_url=getattr(rep.farmer, "photo", None),
                    ),
                    package=PackageSummarySchema(
                        package_code=package.package_code,
                        title=package.title,
                        category=str(getattr(package.category, "value", package.category)),
                        package_total_amount=float(package.fund_amount or 0),
                        farmers_count=len(package.package_farmers),
                        current_tranche=progress["current_stage"],
                        tranches=[
                            DisbursementTrancheSchema(**tranche)
                            for tranche in progress["tranches"]
                        ],
                    ),
                    amount=active_total,
                    current_amount_disbursed=disbursed_total,
                    pending_amount=pending_total,
                    transactions_count=len(rows),
                    disbursement_date=self._most_recent_disbursement_date(
                        package, rep.disbursement_date
                    ),
                    status=agg_status,
                    transaction_reference=rep.transaction_reference,
                    notes=rep.notes,
                    tranche_number=rep.tranche_number,
                    tranche_name=rep.tranche_name,
                    milestone_id=rep.milestone_id,
                    farmers=self._build_disbursement_farmers_summary(package, rows),
                )
            )

        total = len(all_items)
        offset = (page - 1) * page_size
        return all_items[offset : offset + page_size], total

    async def get_disbursement_detail(
        self, disbursement_id: uuid.UUID, cooperative_id: Optional[uuid.UUID]
    ) -> DisbursementDetailResponse:
        query = (
            select(Disbursement)
            .options(
                selectinload(Disbursement.farmer),
                selectinload(Disbursement.package).selectinload(Package.disbursements),
                selectinload(Disbursement.package)
                .selectinload(Package.package_farmers)
                .selectinload(PackageFarmer.farmer),
                selectinload(Disbursement.recorded_by),
            )
            .where(
                Disbursement.id == disbursement_id,
                Disbursement.tranche_number.is_not(None),
            )
        )
        if cooperative_id is not None:
            query = query.where(Disbursement.cooperative_id == cooperative_id)
        result = await self.session.execute(query)
        disbursement = result.scalars().first()

        if not disbursement:
            raise ValueError("Disbursement record not found.")

        package = disbursement.package
        progress = self._package_funding_progress(package)

        pkg_rows = (
            await self.session.execute(
                select(Disbursement)
                .options(selectinload(Disbursement.farmer))
                .where(
                    Disbursement.package_id == package.id,
                    Disbursement.tranche_number.is_not(None),
                )
                .order_by(
                    Disbursement.tranche_number.asc(),
                    Disbursement.created_at.asc(),
                )
            )
        ).scalars().all()

        released_statuses = {
            DisbursementStatus.DISBURSED,
            DisbursementStatus.COMPLETED,
        }
        pending_statuses = {
            DisbursementStatus.PENDING,
            DisbursementStatus.REVIEWING,
        }
        disbursed_total = round(
            sum(float(r.amount or 0.0) for r in pkg_rows if r.status in released_statuses),
            2,
        )
        pending_total = round(
            sum(float(r.amount or 0.0) for r in pkg_rows if r.status in pending_statuses),
            2,
        )
        active_total = round(disbursed_total + pending_total, 2) or round(
            sum(float(r.amount or 0.0) for r in pkg_rows), 2
        )

        transactions = [
            DisbursementTransactionItem(
                id=r.id,
                farmer_id=r.farmer_id,
                farmer_name=r.farmer.full_name if r.farmer else "Farmer",
                farmer_code=getattr(r.farmer, "farmer_code", None) if r.farmer else None,
                tranche_number=r.tranche_number,
                tranche_name=r.tranche_name,
                amount=round(float(r.amount or 0.0), 2),
                status=r.status,
                disbursement_date=r.disbursement_date,
                transaction_reference=r.transaction_reference,
                notes=r.notes,
                milestone_id=r.milestone_id,
            )
            for r in pkg_rows
        ]

        return DisbursementDetailResponse(
            id=disbursement.id,
            package_id=package.id,
            farmer={
                "id": disbursement.farmer.id,
                "full_name": disbursement.farmer.full_name,
                "photo": getattr(disbursement.farmer, "photo", None),
            },
            package=PackageSummarySchema(
                package_code=package.package_code,
                title=package.title,
                category=str(getattr(package.category, "value", package.category)),
                package_total_amount=float(package.fund_amount or 0),
                farmers_count=len(package.package_farmers),
                current_tranche=progress["current_stage"],
                tranches=[
                    DisbursementTrancheSchema(**tranche)
                    for tranche in progress["tranches"]
                ],
            ),
            amount=active_total,
            total_disbursed_amount=disbursed_total,
            pending_amount=pending_total,
            disbursement_date=self._most_recent_disbursement_date(
                package, disbursement.disbursement_date
            ),
            status=self._aggregate_disbursement_status(list(pkg_rows)) if pkg_rows else disbursement.status,
            recorded_by_name=_get_user_display_name(disbursement.recorded_by),
            transaction_reference=disbursement.transaction_reference,
            notes=disbursement.notes,
            tranche_number=disbursement.tranche_number,
            tranche_name=disbursement.tranche_name,
            milestone_id=disbursement.milestone_id,
            tranches=[
                DisbursementTrancheSchema(**tranche)
                for tranche in progress["tranches"]
            ],
            farmers=self._build_disbursement_farmers_summary(package, list(pkg_rows)),
            transactions=transactions,
        )

    async def update_status(
        self,
        disbursement_id: uuid.UUID,
        payload: DisbursementStatusUpdateSchema,
        admin_user: User,
    ) -> Disbursement:
        query = select(Disbursement).where(Disbursement.id == disbursement_id)
        result = await self.session.execute(query)
        disbursement = result.scalars().first()

        if not disbursement:
            raise ValueError("Disbursement record not found.")

        if disbursement.tranche_number is None:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail="Only tranche disbursements can be approved or disbursed.",
            )

        milestone: Optional[DisbursementMilestone] = None
        if disbursement.milestone_id:
            milestone = await self.session.get(
                DisbursementMilestone, disbursement.milestone_id
            )

        if (
            payload.status == DisbursementStatus.DISBURSED
            and disbursement.tranche_number
            and disbursement.tranche_number >= 2
        ):
            if not milestone or milestone.status != MilestoneStatus.APPROVED:
                raise HTTPException(
                    status_code=http_status.HTTP_400_BAD_REQUEST,
                    detail="Milestone must be approved before disbursing this tranche.",
                )

        # Collect all sibling PENDING/REVIEWING rows for this tranche so approving a grouped
        # disbursement updates EVERY farmer row in the tranche (never leaving partial rows stuck).
        sibling_query = select(Disbursement).where(
            Disbursement.status.in_(
                (DisbursementStatus.PENDING, DisbursementStatus.REVIEWING)
            )
        )
        if disbursement.milestone_id:
            sibling_query = sibling_query.where(
                Disbursement.milestone_id == disbursement.milestone_id
            )
        else:
            sibling_query = sibling_query.where(
                Disbursement.package_id == disbursement.package_id,
                Disbursement.tranche_number == disbursement.tranche_number,
            )
        sibling_rows = list(
            (await self.session.execute(sibling_query)).scalars().all()
        )
        target_rows: List[Disbursement] = list(sibling_rows)
        if all(row.id != disbursement.id for row in target_rows):
            target_rows.insert(0, disbursement)

        any_changed = False
        if payload.status == DisbursementStatus.DISBURSED:
            now = datetime.now(timezone.utc)
            rows_to_disburse = [
                row
                for row in target_rows
                if row.status
                not in {DisbursementStatus.DISBURSED, DisbursementStatus.COMPLETED}
            ]
            if rows_to_disburse:
                disburse_total = round(
                    sum(float(row.amount or 0.0) for row in rows_to_disburse), 2
                )
                balances = await self._get_wallet_balances()
                if balances["available_balance"] + 0.01 < disburse_total:
                    raise HTTPException(
                        status_code=http_status.HTTP_400_BAD_REQUEST,
                        detail=(
                            f"Insufficient disbursement wallet balance. "
                            f"Available: ₦{balances['available_balance']:,.2f}, "
                            f"Required: ₦{disburse_total:,.2f}."
                        ),
                    )

                # Execute mock disbursement transfer (bypasses live Paystack resolve-account & transfer)
                coop_user = (
                    await self.session.execute(
                        select(User)
                        .options(selectinload(User.cooperative_profile))
                        .where(User.id == disbursement.cooperative_id)
                    )
                ).unique().scalars().first()
                profile = (
                    getattr(coop_user, "cooperative_profile", None)
                    if coop_user
                    else None
                )
                acct_num = (getattr(profile, "account_number", None) or "").strip()
                bank_name = (getattr(profile, "bank_name", None) or "").strip()
                acct_name = (
                    (getattr(profile, "account_name", None) or "").strip()
                    or _get_cooperative_display_name(coop_user)
                    or "Cooperative"
                )
                payout = self._mock_disbursement_transfer(
                    account_number=acct_num or "0000000000",
                    bank_code=resolve_bank_code(bank_name) or "MOCK",
                    account_name=acct_name,
                )
                base_ref = payout["transfer_code"]

                for idx, row in enumerate(rows_to_disburse, start=1):
                    row.status = DisbursementStatus.DISBURSED
                    row.disbursement_date = now
                    row.recorded_by_id = admin_user.id
                    row.transaction_reference = (
                        base_ref if len(rows_to_disburse) == 1 else f"{base_ref}-{idx}"
                    )
                    if payload.notes:
                        row.notes = payload.notes
                    await self._ensure_settlement_for_disbursement(row, admin_user.id)
                    any_changed = True
            else:
                disbursement.recorded_by_id = admin_user.id
                if payload.notes:
                    disbursement.notes = payload.notes

            if milestone is not None:
                milestone.disbursed_at = now
        else:
            for row in target_rows:
                if row.status != payload.status:
                    any_changed = True
                row.status = payload.status
                row.recorded_by_id = admin_user.id
                if payload.notes:
                    row.notes = payload.notes

        if any_changed:
            package_title = await self.session.scalar(
                select(Package.title).where(Package.id == disbursement.package_id)
            )
            await self._notify_package_stakeholders_disbursement(
                package_id=disbursement.package_id,
                package_title=package_title or "your package",
                cooperative_id=disbursement.cooperative_id,
                actor_id=admin_user.id,
                title="Farmer disbursement updated",
                message=(
                    f"A disbursement for package '{package_title or 'your package'}' "
                    f"is now {payload.status.value.title()}."
                ),
                entity_id=disbursement.id,
            )

        await self.session.commit()
        await self.session.refresh(disbursement)
        return disbursement
