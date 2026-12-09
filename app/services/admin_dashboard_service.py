import csv
import io
import math
import uuid
from datetime import date, datetime, time, timezone
from typing import List, Optional

from fastapi import HTTPException, status as http_status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.agreement_model import InvestmentAgreement
from app.models.audit_log_model import AuditLog
from app.models.complaint_model import Complaint, ComplaintAction, ComplaintStatus
from app.models.cooperative_investment_model import Investment, InvestmentStatus
from app.models.disbursement_model import (
    Disbursement,
    DisbursementMilestone,
    DisbursementStatus,
    MilestoneStatus,
)
from app.models.farmer_model import Farmer, FarmerVerificationStatus
from app.models.package_model import Package, PackageReviewStatus, PackageStatus
from app.models.settlement_model import Settlement, SettlementStatus
from app.models.user_model import User, UserRole, VerificationStatus
from app.models.wallet_model import Transaction, Wallet
from app.schemas.admin_dashboard_schema import (
    AdminAccountSummary,
    AdminDashboardOverviewResponse,
    AdminFundingPipelineResponse,
    AdminReportResponse,
    AdminWorkQueueResponse,
    AuditLogCategoryCount,
    AuditLogDetailResponse,
    AuditLogGenerateRequest,
    AuditLogGenerateResponse,
    AuditLogItem,
    AuditLogSummaryResponse,
    FundingPipelineBar,
    PackageStatusSlice,
    PaginatedAuditLogResponse,
    PaginatedPendingVerificationResponse,
    PaginatedRiskCasesResponse,
    PendingVerificationItem,
    PlatformOverviewMetrics,
    RiskCaseItem,
    WorkQueueCardItem,
)
from app.services.audit_log_service import add_audit_log
from app.services.package_service import PackageService
from app.services.settlement_service import SettlementService


