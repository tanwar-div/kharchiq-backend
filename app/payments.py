import json
import hashlib
import os
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import ForeignKey, UniqueConstraint, select
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base, Campaign

PLATFORM_FEE_PAISE = 100_000


class PlatformFee(Base):
    __tablename__ = "campaign_platform_fees"
    campaign_id: Mapped[str] = mapped_column(ForeignKey("campaigns.id"), primary_key=True)
    budget: Mapped[int]
    funded: Mapped[bool] = mapped_column(default=False)


class Funding(Base):
    __tablename__ = "campaign_funding"
    campaign_id: Mapped[str] = mapped_column(ForeignKey("campaigns.id"), primary_key=True)
    gross: Mapped[int]  # paise per response
    budget: Mapped[int]
    percent: Mapped[int]
    funded: Mapped[bool] = mapped_column(default=False)

    @property
    def fee(self):
        return (self.gross * self.percent + 50) // 100


class Earning(Base):
    __tablename__ = "cash_earnings"
    __table_args__ = (UniqueConstraint("campaign_id", "user_id"),)
    id: Mapped[str] = mapped_column(primary_key=True, default=lambda: uuid4().hex)
    campaign_id: Mapped[str] = mapped_column(ForeignKey("campaigns.id"))
    user_id: Mapped[str] = mapped_column(ForeignKey("consumers.id"))
    net: Mapped[int]
    fee: Mapped[int]
    status: Mapped[str] = mapped_column(default="Earned")


class Contact(BaseModel):
    phone: str = Field(pattern=r"^[6-9][0-9]{9}$")


class BankDetails(Contact):
    name: str = Field(min_length=2, max_length=100)
    number: str = Field(pattern=r"^[0-9]{6,20}$")
    ifsc: str = Field(pattern=r"^[A-Z]{4}0[A-Z0-9]{6}$")


class PayoutAccount(Base):
    __tablename__ = "reviewer_payout_accounts"
    user_id: Mapped[str] = mapped_column(primary_key=True)
    beneficiary: Mapped[str] = mapped_column(unique=True)
    last_four: Mapped[str]


def gateway(method, path, *, payout=False, allow_missing=False, **kwargs):
    prefix = "CASHFREE_PAYOUT" if payout else "CASHFREE"
    key, secret = os.getenv(prefix + "_APP_ID"), os.getenv(prefix + "_SECRET_KEY")
    if not key and not secret:
        config_path = Path(__file__).resolve().parents[1] / "cashfree.local.json"
        try:
            local = json.loads(config_path.read_text(encoding="utf-8-sig"))
            if not isinstance(local, dict):
                raise ValueError
            key, secret = local.get(prefix + "_APP_ID"), local.get(prefix + "_SECRET_KEY")
            if not all(isinstance(value, str) for value in (key or "", secret or "")):
                raise ValueError
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            raise HTTPException(503, "Check the format of backend/cashfree.local.json.")
    if not key or not secret:
        raise HTTPException(503, "Configure Cashfree sandbox credentials on the server.")
    headers = {"x-client-id": key, "x-client-secret": secret,
               "x-api-version": "2024-01-01" if payout else "2025-01-01"}
    try:
        result = httpx.request(method, "https://sandbox.cashfree.com/" + path, headers=headers,
                               timeout=15, **kwargs)
        if allow_missing and result.status_code == 404:
            return None
        if payout and result.status_code in (401, 403):
            raise HTTPException(503, "Cashfree denied sandbox Payouts access. The admin must check Payouts credentials and access settings.")
        result.raise_for_status()
        return result.json()
    except (ValueError, httpx.HTTPError):
        raise HTTPException(502, "Cashfree request failed. Check the order or transfer status before retrying.")


def terms(db, campaign):
    fund = db.get(Funding, campaign.id)
    return {} if not fund else {"net_paise": fund.gross - fund.fee, "gross_paise": fund.gross,
                                "fee_percent": fund.percent, "funded": fund.funded}


def earnings(db, user_id=None):
    query = select(Earning)
    if user_id:
        query = query.where(Earning.user_id == user_id)
    return [{"id": e.id, "campaign_id": e.campaign_id, "net": e.net, "fee": e.fee, "status": e.status}
            for e in db.scalars(query)]


