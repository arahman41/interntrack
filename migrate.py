"""
migrate.py — One-time schema migration to sync the database with current models.

Run once after pulling changes that added new columns or enum values:
    python migrate.py

Migrations are idempotent — safe to run multiple times.
The same logic also runs automatically inside init_db() on every app start.
"""

from dotenv import load_dotenv

load_dotenv()

from database.db import engine, _apply_migrations  # noqa: E402 (after load_dotenv)
from sqlalchemy import text


def main() -> None:
    print("InternTrack — schema migration")
    print("=" * 42)

    # Show current state before migrating
    try:
        with engine.connect() as conn:
            # Check whether the status column already exists
            row = conn.execute(text("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = 'jobs' AND column_name = 'status'
            """)).fetchone()
            if row:
                print("  jobs.status column  : already present")
            else:
                print("  jobs.status column  : MISSING — will add")

            # Check which platform enum values are already present
            _ALLOWED_PLATFORM_VALS = frozenset({
                "indeed", "simplify", "wellfound", "linkedin", "handshake",
                "builtin", "usajobs", "remoteok", "glassdoor", "dice",
                "weworkremotely", "aijobs",
            })
            for val in ("indeed", "simplify", "wellfound"):
                assert val in _ALLOWED_PLATFORM_VALS, f"Unexpected platform value: {val}"
                row = conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "JOIN pg_type ON pg_enum.enumtypid = pg_type.oid "
                        "WHERE pg_type.typname = 'platform' AND enumlabel = :val"
                    ),
                    {"val": val},
                ).fetchone()
                if row:
                    print(f"  platform enum       : '{val}' already present")
                else:
                    print(f"  platform enum       : '{val}' MISSING — will add")
    except Exception as exc:
        print(f"  pre-check failed: {exc}")

    print()

    # Run the migrations
    _apply_migrations()

    print()
    print("✅  Migration complete.")
    print()

    # Confirm final state
    try:
        with engine.connect() as conn:
            col = conn.execute(text("""
                SELECT column_name, column_default, character_maximum_length
                FROM information_schema.columns
                WHERE table_name = 'jobs' AND column_name = 'status'
            """)).fetchone()
            if col:
                print(f"  jobs.status  →  VARCHAR({col[2]})  DEFAULT {col[1]}")

            enums = conn.execute(text("""
                SELECT enumlabel
                FROM pg_enum
                JOIN pg_type ON pg_enum.enumtypid = pg_type.oid
                WHERE pg_type.typname = 'platform'
                ORDER BY enumsortorder
            """)).fetchall()
            if enums:
                labels = ", ".join(r[0] for r in enums)
                print(f"  platform enum values → {labels}")
    except Exception as exc:
        print(f"  post-check failed: {exc}")


if __name__ == "__main__":
    main()
