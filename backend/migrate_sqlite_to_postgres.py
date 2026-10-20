"""Copy a PreQue SQLite database into Postgres (Neon, Cloud SQL, any Postgres).

    python migrate_sqlite_to_postgres.py  <sqlite file>  <postgres url>

Creates the tables if needed, copies every row, and resets the id sequences so new rows keep numbering.
Safe to re-run: with --replace it empties the destination tables first.
"""
import sys

from sqlalchemy import create_engine, select, text, String

from models.database import Base  # noqa: F401  (importing registers every model)


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    replace = "--replace" in sys.argv
    if len(args) != 2:
        print(__doc__)
        sys.exit(1)
    sqlite_path, pg_url = args
    if pg_url.startswith("postgres://"):
        pg_url = "postgresql+psycopg2://" + pg_url[len("postgres://"):]
    elif pg_url.startswith("postgresql://"):
        pg_url = "postgresql+psycopg2://" + pg_url[len("postgresql://"):]

    src = create_engine(f"sqlite:///{sqlite_path}")
    dst = create_engine(pg_url, pool_pre_ping=True)
    Base.metadata.create_all(dst)

    with src.connect() as sc, dst.begin() as dc:
        if replace:
            for t in reversed(Base.metadata.sorted_tables):
                dc.execute(t.delete())
        existing = {t.name for t in Base.metadata.sorted_tables if dc.execute(select(t).limit(1)).first()}
        total = 0
        for t in Base.metadata.sorted_tables:
            if t.name in existing and not replace:
                print(f"  skip {t.name} (destination already has rows; use --replace to overwrite)")
                continue
            try:
                rows = [dict(r._mapping) for r in sc.execute(select(t))]
            except Exception as e:  # table absent in an older SQLite file
                print(f"  skip {t.name}: {str(e)[:80]}")
                continue
            clipped = 0
            for r in rows:
                for col in t.columns:
                    v = r.get(col.name)
                    if isinstance(col.type, String) and col.type.length and isinstance(v, str) and len(v) > col.type.length:
                        r[col.name] = v[:col.type.length]   # SQLite never enforced lengths; Postgres does
                        clipped += 1
            for i in range(0, len(rows), 500):
                dc.execute(t.insert(), rows[i:i + 500])
            total += len(rows)
            print(f"  {t.name}: {len(rows)} rows" + (f" ({clipped} long values shortened)" if clipped else ""))
        # keep auto-numbering going after the explicit ids that were copied in
        for t in Base.metadata.sorted_tables:
            if "id" in t.columns and t.columns["id"].primary_key:
                dc.execute(text(
                    f"SELECT setval(pg_get_serial_sequence('{t.name}', 'id'), COALESCE((SELECT MAX(id) FROM {t.name}), 1), "
                    f"(SELECT COUNT(*) > 0 FROM {t.name}))"))
    print(f"done: {total} rows copied")


if __name__ == "__main__":
    main()