def register(api, connection, brand, admin, consumer, snapshot):
    @api.post("/me/payout-account")
    def add_bank(data: BankDetails, actor=Depends(consumer), db=Depends(connection)):
        existing = db.get(PayoutAccount, actor.id)
        if existing:
            raise HTTPException(409, "A payout account is already linked.")
        digest = hashlib.sha256(f"{actor.id}:{data.ifsc}:{data.number}".encode()).hexdigest()
        beneficiary = "ki" + digest[:36]
        payload = {"beneficiary_id": beneficiary, "beneficiary_name": data.name.strip(),
                   "beneficiary_instrument_details": {"bank_account_number": data.number, "bank_ifsc": data.ifsc},
                   "beneficiary_contact_details": {"beneficiary_phone": data.phone, "beneficiary_country_code": "+91"}}
        result = gateway("GET", "payout/beneficiary", params={"beneficiary_id": beneficiary},
                         payout=True, allow_missing=True)
        if result is None:
            result = gateway("POST", "payout/beneficiary", payout=True, json=payload)
        if result.get("beneficiary_id") != beneficiary:
            raise HTTPException(502, "Cashfree did not confirm the payout account.")
        db.add(PayoutAccount(user_id=actor.id, beneficiary=beneficiary, last_four=data.number[-4:]))
        db.commit()
        return snapshot(db, actor.id)

    @api.post("/brands/campaigns/{id}/fund")
    def fund_campaign(id: str, data: Contact, actor=Depends(brand), db=Depends(connection)):
        campaign = db.get(Campaign, id)
        reward_funding = db.get(Funding, id)
        fund = reward_funding or db.get(PlatformFee, id)
        if not campaign or campaign.brand_id != actor.id or not fund:
            raise HTTPException(404, "Campaign payment unavailable.")
        link_id = ("ki" if reward_funding else "kif") + id.replace("-", "")
        link = gateway("GET", "pg/links/" + link_id, allow_missing=True)
        if link is None:
            link = gateway("POST", "pg/links", json={
                "link_id": link_id, "link_currency": "INR", "link_amount": fund.budget / 100,
                "link_purpose": "Fund KharchIQ research campaign" if reward_funding else "KharchIQ campaign platform fee",
                "link_partial_payments": False,
                "customer_details": {"customer_phone": data.phone}})
        if (link.get("link_id") != link_id or link.get("link_currency") != "INR"
                or Decimal(str(link["link_amount"])) * 100 != fund.budget):
            raise HTTPException(502, "Funding details do not match.")
        if link["link_status"] == "PAID" and Decimal(str(link["link_amount_paid"])) * 100 == fund.budget:
            fund.funded = True
            db.commit()
        return {"funded": fund.funded, "url": link.get("link_url"), "status": link["link_status"]}

    @api.post("/admin/earnings/{id}/payout")
    def payout(id: str, actor=Depends(admin), db=Depends(connection)):
        row = db.get(Earning, id)
        if not row:
            raise HTTPException(404, "Unknown earning.")
        beneficiary = json.loads(os.getenv("CASHFREE_BENEFICIARIES") or "{}").get(row.user_id)
        linked = db.get(PayoutAccount, row.user_id)
        if linked and not beneficiary:
            beneficiary = linked.beneficiary
            record = gateway("GET", "payout/beneficiary", params={"beneficiary_id": beneficiary}, payout=True)
            if record.get("beneficiary_id") != beneficiary or record.get("beneficiary_status") != "VERIFIED":
                raise HTTPException(409, "Cashfree has not verified this reviewer's bank account.")
        if not beneficiary:
            raise HTTPException(409, "Configure the reviewer's verified sandbox beneficiary on the server.")
        transfer = gateway("GET", "payout/transfers", params={"transfer_id": id}, payout=True, allow_missing=True)
        if transfer is None:
            transfer = gateway("POST", "payout/transfers", payout=True, json={
                "transfer_id": id, "transfer_amount": row.net / 100,
                "beneficiary_details": {"beneficiary_id": beneficiary}})
        if (transfer.get("transfer_id") != id or Decimal(str(transfer.get("transfer_amount", 0))) * 100 != row.net
                or transfer.get("beneficiary_details", {}).get("beneficiary_id") != beneficiary):
            raise HTTPException(502, "Transfer details do not match.")
        if row.status != "SUCCESS":
            row.status = transfer["status"]
            db.commit()
        return {"status": row.status}
