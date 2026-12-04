"""Record storage regressions. All writes stay in temporary directories."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from pathlib import Path
import sqlite3
import tempfile
import unittest

from PIL import Image

from database import RecordStore, RecordError


FIELDS = {"name": "菱形纹", "ethnicity": "苗", "category": "几何", "source": "团队自行拍摄"}


def image_url(color="red"):
    stream = BytesIO()
    Image.new("RGB", (600, 60), color).save(stream, format="PNG")
    return "data:image/png;base64," + base64.b64encode(stream.getvalue()).decode()


class RecordStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.store = RecordStore(self.directory)

    def create(self, **kwargs):
        return self.store.create({"record": FIELDS, **kwargs}, "甲")["record"]

    def test_concurrent_allocator_survives_deletion_and_restart(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            rows = list(pool.map(lambda _: self.create(), range(16)))
        self.assertEqual({row["id"] for row in rows}, {f"MI-GE-{i:03}" for i in range(1, 17)})
        for suffix in ("001", "004", "016"):
            self.store.delete("MI-GE-" + suffix, 1, "甲")
        self.store = RecordStore(self.directory)
        with ThreadPoolExecutor(max_workers=3) as pool:
            replacements = list(pool.map(lambda _: self.create(), range(3)))
        self.assertEqual({r["id"] for r in replacements}, {"MI-GE-001", "MI-GE-004", "MI-GE-016"})
        self.assertEqual(self.create()["id"], "MI-GE-017")

    def test_retry_and_content_collision_are_different(self):
        payload = {"record": FIELDS, "image": image_url()}
        r = self.store.create(payload, "甲", "client-key")["record"]
        self.assertEqual(self.store.create(payload, "甲", "client-key")["record"], r)
        for changed, key in [(dict(payload, record=dict(FIELDS, name="别名")), "client-key"), (payload, "another")]:
            with self.assertRaises(RecordError) as caught:
                self.store.create(changed, "甲", key)
            self.assertEqual(caught.exception.status, 409)
        self.assertEqual(len(self.store.list_records()), 1)

    def test_original_bytes_dimensions_and_generated_thumbnail(self):
        original = image_url()
        r = self.create(image=original)
        path, mime = self.store.media(r["id"], "image")
        self.assertTrue(path.is_relative_to(self.directory / "uploads"))
        self.assertEqual(mime, "image/png")
        self.assertEqual(path.read_bytes(), base64.b64decode(original.split(",")[1]))
        self.assertEqual((r["originalWidth"], r["originalHeight"]), (600, 60))
        thumb, mime = self.store.media(r["id"], "thumb")
        with Image.open(thumb) as img:
            self.assertEqual(img.size, (320, 32))
        self.assertEqual(mime, "image/jpeg")
        self.store.delete(r["id"], 1, "甲")
        self.assertTrue(path.exists())
        with self.assertRaises(RecordError):
            self.store.media(r["id"], "image")

    def test_import_preserves_id_times_models_review_and_thumbnail_only(self):
        fields = dict(FIELDS, id="MI-GE-125", createdAt=1000, updatedAt=2000, mode="demo",
                      ai={"model": "旧模型", "confidence": 65, "ms": 234}, review={"judgement": "partial"})
        payload = {"record": fields, "thumb": image_url()}
        first = self.store.create(payload, "迁移员", importing=True)
        r = first["record"]
        self.assertFalse(first["skipped"])
        self.assertEqual((r["id"], r["createdAt"], r["updatedAt"]), ("MI-GE-125", 1000, 2000))
        self.assertEqual((r["ai"], r["review"]), (fields["ai"], fields["review"]))
        self.assertIsNone(r["imageUrl"])
        self.assertEqual(r["imageKind"], "thumbnail-only")
        self.assertTrue(r["thumbUrl"])
        self.assertTrue(self.store.create(payload, "迁移员", importing=True)["skipped"])
        with self.assertRaises(RecordError) as caught:
            self.store.create(dict(payload, record=dict(fields, name="编号冲突")), "迁移员", importing=True)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.create()["id"], "MI-GE-001")

    def test_old_version_and_old_upload_retry_cannot_target_replacement(self):
        payload = {"record": FIELDS, "image": image_url()}
        first = self.store.create(payload, "甲", "old-key")["record"]
        self.store.delete(first["id"], first["version"], "甲")
        new_payload = dict(payload, image=image_url("blue"))
        new = self.store.create(new_payload, "甲", "new-key")["record"]
        self.assertEqual(new["id"], first["id"])
        self.assertGreater(new["version"], first["version"] + 1)
        with self.assertRaises(RecordError):
            self.store.create(payload, "甲", "old-key")
        with self.assertRaises(RecordError):
            self.store.update(first["id"], {"name": "旧页面"}, first["version"], "乙")
        with self.assertRaises(RecordError):
            self.store.delete(first["id"], first["version"], "甲")
        self.assertEqual(self.store.create(new_payload, "甲", "new-key")["record"], new)
        self.assertEqual(self.store.get(new["id"]), new)

    def test_upgrade_reuses_a_previously_deleted_id_and_preserves_its_history(self):
        payload = {"record": FIELDS}
        old = self.store.create(payload, "甲", "before-upgrade")["record"]
        kept = self.create()
        self.store.delete(old["id"], old["version"], "甲")
        with closing(self.store.connect()) as db, db:
            db.execute("ALTER TABLE record_requests DROP COLUMN created_version")
            db.execute("CREATE TABLE record_sequences(prefix TEXT PRIMARY KEY, last INTEGER NOT NULL)")
            db.execute("INSERT INTO record_sequences VALUES('MI-GE', 2)")
            db.execute("UPDATE record_schema SET version=1")
        self.store = RecordStore(self.directory)
        new = self.create()
        self.assertEqual((new["id"], new["version"]), (old["id"], 3))
        self.assertEqual(self.store.get(kept["id"]), kept)
        with self.assertRaises(RecordError):
            self.store.create(payload, "甲", "before-upgrade")
        with closing(self.store.connect()) as db:
            self.assertEqual([r[0] for r in db.execute(
                "SELECT action FROM record_history WHERE record_id=? ORDER BY version", (old["id"],))],
                ["create", "delete", "create"])

    def test_edit_and_delete_require_current_version_and_keep_audit(self):
        r = self.create()
        with self.assertRaises(RecordError):
            self.store.update(r["id"], {"id": "MI-GE-999"}, 1, "乙")
        for v in (None, 4):
            with self.assertRaises(RecordError):
                self.store.update(r["id"], {"name": "错误修改"}, v, "乙")
        changed = self.store.update(r["id"], {"ethnicity": "瑶", "name": "新名称"}, 1, "乙")
        self.assertEqual((changed["id"], changed["version"], changed["updatedBy"]), (r["id"], 2, "乙"))
        self.assertEqual(changed["createdBy"], "甲")
        with self.assertRaises(RecordError):
            self.store.delete(r["id"], 1, "甲")
        self.store.delete(r["id"], 2, "甲")
        self.assertEqual(self.store.list_records(), [])
        with closing(sqlite3.connect(self.directory / "workbench.sqlite3")) as conn:
            self.assertEqual(conn.execute("select action from record_history order by rowid").fetchall(),
                             [("create",), ("update",), ("delete",)])

    def test_review_authorization_and_attribution_survive_edits_and_import(self):
        row = self.store.create({"record": dict(FIELDS, uploader="冒名")}, "甲")["record"]
        self.assertEqual((row.get("uploader"), row.get("authorizationStatus"), row.get("reviewStatus")),
                         ("甲", "待核实", "待复核"))
        changed = self.store.update(row["id"], {"features": "双层菱形", "copyright": "受访者保留权利",
                                                 "authorizationStatus": "已授权",
                                                 "reviewStatus": "已复核"}, 1, "乙")
        self.assertEqual((changed["features"], changed["authorizationStatus"], changed["reviewStatus"]),
                         ("双层菱形", "已授权", "已复核"))
        self.assertEqual(changed["copyright"], "受访者保留权利")
        legacy = self.store.create({"record": dict(FIELDS, id="MI-GE-003", uploader="旧上传者")}, "甲",
                                   importing=True)["record"]
        self.assertEqual((legacy["uploader"], legacy["createdBy"]), ("旧上传者", "甲"))

    def test_pending_classification_and_mode_consistency(self):
        raw = dict(FIELDS, ethnicity="待确认", category="待确认", mode="api",
                   ai={"mode": "api", "confidence": 0})
        row = self.store.create({"record": raw}, "甲")["record"]
        self.assertEqual(row["id"], "OT-OT-001")
        demo = self.store.create({"record": dict(raw, mode="demo", ai={"mode": "demo"})}, "甲")["record"]
        self.assertEqual((demo["mode"], demo["ai"]["mode"]), ("demo", "demo"))
        for invalid in [dict(raw, mode="manual"), dict(raw, ai=None), dict(raw, ai={"mode": "demo"}),
                        dict(raw, mode="demo", ai={"confidence": 40})]:
            with self.assertRaises(RecordError):
                self.store.create({"record": invalid}, "甲")

    def test_reimport_of_own_json_backup_matches_current_record(self):
        row = self.create(image=image_url())
        thumb, mime = self.store.media(row["id"], "thumb")
        url = "data:" + mime + ";base64," + base64.b64encode(thumb.read_bytes()).decode()
        result = self.store.create({"record": row, "thumb": url}, "乙", importing=True)
        self.assertTrue(result["skipped"])
        self.assertEqual(result["record"]["imageUrl"], row["imageUrl"])

    def test_rejects_invalid_data_without_partial_record_or_number_gap(self):
        for payload in [
            {"record": dict(FIELDS, source="")},
            {"record": dict(FIELDS, ethnicity="不属于登记选项")},
            {"record": dict(FIELDS, id="MI-GE-023")},
            {"record": dict(FIELDS, ai={"confidence": "<img src=x>"})},
            {"record": FIELDS, "image": "https://example.invalid/photo.jpg"},
            {"record": FIELDS, "image": "data:image/png;base64,ZmFrZQ=="},
            {"record": FIELDS, "image": image_url().replace("image/png", "image/jpeg")},
        ]:
            with self.subTest(payload=str(payload)[:100]), self.assertRaises(RecordError):
                self.store.create(payload, "甲")
        self.assertEqual(self.create()["id"], "MI-GE-001")
