"""Create tables, load the dataset once, and add two demo logins. Safe to run repeatedly."""

import json

from sqlalchemy import func, select, text

from app import geo
from app.config import ROOT
from app.db import Base, engine, session_scope
from app.models import Dish, Restaurant, User
from app.security import hash_password

DEMO_PASSWORD = "Twiggy@2026"  # public on purpose: reviewers need test logins
DEMO_USERS = [
    {
        "email": "veg@example.com",
        "name": "Asha",
        "diet": "veg",
        "allergens": ["peanut"],
        "city": "Bengaluru",
        "address": "12 Church Street, Bengaluru",
        "budget": 500,
    },
    {
        "email": "nonveg@example.com",
        "name": "Kabir",
        "diet": "nonveg",
        "allergens": ["shellfish"],
        "city": "Mumbai",
        "address": "8 Hill Road, Bandra, Mumbai",
        "budget": 800,
    },
]


def seed() -> None:
    with session_scope() as db:
        if engine.dialect.name == "postgresql":
            # Two copies of the app may start together. The second waits here, then finds the work done.
            db.execute(text("SELECT pg_advisory_xact_lock(20261226)"))
        Base.metadata.create_all(db.connection())
        if db.scalar(select(func.count()).select_from(Dish)) == 0:
            for model, name in ((Restaurant, "restaurants"), (Dish, "dishes")):
                rows = json.loads((ROOT / "data" / f"{name}.json").read_text())
                db.bulk_insert_mappings(model, rows)
                db.flush()
        for demo in DEMO_USERS:
            if db.scalar(select(User).where(User.email == demo["email"])) is None:
                lat, lng = geo.CITY_CENTRES[demo["city"]]
                db.add(User(**demo, lat=lat, lng=lng, password_hash=hash_password(DEMO_PASSWORD)))


if __name__ == "__main__":
    seed()
    print("Database ready")
