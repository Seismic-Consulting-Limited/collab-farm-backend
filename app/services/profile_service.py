from fastapi import HTTPException, UploadFile, status
import math
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.profile_model import CooperativeProfile, GroupProfile, IndividualProfile
from app.schemas.profile_schema import (
    AdminInvestorReviewItem,
    AdminCooperativeReviewItem,
    GroupProfileRead,
    IndividualProfileRead,
    CooperativeProfileRead,
    PaginatedAdminInvestorReviewResponse,
    PaginatedAdminCooperativeReviewResponse,
    UserProfile,
)
from app.models.user_model import InvestorType, User, UserRole, VerificationStatus
from app.utils.cloudinary import upload_kyc_document
from app.services.notification_service import add_notification
from app.services.audit_log_service import add_audit_log
from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload
import uuid
from typing import Optional

class ProfileService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def _notify_admins(
        self,
        *,
        actor: User,
        title: str,
        message: str,
        notification_type: str,
        entity_type: str,
    ) -> None:
        admin_ids = (await self.db.execute(
            select(User.id).where(User.role == UserRole.ADMIN)
        )).scalars().all()
        for admin_id in set(admin_ids) - {actor.id}:
            add_notification(
                self.db,
                admin_id,
                title,
                message,
                notification_type,
                actor_id=actor.id,
                entity_type=entity_type,
                entity_id=actor.id,
                link="/admin/cooperatives/pending"
                if actor.role == UserRole.COOPERATIVE
                else "/admin/investors/pending",
            )

    async def list_pending_cooperative_reviews(
        self, page: int = 1, page_size: int = 12
    ) -> PaginatedAdminCooperativeReviewResponse:
        filters = (
            User.role == UserRole.COOPERATIVE,
            User.verification_status == VerificationStatus.PENDING,
        )
        total = (await self.db.execute(
            select(func.count(User.id)).where(*filters)
        )).scalar() or 0
        users = (await self.db.execute(
            select(User)
            .options(selectinload(User.cooperative_profile))
            .where(*filters)
            .order_by(User.created_at.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )).scalars().unique().all()

        items = []
        for user in users:
            profile = await self.get_user_profile(user.id)
            items.append(
                AdminCooperativeReviewItem(
                    id=user.id,
                    email=user.email,
                    first_name=user.first_name,
                    last_name=user.last_name,
                    phone_number=user.phone_number,
                    verification_status=user.verification_status,
                    verification_note=user.verification_note,
                    profile=profile.profile,
                    created_at=user.created_at,
                )
            )
        return PaginatedAdminCooperativeReviewResponse(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            total_pages=math.ceil(total / page_size) if total else 0,
        )

    async def list_cooperatives(
        self,
        *,
        search: Optional[str] = None,
        verification_status: Optional[VerificationStatus] = None,
        page: int = 1,
        page_size: int = 12,
    ) -> PaginatedAdminCooperativeReviewResponse:
        query = (
            select(User)
            .outerjoin(CooperativeProfile, CooperativeProfile.user_id == User.id)
            .where(User.role == UserRole.COOPERATIVE)
        )
        if verification_status is not None:
            query = query.where(User.verification_status == verification_status)
        if search and search.strip():
            term = f"%{search.strip()}%"
            query = query.where(
                or_(
                    User.email.ilike(term),
                    User.first_name.ilike(term),
                    User.last_name.ilike(term),
                    User.phone_number.ilike(term),
                    CooperativeProfile.cooperative_name.ilike(term),
                    CooperativeProfile.state.ilike(term),
                )
            )

        total = (
            await self.db.execute(
                select(func.count()).select_from(
                    query.with_only_columns(User.id).distinct().subquery()
                )
            )
        ).scalar() or 0

        users = (
            await self.db.execute(
                query.options(selectinload(User.cooperative_profile))
                .order_by(User.created_at.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).scalars().unique().all()

        items = []
        for user in users:
            profile = await self.get_user_profile(user.id)
            items.append(
                AdminCooperativeReviewItem(
                    id=user.id,
                    email=user.email,
                    first_name=user.first_name,
                    last_name=user.last_name,
                    phone_number=user.phone_number,
                    verification_status=user.verification_status,
                    verification_note=user.verification_note,
                    profile=profile.profile,
                    created_at=user.created_at,
                )
            )
        return PaginatedAdminCooperativeReviewResponse(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            total_pages=math.ceil(total / page_size) if total else 0,
        )

    async def review_cooperative(
        self,
        cooperative_id: uuid.UUID,
        approved: bool,
        admin: User,
        note: Optional[str] = None,
    ) -> AdminCooperativeReviewItem:
        user = await self.db.get(User, cooperative_id)
        if not user or user.role != UserRole.COOPERATIVE:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Cooperative account not found.",
            )
        user.verification_status = (
            VerificationStatus.APPROVED if approved else VerificationStatus.REJECTED
        )
        user.verification_note = note
        decision = "approved" if approved else "rejected"
        add_notification(
            self.db,
            user.id,
            f"Cooperative verification {decision}",
            f"Your cooperative profile was {decision} by an admin."
            + (f" Note: {note}" if note else ""),
            "COOPERATIVE_VERIFICATION",
            actor_id=admin.id,
            entity_type="cooperative_profile",
            entity_id=user.id,
            link="/profile/me",
        )
        add_audit_log(
            self.db,
            actor=admin,
            action=f"Verification {decision}",
            description=(
                f"{user.full_name} (Cooperative): Submitted to "
                f"{'Verified' if approved else 'Rejected'}"
            ),
            category="User verification",
            entity_type="cooperative",
            entity_id=user.id,
        )
        await self.db.commit()
        await self.db.refresh(user)
        profile = await self.get_user_profile(user.id)
        return AdminCooperativeReviewItem(
            id=user.id,
            email=user.email,
            first_name=user.first_name,
            last_name=user.last_name,
            phone_number=user.phone_number,
            verification_status=user.verification_status,
            verification_note=user.verification_note,
            profile=profile.profile,
            created_at=user.created_at,
        )

    async def list_pending_investor_reviews(
        self, page: int = 1, page_size: int = 12
    ) -> PaginatedAdminInvestorReviewResponse:
        filters = (
            User.role == UserRole.INVESTOR,
            User.verification_status == VerificationStatus.PENDING,
        )
        total = (await self.db.execute(
            select(func.count(User.id)).where(*filters)
        )).scalar() or 0
        users = (await self.db.execute(
            select(User)
            .options(
                selectinload(User.individual_profile),
                selectinload(User.group_profile),
            )
            .where(*filters)
            .order_by(User.created_at.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )).scalars().unique().all()

        items = []
        for user in users:
            profile = await self.get_user_profile(user.id)
            items.append(
                AdminInvestorReviewItem(
                    id=user.id,
                    email=user.email,
                    first_name=user.first_name,
                    last_name=user.last_name,
                    phone_number=user.phone_number,
                    investor_type=user.investor_type,
                    verification_status=user.verification_status,
                    verification_note=user.verification_note,
                    profile=profile.profile,
                    created_at=user.created_at,
                )
            )
        return PaginatedAdminInvestorReviewResponse(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            total_pages=math.ceil(total / page_size) if total else 0,
        )

    async def list_investors(
        self,
        *,
        search: Optional[str] = None,
        verification_status: Optional[VerificationStatus] = None,
        investor_type: Optional[InvestorType] = None,
        page: int = 1,
        page_size: int = 12,
    ) -> PaginatedAdminInvestorReviewResponse:
        filters = [User.role == UserRole.INVESTOR]
        if verification_status is not None:
            filters.append(User.verification_status == verification_status)
        if investor_type is not None:
            filters.append(User.investor_type == investor_type)
        if search and search.strip():
            term = f"%{search.strip()}%"
            filters.append(
                or_(
                    User.email.ilike(term),
                    User.first_name.ilike(term),
                    User.last_name.ilike(term),
                    User.phone_number.ilike(term),
                )
            )

        total = (
            await self.db.execute(select(func.count(User.id)).where(*filters))
        ).scalar() or 0
        users = (
            await self.db.execute(
                select(User)
                .options(
                    selectinload(User.individual_profile),
                    selectinload(User.group_profile),
                )
                .where(*filters)
                .order_by(User.created_at.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).scalars().unique().all()

        items = []
        for user in users:
            profile = await self.get_user_profile(user.id)
            items.append(
                AdminInvestorReviewItem(
                    id=user.id,
                    email=user.email,
                    first_name=user.first_name,
                    last_name=user.last_name,
                    phone_number=user.phone_number,
                    investor_type=user.investor_type,
                    verification_status=user.verification_status,
                    verification_note=user.verification_note,
                    profile=profile.profile,
                    created_at=user.created_at,
                )
            )
        return PaginatedAdminInvestorReviewResponse(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            total_pages=math.ceil(total / page_size) if total else 0,
        )

    async def review_investor(
        self,
        investor_id: uuid.UUID,
        approved: bool,
        admin: User,
        note: Optional[str] = None,
    ) -> AdminInvestorReviewItem:
        user = await self.db.get(User, investor_id)
        if not user or user.role != UserRole.INVESTOR:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Investor account not found.",
            )
        user.verification_status = (
            VerificationStatus.APPROVED if approved else VerificationStatus.REJECTED
        )
        user.verification_note = note
        decision = "approved" if approved else "rejected"
        add_notification(
            self.db,
            user.id,
            f"Investor verification {decision}",
            f"Your investor profile was {decision} by an admin."
            + (f" Note: {note}" if note else ""),
            "INVESTOR_VERIFICATION",
            actor_id=admin.id,
            entity_type="investor_profile",
            entity_id=user.id,
            link="/profile/me",
        )
        add_audit_log(
            self.db,
            actor=admin,
            action=f"Verification {decision}",
            description=(
                f"{user.full_name} (Investor): Submitted to "
                f"{'Verified' if approved else 'Rejected'}"
            ),
            category="User verification",
            entity_type="investor",
            entity_id=user.id,
        )
        await self.db.commit()
        await self.db.refresh(user)
        profile = await self.get_user_profile(user.id)
        return AdminInvestorReviewItem(
            id=user.id,
            email=user.email,
            first_name=user.first_name,
            last_name=user.last_name,
            phone_number=user.phone_number,
            investor_type=user.investor_type,
            verification_status=user.verification_status,
            verification_note=user.verification_note,
            profile=profile.profile,
            created_at=user.created_at,
        )

    async def submit_individual_profile(
        self,
        user: User,
        id_number: str,
        nationality: str,
        id_file: UploadFile,
        address: Optional[str] = None,
    ) -> dict:
        if user.role == UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Admin accounts bypass profile verification.",
            )

        if user.role != UserRole.INVESTOR:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Account type mismatch. You are not registered as an Investor.",
            )

        # 1. Upload KYC Document
        id_file_res = await upload_kyc_document(id_file, "collabfarm/individual_ids")

        # 2. Check for existing profile (Upsert handling)
        stmt = select(IndividualProfile).where(IndividualProfile.user_id == user.id)
        res = await self.db.execute(stmt)
        profile = res.unique().scalar_one_or_none()

        if not profile:
            profile = IndividualProfile(
                user_id=user.id,
                id_number=id_number,
                nationality=nationality,
                address=address,
                id_file=id_file_res["secure_url"],
            )
            self.db.add(profile)
        else:
            profile.id_number = id_number
            profile.nationality = nationality
            profile.address = address
            profile.id_file = id_file_res["secure_url"]

        # 3. Update User Verification Attributes
        user.investor_type = InvestorType.INDIVIDUAL
        user.verification_status = VerificationStatus.PENDING
        user.verification_note = None
        await self._notify_admins(
            actor=user,
            title="Investor verification submitted",
            message=f"{user.full_name} submitted an individual investor profile for review.",
            notification_type="INVESTOR_PROFILE_SUBMITTED",
            entity_type="investor_profile",
        )

        await self.db.commit()
        await self.db.refresh(user)

        return {
            "status": "success",
            "message": "Individual Investor profile submitted and is awaiting admin review.",
            "verification_status": user.verification_status,
        }

    async def submit_group_profile(
        self,
        user: User,
        company_name: str,
        company_address: str,
        email: str,
        phone_number: str,
        year_established: int,
        company_registration_number: str,
        company_registration_file: UploadFile,
        proof_of_address_file: UploadFile,
    ) -> dict:
        if user.role == UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Admin accounts bypass profile verification.",
            )

        if user.role != UserRole.INVESTOR:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Account type mismatch. You are not registered as an Investor.",
            )

        reg_file_res = await upload_kyc_document(
            company_registration_file, "collabfarm/group_registrations"
        )
        proof_file_res = await upload_kyc_document(
            proof_of_address_file, "collabfarm/group_proofs"
        )

        profile = GroupProfile(
            user_id=user.id,
            company_name=company_name,
            company_address=company_address,
            email=email,
            phone_number=phone_number,
            year_established=year_established,
            company_registration_number=company_registration_number,
            company_registration_file=reg_file_res["secure_url"],
            proof_of_address_file=proof_file_res["secure_url"],
        )

        user.investor_type = InvestorType.INVESTMENT_GROUP
        user.verification_status = VerificationStatus.PENDING
        user.verification_note = None
        await self._notify_admins(
            actor=user,
            title="Investor verification submitted",
            message=f"{company_name} submitted an investment group profile for review.",
            notification_type="INVESTOR_PROFILE_SUBMITTED",
            entity_type="investor_profile",
        )

        self.db.add(profile)
        await self.db.commit()
        await self.db.refresh(user)

        return {
            "status": "success",
            "message": "Group Investment profile submitted and is awaiting admin review.",
            "verification_status": user.verification_status,
        }

    async def submit_cooperative_profile(
        self,
        user: User,
        cooperative_name: str,
        year_established: int,
        registration_number: str,
        phone_number: str,
        address: str,
        lga: str,
        state: str,
        account_number: str,
        bank_name: str,
        account_name: str,
        registration_certificate_file: UploadFile,
        proof_of_address_file: UploadFile,
    ) -> dict:
        if user.role == UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Admin accounts bypass profile verification.",
            )

        if user.role != UserRole.COOPERATIVE:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Account type mismatch. You are not registered as a Cooperative.",
            )

        cert_file_res = await upload_kyc_document(
            registration_certificate_file, "collabfarm/cooperative_certs"
        )
        proof_file_res = await upload_kyc_document(
            proof_of_address_file, "collabfarm/cooperative_proofs"
        )

        profile = CooperativeProfile(
            user_id=user.id,
            cooperative_name=cooperative_name,
            year_established=year_established,
            registration_number=registration_number,
            phone_number=phone_number,
            address=address,
            lga=lga,
            state=state,
            account_number=account_number,
            bank_name=bank_name,
            account_name=account_name,
            registration_certificate_file=cert_file_res["secure_url"],
            proof_of_address_file=proof_file_res["secure_url"],
        )

        user.verification_status = VerificationStatus.PENDING
        user.verification_note = None
        await self._notify_admins(
            actor=user,
            title="Cooperative verification submitted",
            message=f"{cooperative_name} submitted a cooperative profile for review.",
            notification_type="COOPERATIVE_PROFILE_SUBMITTED",
            entity_type="cooperative_profile",
        )

        self.db.add(profile)
        await self.db.commit()
        await self.db.refresh(user)

        return {
            "status": "success",
            "message": "Cooperative profile submitted and is awaiting admin review.",
            "verification_status": user.verification_status,
        }
    
    async def get_user_profile(self, user_id: uuid.UUID) -> UserProfile:
        query = (
            select(User)
            .options(
                selectinload(User.individual_profile),
                selectinload(User.group_profile),
                selectinload(User.cooperative_profile),
            )
            .where(User.id == user_id)
        )
        result = await self.db.execute(query)
        user = result.scalars().first()

        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User account not found.",
            )

        active_profile = None

        if user.individual_profile:
            ip = user.individual_profile
            
            # Instantiate schema with first_name and last_name directly from user
            active_profile = IndividualProfileRead(
                id=ip.id,
                user_id=ip.user_id,
                first_name=user.first_name,
                last_name=user.last_name,
                email=user.email,
                phone_number=user.phone_number,
                id_number=ip.id_number,
                id_file=ip.id_file,
                nationality=ip.nationality,
                address=ip.address,
                created_at=ip.created_at,
                updated_at=ip.updated_at,
            )
        elif user.group_profile:
            active_profile = GroupProfileRead.model_validate(user.group_profile)
        elif user.cooperative_profile:
            active_profile = CooperativeProfileRead.model_validate(
                {
                    **{
                        column.name: getattr(user.cooperative_profile, column.name)
                        for column in CooperativeProfile.__table__.columns
                    },
                    "verification_status": user.verification_status,
                }
            )

        return UserProfile(
            id=user.id,
            email=user.email,
            first_name=user.first_name,
            last_name=user.last_name,
            phone_number=user.phone_number,
            role=user.role,
            investor_type=user.investor_type,
            verification_status=user.verification_status,
            verification_note=user.verification_note,
            profile=active_profile,
        )
