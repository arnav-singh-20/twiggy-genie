"""Database engine and session handling. SQLite locally, Postgres in production."""

from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import DATABASE_URL

_is_sqlite = DATABASE_URL.startswith("sqlite")

if _is_sqlite:
    _options = {"connect_args": {"check_same_thread": False, "timeout": 15}}
else:
    # A small pool, because a host may run several copies of the app. Prepared statements are
    # off because Neon's connection pooler can hand each transaction a different connection.
    _options = {"pool_size": 3, "max_overflow": 5, "pool_recycle": 240, "connect_args": {"prepare_threshold": None}}

engine = create_engine(DATABASE_URL, pool_pre_ping=True, **_options)  # pre_ping: replace connections that went idle

if _is_sqlite:

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA journal_mode=WAL")


SessionLocal = sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


@contextmanager
def session_scope():
    """One unit of work: commit if everything succeeds, roll back if anything raises."""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def get_db():
    """FastAPI dependency version of session_scope."""
    with session_scope() as db:
        yield db
