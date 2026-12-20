import base64
import hashlib
import hmac
import io
import json
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response as BinaryResponse
from PIL import Image, UnidentifiedImageError
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import accounts, payments
from app.database import CampaignProofRequirement, QuestionProof, ReviewProof
from app.schemas import ProofInput, SurveyAnswer
from app.database import Audit, Base, Campaign, ConsentEvent, Consumer, Ledger, Receipt, Redemption, Response, Ticket, Transaction
from app.schemas import (
    BudgetInput, CampaignInput, CampaignStatus, ConsentInput, ExpenseInput, ProfileInput,
    Purpose, QueueStatus, ReceiptInput, ReceiptStatus, RedeemInput, SurveyInput, TicketInput,
)

CONSUMER = "d22a077f-4e73-41fa-85ec-72abaecc436f"
BRAND = "73a16efe-5a90-4273-997b-40a387e08a21"
ADMIN = "e395d192-d068-4dc3-9085-d1a9af0e839e"
STARTER = "7eac7a41-1fca-4a6e-9187-4c33231730a4"
RECEIPT_POINTS = 25
POINTS_PER_CASH_REWARD = 20
CASH_REWARD_PAISE = 500
CATALOG = {
    "shopping-voucher": {"title": "₹100 shopping voucher", "points": 1000},
    "food-voucher": {"title": "₹150 food voucher", "points": 1500},
}


# Vercel functions run on AWS Lambda, so also look for its variable in case Vercel system variables are hidden.
ON_VERCEL = bool(os.getenv("VERCEL") or os.getenv("LAMBDA_TASK_ROOT"))


