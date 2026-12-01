import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Optional
from sqlalchemy import DateTime, Enum as SQLEnum, Float, ForeignKey, Integer, JSON, String, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.models.base import Base, TimestampMixin


def _generate_loan_code() -> str:
    return f"FL-{uuid.uuid4().hex.upper()}"


class DisbursementStatus(str, enum.Enum):
    PENDING = "PENDING"
    REVIEWING = "REVIEWING"
    DISBURSED = "DISBURSED"
    REJECTED = "REJECTED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class MilestoneStatus(str, enum.Enum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


if TYPE_CHECKING:
    from app.models.package_model import Package
    from app.models.user_model import User
    from app.models.farmer_model import Farmer


class DisbursementMilestone(Base, TimestampMixin):
    __tablename__ = "disbursement_milestones"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    package_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("packages.id", ondelete="CASCADE"), nullable=False, index=True
    )
    cooperative_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    submitted_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    tranche_number: Mapped[int] = mapped_column(Integer, nullable=False)
    tranche_name: Mapped[str] = mapped_column(String(120), nullable=False)
    tranche_amount: Mapped[float] = mapped_column(Float, nullable=False)

    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    evidence: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    status: Mapped[MilestoneStatus] = mapped_column(
        SQLEnum(MilestoneStatus, native_enum=False),
        default=MilestoneStatus.PENDING,
        nullable=False,
    )
    review_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    disbursed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    package: Mapped["Package"] = relationship("Package", foreign_keys=[package_id])
    cooperative: Mapped["User"] = relationship("User", foreign_keys=[cooperative_id])
    submitted_by: Mapped[Optional["User"]] = relationship(
        "User", foreign_keys=[submitted_by_id]
    )
    reviewed_by: Mapped[Optional["User"]] = relationship(
        "User", foreign_keys=[reviewed_by_id]
    )
    disbursements: Mapped[list["Disbursement"]] = relationship(
        "Disbursement", back_populates="milestone"
    )


class Disbursement(Base, TimestampMixin):
    __tablename__ = "disbursements"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    loan_code: Mapped[str] = mapped_column(
        String(40), unique=True, nullable=False, default=_generate_loan_code
    )
    package_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("packages.id", ondelete="CASCADE"), nullable=False
    )
    cooperative_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    farmer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("farmers.id", ondelete="CASCADE"), nullable=False
    )
    recorded_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    milestone_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("disbursement_milestones.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    tranche_number: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    tranche_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)

    amount: Mapped[float] = mapped_column(Float, nullable=False)
    disbursement_date: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    transaction_reference: Mapped[str] = mapped_column(
        String(100), unique=True, nullable=False
    )
    status: Mapped[DisbursementStatus] = mapped_column(
        SQLEnum(DisbursementStatus, native_enum=False),
        default=DisbursementStatus.PENDING,
        nullable=False,
    )
    notes: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    package: Mapped["Package"] = relationship(
        "Package", back_populates="disbursements"
    )
    cooperative: Mapped["User"] = relationship(
        "User", foreign_keys=[cooperative_id]
    )
    farmer: Mapped["Farmer"] = relationship(
        "Farmer", foreign_keys=[farmer_id]
    )
    recorded_by: Mapped[Optional["User"]] = relationship(
        "User", foreign_keys=[recorded_by_id]
    )
    milestone: Mapped[Optional["DisbursementMilestone"]] = relationship(
        "DisbursementMilestone", back_populates="disbursements", foreign_keys=[milestone_id]
    )
