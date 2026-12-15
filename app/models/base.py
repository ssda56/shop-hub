"""SQLAlchemy 2.0 DeclarativeBase and MySQL/SQLite compatible types."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import BigInteger, Integer
from sqlalchemy.orm import DeclarativeBase

MYSQL_TZ = timezone(timedelta(hours=8))

# On MySQL this maps to BIGINT; on SQLite autoincrement PKs must be INTEGER.
AutoBigInt = BigInteger().with_variant(Integer, "sqlite")


def now_mysql_naive() -> datetime:
    """Return current UTC+08:00 wall-clock time as naive datetime matching MySQL session TZ."""
    return datetime.now(tz=MYSQL_TZ).replace(tzinfo=None)


class Base(DeclarativeBase):
    """Shared SQLAlchemy ORM base for `shop_db`."""
