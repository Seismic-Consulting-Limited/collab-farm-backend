import uuid
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    JSON,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.models.base import Base, TimestampMixin


class InvestmentAgreement(Base, TimestampMixin):
    __tablename__ = "investment_agreements"
    __table_args__ = {"extend_existing": True}

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reference = Column(String(64), unique=True, nullable=False, index=True)

    investor_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    package_id = Column(
        UUID(as_uuid=True),
        ForeignKey("packages.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    investment_id = Column(
        UUID(as_uuid=True),
        ForeignKey("investments.id", ondelete="SET NULL"),
        nullable=True,
        unique=True,
        index=True,
    )

    amount = Column(Float, nullable=True)
    agreement_version = Column(String(40), nullable=False, default="1.0")
    accepted_terms = Column(Boolean, nullable=False, default=False)
    accepted_risk_disclosure = Column(Boolean, nullable=False, default=False)
    acknowledged_risks = Column(JSON, nullable=True)
    agreement_summary = Column(Text, nullable=True)

    ip_address = Column(String(64), nullable=True)
    user_agent = Column(String(512), nullable=True)

    accepted_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    investor = relationship("User", foreign_keys=[investor_id])
    package = relationship("Package", foreign_keys=[package_id])
    investment = relationship("Investment", foreign_keys=[investment_id])
