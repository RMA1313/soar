from __future__ import annotations

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from soar_harvester.settings import get_settings


class Base(DeclarativeBase):
    pass


def make_engine(database_url: str | None = None) -> Engine:
    url = database_url or get_settings().database_url
    return create_engine(url, pool_pre_ping=True)


def make_session_factory(database_url: str | None = None) -> sessionmaker[Session]:
    return sessionmaker(
        bind=make_engine(database_url),
        class_=Session,
        expire_on_commit=False,
    )


def check_database(database_url: str | None = None) -> tuple[bool, str]:
    engine = make_engine(database_url)
    try:
        with engine.connect() as connection:
            version = connection.execute(text("SELECT version()")).scalar_one()
            postgis = connection.execute(
                text("SELECT postgis_full_version()")
            ).scalar_one()
        return True, f"{version} | {postgis}"
    finally:
        engine.dispose()
