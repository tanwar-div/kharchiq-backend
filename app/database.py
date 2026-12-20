from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import Date, DateTime, ForeignKey, JSON, LargeBinary, Numeric, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def identifier() -> str:
    return str(uuid4())


class Base(DeclarativeBase):
    pass


class Consumer(Base):
    __tablename__ = "consumers"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(60), default="Aarav Sharma")
    city: Mapped[str] = mapped_column(String(60), default="Bengaluru")
    language: Mapped[str] = mapped_column(String(30), default="English")
    budget: Mapped[int] = mapped_column(default=0)
    consents: Mapped[list] = mapped_column(JSON, default=list)


class ConsentEvent(Base):
    __tablename__ = "consent_events"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=identifier)
    user_id: Mapped[str] = mapped_column(ForeignKey("consumers.id"), index=True)
    purpose: Mapped[str] = mapped_column(String(30))
    version: Mapped[str] = mapped_column(String(12))
    granted: Mapped[bool]
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class Campaign(Base):
    __tablename__ = "campaigns"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=identifier)
    brand_id: Mapped[str] = mapped_column(String(36), index=True)
    title: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(String(600))
    city: Mapped[str] = mapped_column(String(60), default="")
    language: Mapped[str] = mapped_column(String(30), default="")
    budget: Mapped[int]
    points: Mapped[int]
    questions: Mapped[list] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(20), index=True, default="Draft")


class Response(Base):
    __tablename__ = "survey_responses"
    __table_args__ = (UniqueConstraint("campaign_id", "user_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=identifier)
    campaign_id: Mapped[str] = mapped_column(ForeignKey("campaigns.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("consumers.id"))
    answers: Mapped[list] = mapped_column(JSON)


class ReviewProof(Base):
    __tablename__ = "review_proofs"
    response_id: Mapped[str] = mapped_column(ForeignKey("survey_responses.id"), primary_key=True)
    status: Mapped[str] = mapped_column(default="Awaiting image")
    image: Mapped[bytes | None] = mapped_column(LargeBinary)
    media_type: Mapped[str | None]
    digest: Mapped[str | None] = mapped_column(unique=True)


class CampaignProofRequirement(Base):
    __tablename__ = "campaign_proof_requirements"
    campaign_id: Mapped[str] = mapped_column(ForeignKey("campaigns.id"), primary_key=True)


class QuestionProof(Base):
    __tablename__ = "survey_question_proofs"
    response_id: Mapped[str] = mapped_column(ForeignKey("survey_responses.id"), primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    image: Mapped[bytes | None] = mapped_column(LargeBinary)
    media_type: Mapped[str]


class Ledger(Base):
    __tablename__ = "reward_ledger"
    __table_args__ = (UniqueConstraint("user_id", "reference"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=identifier)
    user_id: Mapped[str] = mapped_column(ForeignKey("consumers.id"), index=True)
    reference: Mapped[str] = mapped_column(String(100))
    title: Mapped[str] = mapped_column(String(100))
    points: Mapped[int]
    created: Mapped[date] = mapped_column(Date, default=date.today)


class Receipt(Base):
    __tablename__ = "receipts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=identifier)
    user_id: Mapped[str] = mapped_column(ForeignKey("consumers.id"), index=True)
    merchant: Mapped[str] = mapped_column(String(100))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    date: Mapped[date] = mapped_column(Date)
    category: Mapped[str] = mapped_column(String(30))
    image: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    image_type: Mapped[str] = mapped_column(String(20))
    image_hash: Mapped[str] = mapped_column(String(64), unique=True)
    details_hash: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(20), index=True, default="Pending")


class Transaction(Base):
    __tablename__ = "transactions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=identifier)
    user_id: Mapped[str] = mapped_column(ForeignKey("consumers.id"), index=True)
    title: Mapped[str] = mapped_column(String(100))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    category: Mapped[str] = mapped_column(String(30))
    date: Mapped[date] = mapped_column(Date, default=date.today)


class Redemption(Base):
    __tablename__ = "redemptions"
    __table_args__ = (UniqueConstraint("user_id", "request_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=identifier)
    user_id: Mapped[str] = mapped_column(ForeignKey("consumers.id"), index=True)
    request_id: Mapped[str] = mapped_column(String(64))
    item: Mapped[str] = mapped_column(String(60))
    title: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(30), index=True, default="Requested")
    cost: Mapped[int]
    date: Mapped[date] = mapped_column(Date, default=date.today)


class Ticket(Base):
    __tablename__ = "support_tickets"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=identifier)
    user_id: Mapped[str] = mapped_column(ForeignKey("consumers.id"), index=True)
    title: Mapped[str] = mapped_column(String(100))
    detail: Mapped[str] = mapped_column(String(2000))
    date: Mapped[date] = mapped_column(Date, default=date.today)
    status: Mapped[str] = mapped_column(String(20), default="Open")


class Audit(Base):
    __tablename__ = "audit_logs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=identifier)
    actor: Mapped[str] = mapped_column(String(36))
    action: Mapped[str] = mapped_column(String(60))
    target: Mapped[str] = mapped_column(String(36))
    date: Mapped[date] = mapped_column(Date, default=date.today)
