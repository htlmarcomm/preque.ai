"""Additive schema patch: create_all() creates missing TABLES but not new COLUMNS on a table that already exists.
Every statement is tried on its own and a "column already exists" failure is ignored, so this is safe on every start."""
from sqlalchemy import text

# (table, column, type)
ADDED_COLUMNS = [
    ("project_references", "area_sqft_numeric", "FLOAT"),
    ("project_references", "project_value_cr", "FLOAT"),
    ("project_references", "third_party", "VARCHAR(200)"),
    ("project_references", "notes", "TEXT"),
    ("filled_forms", "row_inserts", "JSON"),
    ("filled_forms", "contact_scope", "VARCHAR(20)"),
    ("users", "role", "VARCHAR(20)"),
    ("unified_projects", "capacity", "VARCHAR(100)"),
    ("unified_projects", "project_type", "VARCHAR(100)"),
    ("unified_projects", "remarks", "VARCHAR(100)"),
    ("unified_projects", "register_name", "VARCHAR(400)"),
]


def add_missing_columns(engine, is_sqlite: bool):
    # SQLite has no "ADD COLUMN IF NOT EXISTS"; Postgres has it, and aborts the whole transaction on a failed
    # statement, so each statement is committed (or rolled back) on its own.
    with engine.connect() as conn:
        for table, col, typ in ADDED_COLUMNS:
            try:
                if is_sqlite:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {typ}"))
                else:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {typ}"))
                conn.commit()
            except Exception:
                conn.rollback()
