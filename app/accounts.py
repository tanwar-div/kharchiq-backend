import hashlib
import hmac
import os
import secrets
import time
from uuid import uuid4

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import ForeignKey, select
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base, Consumer


class Login(Base):
    __tablename__ = "consumer_logins"
    email: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("consumers.id"), unique=True)
    password: Mapped[str | None]
    google_sub: Mapped[str | None] = mapped_column(unique=True)


class AuthSession(Base):
    __tablename__ = "consumer_sessions"
    digest: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("consumers.id"))
    expires: Mapped[int]


class Credentials(BaseModel):
    email: str = Field(max_length=254, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    password: str = Field(min_length=1, max_length=128)


class Registration(Credentials):
    name: str = Field(min_length=1, max_length=60)
    city: str = Field(min_length=1, max_length=60)
    language: str = Field(min_length=1, max_length=30)


class GoogleInput(BaseModel):
    id_token: str = Field(max_length=8192)


def session_user(db, token):
    row = db.get(AuthSession, hashlib.sha256(token).hexdigest())
    return row.user_id if row and row.expires > time.time() else None


def issue(db, user_id):
    token = secrets.token_urlsafe(40)
    db.add(AuthSession(digest=hashlib.sha256(token.encode()).hexdigest(), user_id=user_id,
                       expires=int(time.time()) + 86400))
    db.commit()
    return {"access_token": token}


def derive(password, salt):
    return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=32768, r=8, p=1,
                          maxmem=64*1024*1024).hex()


def register(api, connection):
    @api.post("/auth/signup")
    def signup(data: Registration, db=Depends(connection)):
        if len(data.password) < 10 or not data.name.strip() or not data.city.strip():
            raise HTTPException(422, "Enter a name, city and password of at least 10 characters.")
        email = data.email.casefold()
        if db.get(Login, email):
            raise HTTPException(409, "This email already has an account.")
        user = Consumer(id=str(uuid4()), name=data.name.strip(), city=data.city.strip(), language=data.language.strip())
        db.add(user)
        db.flush()
        salt = secrets.token_hex(16)
        db.add(Login(email=email, user_id=user.id, password=salt + ":" + derive(data.password, salt)))
        return issue(db, user.id)

    @api.post("/auth/login")
    def login(data: Credentials, db=Depends(connection)):
        row = db.get(Login, data.email.casefold())
        stored = row.password if row and row.password else "00" * 16 + ":" + "00" * 64
        salt, expected = stored.split(":")
        if not hmac.compare_digest(derive(data.password, salt), expected) or not row or not row.password:
            raise HTTPException(401, "Email or password is incorrect.")
        return issue(db, row.user_id)

    @api.post("/auth/google")
    def google(data: GoogleInput, db=Depends(connection)):
        audience = os.getenv("GOOGLE_WEB_CLIENT_ID")
        if not audience:
            raise HTTPException(503, "Google OAuth client ID is required.")
        from google.auth.transport.requests import Request
        from google.oauth2.id_token import verify_oauth2_token
        try:
            claims = verify_oauth2_token(data.id_token, Request(), audience)
        except ValueError:
            raise HTTPException(401, "Invalid Google sign-in.")
        if claims.get("email_verified") is not True:
            raise HTTPException(401, "A verified Google email is required.")
        row = db.scalar(select(Login).where(Login.google_sub == claims["sub"]))
        if not row:
            email = claims["email"].casefold()
            if db.get(Login, email):
                raise HTTPException(409, "Use the original sign-in method for this address.")
            user = Consumer(id=str(uuid4()), name=(claims.get("name") or email)[:60], city="", language="English")
            db.add(user)
            db.flush()
            row = Login(email=email, user_id=user.id, google_sub=claims["sub"])
            db.add(row)
        return issue(db, row.user_id)
