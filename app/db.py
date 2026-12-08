from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings


class Base(DeclarativeBase):
    pass


# A connection that cannot be established must fail instead of hanging. The
# scheduled quote opens one connection; without this a database that is down
# (or a port that silently drops packets) blocks the run until the workflow
# timeout, which looks identical to a slow send and delivers nothing.
_connect_args = (
    {"connect_timeout": 10}
    if settings.database_url.startswith(("postgresql", "postgres"))
    else {}
)
engine = create_engine(
    settings.database_url, pool_pre_ping=True, connect_args=_connect_args
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        # Always return the connection to the pool in a clean state. A request
        # that raised before commit would otherwise leave the pooled connection
        # in an aborted transaction and poison the next request.
        db.rollback()
        db.close()
