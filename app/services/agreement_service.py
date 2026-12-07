import uuid
from datetime import datetime, timezone
from typing import List, Optional, Tuple
from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.agreement_model import InvestmentAgreement
from app.models.cooperative_investment_model import Investment
from app.models.package_model import Package, PackageReviewStatus
from app.models.user_model import User, UserRole
from app.schemas.agreement_schema import (
    AgreementAcceptRequest,
    AgreementDetailResponse,
    AgreementInvestmentSummary,
    AgreementListItem,
    AgreementPackageSummary,
    PackageAgreementStatusResponse,
)
from app.services.audit_log_service import add_audit_log
from app.utils.settlement_dates import package_settlement_date


def _user_display_name(user: Optional[User]) -> Optional[str]:
    if not user:
        return None
    first = getattr(user, "first_name", "") or ""
    last = getattr(user, "last_name", "") or ""
    full = f"{first} {last}".strip()
    return full or getattr(user, "email", None)


def _coop_display_name(package: Optional[Package]) -> Optional[str]:
    coop = getattr(package, "cooperative", None) if package else None
    if not coop:
        return None
    profile = getattr(coop, "cooperative_profile", None)
    if profile and getattr(profile, "cooperative_name", None):
        return profile.cooperative_name
    return _user_display_name(coop)


