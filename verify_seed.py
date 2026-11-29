import asyncio
from sqlalchemy import text

from app.core.database import Base, engine
import app.models.domain  # noqa: F401  registers all tables on Base.metadata


async def main():
    async with engine.connect() as conn:
        print("\nTable row counts:\n")
        for table in Base.metadata.sorted_tables:
            result = await conn.execute(text(f'SELECT COUNT(*) FROM "{table.name}"'))
            count = result.scalar()
            print(f"  {table.name:<25} {count}")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())