class AdminDashboardService:
    def __init__(self, db: AsyncSession):
        self.db = db

    @staticmethod
    def _initial(email_or_name: Optional[str]) -> str:
        text = (email_or_name or "S").strip()
        return text[0].upper() if text else "S"

    @staticmethod
    def _as_utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    async def _overdue_settlements(self) -> List[Settlement]:
        rows = (
            await self.db.execute(
                select(Settlement)
                .options(
                    selectinload(Settlement.package),
                    selectinload(Settlement.farmer),
                    selectinload(Settlement.disbursement),
                )
                .where(
                    Settlement.status.in_(
                        (
                            SettlementStatus.ONGOING,
                            SettlementStatus.PENDING,
                            SettlementStatus.DISBURSED,
                            SettlementStatus.OVERDUE,
                        )
                    )
                )
            )
        ).scalars().unique().all()
        today = datetime.now(timezone.utc).date()
        overdue = []
        for row in rows:
            if row.status == SettlementStatus.OVERDUE:
                overdue.append(row)
                continue
            due = SettlementService._settlement_due_date(row)
            if due and due < today:
                overdue.append(row)
        return overdue

    async def get_metrics(self) -> PlatformOverviewMetrics:
        await PackageService.close_expired_packages(self.db)

        registered_users = int(
            (await self.db.execute(select(func.count(User.id)))).scalar_one()
        )
        total_cooperatives = int(
            (
                await self.db.execute(
                    select(func.count(User.id)).where(User.role == UserRole.COOPERATIVE)
                )
            ).scalar_one()
        )
        verified_cooperatives = int(
            (
                await self.db.execute(
                    select(func.count(User.id)).where(
                        User.role == UserRole.COOPERATIVE,
                        User.verification_status == VerificationStatus.APPROVED,
                    )
                )
            ).scalar_one()
        )
        total_investors = int(
            (
                await self.db.execute(
                    select(func.count(User.id)).where(User.role == UserRole.INVESTOR)
                )
            ).scalar_one()
        )
        verified_investors = int(
            (
                await self.db.execute(
                    select(func.count(User.id)).where(
                        User.role == UserRole.INVESTOR,
                        User.verification_status == VerificationStatus.APPROVED,
                    )
                )
            ).scalar_one()
        )
        total_packages = int(
            (await self.db.execute(select(func.count(Package.id)))).scalar_one()
        )
        verified_packages = int(
            (
                await self.db.execute(
                    select(func.count(Package.id)).where(
                        Package.review_status == PackageReviewStatus.APPROVED
                    )
                )
            ).scalar_one()
        )
        total_farmers = int(
            (await self.db.execute(select(func.count(Farmer.id)))).scalar_one()
        )
        verified_farmers = int(
            (
                await self.db.execute(
                    select(func.count(Farmer.id)).where(
                        Farmer.verification_status == FarmerVerificationStatus.APPROVED
                    )
                )
            ).scalar_one()
        )

        return PlatformOverviewMetrics(
            registered_users=registered_users,
            verified_cooperatives=verified_cooperatives,
            total_cooperatives=total_cooperatives,
            verified_investors=verified_investors,
            total_investors=total_investors,
            verified_packages=verified_packages,
            total_packages=total_packages,
            verified_farmers=verified_farmers,
            total_farmers=total_farmers,
        )

    async def get_work_queue(self) -> AdminWorkQueueResponse:
        pending_investors = int(
            (
                await self.db.execute(
                    select(func.count(User.id)).where(
                        User.role == UserRole.INVESTOR,
                        User.verification_status == VerificationStatus.PENDING,
                    )
                )
            ).scalar_one()
        )
        pending_farmers = int(
            (
                await self.db.execute(
                    select(func.count(Farmer.id)).where(
                        Farmer.verification_status == FarmerVerificationStatus.PENDING
                    )
                )
            ).scalar_one()
        )
        cooperatives_awaiting_review = int(
            (
                await self.db.execute(
                    select(func.count(User.id)).where(
                        User.role == UserRole.COOPERATIVE,
                        User.verification_status == VerificationStatus.PENDING,
                    )
                )
            ).scalar_one()
        )
        users_awaiting_verification = pending_investors + pending_farmers

        applications_to_review = int(
            (
                await self.db.execute(
                    select(func.count(Package.id)).where(
                        Package.review_status == PackageReviewStatus.PENDING_ADMIN
                    )
                )
            ).scalar_one()
        )
        milestones_awaiting_approval = int(
            (
                await self.db.execute(
                    select(func.count(DisbursementMilestone.id)).where(
                        DisbursementMilestone.status == MilestoneStatus.PENDING
                    )
                )
            ).scalar_one()
        )
        approved_milestones_ready = int(
            (
                await self.db.execute(
                    select(func.count(DisbursementMilestone.id)).where(
                        DisbursementMilestone.status == MilestoneStatus.APPROVED,
                        DisbursementMilestone.disbursed_at.is_(None),
                    )
                )
            ).scalar_one()
        )
        reviewing_disbursements = int(
            (
                await self.db.execute(
                    select(func.count(Disbursement.id)).where(
                        Disbursement.tranche_number.is_not(None),
                        Disbursement.status == DisbursementStatus.REVIEWING,
                        Disbursement.milestone_id.is_(None),
                    )
                )
            ).scalar_one()
        )
        disbursements_awaiting_approval = (
            approved_milestones_ready + reviewing_disbursements
        )

        reconciliations_pending_receipt = int(
            (
                await self.db.execute(
                    select(func.count(Settlement.id)).where(
                        Settlement.status == SettlementStatus.REVIEWING
                    )
                )
            ).scalar_one()
        )
        reconciliations_ready_for_payout = int(
            (
                await self.db.execute(
                    select(func.count(Settlement.id)).where(
                        Settlement.status == SettlementStatus.SETTLED,
                        Settlement.receipt_verified_by_id.is_not(None),
                        Settlement.investors_paid_at.is_(None),
                    )
                )
            ).scalar_one()
        )
        reconciliations = (
            reconciliations_pending_receipt + reconciliations_ready_for_payout
        )

        overdue_settlements = await self._overdue_settlements()
        escalated_complaints = int(
            (
                await self.db.execute(
                    select(func.count(Complaint.id)).where(
                        Complaint.status == ComplaintStatus.ESCALATED
                    )
                )
            ).scalar_one()
        )
        open_risk_cases = len(overdue_settlements) + escalated_complaints

        open_complaints = int(
            (
                await self.db.execute(
                    select(func.count(Complaint.id)).where(
                        Complaint.status != ComplaintStatus.RESOLVED
                    )
                )
            ).scalar_one()
        )

        def _subtitle(count: int, active_text: str) -> str:
            return active_text if count > 0 else "Nothing waiting"

        cards = [
            WorkQueueCardItem(
                key="users_awaiting_verification",
                label="Users awaiting verification",
                count=users_awaiting_verification,
                subtitle=_subtitle(users_awaiting_verification, "Registrations to check"),
                route="/admin/dashboard/users-awaiting-verification",
            ),
            WorkQueueCardItem(
                key="cooperatives_awaiting_review",
                label="Cooperatives awaiting review",
                count=cooperatives_awaiting_review,
                subtitle=_subtitle(cooperatives_awaiting_review, "Cooperatives to check"),
                route="/admin/cooperatives/pending",
            ),
            WorkQueueCardItem(
                key="applications_to_review",
                label="Applications to review",
                count=applications_to_review,
                subtitle=_subtitle(applications_to_review, "Packages to review"),
                route="/admin/packages/pending",
            ),
            WorkQueueCardItem(
                key="milestones_awaiting_approval",
                label="Milestones awaiting approval",
                count=milestones_awaiting_approval,
                subtitle=_subtitle(milestones_awaiting_approval, "Milestones to check"),
                route="/admin/milestones/pending",
            ),
            WorkQueueCardItem(
                key="disbursements_awaiting_approval",
                label="Disbursements awaiting approval",
                count=disbursements_awaiting_approval,
                subtitle=_subtitle(disbursements_awaiting_approval, "Tranches ready to disburse"),
                route="/admin/disbursements/wallet/overview",
            ),
            WorkQueueCardItem(
                key="reconciliations",
                label="Reconciliations",
                count=reconciliations,
                subtitle=_subtitle(reconciliations, "Settlements to verify or pay"),
                route="/settlements/pending-verification",
            ),
            WorkQueueCardItem(
                key="open_risk_cases",
                label="Open risk cases",
                count=open_risk_cases,
                subtitle=_subtitle(open_risk_cases, "Risk items requiring attention"),
                route="/admin/dashboard/risk-cases",
            ),
            WorkQueueCardItem(
                key="open_complaints",
                label="Open complaints",
                count=open_complaints,
                subtitle=_subtitle(open_complaints, "Complaints to resolve"),
                route="/complaints",
            ),
        ]

        total_pending = sum(card.count for card in cards)
        return AdminWorkQueueResponse(
            users_awaiting_verification=users_awaiting_verification,
            pending_investors=pending_investors,
            pending_farmers=pending_farmers,
            cooperatives_awaiting_review=cooperatives_awaiting_review,
            applications_to_review=applications_to_review,
            milestones_awaiting_approval=milestones_awaiting_approval,
            disbursements_awaiting_approval=disbursements_awaiting_approval,
            reconciliations=reconciliations,
            reconciliations_pending_receipt=reconciliations_pending_receipt,
            reconciliations_ready_for_payout=reconciliations_ready_for_payout,
            open_risk_cases=open_risk_cases,
            open_complaints=open_complaints,
            total_pending_items=total_pending,
            cards=cards,
        )

    async def get_funding_pipeline(self) -> AdminFundingPipelineResponse:
        await PackageService.close_expired_packages(self.db)

        packages = (await self.db.execute(select(Package))).scalars().all()
        total_packages = len(packages)

        in_review = 0
        approved_or_open = 0
        closed = 0
        ongoing = 0
        completed = 0
        rejected = 0

        for pkg in packages:
            if pkg.review_status == PackageReviewStatus.REJECTED:
                rejected += 1
            elif pkg.review_status in {
                PackageReviewStatus.PENDING_ADMIN,
                PackageReviewStatus.PENDING_COOPERATIVE,
            }:
                in_review += 1
            elif pkg.status == PackageStatus.ACTIVE:
                approved_or_open += 1
            elif pkg.status == PackageStatus.CLOSED:
                closed += 1
            elif pkg.status == PackageStatus.DISBURSED:
                ongoing += 1
            elif pkg.status == PackageStatus.COMPLETED:
                completed += 1
            else:
                in_review += 1

        packages_by_status = [
            PackageStatusSlice(key="in_review", label="In review", count=in_review),
            PackageStatusSlice(
                key="approved_or_open",
                label="Approved or open",
                count=approved_or_open,
            ),
            PackageStatusSlice(key="closed", label="Closed", count=closed),
            PackageStatusSlice(key="ongoing", label="Ongoing", count=ongoing),
            PackageStatusSlice(key="completed", label="Completed", count=completed),
            PackageStatusSlice(key="rejected", label="Rejected", count=rejected),
        ]

        invested_amount = round(
            float(
                (
                    await self.db.execute(
                        select(func.coalesce(func.sum(Investment.amount), 0.0))
                    )
                ).scalar_one()
            ),
            2,
        )
        disbursed_amount = round(
            float(
                (
                    await self.db.execute(
                        select(func.coalesce(func.sum(Disbursement.amount), 0.0)).where(
                            Disbursement.tranche_number.is_not(None),
                            Disbursement.status.in_(
                                (
                                    DisbursementStatus.DISBURSED,
                                    DisbursementStatus.COMPLETED,
                                )
                            )
                        )
                    )
                ).scalar_one()
            ),
            2,
        )
        reconciled_amount = round(
            float(
                (
                    await self.db.execute(
                        select(
                            func.coalesce(func.sum(Settlement.amount_settled), 0.0)
                        ).where(Settlement.status == SettlementStatus.SETTLED)
                    )
                ).scalar_one()
            ),
            2,
        )
        paid_to_investors_amount = round(
            float(
                (
                    await self.db.execute(
                        select(
                            func.coalesce(func.sum(Settlement.amount_settled), 0.0)
                        ).where(
                            Settlement.status == SettlementStatus.SETTLED,
                            Settlement.investors_paid_at.is_not(None),
                        )
                    )
                ).scalar_one()
            ),
            2,
        )

        if invested_amount > 0:
            invested_pct = 100.0
            disbursed_pct = round(min((disbursed_amount / invested_amount) * 100.0, 100.0), 2)
            reconciled_pct = round(min((reconciled_amount / invested_amount) * 100.0, 100.0), 2)
        else:
            invested_pct = 0.0
            disbursed_pct = 0.0
            reconciled_pct = 0.0

        bars = [
            FundingPipelineBar(
                key="invested",
                label="Invested",
                amount=invested_amount,
                percentage=invested_pct,
            ),
            FundingPipelineBar(
                key="disbursed",
                label="Disbursed",
                amount=disbursed_amount,
                percentage=disbursed_pct,
            ),
            FundingPipelineBar(
                key="reconciled",
                label="Reconciled",
                amount=reconciled_amount,
                percentage=reconciled_pct,
            ),
        ]

        return AdminFundingPipelineResponse(
            total_packages=total_packages,
            in_review=in_review,
            approved_or_open=approved_or_open,
            closed=closed,
            ongoing=ongoing,
            completed=completed,
            rejected=rejected,
            packages_by_status=packages_by_status,
            invested_amount=invested_amount,
            disbursed_amount=disbursed_amount,
            reconciled_amount=reconciled_amount,
            paid_to_investors_amount=paid_to_investors_amount,
            invested_percentage=invested_pct,
            disbursed_percentage=disbursed_pct,
            reconciled_percentage=reconciled_pct,
            bars=bars,
        )

    def _serialize_audit_log(self, log: AuditLog) -> AuditLogItem:
        return AuditLogItem(
            id=log.id,
            actor_id=log.actor_id,
            actor_email=log.actor_email,
            actor_name=log.actor_name,
            actor_initial=self._initial(log.actor_email or log.actor_name),
            action=log.action,
            description=log.description,
            category=log.category,
            entity_type=log.entity_type,
            entity_id=log.entity_id,
            metadata_json=log.metadata_json,
            created_at=log.created_at,
        )

    async def _synthesize_fallback_activity(self, limit: int = 10) -> List[AuditLogItem]:
        """Fallback feed from core tables when no explicit audit_logs exist yet."""
        items: List[AuditLogItem] = []

        farmers = (
            await self.db.execute(
                select(Farmer)
                .options(selectinload(Farmer.cooperative))
                .order_by(Farmer.updated_at.desc())
                .limit(limit)
            )
        ).scalars().all()
        for farmer in farmers:
            coop_email = farmer.cooperative.email if farmer.cooperative else "cooperative@collabfarm.com"
            cat_val = getattr(farmer.farming_category, "value", farmer.farming_category) or "General"
            items.append(
                AuditLogItem(
                    id=farmer.id,
                    actor_id=farmer.cooperative_id,
                    actor_email=coop_email,
                    actor_name=farmer.cooperative.full_name if farmer.cooperative else None,
                    actor_initial=self._initial(coop_email),
                    action="Farmer added",
                    description=f"{farmer.full_name} added. Farming category: {str(cat_val).replace('_', ' ').title()}",
                    category="Farmer",
                    entity_type="farmer",
                    entity_id=farmer.id,
                    created_at=farmer.created_at,
                )
            )

        packages = (
            await self.db.execute(
                select(Package)
                .options(selectinload(Package.cooperative))
                .order_by(Package.created_at.desc())
                .limit(limit)
            )
        ).scalars().all()
        for pkg in packages:
            coop_email = pkg.cooperative.email if pkg.cooperative else "cooperative@collabfarm.com"
            items.append(
                AuditLogItem(
                    id=pkg.id,
                    actor_id=pkg.cooperative_id,
                    actor_email=coop_email,
                    actor_name=pkg.cooperative.full_name if pkg.cooperative else None,
                    actor_initial=self._initial(coop_email),
                    action="Package created",
                    description=f"Package '{pkg.title}' submitted ({pkg.review_status.value}).",
                    category="Package",
                    entity_type="package",
                    entity_id=pkg.id,
                    created_at=pkg.created_at,
                )
            )

        items.sort(key=lambda x: self._as_utc(x.created_at).timestamp(), reverse=True)
        return items[:limit]

    async def get_recent_activity(self, limit: int = 6) -> List[AuditLogItem]:
        logs = (
            await self.db.execute(
                select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)
            )
        ).scalars().all()
        if logs:
            return [self._serialize_audit_log(log) for log in logs]
        return await self._synthesize_fallback_activity(limit=limit)

    async def list_audit_logs(
        self,
        *,
        search: Optional[str] = None,
        category: Optional[str] = None,
        action: Optional[str] = None,
        actor_email: Optional[str] = None,
        actor_id: Optional[uuid.UUID] = None,
        entity_type: Optional[str] = None,
        entity_id: Optional[uuid.UUID] = None,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> PaginatedAuditLogResponse:
        query = select(AuditLog)
        if search and search.strip():
            term = f"%{search.strip()}%"
            query = query.where(
                or_(
                    AuditLog.actor_email.ilike(term),
                    AuditLog.actor_name.ilike(term),
                    AuditLog.action.ilike(term),
                    AuditLog.description.ilike(term),
                    AuditLog.category.ilike(term),
                )
            )
        if category and category.strip():
            query = query.where(AuditLog.category.ilike(f"%{category.strip()}%"))
        if action and action.strip():
            query = query.where(AuditLog.action.ilike(f"%{action.strip()}%"))
        if actor_email and actor_email.strip():
            query = query.where(AuditLog.actor_email.ilike(f"%{actor_email.strip()}%"))
        if actor_id is not None:
            query = query.where(AuditLog.actor_id == actor_id)
        if entity_type and entity_type.strip():
            query = query.where(AuditLog.entity_type.ilike(f"%{entity_type.strip()}%"))
        if entity_id is not None:
            query = query.where(AuditLog.entity_id == entity_id)
        if start_date:
            query = query.where(AuditLog.created_at >= start_date)
        if end_date:
            query = query.where(AuditLog.created_at <= end_date)

        total = int(
            (
                await self.db.execute(select(func.count()).select_from(query.subquery()))
            ).scalar_one()
        )
        offset = (page - 1) * page_size
        rows = (
            await self.db.execute(
                query.order_by(AuditLog.created_at.desc()).offset(offset).limit(page_size)
            )
        ).scalars().all()

        return PaginatedAuditLogResponse(
            items=[self._serialize_audit_log(row) for row in rows],
            total=total,
            page=page,
            page_size=page_size,
            total_pages=math.ceil(total / page_size) if total else 0,
        )

    async def get_audit_log_summary(self) -> AuditLogSummaryResponse:
        total_logs = int(
            (await self.db.execute(select(func.count(AuditLog.id)))).scalar_one()
        )
        cat_rows = (
            await self.db.execute(
                select(AuditLog.category, func.count(AuditLog.id))
                .group_by(AuditLog.category)
                .order_by(func.count(AuditLog.id).desc())
            )
        ).all()
        latest_at = (
            await self.db.execute(select(func.max(AuditLog.created_at)))
        ).scalar_one()
        return AuditLogSummaryResponse(
            total_logs=total_logs,
            categories=[
                AuditLogCategoryCount(category=cat, count=int(cnt))
                for cat, cnt in cat_rows
            ],
            latest_log_at=latest_at,
        )

    async def _hydrate_related_entity(
        self, entity_type: Optional[str], entity_id: Optional[uuid.UUID]
    ) -> Optional[dict]:
        if not entity_type or not entity_id:
            return None
        etype = entity_type.strip().lower()
        if etype == "user":
            u = (
                await self.db.execute(select(User).where(User.id == entity_id))
            ).unique().scalars().first()
            if not u:
                return None
            return {
                "type": "user",
                "id": str(u.id),
                "email": u.email,
                "full_name": u.full_name,
                "role": getattr(u.role, "value", str(u.role)),
                "verification_status": getattr(
                    u.verification_status, "value", str(u.verification_status)
                ),
                "is_verified": bool(u.is_verified),
            }
        if etype == "farmer":
            f = (
                await self.db.execute(select(Farmer).where(Farmer.id == entity_id))
            ).scalars().first()
            if not f:
                return None
            return {
                "type": "farmer",
                "id": str(f.id),
                "farmer_code": f.farmer_code,
                "full_name": f.full_name,
                "email": f.email,
                "farming_category": str(
                    getattr(f.farming_category, "value", f.farming_category)
                ),
                "verification_status": str(
                    getattr(f.verification_status, "value", f.verification_status)
                ),
            }
        if etype == "package":
            p = (
                await self.db.execute(select(Package).where(Package.id == entity_id))
            ).scalars().first()
            if not p:
                return None
            return {
                "type": "package",
                "id": str(p.id),
                "package_code": p.package_code,
                "title": p.title,
                "category": str(getattr(p.category, "value", p.category)),
                "fund_amount": float(p.fund_amount or 0.0),
                "expected_roi": float(p.expected_roi or 0.0),
                "status": str(getattr(p.status, "value", p.status)),
                "review_status": str(
                    getattr(p.review_status, "value", p.review_status)
                ),
            }
        if etype == "investment":
            inv = (
                await self.db.execute(
                    select(Investment)
                    .options(
                        selectinload(Investment.package),
                        selectinload(Investment.investor),
                    )
                    .where(Investment.id == entity_id)
                )
            ).unique().scalars().first()
            if not inv:
                return None
            return {
                "type": "investment",
                "id": str(inv.id),
                "transaction_reference": inv.transaction_reference,
                "amount": float(inv.amount or 0.0),
                "status": str(getattr(inv.status, "value", inv.status)),
                "package_id": str(inv.package_id),
                "package_title": inv.package.title if inv.package else None,
                "investor_email": inv.investor.email if inv.investor else None,
            }
        if etype == "investment_agreement":
            agr = (
                await self.db.execute(
                    select(InvestmentAgreement)
                    .options(selectinload(InvestmentAgreement.package))
                    .where(InvestmentAgreement.id == entity_id)
                )
            ).scalars().first()
            if not agr:
                return None
            return {
                "type": "investment_agreement",
                "id": str(agr.id),
                "reference": agr.reference,
                "agreement_version": agr.agreement_version,
                "amount": float(agr.amount) if agr.amount is not None else None,
                "package_id": str(agr.package_id),
                "package_title": agr.package.title if agr.package else None,
                "investment_id": str(agr.investment_id) if agr.investment_id else None,
                "accepted_at": agr.accepted_at.isoformat() if agr.accepted_at else None,
            }
        if etype == "milestone":
            ms = (
                await self.db.execute(
                    select(DisbursementMilestone)
                    .options(selectinload(DisbursementMilestone.package))
                    .where(DisbursementMilestone.id == entity_id)
                )
            ).scalars().first()
            if not ms:
                return None
            return {
                "type": "milestone",
                "id": str(ms.id),
                "title": ms.title,
                "tranche_number": ms.tranche_number,
                "tranche_name": ms.tranche_name,
                "tranche_amount": float(ms.tranche_amount or 0.0),
                "status": str(getattr(ms.status, "value", ms.status)),
                "package_id": str(ms.package_id),
                "package_title": ms.package.title if ms.package else None,
                "disbursed_at": ms.disbursed_at.isoformat() if ms.disbursed_at else None,
            }
        if etype == "disbursement":
            d = (
                await self.db.execute(
                    select(Disbursement)
                    .options(
                        selectinload(Disbursement.package),
                        selectinload(Disbursement.farmer),
                    )
                    .where(Disbursement.id == entity_id)
                )
            ).scalars().first()
            if not d:
                return None
            return {
                "type": "disbursement",
                "id": str(d.id),
                "transaction_reference": d.transaction_reference,
                "tranche_number": d.tranche_number,
                "tranche_name": d.tranche_name,
                "amount": float(d.amount or 0.0),
                "status": str(getattr(d.status, "value", d.status)),
                "package_id": str(d.package_id),
                "package_title": d.package.title if d.package else None,
                "farmer_name": d.farmer.full_name if d.farmer else None,
            }
        if etype == "settlement":
            s = (
                await self.db.execute(
                    select(Settlement)
                    .options(
                        selectinload(Settlement.package),
                        selectinload(Settlement.farmer),
                    )
                    .where(Settlement.id == entity_id)
                )
            ).scalars().first()
            if not s:
                return None
            return {
                "type": "settlement",
                "id": str(s.id),
                "reference": s.reference,
                "amount_settled": float(s.amount_settled or 0.0),
                "amount_due": float(SettlementService._amount_due(s)) if s.package else float(s.amount_settled or 0.0),
                "status": str(getattr(s.status, "value", s.status)),
                "package_id": str(s.package_id),
                "package_title": s.package.title if s.package else None,
                "farmer_name": s.farmer.full_name if s.farmer else None,
                "investors_paid": s.investors_paid_at is not None,
            }
        if etype == "transaction":
            tx = (
                await self.db.execute(
                    select(Transaction).where(Transaction.id == entity_id)
                )
            ).scalars().first()
            if not tx:
                return None
            return {
                "type": "transaction",
                "id": str(tx.id),
                "reference": tx.reference,
                "amount": float(tx.amount or 0.0),
                "transaction_type": str(getattr(tx.type, "value", tx.type)),
                "status": str(getattr(tx.status, "value", tx.status)),
                "description": tx.description,
            }
        if etype == "complaint":
            c = (
                await self.db.execute(
                    select(Complaint).where(Complaint.id == entity_id)
                )
            ).scalars().first()
            if not c:
                return None
            return {
                "type": "complaint",
                "id": str(c.id),
                "reference": c.reference,
                "subject": c.subject,
                "category": str(getattr(c.category, "value", c.category)),
                "status": str(getattr(c.status, "value", c.status)),
            }
        return None

    async def get_audit_log_detail(
        self, log_id: uuid.UUID
    ) -> AuditLogDetailResponse:
        log = (
            await self.db.execute(
                select(AuditLog)
                .options(selectinload(AuditLog.actor))
                .where(AuditLog.id == log_id)
            )
        ).unique().scalars().first()
        if not log:
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail="Audit log entry not found.",
            )
        actor_role = None
        if log.actor is not None:
            actor_role = getattr(log.actor.role, "value", str(log.actor.role))
        related = await self._hydrate_related_entity(log.entity_type, log.entity_id)
        base = self._serialize_audit_log(log)
        return AuditLogDetailResponse(
            **base.model_dump(),
            actor_role=actor_role,
            related_entity=related,
        )

    async def generate_audit_logs(
        self,
        *,
        admin: User,
        payload: Optional[AuditLogGenerateRequest] = None,
    ) -> AuditLogGenerateResponse:
        """
        Scan all platform activity tables and idempotently generate persistent
        AuditLog entries for every historical or unlogged event across the system.
        """
        req = payload or AuditLogGenerateRequest()
        allowed_cats = (
            {c.strip().lower() for c in req.categories if c and c.strip()}
            if req.categories
            else None
        )

        def _want(cat: str) -> bool:
            return allowed_cats is None or cat.lower() in allowed_cats

        def _in_range(dt: Optional[datetime]) -> bool:
            if dt is None:
                return True
            dt_utc = self._as_utc(dt)
            if req.start_date and dt_utc < self._as_utc(req.start_date):
                return False
            if req.end_date and dt_utc > self._as_utc(req.end_date):
                return False
            return True

        # Load existing source_keys & (entity_type, entity_id, action) to stay strictly idempotent
        existing_rows = (
            await self.db.execute(
                select(
                    AuditLog.entity_type,
                    AuditLog.entity_id,
                    AuditLog.action,
                    AuditLog.metadata_json,
                )
            )
        ).all()
        existing_source_keys: set[str] = set()
        existing_tuples: set[tuple] = set()
        for etype, eid, act, meta in existing_rows:
            if isinstance(meta, dict) and meta.get("source_key"):
                existing_source_keys.add(str(meta["source_key"]))
            if etype and eid and act:
                existing_tuples.add((etype, str(eid), act.lower()))

        generated_count = 0
        skipped_count = 0
        breakdown: dict[str, int] = {}

        def _queue(
            *,
            source_key: str,
            actor: Optional[User],
            action: str,
            description: str,
            category: str,
            entity_type: str,
            entity_id: uuid.UUID,
            created_at: Optional[datetime],
            metadata: dict,
            actor_email_fallback: str = "system@collabfarm.com",
        ) -> None:
            nonlocal generated_count, skipped_count
            if not _in_range(created_at):
                return
            tup = (entity_type, str(entity_id), action.lower())
            if source_key in existing_source_keys or tup in existing_tuples:
                skipped_count += 1
                return
            meta_payload = {"source_key": source_key, "generated": True, **metadata}
            add_audit_log(
                self.db,
                actor=actor,
                action=action,
                description=description,
                category=category,
                entity_type=entity_type,
                entity_id=entity_id,
                metadata_json=meta_payload,
                actor_email_fallback=actor_email_fallback,
                created_at=created_at,
            )
            existing_source_keys.add(source_key)
            existing_tuples.add(tup)
            generated_count += 1
            breakdown[category] = breakdown.get(category, 0) + 1

        # 1. Users (registrations & KYC approvals/rejections)
        if _want("User") or _want("User verification"):
            users = (await self.db.execute(select(User))).unique().scalars().all()
            for u in users:
                role_str = getattr(u.role, "value", str(u.role))
                if _want("User"):
                    _queue(
                        source_key=f"user:registered:{u.id}",
                        actor=u,
                        action="User registered",
                        description=f"{u.full_name} ({role_str}) registered an account.",
                        category="User",
                        entity_type="user",
                        entity_id=u.id,
                        created_at=u.created_at,
                        metadata={"role": role_str, "email": u.email, "is_verified": bool(u.is_verified)},
                    )
                if _want("User verification") and u.verification_status in {
                    VerificationStatus.APPROVED,
                    VerificationStatus.REJECTED,
                }:
                    vstat = u.verification_status.value
                    _queue(
                        source_key=f"user:verification:{u.id}:{vstat}",
                        actor=admin,
                        action=f"Verification {vstat}",
                        description=f"{u.full_name} ({role_str}) KYC verification status: {vstat.title()}.",
                        category="User verification",
                        entity_type="user",
                        entity_id=u.id,
                        created_at=u.updated_at or u.created_at,
                        metadata={"role": role_str, "verification_status": vstat},
                    )

        # 2. Farmers
        if _want("Farmer"):
            farmers = (
                await self.db.execute(
                    select(Farmer).options(selectinload(Farmer.cooperative))
                )
            ).unique().scalars().all()
            for f in farmers:
                cat_val = str(getattr(f.farming_category, "value", f.farming_category) or "General")
                _queue(
                    source_key=f"farmer:added:{f.id}",
                    actor=f.cooperative,
                    action="Farmer added",
                    description=f"{f.full_name} ({f.farmer_code}) added. Category: {cat_val.replace('_', ' ').title()}.",
                    category="Farmer",
                    entity_type="farmer",
                    entity_id=f.id,
                    created_at=f.created_at,
                    metadata={"farmer_code": f.farmer_code, "farming_category": cat_val},
                )
                if f.verification_status in {
                    FarmerVerificationStatus.APPROVED,
                    FarmerVerificationStatus.REJECTED,
                }:
                    fstat = f.verification_status.value
                    _queue(
                        source_key=f"farmer:verification:{f.id}:{fstat}",
                        actor=admin,
                        action=f"Farmer verification {fstat}",
                        description=f"Farmer {f.full_name} ({f.farmer_code}) verification {fstat}.",
                        category="Farmer",
                        entity_type="farmer",
                        entity_id=f.id,
                        created_at=f.updated_at or f.created_at,
                        metadata={"farmer_code": f.farmer_code, "verification_status": fstat},
                    )

        # 3. Packages
        if _want("Package"):
            packages = (
                await self.db.execute(
                    select(Package).options(selectinload(Package.cooperative))
                )
            ).unique().scalars().all()
            for p in packages:
                _queue(
                    source_key=f"package:created:{p.id}",
                    actor=p.cooperative,
                    action="Package created",
                    description=f"Package '{p.title}' ({p.package_code}) created for ₦{float(p.fund_amount or 0):,.2f}.",
                    category="Package",
                    entity_type="package",
                    entity_id=p.id,
                    created_at=p.created_at,
                    metadata={
                        "package_code": p.package_code,
                        "fund_amount": float(p.fund_amount or 0.0),
                        "category": str(getattr(p.category, "value", p.category)),
                    },
                )
                if p.review_status in {
                    PackageReviewStatus.APPROVED,
                    PackageReviewStatus.REJECTED,
                }:
                    rstat = p.review_status.value.lower()
                    _queue(
                        source_key=f"package:reviewed:{p.id}:{rstat}",
                        actor=admin,
                        action=f"Package {rstat}",
                        description=f"Package '{p.title}' ({p.package_code}) was {rstat}.",
                        category="Package",
                        entity_type="package",
                        entity_id=p.id,
                        created_at=p.updated_at or p.created_at,
                        metadata={"package_code": p.package_code, "review_status": rstat},
                    )

        # 4. Investment Agreements
        if _want("Agreement"):
            agreements = (
                await self.db.execute(
                    select(InvestmentAgreement).options(
                        selectinload(InvestmentAgreement.investor),
                        selectinload(InvestmentAgreement.package),
                    )
                )
            ).unique().scalars().all()
            for agr in agreements:
                pkg_title = agr.package.title if agr.package else "Package"
                _queue(
                    source_key=f"agreement:accepted:{agr.id}",
                    actor=agr.investor,
                    action="Investment agreement accepted",
                    description=(
                        f"Accepted terms & risk disclosures (v{agr.agreement_version}) "
                        f"for '{pkg_title}' ({agr.reference})."
                    ),
                    category="Agreement",
                    entity_type="investment_agreement",
                    entity_id=agr.id,
                    created_at=agr.accepted_at or agr.created_at,
                    metadata={
                        "reference": agr.reference,
                        "agreement_version": agr.agreement_version,
                        "package_id": str(agr.package_id),
                        "investment_id": str(agr.investment_id) if agr.investment_id else None,
                        "amount": float(agr.amount) if agr.amount is not None else None,
                    },
                )

        # 5. Investments
        if _want("Investment"):
            investments = (
                await self.db.execute(
                    select(Investment).options(
                        selectinload(Investment.investor),
                        selectinload(Investment.package),
                    )
                )
            ).unique().scalars().all()
            for inv in investments:
                pkg_title = inv.package.title if inv.package else "Package"
                _queue(
                    source_key=f"investment:created:{inv.id}",
                    actor=inv.investor,
                    action="Investment created",
                    description=(
                        f"Invested ₦{float(inv.amount or 0):,.2f} in '{pkg_title}' "
                        f"({inv.transaction_reference or str(inv.id)[:8]})."
                    ),
                    category="Investment",
                    entity_type="investment",
                    entity_id=inv.id,
                    created_at=inv.created_at,
                    metadata={
                        "amount": float(inv.amount or 0.0),
                        "package_id": str(inv.package_id),
                        "package_title": pkg_title,
                        "transaction_reference": inv.transaction_reference,
                        "status": str(getattr(inv.status, "value", inv.status)),
                    },
                )

        # 6. Wallet Transactions
        if _want("Wallet"):
            tx_rows = (
                await self.db.execute(
                    select(Transaction, Wallet, User)
                    .join(Wallet, Wallet.id == Transaction.wallet_id)
                    .join(User, User.id == Wallet.user_id)
                )
            ).unique().all()
            for tx, _wallet, owner in tx_rows:
                tx_type = str(getattr(tx.type, "value", tx.type))
                tx_status = str(getattr(tx.status, "value", tx.status))
                _queue(
                    source_key=f"wallet:tx:{tx.id}",
                    actor=owner,
                    action=f"Wallet {tx_type.lower()}",
                    description=(
                        f"{tx_type} of ₦{float(tx.amount or 0):,.2f} ({tx_status}) — "
                        f"{tx.description or tx.reference}."
                    ),
                    category="Wallet",
                    entity_type="transaction",
                    entity_id=tx.id,
                    created_at=tx.created_at,
                    metadata={
                        "reference": tx.reference,
                        "amount": float(tx.amount or 0.0),
                        "transaction_type": tx_type,
                        "status": tx_status,
                    },
                )

        # 7. Disbursement Milestones
        if _want("Milestone"):
            milestones = (
                await self.db.execute(
                    select(DisbursementMilestone).options(
                        selectinload(DisbursementMilestone.package),
                        selectinload(DisbursementMilestone.submitted_by),
                        selectinload(DisbursementMilestone.reviewed_by),
                    )
                )
            ).unique().scalars().all()
            for ms in milestones:
                pkg_title = ms.package.title if ms.package else "Package"
                _queue(
                    source_key=f"milestone:submitted:{ms.id}",
                    actor=ms.submitted_by,
                    action="Milestone submitted",
                    description=(
                        f"{ms.tranche_name} (₦{float(ms.tranche_amount or 0):,.2f}) "
                        f"milestone '{ms.title}' submitted for '{pkg_title}'."
                    ),
                    category="Milestone",
                    entity_type="milestone",
                    entity_id=ms.id,
                    created_at=ms.created_at,
                    metadata={
                        "package_id": str(ms.package_id),
                        "tranche_number": ms.tranche_number,
                        "tranche_amount": float(ms.tranche_amount or 0.0),
                    },
                )
                if ms.status in {MilestoneStatus.APPROVED, MilestoneStatus.REJECTED}:
                    mstat = ms.status.value.lower()
                    _queue(
                        source_key=f"milestone:reviewed:{ms.id}:{mstat}",
                        actor=ms.reviewed_by or admin,
                        action=f"Milestone {mstat}",
                        description=f"{ms.tranche_name} on '{pkg_title}' milestone was {mstat}.",
                        category="Milestone",
                        entity_type="milestone",
                        entity_id=ms.id,
                        created_at=ms.reviewed_at or ms.updated_at or ms.created_at,
                        metadata={
                            "package_id": str(ms.package_id),
                            "tranche_number": ms.tranche_number,
                            "status": mstat,
                        },
                    )

        # 8. Tranche Disbursements
        if _want("Disbursement"):
            disbs = (
                await self.db.execute(
                    select(Disbursement)
                    .options(
                        selectinload(Disbursement.package),
                        selectinload(Disbursement.farmer),
                        selectinload(Disbursement.recorded_by),
                    )
                    .where(Disbursement.tranche_number.is_not(None))
                )
            ).unique().scalars().all()
            for d in disbs:
                pkg_title = d.package.title if d.package else "Package"
                farmer_name = d.farmer.full_name if d.farmer else "Farmer"
                dstat = str(getattr(d.status, "value", d.status))
                _queue(
                    source_key=f"disbursement:{d.id}:{dstat.lower()}",
                    actor=d.recorded_by or admin,
                    action=f"Disbursement {dstat.lower()}",
                    description=(
                        f"{d.tranche_name or f'Tranche {d.tranche_number}'} of "
                        f"₦{float(d.amount or 0):,.2f} to {farmer_name} for '{pkg_title}' ({d.transaction_reference})."
                    ),
                    category="Disbursement",
                    entity_type="disbursement",
                    entity_id=d.id,
                    created_at=d.disbursement_date or d.created_at,
                    metadata={
                        "package_id": str(d.package_id),
                        "farmer_id": str(d.farmer_id),
                        "tranche_number": d.tranche_number,
                        "amount": float(d.amount or 0.0),
                        "reference": d.transaction_reference,
                        "status": dstat,
                    },
                )

        # 9. Settlements
        if _want("Settlement"):
            stls = (
                await self.db.execute(
                    select(Settlement).options(
                        selectinload(Settlement.package),
                        selectinload(Settlement.farmer),
                        selectinload(Settlement.returned_by),
                        selectinload(Settlement.receipt_verified_by),
                        selectinload(Settlement.investors_paid_by),
                    )
                )
            ).unique().scalars().all()
            for s in stls:
                pkg_title = s.package.title if s.package else "Package"
                amt_due = float(SettlementService._amount_due(s)) if s.package else float(s.amount_settled or 0.0)
                if s.return_reported_at is not None:
                    _queue(
                        source_key=f"settlement:returned:{s.id}",
                        actor=s.returned_by,
                        action="Settlement return reported",
                        description=f"Cooperative reported ₦{amt_due:,.2f} return ({s.reference}) for '{pkg_title}'.",
                        category="Settlement",
                        entity_type="settlement",
                        entity_id=s.id,
                        created_at=s.return_reported_at,
                        metadata={"reference": s.reference, "amount_due": amt_due, "package_id": str(s.package_id)},
                    )
                if s.status == SettlementStatus.SETTLED and s.receipt_verified_by_id is not None:
                    _queue(
                        source_key=f"settlement:verified:{s.id}",
                        actor=s.receipt_verified_by or admin,
                        action="Settlement receipt verified",
                        description=f"Verified receipt of ₦{amt_due:,.2f} ({s.reference}) for '{pkg_title}'.",
                        category="Settlement",
                        entity_type="settlement",
                        entity_id=s.id,
                        created_at=s.date_settled or s.updated_at or s.created_at,
                        metadata={"reference": s.reference, "amount_due": amt_due, "package_id": str(s.package_id)},
                    )
                if s.investors_paid_at is not None:
                    _queue(
                        source_key=f"settlement:paid_investors:{s.id}",
                        actor=s.investors_paid_by or admin,
                        action="Settlement paid to investors",
                        description=f"Paid ₦{amt_due:,.2f} ({s.reference}) back to investor wallet(s) for '{pkg_title}'.",
                        category="Settlement",
                        entity_type="settlement",
                        entity_id=s.id,
                        created_at=s.investors_paid_at,
                        metadata={"reference": s.reference, "amount_due": amt_due, "package_id": str(s.package_id)},
                    )

        # 10. Complaints & Complaint Actions
        if _want("Complaint"):
            complaints = (
                await self.db.execute(
                    select(Complaint).options(
                        selectinload(Complaint.submitted_by),
                        selectinload(Complaint.actions).selectinload(ComplaintAction.actor),
                    )
                )
            ).unique().scalars().all()
            for cmp_item in complaints:
                _queue(
                    source_key=f"complaint:created:{cmp_item.id}",
                    actor=cmp_item.submitted_by,
                    action="Complaint submitted",
                    description=f"Complaint {cmp_item.reference}: {cmp_item.subject}",
                    category="Complaint",
                    entity_type="complaint",
                    entity_id=cmp_item.id,
                    created_at=cmp_item.created_at,
                    metadata={
                        "reference": cmp_item.reference,
                        "status": str(getattr(cmp_item.status, "value", cmp_item.status)),
                    },
                )
                for act in cmp_item.actions or []:
                    act_desc = getattr(act, "description", None) or act.action
                    _queue(
                        source_key=f"complaint:action:{act.id}",
                        actor=act.actor or admin,
                        action=f"Complaint {act.action.replace('_', ' ')}",
                        description=f"Complaint {cmp_item.reference}: {act_desc}",
                        category="Complaint",
                        entity_type="complaint",
                        entity_id=cmp_item.id,
                        created_at=act.created_at,
                        metadata={"reference": cmp_item.reference, "complaint_action": act.action},
                    )

        await self.db.commit()
        total_audit_logs = int(
            (await self.db.execute(select(func.count(AuditLog.id)))).scalar_one()
        )
        return AuditLogGenerateResponse(
            status="success",
            message=(
                f"Generated {generated_count} new audit log(s) across system activity "
                f"({skipped_count} already recorded)."
            ),
            generated_count=generated_count,
            skipped_existing_count=skipped_count,
            total_audit_logs=total_audit_logs,
            breakdown_by_category=breakdown,
            generated_at=datetime.now(timezone.utc),
        )

    @staticmethod
    def audit_logs_to_csv(items: List[AuditLogItem]) -> str:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "id",
                "created_at",
                "category",
                "action",
                "actor_email",
                "actor_name",
                "entity_type",
                "entity_id",
                "description",
            ]
        )
        for item in items:
            writer.writerow(
                [
                    str(item.id),
                    item.created_at.isoformat() if item.created_at else "",
                    item.category,
                    item.action,
                    item.actor_email,
                    item.actor_name or "",
                    item.entity_type or "",
                    str(item.entity_id) if item.entity_id else "",
                    item.description,
                ]
            )
        return buf.getvalue()

    async def get_overview(self, admin: User) -> AdminDashboardOverviewResponse:
        metrics = await self.get_metrics()
        work_queue = await self.get_work_queue()
        funding_pipeline = await self.get_funding_pipeline()
        recent_activity = await self.get_recent_activity(limit=6)

        return AdminDashboardOverviewResponse(
            admin=AdminAccountSummary(
                id=admin.id,
                email=admin.email,
                full_name=admin.full_name,
                role=admin.role.value if hasattr(admin.role, "value") else str(admin.role),
            ),
            metrics=metrics,
            work_queue=work_queue,
            funding_pipeline=funding_pipeline,
            recent_activity=recent_activity,
        )

    async def list_users_awaiting_verification(
        self,
        *,
        entity_type: Optional[str] = None,
        search: Optional[str] = None,
        page: int = 1,
        page_size: int = 12,
    ) -> PaginatedPendingVerificationResponse:
        filter_type = (entity_type or "").strip().lower()
        needle = (search or "").strip().lower()
        items: List[PendingVerificationItem] = []

        if not filter_type or filter_type in {"investor", "cooperative"}:
            role_filter = []
            if not filter_type or filter_type == "investor":
                role_filter.append(UserRole.INVESTOR)
            if filter_type == "cooperative":
                role_filter.append(UserRole.COOPERATIVE)

            users = (
                await self.db.execute(
                    select(User).where(
                        User.role.in_(role_filter),
                        User.verification_status == VerificationStatus.PENDING,
                    )
                )
            ).scalars().unique().all()
            for u in users:
                kind = "cooperative" if u.role == UserRole.COOPERATIVE else "investor"
                name = u.full_name
                if needle and needle not in name.lower() and needle not in u.email.lower():
                    continue
                items.append(
                    PendingVerificationItem(
                        id=u.id,
                        entity_type=kind,
                        name=name,
                        email=u.email,
                        role_or_type=(
                            getattr(u.investor_type, "value", None) or u.role.value
                        ),
                        verification_status=u.verification_status.value,
                        submitted_at=u.updated_at or u.created_at,
                        review_route=(
                            f"/admin/cooperatives/{u.id}/verification"
                            if kind == "cooperative"
                            else f"/admin/investors/{u.id}/verification"
                        ),
                    )
                )

        if not filter_type or filter_type == "farmer":
            farmers = (
                await self.db.execute(
                    select(Farmer).where(
                        Farmer.verification_status == FarmerVerificationStatus.PENDING
                    )
                )
            ).scalars().all()
            for f in farmers:
                if (
                    needle
                    and needle not in (f.full_name or "").lower()
                    and needle not in (f.email or "").lower()
                ):
                    continue
                items.append(
                    PendingVerificationItem(
                        id=f.id,
                        entity_type="farmer",
                        name=f.full_name,
                        email=f.email,
                        role_or_type="FARMER",
                        verification_status=f.verification_status.value.lower(),
                        submitted_at=f.created_at,
                        review_route=f"/admin/farmers/{f.id}/verification",
                    )
                )

        items.sort(key=lambda i: self._as_utc(i.submitted_at).timestamp(), reverse=True)
        total = len(items)
        offset = (page - 1) * page_size
        return PaginatedPendingVerificationResponse(
            items=items[offset : offset + page_size],
            total=total,
            page=page,
            page_size=page_size,
            total_pages=math.ceil(total / page_size) if total else 0,
        )

    async def list_open_risk_cases(
        self,
        *,
        case_type: Optional[str] = None,
        page: int = 1,
        page_size: int = 12,
    ) -> PaginatedRiskCasesResponse:
        filter_type = (case_type or "").strip().lower()
        cases: List[RiskCaseItem] = []

        if not filter_type or filter_type == "overdue_settlement":
            overdue = await self._overdue_settlements()
            for stl in overdue:
                due_date = SettlementService._settlement_due_date(stl)
                amount_due = float(SettlementService._amount_due(stl))
                cases.append(
                    RiskCaseItem(
                        id=stl.id,
                        case_type="overdue_settlement",
                        severity="high",
                        reference=stl.reference,
                        title=f"Overdue settlement: {stl.package.title}",
                        description=(
                            f"Farmer {stl.farmer.full_name} has an overdue settlement "
                            f"of ₦{amount_due:,.2f} (due {due_date.isoformat() if due_date else 'N/A'})."
                        ),
                        package_id=stl.package_id,
                        package_title=stl.package.title,
                        amount_at_risk=amount_due,
                        due_date=due_date,
                        status="OVERDUE",
                        created_at=stl.created_at,
                        route=f"/settlements/{stl.id}",
                    )
                )

        if not filter_type or filter_type == "escalated_complaint":
            escalated = (
                await self.db.execute(
                    select(Complaint)
                    .options(selectinload(Complaint.package))
                    .where(Complaint.status == ComplaintStatus.ESCALATED)
                    .order_by(Complaint.updated_at.desc())
                )
            ).scalars().all()
            for cmp_item in escalated:
                cases.append(
                    RiskCaseItem(
                        id=cmp_item.id,
                        case_type="escalated_complaint",
                        severity="high",
                        reference=cmp_item.reference,
                        title=f"Escalated complaint: {cmp_item.subject}",
                        description=cmp_item.description[:300],
                        package_id=cmp_item.package_id,
                        package_title=cmp_item.package.title if cmp_item.package else None,
                        amount_at_risk=None,
                        due_date=None,
                        status=cmp_item.status.value,
                        created_at=cmp_item.created_at,
                        route=f"/complaints/{cmp_item.id}",
                    )
                )

        cases.sort(key=lambda c: self._as_utc(c.created_at).timestamp(), reverse=True)
        total = len(cases)
        offset = (page - 1) * page_size
        return PaginatedRiskCasesResponse(
            items=cases[offset : offset + page_size],
            total=total,
            page=page,
            page_size=page_size,
            total_pages=math.ceil(total / page_size) if total else 0,
        )

    async def generate_report(
        self,
        *,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> AdminReportResponse:
        metrics = await self.get_metrics()
        work_queue = await self.get_work_queue()
        pipeline = await self.get_funding_pipeline()

        start_dt = (
            datetime.combine(start_date, time.min, tzinfo=timezone.utc)
            if start_date
            else None
        )
        end_dt = (
            datetime.combine(end_date, time.max, tzinfo=timezone.utc)
            if end_date
            else None
        )

        inv_q = select(func.coalesce(func.sum(Investment.amount), 0.0), func.count(Investment.id))
        if start_dt:
            inv_q = inv_q.where(Investment.created_at >= start_dt)
        if end_dt:
            inv_q = inv_q.where(Investment.created_at <= end_dt)
        period_inv_amt, period_inv_cnt = (await self.db.execute(inv_q)).one()

        disb_q = select(
            func.coalesce(func.sum(Disbursement.amount), 0.0), func.count(Disbursement.id)
        ).where(
            Disbursement.tranche_number.is_not(None),
            Disbursement.status.in_(
                (DisbursementStatus.DISBURSED, DisbursementStatus.COMPLETED)
            ),
        )
        if start_dt:
            disb_q = disb_q.where(Disbursement.disbursement_date >= start_dt)
        if end_dt:
            disb_q = disb_q.where(Disbursement.disbursement_date <= end_dt)
        period_disb_amt, period_disb_cnt = (await self.db.execute(disb_q)).one()

        stl_q = select(
            func.coalesce(func.sum(Settlement.amount_settled), 0.0),
            func.count(Settlement.id),
        ).where(Settlement.status == SettlementStatus.SETTLED)
        if start_dt:
            stl_q = stl_q.where(Settlement.date_settled >= start_dt)
        if end_dt:
            stl_q = stl_q.where(Settlement.date_settled <= end_dt)
        period_stl_amt, period_stl_cnt = (await self.db.execute(stl_q)).one()

        return AdminReportResponse(
            generated_at=datetime.now(timezone.utc),
            start_date=start_date,
            end_date=end_date,
            users={
                "registered_users": metrics.registered_users,
                "verified_cooperatives": metrics.verified_cooperatives,
                "total_cooperatives": metrics.total_cooperatives,
                "verified_investors": metrics.verified_investors,
                "total_investors": metrics.total_investors,
                "verified_farmers": metrics.verified_farmers,
                "total_farmers": metrics.total_farmers,
            },
            packages={
                "total_packages": pipeline.total_packages,
                "verified_packages": metrics.verified_packages,
                "in_review": pipeline.in_review,
                "approved_or_open": pipeline.approved_or_open,
                "closed": pipeline.closed,
                "ongoing": pipeline.ongoing,
                "completed": pipeline.completed,
                "rejected": pipeline.rejected,
            },
            financials={
                "total_invested": pipeline.invested_amount,
                "total_disbursed": pipeline.disbursed_amount,
                "total_reconciled": pipeline.reconciled_amount,
                "paid_to_investors": pipeline.paid_to_investors_amount,
                "wallet_available_balance": round(
                    max(pipeline.invested_amount - pipeline.disbursed_amount, 0.0), 2
                ),
                "period_invested_amount": round(float(period_inv_amt or 0.0), 2),
                "period_investments_count": int(period_inv_cnt or 0),
                "period_disbursed_amount": round(float(period_disb_amt or 0.0), 2),
                "period_disbursements_count": int(period_disb_cnt or 0),
            },
            settlements={
                "period_settled_amount": round(float(period_stl_amt or 0.0), 2),
                "period_settled_count": int(period_stl_cnt or 0),
                "pending_receipt_verification": work_queue.reconciliations_pending_receipt,
                "ready_for_investor_payout": work_queue.reconciliations_ready_for_payout,
            },
            governance={
                "milestones_awaiting_approval": work_queue.milestones_awaiting_approval,
                "open_risk_cases": work_queue.open_risk_cases,
                "open_complaints": work_queue.open_complaints,
            },
        )

    @staticmethod
    def report_to_csv(report: AdminReportResponse) -> str:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["Section", "Metric", "Value"])
        for section_name, section_data in (
            ("Users", report.users),
            ("Packages", report.packages),
            ("Financials", report.financials),
            ("Settlements", report.settlements),
            ("Governance", report.governance),
        ):
            for key, value in section_data.items():
                writer.writerow([section_name, key, value])
        return buf.getvalue()
