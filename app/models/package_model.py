import uuid
from datetime import date
from enum import Enum
from typing import TYPE_CHECKING, List, Optional
from sqlalchemy import Date, Enum as SQLEnum, Float, ForeignKey, Integer, Numeric, String, Column, JSON
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.models.base import Base, TimestampMixin


def _generate_package_code() -> str:
    return f"PKG-{uuid.uuid4().hex[:12].upper()}"


if TYPE_CHECKING:
    from app.models.farmer_model import Farmer
    from app.models.cooperative_investment_model import Investment
    from app.models.user_model import User
    from app.models.disbursement_model import Disbursement
    from app.models.profile_model import CooperativeProfile


class PackageType(str, Enum):
    STARTER = "STARTER"
    GROWTH = "GROWTH"
    COMMERCIAL = "COMMERCIAL"


class PackageCategory(str, Enum):
    CROP_FARMING = "CROP_FARMING"
    FISHERY = "FISHERY"
    MIXED_FARMING = "MIXED_FARMING"
    LIVESTOCK = "LIVESTOCK"
    POULTRY = "POULTRY"
    CUSTOM = "CUSTOM"


class PackageStatus(str, Enum):
    PENDING = "PENDING"
    ACTIVE = "ACTIVE"
    CLOSED = "CLOSED"
    DISBURSED = "DISBURSED"
    COMPLETED = "COMPLETED"


class PackageReviewStatus(str, Enum):
    PENDING_ADMIN = "PENDING_ADMIN"
    PENDING_COOPERATIVE = "PENDING_COOPERATIVE"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class PackageCurrentStatus(str, Enum):
    UNDER_REVIEW = "UNDER_REVIEW"
    PENDING_COOPERATIVE = "PENDING_COOPERATIVE"
    REJECTED = "REJECTED"
    APPROVED = "APPROVED"
    CLOSED = "CLOSED"
    ONGOING = "ONGOING"
    COMPLETED = "COMPLETED"


class FarmerPackageStatus(str, Enum):
    PENDING = "PENDING"
    ACTIVE = "ACTIVE"
    DISBURSED = "DISBURSED"
    COMPLETED = "COMPLETED"


class Package(Base, TimestampMixin):
    __tablename__ = "packages"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    package_code: Mapped[str] = mapped_column(
        String(20), unique=True, nullable=False, default=_generate_package_code
    )
    cooperative_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )

    title: Mapped[str] = mapped_column(String(150), nullable=False)
    package_type: Mapped[PackageType] = mapped_column(
        SQLEnum(PackageType, native_enum=False), nullable=False
    )
    category: Mapped[PackageCategory] = mapped_column(
        SQLEnum(PackageCategory, native_enum=False), nullable=False
    )

    fund_amount: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    funding_closes_on: Mapped[date] = mapped_column(Date, nullable=False)
    minimum_funding_target: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)
    maximum_investment: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)
    minimum_investment: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)
    expected_output: Mapped[str] = mapped_column(String, nullable=False)
    expected_return_min: Mapped[float] = mapped_column(Float, nullable=False)
    expected_return_max: Mapped[float] = mapped_column(Float, nullable=False)
    tenure_months: Mapped[int] = mapped_column(Integer, nullable=False)
    expected_payback_date: Mapped[date] = mapped_column(Date, nullable=False)
    expected_roi: Mapped[float] = mapped_column(Float, nullable=False)
    farming_cycle: Mapped[str] = mapped_column(String, nullable=False)
    short_description: Mapped[str] = mapped_column(String, nullable=False)
    cooperative_share: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[PackageStatus] = mapped_column(
        SQLEnum(PackageStatus, native_enum=False),
        default=PackageStatus.PENDING,
        nullable=False,
    )
    review_status: Mapped[PackageReviewStatus] = mapped_column(
        SQLEnum(PackageReviewStatus, native_enum=False),
        default=PackageReviewStatus.PENDING_ADMIN,
        nullable=False,
    )
    review_note: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    cooperative_note: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    proposed_changes = Column(JSON, nullable=True)

    cooperative: Mapped["User"] = relationship(
        "User", foreign_keys=[cooperative_id]
    )
    package_farmers: Mapped[List["PackageFarmer"]] = relationship(
        "PackageFarmer", back_populates="package", cascade="all, delete-orphan"
    )
    investments: Mapped[List["Investment"]] = relationship(
        "Investment",
        back_populates="package",
        cascade="all, delete-orphan",
    )
    disbursements: Mapped[List["Disbursement"]] = relationship(
        "Disbursement", back_populates="package", cascade="all, delete-orphan"
    )
    whats_included = Column(JSON, nullable=True, default=list)


class PackageFarmer(Base, TimestampMixin):
    __tablename__ = "package_farmers"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    package_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("packages.id", ondelete="CASCADE"), nullable=False
    )
    farmer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("farmers.id", ondelete="CASCADE"), nullable=False
    )

    allocated_amount: Mapped[float] = mapped_column(
        Numeric(12, 2), default=0.0, nullable=False
    )
    progress_percentage: Mapped[float] = mapped_column(
        Float, default=0.0, nullable=False
    )
    tenure_months: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    expected_roi: Mapped[float] = mapped_column(
        Numeric(5, 2), nullable=False, default=0.0
    )
    status: Mapped[FarmerPackageStatus] = mapped_column(
        SQLEnum(FarmerPackageStatus, native_enum=False),
        default=FarmerPackageStatus.PENDING,
        nullable=False,
    )

    package: Mapped["Package"] = relationship(
        "Package", back_populates="package_farmers"
    )
    farmer: Mapped["Farmer"] = relationship("Farmer")
    
    @property
    def name(self) -> str:
        if self.farmer:
            return getattr(self.farmer, "full_name", "") or ""
        return ""

    @property
    def photo(self) -> Optional[str]:
        if self.farmer:
            return (
                getattr(self.farmer, "photo", None)
                or getattr(self.farmer, "photo_url", None)
                or getattr(self.farmer, "avatar_url", None)
            )
        return None
    
    @property
    def cooperative_name(self) -> Optional[str]:
        package = getattr(self, "package", None)
        cooperative = getattr(package, "cooperative", None)
        if cooperative and cooperative.cooperative_profile:
            return cooperative.cooperative_profile.cooperative_name
        return None