def resolve_database_url(explicit: str | None = None) -> str | None:
    """Pick the database URL and make it SQLAlchemy/psycopg3 compatible.

    Order: explicit argument, KHARCHIQ_DATABASE_URL, then the DATABASE_URL / POSTGRES_URL
    variables that the Vercel Neon integration injects. Locally it falls back to SQLite;
    on Vercel there is no persistent disk, so it returns None instead.
    """
    url = (explicit or os.getenv("KHARCHIQ_DATABASE_URL")
           or os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL"))
    if not url:
        return None if ON_VERCEL else "sqlite:///./kharchiq.db"
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def unconfigured_app() -> FastAPI:
    """Tiny app that explains the problem instead of crashing when no database is attached."""
    app = FastAPI(title="KharchIQ API (database not configured)")

    @app.api_route("/{path:path}", methods=["GET", "POST", "DELETE", "OPTIONS"])
    async def explain(path: str):
        return JSONResponse({"detail": "No database configured. Add a Postgres database "
                                       "(Vercel Storage > Neon) to this project and redeploy."}, status_code=503)
    return app


@dataclass(frozen=True)
class Actor:
    role: str
    id: str


def create_app(database_url: str | None = None, access: dict | None = None) -> FastAPI:
    database_url = resolve_database_url(database_url)
    if database_url is None:
        return unconfigured_app()
    engine_options = {"pool_pre_ping": True}
    if database_url.startswith("postgresql+psycopg://"):
        # Serverless friendly: small pool, recycle idle connections, and no server-side prepared
        # statements so it also works through Neon's pooled (PgBouncer) connection string.
        engine_options.update(pool_size=5, max_overflow=5, pool_recycle=300,
                              connect_args={"prepare_threshold": None})
    engine = create_engine(database_url, **engine_options)
    sqlite = engine.dialect.name == "sqlite"
    if access is None:
        access = {}
        for env, role, actor_id in [
            ("KHARCHIQ_CONSUMER_TOKEN", "consumer", CONSUMER),
            ("KHARCHIQ_BRAND_TOKEN", "brand", BRAND),
            ("KHARCHIQ_ADMIN_TOKEN", "admin", ADMIN),
        ]:
            token = os.getenv(env)
            if token:
                if token in access:
                    raise ValueError("Each KharchIQ role must use a different access token.")
                access[token] = Actor(role, actor_id)
        additional = json.loads(os.getenv("KHARCHIQ_ADDITIONAL_CONSUMERS") or "{}")
        if not isinstance(additional, dict):
            raise ValueError("KHARCHIQ_ADDITIONAL_CONSUMERS must map UUIDs to tokens.")
        for user_id, token in additional.items():
            user_id = str(UUID(user_id))
            if user_id == CONSUMER or not isinstance(token, str) or not token or token in access:
                raise ValueError("Each additional consumer needs a distinct ID and access token.")
            access[token] = Actor("consumer", user_id)

    if sqlite:
        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, record):
            connection.execute("PRAGMA foreign_keys=ON")

    @asynccontextmanager
    async def lifespan(app):
        with Session(engine) as db, db.begin():
            if not sqlite:
                # Several serverless instances can cold-start together: let only one create tables and seed.
                db.execute(text("SELECT pg_advisory_xact_lock(727274)"))
            Base.metadata.create_all(db.connection())
            for user_id in {CONSUMER, *(actor.id for actor in access.values() if actor.role == "consumer")}:
                if not db.get(Consumer, user_id):
                    db.add(Consumer(id=user_id))
            if not db.get(Campaign, STARTER):
                db.add(Campaign(
                    id=STARTER, brand_id=BRAND, title="Shopping habits survey",
                    description="Tell us how you shop for everyday essentials.", budget=4000, points=40,
                    status="Active", questions=[
                        {"prompt": "Where do you usually shop?", "options": ["Local kirana store", "Supermarket", "Online"]},
                        {"prompt": "What matters most when choosing a store?", "options": ["Price", "Quality", "Convenience"]},
                    ],
                ))
        yield
        engine.dispose()

    app = FastAPI(title="KharchIQ API", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[origin.strip() for origin in os.getenv(
            "KHARCHIQ_ORIGINS", "http://localhost:3000,http://localhost:8080").split(",") if origin.strip()],
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
    )
    api = APIRouter(prefix="/api/v1")

    @app.exception_handler(IntegrityError)
    async def database_conflict(request, exception):
        return JSONResponse({"detail": "This record already exists or was just updated."}, status_code=409)

    def connection():
        with Session(engine, expire_on_commit=False) as db:
            yield db

    def identity(authorization: Annotated[str, Header()] = "", db=Depends(connection)) -> Actor:
        if authorization.startswith("Bearer "):
            token = authorization.removeprefix("Bearer ").encode()
            for key, actor in access.items():
                if hmac.compare_digest(token, key.encode()):
                    return actor
            user_id = accounts.session_user(db, token)
            if user_id:
                return Actor("consumer", user_id)
        raise HTTPException(401, "A valid access token is required.")

    def allow(role):
        def authorise(actor=Depends(identity)):
            if actor.role != role:
                raise HTTPException(403, "This access token cannot use this area.")
            return actor
        return authorise

    consumer = allow("consumer")
    brand = allow("brand")
    admin = allow("admin")

    def begin_write(db):
        if sqlite:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")

    def account(db, user_id, lock=False):
        query = select(Consumer).where(Consumer.id == user_id)
        if lock:
            query = query.with_for_update()
        row = db.scalar(query)
        if row is None:
            raise HTTPException(404, "Account could not be found.")
        return row

    def owned(db, model, id, user_id):
        row = db.scalar(select(model).where(model.id == id, model.user_id == user_id))
        if row is None:
            raise HTTPException(404, "This record could not be found.")
        return row

    def permitted(user, purpose):
        if purpose not in user.consents:
            raise HTTPException(403, "Grant permission for this feature first.")

    def eligible(user, campaign):
        return (not campaign.city or campaign.city.casefold() == user.city.casefold()) and (
            not campaign.language or campaign.language == user.language
        )

    def ledger(db, user_id):
        return db.scalars(select(Ledger).where(Ledger.user_id == user_id).order_by(Ledger.created.desc(), Ledger.id)).all()

    def receipt_info(row):
        return {key: getattr(row, key) for key in ("id", "merchant", "amount", "date", "category", "status")}

    def requires_post_survey_proof(db, campaign):
        if db.get(CampaignProofRequirement, campaign.id):
            return True
        # Older cash campaigns used an implicit upload after the survey.
        return (not any(question.get("image") for question in campaign.questions)
                and db.get(payments.Funding, campaign.id) is not None)

    def task(db, row):
        return {
            "post_survey_proof": requires_post_survey_proof(db, row),
            **payments.terms(db, row), "id": row.id, "kind": "survey", "title": row.title, "description": row.description,
            "minutes": max(1, len(row.questions)), "points": row.points, "questions": row.questions,
        }

    def points_available(db, campaign):
        count = db.scalar(select(func.count(Response.id)).where(Response.campaign_id == campaign.id))
        return (count + 1) * campaign.points <= campaign.budget

    def opportunities(db, user, completed):
        rows = db.scalars(select(Campaign).where(
            (Campaign.status == "Active") | (Campaign.id.in_(completed)),
        ).order_by(Campaign.title)).all()
        tasks = [task(db, row) for row in rows if row.id in completed or (eligible(user, row) and points_available(db, row))]
        tasks.insert(min(1, len(tasks)), {
            "id": "grocery", "kind": "receipt", "title": "Upload a grocery receipt",
            "description": "Turn your everyday grocery bills into rewards.", "minutes": 2, "points": RECEIPT_POINTS,
        })
        return tasks

    def proofs(db, user_id=None):
        query = select(ReviewProof.response_id, ReviewProof.status, Campaign.title, Response.campaign_id, Campaign.questions).join(
            Response, Response.id == ReviewProof.response_id).join(Campaign, Campaign.id == Response.campaign_id)
        query = query.where(Response.user_id == user_id) if user_id else query.where(ReviewProof.status == "Pending")
        return [{"response_id": row.response_id, "campaign_id": row.campaign_id,
                 "title": row.title, "status": row.status,
                 "post_survey_proof": db.get(CampaignProofRequirement, row.campaign_id) is not None,
                 "post_survey_uploaded": db.get(ReviewProof, row.response_id).image is not None,
                 "image_questions": [
            {"index": index, "prompt": question["prompt"],
             "uploaded": bool((image := db.get(QuestionProof, (row.response_id, index))) and image.image)}
            for index, question in enumerate(row.questions) if question.get("image")
        ]} for row in db.execute(query).mappings()]

    def snapshot(db, user_id):
        user = account(db, user_id)
        entries = ledger(db, user_id)
        earned_points = sum(row.points for row in entries
                            if row.reference.startswith(("survey:", "receipt:")) and row.points > 0)
        reward_count, progress = divmod(earned_points, POINTS_PER_CASH_REWARD)
        completed = list(db.scalars(select(Response.campaign_id).where(Response.user_id == user_id)))

        def personal(model, field_names):
            rows = db.scalars(select(model).where(model.user_id == user_id).order_by(model.date.desc())).all()
            return [{field: getattr(row, field) for field in field_names} for row in rows]

        bank = db.get(payments.PayoutAccount, user_id)
        return {
            "payout_last_four": bank.last_four if bank else None,
            "name": user.name, "city": user.city, "language": user.language, "budget": user.budget,
            "consents": user.consents, "completed": completed, "tasks": opportunities(db, user, completed),
            "cash_earnings": payments.earnings(db, user_id),
            "points_cash_reward": {"amount_paise": reward_count * CASH_REWARD_PAISE,
                                   "progress_points": progress, "target_points": POINTS_PER_CASH_REWARD,
                                   "reward_paise": CASH_REWARD_PAISE},
            "review_proofs": proofs(db, user_id),
            "ledger": [{"title": row.title, "date": row.created, "points": row.points} for row in entries],
            "receipts": personal(Receipt, ("id", "merchant", "amount", "date", "category", "status")),
            "spending": personal(Transaction, ("id", "title", "amount", "date", "category")),
            "redemptions": personal(Redemption, ("id", "title", "date", "status")),
            "tickets": personal(Ticket, ("id", "title", "detail", "date", "status")),
            "catalog": [{"id": key, **value} for key, value in CATALOG.items()],
        }

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @api.get("/home")
    def home(actor=Depends(consumer), db=Depends(connection)):
        return snapshot(db, actor.id)

    @api.get("/me")
    def me(actor=Depends(consumer), db=Depends(connection)):
        user = account(db, actor.id)
        return {"name": user.name, "city": user.city, "language": user.language}

    @api.post("/me")
    def update_profile(data: ProfileInput, actor=Depends(consumer), db=Depends(connection)):
        begin_write(db)
        user = account(db, actor.id, lock=True)
        user.name, user.city, user.language = data.name, data.city, data.language
        db.commit()
        return snapshot(db, actor.id)

    def update_consent(db, user_id, purpose, granted):
        begin_write(db)
        user = account(db, user_id, lock=True)
        if (purpose in user.consents) == granted:
            return snapshot(db, user_id)
        user.consents = sorted(set(user.consents) | {purpose} if granted else set(user.consents) - {purpose})
        db.add(ConsentEvent(user_id=user.id, purpose=purpose, version="1", granted=granted))
        if not granted and purpose == "research":
            for response in db.scalars(select(Response).where(Response.user_id == user.id)):
                response.answers = []
                proof = db.get(ReviewProof, response.id)
                if proof and proof.status != "Approved":
                    proof.image = None
                    proof.status = "Withdrawn"
                for image in db.scalars(select(QuestionProof).where(QuestionProof.response_id == response.id)):
                    image.image = None
        if not granted and purpose == "receipts":
            for receipt in db.scalars(select(Receipt).where(Receipt.user_id == user.id)):
                receipt.image = None
                if receipt.status == "Pending":
                    receipt.status = "Withdrawn"
        db.commit()
        return snapshot(db, user_id)

    @api.post("/consents")
    def consent(data: ConsentInput, actor=Depends(consumer), db=Depends(connection)):
        return update_consent(db, actor.id, data.purpose, data.granted)

    @api.delete("/consents/{purpose}")
    def revoke(purpose: Purpose, actor=Depends(consumer), db=Depends(connection)):
        return update_consent(db, actor.id, purpose, False)

    @api.get("/tasks")
    def tasks(actor=Depends(consumer), db=Depends(connection)):
        return snapshot(db, actor.id)["tasks"]

    @api.get("/surveys/{id}")
    def survey(id: str, actor=Depends(consumer), db=Depends(connection)):
        options = snapshot(db, actor.id)["tasks"]
        match = next((row for row in options if row["id"] == id and row["kind"] == "survey"), None)
        if not match:
            raise HTTPException(404, "This survey is unavailable.")
        return match

    @api.post("/surveys/{id}/responses")
    def respond(id: str, data: SurveyInput, actor=Depends(consumer), db=Depends(connection)):
        begin_write(db)
        user = account(db, actor.id, lock=True)
        permitted(user, "research")
        if db.scalar(select(Response.id).where(Response.campaign_id == id, Response.user_id == user.id)):
            return snapshot(db, user.id)
        campaign = db.scalar(select(Campaign).where(Campaign.id == id).with_for_update())
        if campaign is None or campaign.status != "Active" or not eligible(user, campaign) or not points_available(db, campaign):
            raise HTTPException(409, "This survey is no longer available.")
        if len(data.answers) != len(campaign.questions):
            raise HTTPException(422, "Answer every question.")
        answers, images = [], []
        for index, (answer, question) in enumerate(zip(data.answers, campaign.questions)):
            answer = SurveyAnswer(choice=answer) if isinstance(answer, str) else answer
            options = question.get("options", [])
            if ((answer.choice not in options if options else answer.choice is not None)
                    or bool(answer.text) != bool(question.get("written"))
                    or bool(answer.image) != bool(question.get("image"))):
                raise HTTPException(422, f"Complete the required fields for question {index + 1}.")
            answers.append({"choice": answer.choice, "text": answer.text} if answer.text or answer.image else answer.choice)
            if answer.image:
                content, media = decode_image(answer.image)
                images.append((index, content, media))
        response = Response(campaign_id=id, user_id=user.id, answers=answers)
        db.add(response)
        fund = db.get(payments.Funding, id)
        if fund:
            if not fund.funded:
                raise HTTPException(409, "Campaign funding is pending.")
        post_survey_proof = requires_post_survey_proof(db, campaign)
        if post_survey_proof or images:
            db.flush()
            db.add(ReviewProof(response_id=response.id, status="Awaiting image" if post_survey_proof else "Pending"))
            for index, content, media in images:
                db.add(QuestionProof(response_id=response.id, position=index, image=content, media_type=media))
        db.add(Ledger(user_id=user.id, reference=f"survey:{id}", title=campaign.title, points=campaign.points))
        db.commit()
        return snapshot(db, user.id)

    def decode_image(encoded):
        try:
            content = base64.b64decode(encoded, validate=True)
            if len(content) > 5 * 1024 * 1024:
                raise ValueError
            with Image.open(io.BytesIO(content), formats=["JPEG", "PNG", "WEBP"]) as image:
                if image.width * image.height > 16_000_000:
                    raise ValueError
                media_type = Image.MIME[image.format]
                image.verify()
        except (ValueError, OSError, SyntaxError, UnidentifiedImageError, Image.DecompressionBombError):
            raise HTTPException(422, "Choose a valid JPEG, PNG or WebP image under 5 MB.")
        return content, media_type

    @api.post("/review-proofs/{id}")
    def submit_proof(id: str, data: ProofInput, actor=Depends(consumer), db=Depends(connection)):
        begin_write(db)
        user = account(db, actor.id, lock=True)
        permitted(user, "research")
        response = db.get(Response, id)
        proof = db.get(ReviewProof, id, with_for_update=True)
        if not response or response.user_id != actor.id or not proof:
            raise HTTPException(404, "Review unavailable.")
        content, media = decode_image(data.image)
        images = list(db.scalars(select(QuestionProof).where(QuestionProof.response_id == id)))
        post_survey_required = db.get(CampaignProofRequirement, response.campaign_id) is not None
        if data.question_index is not None:
            image = next((item for item in images if item.position == data.question_index), None)
            if proof.status != "Rejected" or image is None:
                raise HTTPException(409, "Upload the replacement image for its survey question.")
            image.image, image.media_type = content, media
            if all(item.image for item in images) and (not post_survey_required or proof.image):
                proof.status = "Pending"
            db.commit()
            return snapshot(db, actor.id)
        if images and not post_survey_required:
            raise HTTPException(409, "Upload the replacement image for its survey question.")
        digest = hashlib.sha256(content).hexdigest()
        if proof.status == "Pending" and proof.digest == digest:
            return snapshot(db, actor.id)
        if proof.status not in ("Awaiting image", "Rejected"):
            raise HTTPException(409, "This proof cannot be changed.")
        proof.image, proof.media_type, proof.digest = content, media, digest
        if all(item.image for item in images):
            proof.status = "Pending"
        db.commit()
        return snapshot(db, actor.id)

    @api.get("/admin/review-proofs/{id}/image")
    def proof_image(id: str, actor=Depends(admin), db=Depends(connection)):
        proof = db.get(ReviewProof, id)
        if not proof or not proof.image or proof.status != "Pending":
            raise HTTPException(404, "Image unavailable.")
        return BinaryResponse(proof.image, media_type=proof.media_type, headers={"Cache-Control": "no-store"})

    @api.get("/admin/review-proofs/{id}/questions/{index}/image")
    def question_image(id: str, index: int, actor=Depends(admin), db=Depends(connection)):
        proof = db.get(ReviewProof, id)
        image = db.get(QuestionProof, (id, index))
        if not proof or proof.status != "Pending" or not image or not image.image:
            raise HTTPException(404, "Image unavailable.")
        return BinaryResponse(image.image, media_type=image.media_type, headers={"Cache-Control": "no-store"})

    @api.post("/admin/review-proofs/{id}/status")
    def moderate_proof(id: str, data: ReceiptStatus, actor=Depends(admin), db=Depends(connection)):
        begin_write(db)
        proof = db.get(ReviewProof, id, with_for_update=True)
        if not proof:
            raise HTTPException(404, "Review unavailable.")
        if proof.status == data.status:
            return {"status": proof.status}
        images = list(db.scalars(select(QuestionProof).where(QuestionProof.response_id == id)))
        if proof.status != "Pending" or not (proof.image or any(image.image for image in images)):
            raise HTTPException(409, "Only a submitted image can be reviewed.")
        if data.status == "Approved":
            response = db.get(Response, id)
            fund = db.get(payments.Funding, response.campaign_id)
            if fund:
                db.add(payments.Earning(campaign_id=response.campaign_id, user_id=response.user_id,
                                        net=fund.gross-fund.fee, fee=fund.fee))
        for image in images:
            image.image = None
        proof.status, proof.image = data.status, None
        db.commit()
        return {"status": proof.status}

    @api.post("/receipts")
    def submit_receipt(data: ReceiptInput, actor=Depends(consumer), db=Depends(connection)):
        if data.date > date.today():
            raise HTTPException(422, "Use a receipt dated today or earlier.")
        content, media_type = decode_image(data.image)
        image_hash = hashlib.sha256(content).hexdigest()
        matching = [actor.id, data.merchant.casefold(), data.date.isoformat(), format(data.amount, ".2f")]
        details_hash = hashlib.sha256(json.dumps(matching).encode()).hexdigest()
        begin_write(db)
        user = account(db, actor.id, lock=True)
        permitted(user, "receipts")
        previous = db.scalar(select(Receipt).where(Receipt.image_hash == image_hash))
        if previous and previous.user_id == user.id and previous.details_hash == details_hash:
            return snapshot(db, user.id)
        if previous or db.scalar(select(Receipt.id).where(Receipt.details_hash == details_hash)):
            raise HTTPException(409, "A matching receipt has already been submitted.")
        db.add(Receipt(
            **data.model_dump(exclude={"image"}), user_id=user.id, image=content,
            image_type=media_type, image_hash=image_hash, details_hash=details_hash,
        ))
        db.commit()
        return snapshot(db, user.id)

    @api.get("/receipts/{id}")
    def receipt_status(id: str, actor=Depends(consumer), db=Depends(connection)):
        return receipt_info(owned(db, Receipt, id, actor.id))

    @api.get("/wallet")
    def wallet(actor=Depends(consumer), db=Depends(connection)):
        entries = snapshot(db, actor.id)["ledger"]
        return {"points": sum(entry["points"] for entry in entries), "ledger": entries}

    @api.get("/rewards/catalog")
    def rewards(actor=Depends(consumer)):
        return [{"id": key, **value} for key, value in CATALOG.items()]

    @api.post("/redemptions")
    def redeem(data: RedeemInput, actor=Depends(consumer), db=Depends(connection)):
        begin_write(db)
        user = account(db, actor.id, lock=True)
        previous = db.scalar(select(Redemption).where(Redemption.user_id == user.id, Redemption.request_id == data.request_id))
        if previous:
            if previous.item != data.item:
                raise HTTPException(409, "This request ID belongs to another reward.")
            return snapshot(db, user.id)
        item = CATALOG[data.item]
        if sum(entry.points for entry in ledger(db, user.id)) < item["points"]:
            raise HTTPException(409, "You need more points for this reward.")
        db.add_all([
            Redemption(user_id=user.id, request_id=data.request_id, item=data.item, title=item["title"], cost=item["points"]),
            Ledger(user_id=user.id, reference=f"redeem:{data.request_id}", title=item["title"], points=-item["points"]),
        ])
        db.commit()
        return snapshot(db, user.id)

    @api.get("/insights")
    def insights(actor=Depends(consumer), db=Depends(connection)):
        permitted(account(db, actor.id), "analytics")
        data = snapshot(db, actor.id)
        return {key: data[key] for key in ("budget", "spending", "receipts")}

    @api.post("/insights/transactions")
    def add_expense(data: ExpenseInput, actor=Depends(consumer), db=Depends(connection)):
        db.add(Transaction(user_id=actor.id, **data.model_dump()))
        db.commit()
        return snapshot(db, actor.id)

    @api.post("/insights/budget")
    def budget(data: BudgetInput, actor=Depends(consumer), db=Depends(connection)):
        begin_write(db)
        user = account(db, actor.id, lock=True)
        permitted(user, "analytics")
        user.budget = data.budget
        db.commit()
        return snapshot(db, actor.id)

    @api.post("/support")
    def open_ticket(data: TicketInput, actor=Depends(consumer), db=Depends(connection)):
        db.add(Ticket(user_id=actor.id, **data.model_dump()))
        db.commit()
        return snapshot(db, actor.id)

    def campaign_row(db, id, brand_id=None, lock=False):
        query = select(Campaign).where(Campaign.id == id)
        if brand_id is not None:
            query = query.where(Campaign.brand_id == brand_id)
        row = db.scalar(query.with_for_update() if lock else query)
        if row is None:
            raise HTTPException(404, "Campaign could not be found.")
        return row

    def campaign_info(db, row):
        count = db.scalar(select(func.count(Response.id)).where(Response.campaign_id == row.id))
        platform_fee = db.get(payments.PlatformFee, row.id)
        return {
            **task(db, row), "status": row.status, "budget": row.budget,
            "city": row.city, "language": row.language, "responses": count,
            "platform_fee_paise": platform_fee.budget if platform_fee else None,
            "platform_fee_paid": platform_fee.funded if platform_fee else False,
        }

    @api.get("/brands/campaigns")
    def brand_campaigns(actor=Depends(brand), db=Depends(connection)):
        rows = db.scalars(select(Campaign).where(Campaign.brand_id == actor.id).order_by(Campaign.title))
        return [campaign_info(db, row) for row in rows]

    @api.post("/brands/campaigns", status_code=201)
    def create_campaign(data: CampaignInput, actor=Depends(brand), db=Depends(connection)):
        if data.cash and not (data.post_survey_proof or any(question.image for question in data.questions)):
            raise HTTPException(422, "Cash campaigns must request image proof.")
        if data.points > data.budget:
            raise HTTPException(422, "Budget must cover at least one response.")
        row = Campaign(brand_id=actor.id, **data.model_dump(exclude={"cash", "post_survey_proof"}))
        db.add(row)
        db.flush()
        if data.post_survey_proof:
            db.add(CampaignProofRequirement(campaign_id=row.id))
        if data.cash:
            percent = int(os.getenv('KHARCHIQ_COMMISSION_PERCENT', '15'))
            if not 10 <= percent <= 20:
                raise HTTPException(503, 'Commission must be between 10 and 20 percent.')
            db.add(payments.Funding(campaign_id=row.id, gross=data.points*100, budget=data.budget*100, percent=percent))
        elif not (data.post_survey_proof or any(question.image for question in data.questions)):
            db.add(payments.PlatformFee(campaign_id=row.id, budget=payments.PLATFORM_FEE_PAISE))
        db.commit()
        return campaign_info(db, row)

    def transition(db, row, desired, allowed, actor):
        if desired not in allowed.get(row.status, ()):
            raise HTTPException(409, "This status change is unavailable.")
        fund = db.get(payments.Funding, row.id)
        platform_fee = db.get(payments.PlatformFee, row.id)
        if desired == "Active" and platform_fee and not platform_fee.funded:
            raise HTTPException(409, "Pay the campaign platform fee before approval.")
        if desired == "Active" and fund and not fund.funded:
            raise HTTPException(409, "Verify brand payment before activation.")
        row.status = desired
        db.add(Audit(actor=actor.id, action=f"campaign:{desired}", target=row.id))
        db.commit()
        return campaign_info(db, row)

    @api.post("/brands/campaigns/{id}/status")
    def campaign_submit(id: str, data: CampaignStatus, actor=Depends(brand), db=Depends(connection)):
        begin_write(db)
        row = campaign_row(db, id, actor.id, lock=True)
        return transition(db, row, data.status, {
            "Draft": ("In review",), "Rejected": ("In review",),
            "Active": ("Paused", "Completed"), "Paused": ("Active", "Completed"),
        }, actor)

    @api.get("/brands/campaigns/{id}/analytics")
    def results(id: str, actor=Depends(brand), db=Depends(connection)):
        campaign = campaign_row(db, id, actor.id)
        answers = [answer for answer in db.scalars(select(Response.answers).where(Response.campaign_id == id)) if answer]
        return {
            "responses": len(answers), "minimum_responses": 5,
            "questions": [
                {"prompt": question["prompt"], "counts": {
                    option: sum((answer[i].get("choice") if isinstance(answer[i], dict) else answer[i]) == option
                                for answer in answers) for option in question["options"]
                }} for i, question in enumerate(campaign.questions) if question.get("options")
            ] if len(answers) >= 5 else [],
        }

    @api.get("/admin/overview")
    def operations(actor=Depends(admin), db=Depends(connection)):
        return {
            "campaigns": [campaign_info(db, row) for row in db.scalars(select(Campaign).order_by(Campaign.title))],
            "receipts": [receipt_info(row) for row in db.scalars(select(Receipt).where(Receipt.status == "Pending").order_by(Receipt.date))],
            "redemptions": [{
                "id": row.id, "title": row.title, "status": row.status, "points": row.cost,
            } for row in db.scalars(select(Redemption).where(Redemption.status == "Requested"))],
            "tickets": [{
                "id": row.id, "title": row.title, "detail": row.detail, "status": row.status,
            } for row in db.scalars(select(Ticket).where(Ticket.status == "Open"))],
            "users": db.scalar(select(func.count(Consumer.id))),
            "cash_earnings": payments.earnings(db),
            "review_proofs": proofs(db),
            "points_liability": db.scalar(select(func.coalesce(func.sum(Ledger.points), 0))),
        }

    @api.post("/admin/campaigns/{id}/status")
    def moderate_campaign(id: str, data: CampaignStatus, actor=Depends(admin), db=Depends(connection)):
        begin_write(db)
        row = campaign_row(db, id, lock=True)
        return transition(db, row, data.status, {"In review": ("Active", "Rejected"), "Active": ("Paused",)}, actor)

    @api.get("/admin/receipts/{id}/image")
    def view_receipt(id: str, actor=Depends(admin), db=Depends(connection)):
        row = db.get(Receipt, id)
        if not row or not row.image or row.status != "Pending":
            raise HTTPException(404, "Receipt image unavailable.")
        return BinaryResponse(row.image, media_type=row.image_type, headers={"Cache-Control": "no-store"})

    @api.post("/admin/receipts/{id}/status")
    def moderate_receipt(id: str, data: ReceiptStatus, actor=Depends(admin), db=Depends(connection)):
        begin_write(db)
        user_id = db.scalar(select(Receipt.user_id).where(Receipt.id == id))
        if user_id is None:
            raise HTTPException(404, "Receipt could not be found.")
        user = account(db, user_id, lock=True)
        row = db.get(Receipt, id)
        if row.status == data.status:
            return receipt_info(row)
        if row.status != "Pending":
            raise HTTPException(409, "This receipt is no longer pending review.")
        permitted(user, "receipts")
        row.status = data.status
        row.image = None
        if row.status == "Approved" and row.category == "Groceries":
            db.add(Ledger(user_id=user_id, reference=f"receipt:{id}", title="Verified grocery receipt", points=RECEIPT_POINTS))
        db.add(Audit(actor=actor.id, action=f"receipt:{row.status}", target=id))
        db.commit()
        return receipt_info(row)

    @api.post("/admin/redemptions/{id}/status")
    def resolve_redemption(id: str, data: QueueStatus, actor=Depends(admin), db=Depends(connection)):
        begin_write(db)
        user_id = db.scalar(select(Redemption.user_id).where(Redemption.id == id))
        if user_id is None:
            raise HTTPException(404, "Redemption could not be found.")
        account(db, user_id, lock=True)
        row = db.get(Redemption, id)
        if row.status == data.status:
            return {"status": row.status}
        if row.status != "Requested":
            raise HTTPException(409, "This redemption has already been processed.")
        row.status = data.status
        if row.status == "Cancelled":
            db.add(Ledger(user_id=user_id, reference=f"refund:{id}", title="Redemption refunded", points=row.cost))
        db.add(Audit(actor=actor.id, action=f"redemption:{row.status}", target=id))
        db.commit()
        return {"status": row.status}

    @api.post("/admin/tickets/{id}/resolve")
    def resolve_ticket(id: str, actor=Depends(admin), db=Depends(connection)):
        begin_write(db)
        row = db.scalar(select(Ticket).where(Ticket.id == id).with_for_update())
        if row is None:
            raise HTTPException(404, "Support request could not be found.")
        if row.status == "Open":
            row.status = "Resolved"
            db.add(Audit(actor=actor.id, action="ticket:Resolved", target=id))
            db.commit()
        return {"status": row.status}

    accounts.register(api, connection)
    payments.register(api, connection, brand, admin, consumer, snapshot)
    app.include_router(api)
    return app


app = create_app()
