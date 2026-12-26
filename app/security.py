"""Passwords, tokens and a small rate limiter."""

import time
from collections import defaultdict, deque
from datetime import timedelta
from typing import Annotated

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.config import JWT_SECRET, ON_VERCEL
from app.db import get_db
from app.models import User, utcnow

COOKIE = "twiggy_session"
LIFETIME = {"web": timedelta(days=7), "mcp": timedelta(days=60)}


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


_DUMMY_HASH = hash_password("not-a-real-password")


def check_password(password: str, hashed: str | None) -> bool:
    """Always does the slow hash, so response time does not reveal which emails exist."""
    ok = bcrypt.checkpw(password.encode(), (hashed or _DUMMY_HASH).encode())
    return ok and hashed is not None


def create_token(user: User, kind: str) -> str:
    """kind "web" is the browser session; kind "mcp" is what assistants use as a bearer token."""
    now = utcnow()
    claims = {"sub": str(user.id), "kind": kind, "iat": now, "exp": now + LIFETIME[kind]}
    if kind == "mcp":
        claims["ver"] = user.mcp_token_version
    return jwt.encode(claims, JWT_SECRET, algorithm="HS256")


def user_from_token(db: Session, token: str) -> User | None:
    try:
        claims = jwt.decode(token, JWT_SECRET, algorithms=["HS256"], options={"require": ["exp", "sub"]})
    except jwt.InvalidTokenError:
        return None
    user = db.get(User, int(claims["sub"]))
    if user and claims.get("kind") == "mcp" and claims.get("ver") != user.mcp_token_version:
        return None  # the user regenerated their token
    return user


def token_from_request(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return request.cookies.get(COOKIE)


# scope="function" commits before the response is sent. With FastAPI's default the commit comes
# after it, so a fast client could use a new token before its user existed (our evals caught this).
DB = Annotated[Session, Depends(get_db, scope="function")]


def current_user(request: Request, db: DB) -> User:
    token = token_from_request(request)
    user = user_from_token(db, token) if token else None
    if user is None:
        raise HTTPException(401, "Please log in")
    return user


CurrentUser = Annotated[User, Depends(current_user, scope="function")]


def client_address(request: Request) -> str:
    """The caller's address. Vercel's proxy sets x-real-ip itself, so there it can be trusted."""
    if ON_VERCEL and (address := request.headers.get("x-real-ip")):
        return address
    return request.client.host if request.client else "?"


class RateLimit:
    """At most `limit` calls per `window` seconds for each client address, counted per copy of the app."""

    def __init__(self, limit: int, window: int = 60):
        self.limit, self.window = limit, window
        self.calls: dict[str, deque] = defaultdict(deque)

    def __call__(self, request: Request) -> None:
        now = time.monotonic()
        if len(self.calls) > 10_000:
            self.calls.clear()
        calls = self.calls[client_address(request)]
        while calls and now - calls[0] > self.window:
            calls.popleft()
        if len(calls) >= self.limit:
            raise HTTPException(429, "Too many requests. Please wait a minute.")
        calls.append(now)
