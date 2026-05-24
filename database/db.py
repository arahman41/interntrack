"""
database/db.py — PostgreSQL connection via SQLAlchemy.
Reads DATABASE_URL from environment (set in .env).
"""

import os
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker, Session
from contextlib import contextmanager
from .models import Base

# ── Connection ─────────────────────────────────────────────────────────────
# Set this in your .env file:
# DATABASE_URL=postgresql://user:password@localhost:5432/interntrack

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL is not set. "
        "Add it to your .env file, e.g.:\n"
        "  DATABASE_URL=postgresql://user:password@localhost:5432/interntrack"
    )

engine = create_engine(
    DATABASE_URL,
    pool_size=5,
    max_overflow=10,
    pool_pre_ping=True,           # reconnect if connection dropped
    echo=False,                   # set True to log all SQL
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _apply_migrations() -> None:
    """
    Idempotent incremental migrations — safe to run on every startup.

    Why two separate connections:
    - ALTER TYPE … ADD VALUE cannot run inside a transaction in PostgreSQL,
      so it requires an AUTOCOMMIT connection.
    - ALTER TABLE … ADD COLUMN IF NOT EXISTS is fine in a normal transaction.
    """
    # 1. Enum values — must use AUTOCOMMIT (PG restriction on ALTER TYPE)
    _ALLOWED_PLATFORM_VALS = frozenset({
        "indeed", "simplify", "wellfound", "linkedin", "handshake",
        "builtin", "usajobs", "remoteok", "glassdoor", "dice",
        "weworkremotely", "aijobs",
    })
    new_platform_values = ["indeed", "simplify", "wellfound"]
    try:
        with engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as conn:
            for val in new_platform_values:
                if val not in _ALLOWED_PLATFORM_VALS:
                    raise ValueError(f"Unexpected platform value: {val!r}")
                # DDL cannot use $1 parameters in PostgreSQL; value is allowlisted above
                conn.execute(
                    text(f"ALTER TYPE platform ADD VALUE IF NOT EXISTS '{val}'")
                )
    except Exception as exc:
        # Enum or value may already exist; not a fatal error
        print(f"   migration note (platform enum): {exc}")

    # 2. Column additions — normal transactional DDL
    ddl_statements = [
        "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS status VARCHAR(50) DEFAULT 'discovered'",
        "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS salary_estimate VARCHAR(500)",
    ]
    try:
        with engine.connect() as conn:
            for stmt in ddl_statements:
                conn.execute(text(stmt))
            conn.commit()
    except Exception as exc:
        print(f"   migration error (column DDL): {exc}")
        raise


def init_db():
    """Create all tables if they don't exist, then apply incremental migrations."""
    Base.metadata.create_all(bind=engine)
    _apply_migrations()
    print("[OK] Database tables created/verified.")


def get_db():
    """FastAPI dependency — yields a DB session and closes it after the request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def get_db_context() -> Session:
    """Context manager for use outside FastAPI (e.g. automation scripts)."""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
