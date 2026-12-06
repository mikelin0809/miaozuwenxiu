"""PostgreSQL storage for independent workbench instances behind a transaction pooler."""
from contextlib import contextmanager
from threading import Lock
from urllib.parse import unquote, urlsplit, urlunsplit

from accounts import ACCOUNT_SCHEMA, Accounts
from database import SCHEMA, RecordError, RecordStore


# Two-key transaction locks in this application's namespace.
LOCK_NAMESPACE = 0x50575442
MIGRATION_LOCK, CATALOGUE_LOCK, ACCOUNTS_LOCK, VISION_LOCK = range(4)

SEARCH_PATH = "SET LOCAL search_path TO pattern_workbench, pg_catalog, pg_temp"


def native_dsn(dsn):
    """Integration-provided Prisma URLs sometimes carry options unknown to libpq."""
    if not dsn.startswith(("postgres://", "postgresql://")):
        return dsn
    uri = urlsplit(dsn)
    query = "&".join(part for part in uri.query.split("&")
                     if unquote(part.partition("=")[0]) not in {"pgbouncer", "connection_limit", "supa"})
    return urlunsplit(uri._replace(query=query))


def initial_migration():
    """These same statements can be installed by CLI or by the hosting control plane."""
    return (
        "CREATE SCHEMA IF NOT EXISTS pattern_workbench",
        *SCHEMA,
        """DO $migration$
        DECLARE versions integer[];
        BEGIN
            SELECT array_agg(version ORDER BY version) INTO versions FROM record_schema;
            IF versions IS NULL THEN
                INSERT INTO record_schema VALUES(2);
            ELSIF versions = ARRAY[1] THEN
                ALTER TABLE record_requests ADD COLUMN created_version INTEGER NOT NULL DEFAULT 1;
                DROP TABLE IF EXISTS record_sequences;
                UPDATE record_schema SET version=2 WHERE version=1;
            ELSIF versions <> ARRAY[2] THEN
                RAISE EXCEPTION 'Unsupported record schema version %', versions;
            END IF;
        END
        $migration$""",
        *(s.replace(" BLOB ", " BYTEA ") for s in ACCOUNT_SCHEMA),
        "CREATE TABLE IF NOT EXISTS vision_requests(actor TEXT NOT NULL, at TIMESTAMPTZ NOT NULL)",
        "CREATE TABLE IF NOT EXISTS cloud_schema(version INTEGER PRIMARY KEY CHECK(version = 1))",
        "INSERT INTO cloud_schema VALUES(1) ON CONFLICT(version) DO NOTHING",
        "REVOKE ALL ON SCHEMA pattern_workbench FROM PUBLIC",
        "REVOKE ALL ON ALL TABLES IN SCHEMA pattern_workbench FROM PUBLIC",
        """DO $privileges$
        DECLARE api_role text;
        BEGIN
            FOR api_role IN SELECT rolname FROM pg_catalog.pg_roles WHERE rolname IN ('anon','authenticated')
            LOOP
                EXECUTE format('REVOKE ALL ON SCHEMA pattern_workbench FROM %I', api_role);
                EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA pattern_workbench FROM %I', api_role);
            END LOOP;
        END
        $privileges$""",
    )


class QueryConnection:
    """The shared stores use bound qmark parameters in fixed, application-owned SQL."""

    def __init__(self, connection):
        self.connection = connection

    def execute(self, statement, parameters=None):
        return self.connection.execute(statement.replace("?", "%s"), parameters)


class PostgresDatabase:
    def __init__(self, dsn):
        self._dsn = native_dsn(dsn)
        self._initialized = False
        self._init_lock = Lock()

    @contextmanager
    def _session(self, *, mappings, lock=None):
        import psycopg
        from psycopg.rows import dict_row, tuple_row

        try:
            with psycopg.connect(self._dsn, connect_timeout=10, prepare_threshold=None,
                                 row_factory=dict_row if mappings else tuple_row) as conn:
                db = QueryConnection(conn)
                db.execute(SEARCH_PATH)
                db.execute("SET LOCAL lock_timeout TO '15s'")
                if lock is not None:
                    db.execute("SELECT pg_advisory_xact_lock(?::integer, ?::integer)", (LOCK_NAMESPACE, lock))
                yield db
        except psycopg.OperationalError:
            raise RecordError(503, "暂时无法连接云数据库或数据库正忙，请稍后重试。") from None

    def initialize(self):
        if self._initialized:
            return
        with self._init_lock:
            if self._initialized:
                return
            with self._session(mappings=True, lock=MIGRATION_LOCK) as db:
                exists = db.execute("SELECT to_regclass('pattern_workbench.cloud_schema') AS name").fetchone()["name"]
                if exists:
                    versions = [r["version"] for r in db.execute("SELECT version FROM cloud_schema")]
                    if versions != [1]:
                        raise RuntimeError(f"不支持的云数据库版本 {versions}")
                else:
                    for statement in initial_migration():
                        db.execute(statement)
            self._initialized = True

    def session(self, *, mappings, lock=None):
        self.initialize()
        return self._session(mappings=mappings, lock=lock)


class PostgresRecords(RecordStore):
    def __init__(self, database, media):
        self.database = database
        self.media_backend = media

    def reading(self):
        return self.database.session(mappings=True)

    def transaction(self):
        return self.database.session(mappings=True, lock=CATALOGUE_LOCK)

    def check_ready(self):
        with self.reading() as db:
            db.execute("SELECT version FROM record_schema").fetchone()

    def admit_vision(self, actor):
        with self.database.session(mappings=True, lock=VISION_LOCK) as db:
            db.execute("DELETE FROM vision_requests WHERE at <= statement_timestamp() - INTERVAL '1 hour'")
            usage = db.execute("""SELECT count(*) AS total, count(*) FILTER (WHERE actor=?
                               AND at > statement_timestamp() - INTERVAL '1 minute') AS recent
                               FROM vision_requests""", (actor,)).fetchone()
            if usage["total"] >= 120 or usage["recent"] >= 20:
                return False
            db.execute("INSERT INTO vision_requests(actor,at) VALUES(?,statement_timestamp())", (actor,))
            return True


class PostgresAccounts(Accounts):
    def __init__(self, database):
        self.database = database

    def reading(self):
        return self.database.session(mappings=False)

    def transaction(self):
        return self.database.session(mappings=False, lock=ACCOUNTS_LOCK)


def cloud_stores(dsn, media):
    """Migrations and network access are deferred until the first database operation."""
    if media is None:
        raise ValueError("云端登记必须配置私有图片存储。")
    database = PostgresDatabase(dsn)
    return PostgresRecords(database, media), PostgresAccounts(database)


if __name__ == "__main__":
    # Migration tools submit this SQL as one transaction.
    statements = (SEARCH_PATH, f"SELECT pg_advisory_xact_lock({LOCK_NAMESPACE}, {MIGRATION_LOCK})",
                  *initial_migration())
    print(";\n".join(statements) + ";")