class AgreementService:
    def __init__(self, db: AsyncSession):
        self.db = db

    @staticmethod
    def _generate_reference() -> str:
        return f"AGR-{uuid.uuid4().hex[:10].upper()}"

    @staticmethod
    def _base_query():
        return select(InvestmentAgreement).options(
            selectinload(InvestmentAgreement.investor),
            selectinload(InvestmentAgreement.package)
            .selectinload(Package.cooperative)
            .selectinload(User.cooperative_profile),
            selectinload(InvestmentAgreement.package).selectinload(
                Package.disbursements
            ),
            selectinload(InvestmentAgreement.investment),
        )

    @staticmethod
    def _serialize_list_item(agreement: InvestmentAgreement) -> AgreementListItem:
        pkg = agreement.package
        inv = agreement.investment
        return AgreementListItem(
            id=agreement.id,
            reference=agreement.reference,
            investor_id=agreement.investor_id,
            investor_name=_user_display_name(agreement.investor),
            package_id=agreement.package_id,
            package_code=getattr(pkg, "package_code", "") if pkg else "",
            package_title=getattr(pkg, "title", "Investment Package") if pkg else "Investment Package",
            package_category=(
                str(getattr(pkg.category, "value", pkg.category)) if pkg else ""
            ),
            cooperative_name=_coop_display_name(pkg),
            investment_id=agreement.investment_id,
            investment_reference=getattr(inv, "transaction_reference", None) if inv else None,
            investment_status=(
                str(getattr(inv.status, "value", inv.status)) if inv else None
            ),
            amount=(
                float(inv.amount)
                if inv and inv.amount is not None
                else (float(agreement.amount) if agreement.amount is not None else None)
            ),
            agreement_version=agreement.agreement_version,
            accepted_terms=bool(agreement.accepted_terms),
            accepted_risk_disclosure=bool(agreement.accepted_risk_disclosure),
            acknowledged_risks=list(agreement.acknowledged_risks or []),
            is_invested=agreement.investment_id is not None,
            accepted_at=agreement.accepted_at,
        )

    @staticmethod
    def _serialize_detail(agreement: InvestmentAgreement) -> AgreementDetailResponse:
        pkg = agreement.package
        inv = agreement.investment
        expected_roi = float(getattr(pkg, "expected_roi", 0.0) or 0.0)
        coop_share = float(getattr(pkg, "cooperative_share", 0.0) or 0.0)
        investor_roi = max(expected_roi - coop_share, 0.0)

        pkg_summary = AgreementPackageSummary(
            id=pkg.id,
            package_code=pkg.package_code,
            title=pkg.title,
            category=str(getattr(pkg.category, "value", pkg.category)),
            package_type=str(getattr(pkg.package_type, "value", pkg.package_type)),
            cooperative_name=_coop_display_name(pkg),
            fund_amount=float(pkg.fund_amount or 0.0),
            expected_roi=expected_roi,
            cooperative_share=coop_share,
            investor_roi_percentage=investor_roi,
            tenure_months=int(pkg.tenure_months or 0),
            start_date=getattr(pkg, "start_date", None),
            end_date=getattr(pkg, "end_date", None),
        )

        inv_summary: Optional[AgreementInvestmentSummary] = None
        if inv is not None:
            inv_amount = float(inv.amount or 0.0)
            due_date = package_settlement_date(
                pkg, disbursements=getattr(pkg, "disbursements", None) or []
            )
            inv_summary = AgreementInvestmentSummary(
                investment_id=inv.id,
                transaction_reference=inv.transaction_reference,
                amount=inv_amount,
                expected_returns=round(inv_amount * (1.0 + investor_roi / 100.0), 2),
                roi_percentage=investor_roi,
                status=str(getattr(inv.status, "value", inv.status)),
                payment_method=inv.payment_method,
                due_date=due_date,
                created_at=inv.created_at,
            )

        return AgreementDetailResponse(
            id=agreement.id,
            reference=agreement.reference,
            investor_id=agreement.investor_id,
            investor_name=_user_display_name(agreement.investor),
            investor_email=getattr(agreement.investor, "email", None),
            package=pkg_summary,
            investment_id=agreement.investment_id,
            investment=inv_summary,
            amount=(
                float(inv.amount)
                if inv and inv.amount is not None
                else (float(agreement.amount) if agreement.amount is not None else None)
            ),
            agreement_version=agreement.agreement_version,
            accepted_terms=bool(agreement.accepted_terms),
            accepted_risk_disclosure=bool(agreement.accepted_risk_disclosure),
            acknowledged_risks=list(agreement.acknowledged_risks or []),
            agreement_summary=agreement.agreement_summary,
            is_invested=agreement.investment_id is not None,
            ip_address=agreement.ip_address,
            user_agent=agreement.user_agent,
            accepted_at=agreement.accepted_at,
        )

    async def accept_agreement(
        self,
        *,
        user: User,
        payload: AgreementAcceptRequest,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> AgreementDetailResponse:
        if user.role != UserRole.INVESTOR:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only investors can accept investment agreements.",
            )
        if not payload.accepted_terms or not payload.accepted_risk_disclosure:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "You must accept both the investment terms and risk disclosures "
                    "before proceeding with an investment."
                ),
            )

        package = (
            await self.db.execute(
                select(Package).where(Package.id == payload.package_id)
            )
        ).scalars().first()
        if not package or package.review_status != PackageReviewStatus.APPROVED:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Investment package not found.",
            )

        agreement = InvestmentAgreement(
            reference=self._generate_reference(),
            investor_id=user.id,
            package_id=package.id,
            amount=float(payload.amount) if payload.amount is not None else None,
            agreement_version=payload.agreement_version.strip() or "1.0",
            accepted_terms=True,
            accepted_risk_disclosure=True,
            acknowledged_risks=[
                str(item).strip()
                for item in (payload.acknowledged_risks or [])
                if str(item).strip()
            ],
            agreement_summary=(
                payload.agreement_summary.strip()
                if payload.agreement_summary and payload.agreement_summary.strip()
                else None
            ),
            ip_address=(ip_address or "")[:64] or None,
            user_agent=(user_agent or "")[:512] or None,
            accepted_at=datetime.now(timezone.utc),
        )
        self.db.add(agreement)
        await self.db.flush()

        add_audit_log(
            self.db,
            actor=user,
            action="Investment agreement accepted",
            description=(
                f"Accepted terms & risk disclosures (v{agreement.agreement_version}) "
                f"for package '{package.title}' ({agreement.reference})"
            ),
            category="Agreement",
            entity_type="investment_agreement",
            entity_id=agreement.id,
        )
        await self.db.commit()

        loaded = (
            await self.db.execute(
                self._base_query().where(InvestmentAgreement.id == agreement.id)
            )
        ).unique().scalars().first()
        return self._serialize_detail(loaded)

    async def get_package_agreement_status(
        self, *, user: User, package_id: uuid.UUID
    ) -> PackageAgreementStatusResponse:
        if user.role != UserRole.INVESTOR:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only investors can check investment agreement status.",
            )
        latest = (
            await self.db.execute(
                select(InvestmentAgreement)
                .where(
                    InvestmentAgreement.investor_id == user.id,
                    InvestmentAgreement.package_id == package_id,
                    InvestmentAgreement.investment_id.is_(None),
                    InvestmentAgreement.accepted_terms.is_(True),
                    InvestmentAgreement.accepted_risk_disclosure.is_(True),
                )
                .order_by(InvestmentAgreement.accepted_at.desc())
            )
        ).scalars().first()
        if not latest:
            return PackageAgreementStatusResponse(
                package_id=package_id,
                has_active_agreement=False,
            )
        return PackageAgreementStatusResponse(
            package_id=package_id,
            has_active_agreement=True,
            agreement_id=latest.id,
            reference=latest.reference,
            agreement_version=latest.agreement_version,
            accepted_at=latest.accepted_at,
        )

    async def list_agreements(
        self,
        *,
        user: User,
        search: Optional[str] = None,
        package_id: Optional[uuid.UUID] = None,
        investor_id: Optional[uuid.UUID] = None,
        confirmed_only: Optional[bool] = None,
        page: int = 1,
        page_size: int = 10,
    ) -> Tuple[List[AgreementListItem], int]:
        if user.role not in {UserRole.INVESTOR, UserRole.ADMIN}:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only investors and admins can view investment agreements.",
            )

        query = self._base_query().join(
            Package, Package.id == InvestmentAgreement.package_id
        )
        if user.role == UserRole.INVESTOR:
            query = query.where(InvestmentAgreement.investor_id == user.id)
        elif investor_id is not None:
            query = query.where(InvestmentAgreement.investor_id == investor_id)

        if package_id is not None:
            query = query.where(InvestmentAgreement.package_id == package_id)
        if confirmed_only is True:
            query = query.where(InvestmentAgreement.investment_id.is_not(None))
        elif confirmed_only is False:
            query = query.where(InvestmentAgreement.investment_id.is_(None))

        if search and search.strip():
            term = f"%{search.strip()}%"
            query = query.where(
                or_(
                    Package.title.ilike(term),
                    Package.package_code.ilike(term),
                    InvestmentAgreement.reference.ilike(term),
                )
            )

        count_stmt = select(func.count()).select_from(
            query.with_only_columns(InvestmentAgreement.id).subquery()
        )
        total = int((await self.db.execute(count_stmt)).scalar_one())

        offset = (page - 1) * page_size
        rows = (
            await self.db.execute(
                query.order_by(InvestmentAgreement.accepted_at.desc())
                .offset(offset)
                .limit(page_size)
            )
        ).unique().scalars().all()

        return [self._serialize_list_item(row) for row in rows], total

    async def get_agreement_detail(
        self, *, agreement_id: uuid.UUID, user: User
    ) -> AgreementDetailResponse:
        if user.role not in {UserRole.INVESTOR, UserRole.ADMIN}:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only investors and admins can view investment agreements.",
            )
        agreement = (
            await self.db.execute(
                self._base_query().where(InvestmentAgreement.id == agreement_id)
            )
        ).unique().scalars().first()
        if not agreement:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Investment agreement record not found.",
            )
        if user.role == UserRole.INVESTOR and agreement.investor_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You can only view your own investment agreements.",
            )
        return self._serialize_detail(agreement)

    async def get_agreement_by_investment(
        self, *, investment_id: uuid.UUID, user: User
    ) -> AgreementDetailResponse:
        if user.role not in {UserRole.INVESTOR, UserRole.ADMIN}:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only investors and admins can view investment agreements.",
            )
        agreement = (
            await self.db.execute(
                self._base_query().where(
                    InvestmentAgreement.investment_id == investment_id
                )
            )
        ).unique().scalars().first()
        if not agreement:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No agreement found for this investment.",
            )
        if user.role == UserRole.INVESTOR and agreement.investor_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You can only view your own investment agreements.",
            )
        return self._serialize_detail(agreement)
