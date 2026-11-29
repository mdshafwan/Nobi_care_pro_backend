import asyncio
from sqlalchemy import text
from app.core.database import AsyncSessionLocal


async def main():
    async with AsyncSessionLocal() as db:
        tables = [r[0] for r in (await db.execute(text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' ORDER BY table_name"
        ))).fetchall()]

        print("TABLES:", tables)

        print("\n=== row counts ===")
        for name in tables:
            n = (await db.execute(text(f'SELECT COUNT(*) FROM "{name}"'))).scalar()
            print(f"{name}: {n} row(s)")

        print("\n=== opd_queue ===")
        res = await db.execute(text(
            "SELECT token_number, patient_name, mrn, status "
            "FROM opd_queue ORDER BY token_number"
        ))
        for r in res.fetchall():
            print(tuple(r))

        if "patients" in tables:
            print("\n=== patients ===")
            res = await db.execute(text('SELECT * FROM "patients"'))
            print(list(res.keys()))
            for r in res.fetchall():
                print(tuple(r))


asyncio.run(main())