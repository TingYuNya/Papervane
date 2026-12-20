from collections.abc import Generator

from fastapi import Request
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker


class Database:
    def __init__(self, database_url: str) -> None:
        is_sqlite = database_url.startswith("sqlite")
        connect_args: dict[str, object] = {"check_same_thread": False, "timeout": 5} if is_sqlite else {}
        engine_kwargs: dict[str, object] = {
            "pool_pre_ping": True,
            "connect_args": connect_args,
            "hide_parameters": True,
        }
        if not is_sqlite:
            engine_kwargs.update(pool_size=10, max_overflow=20, pool_recycle=1800, pool_timeout=10)
        if database_url.startswith(("postgresql:", "postgresql+psycopg:", "postgresql+psycopg2:")):
            # Keep the deployment's own options. Bound lock contention, network
            # failure and stalled queries on application connections, not DDL.
            query = make_url(database_url).query
            if "connect_timeout" not in query:
                connect_args["connect_timeout"] = 8
            options = query.get("options", "")
            if isinstance(options, str):
                defaults = " ".join(
                    f"-c {name}={value}" for name, value in (
                        ("statement_timeout", 30000),
                        ("lock_timeout", 5000),
                        ("idle_in_transaction_session_timeout", 60000),
                    ) if name not in options
                )
                connect_args["options"] = f"{defaults} {options}".strip()
        self.engine: Engine = create_engine(database_url, **engine_kwargs)
        if database_url.startswith("sqlite"):
            @event.listens_for(self.engine, "connect")
            def enable_foreign_keys(connection, _):
                connection.execute("PRAGMA foreign_keys=ON")
        self.session_factory = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)

    def check_connection(self) -> None:
        with self.engine.connect() as connection:
            connection.execute(text("SELECT 1"))

    def dispose(self) -> None:
        self.engine.dispose()


def get_db(request: Request) -> Generator[Session, None, None]:
    database: Database = request.app.state.database
    with database.session_factory() as session:
        yield session
