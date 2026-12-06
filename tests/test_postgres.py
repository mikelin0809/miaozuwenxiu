"""Cloud storage contract and optional isolated PostgreSQL integration."""
import base64
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
import unittest
import uuid

from database import RecordError, RecordStore
from test_records import FIELDS, image_url


class MemoryMedia:
    def __init__(self):
        self.stages = {}
        self.published = {}

    def read_stage(self, actor, ticket):
        try:
            return self.stages[actor, ticket]
        except KeyError:
            raise RecordError(404, "找不到上传文件。")

    def discard_stage(self, actor, ticket):
        self.stages.pop((actor, ticket), None)

    def publish(self, media):
        if media is not None:
            self.published[media.digest] = media.data

    def signed_url(self, digest):
        return "https://storage.example/" + digest


class CloudContractTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def test_staged_original_retry_after_cleanup_and_number_reuse(self):
        media = MemoryMedia()
        store = RecordStore(self.folder, media_backend=media)
        media.stages["甲", "ticket"] = base64.b64decode(image_url().split(",")[1]), "image/png"
        payload = {"record": FIELDS, "uploadId": "ticket"}
        created = store.create(payload, "甲", "key")["record"]
        self.assertEqual(created["originalWidth"], 600)
        self.assertFalse(media.stages)
        self.assertTrue(store.media(created["id"], "image")[0].startswith("https://"))
        self.assertEqual(store.create(payload, "甲", "key"), {"record": created, "skipped": True})
        with self.assertRaises(RecordError) as caught:
            store.create(dict(payload, record=dict(FIELDS, name="变更")), "甲", "key")
        self.assertEqual(caught.exception.status, 409)
        store.delete(created["id"], created["version"], "甲")
        store.create({"record": FIELDS}, "甲")
        with self.assertRaises(RecordError) as caught:
            store.create(payload, "甲", "key")
        self.assertEqual(caught.exception.status, 409)

    def test_staged_legacy_thumbnail_is_never_an_original(self):
        media = MemoryMedia()
        store = RecordStore(self.folder, media_backend=media)
        media.stages["甲", "ticket"] = base64.b64decode(image_url().split(",")[1]), "image/png"
        payload = {"record": dict(FIELDS, id="MI-GE-153"), "thumbUploadId": "ticket"}
        result = store.create(payload, "甲", importing=True)
        self.assertIsNone(result["record"]["imageUrl"])
        self.assertEqual(result["record"]["imageKind"], "thumbnail-only")
        self.assertTrue(store.create(payload, "甲", importing=True)["skipped"])
        self.assertFalse(media.stages)

    def test_keyset_pagination_survives_deleting_the_cursor(self):
        store = RecordStore(self.folder)
        rows = [store.create({"record": FIELDS}, "甲")["record"] for _ in range(3)]
        first = store.page(2)
        self.assertEqual([r["id"] for r in first["records"]], ["MI-GE-001", "MI-GE-002"])
        self.assertEqual(first["nextCursor"], "MI-GE-002")
        store.delete(first["nextCursor"], 1, "甲")
        self.assertEqual(store.page(2, first["nextCursor"]), {"records": rows[2:], "nextCursor": None})

    def test_cloud_store_construction_needs_no_network(self):
        from pg_backend import cloud_stores

        records, accounts = cloud_stores("postgresql://unused.invalid/workbench", MemoryMedia())
        self.assertIsNone(accounts.user(None))
        with self.assertRaises(RecordError) as caught:
            records.create({"record": {}}, "甲")
        self.assertEqual(caught.exception.status, 422)

    def test_pooler_url_keeps_libpq_options_and_encoded_credentials(self):
        from pg_backend import native_dsn

        dsn = "postgresql://member:p%40ss@db.invalid:6543/app?supa=base-pooler.x&pgbouncer=true&sslmode=require&connection_limit=1"
        self.assertEqual(native_dsn(dsn), "postgresql://member:p%40ss@db.invalid:6543/app?sslmode=require")
        self.assertEqual(native_dsn("host=localhost dbname=test"), "host=localhost dbname=test")


@unittest.skipUnless(os.getenv("PATTERN_TEST_DATABASE_URL"), "requires a PostgreSQL role with CREATEDB")
class PostgreSQLTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo
        from pg_backend import cloud_stores

        admin = psycopg.connect(os.environ["PATTERN_TEST_DATABASE_URL"], autocommit=True)
        cls.addClassCleanup(admin.close)
        name = "test_workbench_" + uuid.uuid4().hex
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        cls.addClassCleanup(admin.execute, sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
        cls.dsn = make_conninfo(os.environ["PATTERN_TEST_DATABASE_URL"], dbname=name)
        cls.instances = [cloud_stores(cls.dsn, MemoryMedia()) for _ in range(2)]

    def test_cross_instance_sessions_and_revocation(self):
        (_, first), (_, second) = self.instances
        first.set_user("管理员", "test-password-1234", "admin")
        token = second.login("管理员", "test-password-1234")
        self.assertEqual(first.user(token), {"username": "管理员", "role": "admin"})
        second.logout(token)
        self.assertIsNone(first.user(token))

    def test_cross_instance_number_versions_and_idempotency(self):
        stores = [records for records, _ in self.instances]
        def create(i):
            return stores[i % 2].create({"record": FIELDS}, "甲", "key-" + str(i))["record"]
        with ThreadPoolExecutor(max_workers=6) as pool:
            records = list(pool.map(create, range(8)))
        self.assertEqual({r["id"] for r in records}, {f"MI-GE-{i:03}" for i in range(1, 9)})
        self.assertEqual(stores[1].create({"record": FIELDS}, "甲", "key-0")["record"], records[0])
        first = stores[0].get("MI-GE-001")
        self.assertGreater(first["createdAt"], 2**31)
        stores[1].delete(first["id"], 1, "甲")
        next_record = stores[0].create({"record": FIELDS}, "乙")["record"]
        self.assertEqual((next_record["id"], next_record["version"]), ("MI-GE-001", 3))
        with self.assertRaises(RecordError):
            stores[1].update(next_record["id"], {"name": "旧页面"}, 1, "甲")

    def test_shared_vision_quota(self):
        first, second = [records for records, _ in self.instances]
        with ThreadPoolExecutor(max_workers=5) as pool:
            admitted = list(pool.map(lambda i: (first, second)[i % 2].admit_vision("甲"), range(22)))
        self.assertEqual(sum(admitted), 20)
        self.assertTrue(second.admit_vision("乙"))

    def test_tables_are_private(self):
        import psycopg
        records = self.instances[0][0]
        records.check_ready()
        with psycopg.connect(self.dsn) as db:
            self.assertIsNone(db.execute("SELECT to_regclass('public.records')").fetchone()[0])
            owner, acl = db.execute("""SELECT nspowner, nspacl FROM pg_namespace
                                      WHERE nspname='pattern_workbench'""").fetchone()
            public_usage = db.execute("""SELECT EXISTS(SELECT 1 FROM aclexplode(%s::aclitem[])
                                       WHERE grantee=0 AND privilege_type='USAGE')""", (acl,)).fetchone()[0]
            self.assertFalse(public_usage)
