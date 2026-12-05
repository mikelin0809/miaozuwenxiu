"""Shared catalogue and its authenticated media routes.

Transactions serialize number allocation, versions and audit entries. Files
are immutable once published. An interrupted transaction may leave an unreferenced
file in uploads, but a committed record never points to a partially written file.
"""
import base64
import binascii
from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
import warnings

from PIL import Image, ImageOps, UnidentifiedImageError


ETHNICITIES = {"苗": "MI", "瑶": "YA", "彝": "YI", "土家": "TJ", "其他": "OT", "待确认": "OT"}
CATEGORIES = {"花卉": "FL", "几何": "GE", "动物": "AN", "人物": "RX", "其他": "OT", "待确认": "OT"}
SOURCES = {"博物馆数字藏品", "非遗数据库公开图片", "受访者授权提供", "团队自行拍摄", "其他"}
RECORD_ID = re.compile(r"(MI|YA|YI|TJ|OT)-(FL|GE|AN|RX|OT)-([0-9]{3,15})")
MIMES = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp",
         "GIF": "image/gif", "TIFF": "image/tiff", "BMP": "image/bmp", "AVIF": "image/avif"}
MAX_BYTES = 30 * 1024 * 1024
TEXT_FIELDS = {"name": 240, "provider": 1024, "note": 8192, "fileName": 512, "features": 8192,
               "copyright": 2048}
EDITABLE = {"name", "source", "ethnicity", "category", "provider", "note", "review",
            "features", "copyright", "authorizationStatus", "reviewStatus"}


class RecordError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def compact(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def text_field(value, limit, label):
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise RecordError(422, f"{label} 必须是最多 {limit} 个字符的文本。")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise RecordError(422, f"{label} 字符编码无效。") from exc
    return value.strip()


def number(value, label, maximum=2**53-1):
    if type(value) is not int or not 0 <= value <= maximum:
        raise RecordError(422, f"{label} 超出范围或不是整数。")
    return value


def json_object(value, label, limit):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise RecordError(422, f"{label} 格式错误。")
    try:
        serialized = compact(value)
        if len(serialized.encode("utf-8")) > limit:
            raise RecordError(422, f"{label} 内容过长。")
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise RecordError(422, f"{label} 格式错误。") from exc
    return value


def fields_from(raw):
    if not isinstance(raw, dict):
        raise RecordError(422, "缺少 record 登记对象。")
    fields = {k: text_field(raw.get(k, ""), lim, k) for k, lim in TEXT_FIELDS.items()}
    if not fields["name"]:
        raise RecordError(422, "请填写纹样名称。")
    for field, options, default in [
        ("ethnicity", ETHNICITIES, ""), ("category", CATEGORIES, ""), ("source", SOURCES, ""),
        ("mode", {"manual", "demo", "api"}, "manual"),
        ("authorizationStatus", {"待核实", "已授权", "公开许可", "未授权"}, "待核实"),
        ("reviewStatus", {"待复核", "已复核", "需补充"}, "待复核")
    ]:
        value = raw.get(field, default)
        if not isinstance(value, str) or value not in options:
            raise RecordError(422, f"{field} 不在可选范围内。")
        fields[field] = value
    for field in ("width", "height", "originalWidth", "originalHeight", "fileSize"):
        fields[field] = number(raw.get(field, 0), field)
    ai = json_object(raw.get("ai"), "AI 结果", 32768)
    if ai is not None:
        if "confidence" in ai:
            number(ai["confidence"], "置信度", 100)
        for key in ("at", "ms"):
            if key in ai:
                number(ai[key], key)
        for key in ("name", "ethnicity", "category", "features", "notes", "model", "provider", "requestedModel"):
            if key in ai:
                text_field(ai[key], 8192, key)
    fields["ai"] = ai
    if (ai is None) != (fields["mode"] == "manual"):
        raise RecordError(422, "登记模式与 AI 结果不符。")
    if ai is not None and ai.get("mode", fields["mode"]) != fields["mode"]:
        raise RecordError(422, "识别结果的模式与登记模式不符。")
    review = json_object(raw.get("review"), "人工复核", 16384)
    if review is not None:
        for key in ("judgement", "reason", "note"):
            if key in review:
                text_field(review[key], 8192, key)
        if review.get("judgement", "") not in {"", "correct", "partial", "wrong"}:
            raise RecordError(422, "人工判定选项无效。")
    fields["review"] = review
    return fields


@dataclass
class Media:
    data: bytes
    mime: str
    width: int
    height: int
    digest: str

    @classmethod
    def make(cls, data, mime, size):
        return cls(data, mime, *size, hashlib.sha256(data).hexdigest())


def decode_image(value, thumbnail_only=False):
    """Decode a data URL once. A legacy thumbnail can never become an original."""
    if value in (None, ""):
        return None, None
    if not isinstance(value, str) or len(value) > MAX_BYTES * 4 // 3 + 100:
        raise RecordError(413, "单张图片超过 30 MiB 或内容格式错误。")
    header, _, payload = value.partition(",")
    match = re.fullmatch(r"data:(image/[a-zA-Z0-9.+-]+);base64", header)
    if not match or not payload:
        raise RecordError(422, "图片须为内嵌的 base64 图片。")
    try:
        binary = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise RecordError(422, "图片的 base64 编码无效。") from exc
    return decode_image_bytes(binary, match[1].lower(), thumbnail_only)


def decode_image_bytes(binary, declared_mime, thumbnail_only=False):
    try:
        if len(binary) > MAX_BYTES:
            raise RecordError(413, "单张图片超过 30 MiB。")
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(binary)) as probe:
                mime = MIMES.get(probe.format)
                if not mime or mime != declared_mime:
                    raise RecordError(422, "图片类型与文件内容不一致，或格式不受支持。")
                if probe.width * probe.height > 40_000_000:
                    raise RecordError(413, "图片像素数超过 4000 万。")
                probe.verify()
            with Image.open(BytesIO(binary)) as source:
                source.load()
                original = Media.make(binary, mime, source.size)
                if thumbnail_only and max(source.size) <= 320 and not getattr(source, "is_animated", False):
                    return None, original
                shown = ImageOps.exif_transpose(source)
                shown.thumbnail((320, 320), Image.Resampling.LANCZOS)
                rgba = shown.convert("RGBA")
                flat = Image.new("RGB", rgba.size, "white")
                flat.paste(rgba, mask=rgba.getchannel("A"))
                output = BytesIO()
                flat.save(output, format="JPEG", quality=80)
                thumb = Media.make(output.getvalue(), "image/jpeg", flat.size)
    except (binascii.Error, UnidentifiedImageError, OSError, SyntaxError, ValueError,
            Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise RecordError(422, "图片内容损坏、过大或无法解码。") from exc
    return (None if thumbnail_only else original), thumb


SCHEMA = (
    "CREATE TABLE IF NOT EXISTS record_schema(version INTEGER PRIMARY KEY)",
    """CREATE TABLE IF NOT EXISTS records(
        id TEXT PRIMARY KEY, fields TEXT NOT NULL, version INTEGER NOT NULL,
        created_at BIGINT NOT NULL, updated_at BIGINT NOT NULL,
        created_by TEXT NOT NULL, updated_by TEXT NOT NULL,
        image_hash TEXT UNIQUE, image_mime TEXT, thumb_hash TEXT, thumb_mime TEXT,
        image_kind TEXT, import_hash TEXT)""",
    "CREATE INDEX IF NOT EXISTS records_created ON records(created_at DESC, id)",
    """CREATE TABLE IF NOT EXISTS record_history(
        record_id TEXT NOT NULL, version INTEGER NOT NULL, action TEXT NOT NULL,
        actor TEXT NOT NULL, at BIGINT NOT NULL, snapshot TEXT NOT NULL,
        PRIMARY KEY(record_id,version))""",
    """CREATE TABLE IF NOT EXISTS record_requests(
        actor TEXT NOT NULL, key TEXT NOT NULL, fingerprint TEXT NOT NULL,
        record_id TEXT NOT NULL, created_version INTEGER NOT NULL, PRIMARY KEY(actor,key))""",
    """CREATE TABLE IF NOT EXISTS upload_receipts(
        actor TEXT NOT NULL, ticket_hash TEXT NOT NULL, fingerprint TEXT NOT NULL,
        record_id TEXT NOT NULL, created_version INTEGER NOT NULL, PRIMARY KEY(actor,ticket_hash))""",
)


class RecordStore:
    def __init__(self, data_dir, media_backend=None):
        self.media_backend = media_backend
        self.directory = Path(data_dir).resolve()
        self.uploads = self.directory / "uploads"
        self.uploads.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "workbench.sqlite3"
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
        with self.transaction() as db:
            self.migrate(db)

    @staticmethod
    def migrate(db):
        db.execute(SCHEMA[0])
        versions = [r["version"] for r in db.execute("SELECT version FROM record_schema")]
        if versions not in ([], [1], [2]):
            raise RuntimeError(f"不支持的记录数据库版本 {versions}")
        for statement in SCHEMA[1:]:
            db.execute(statement)
        if versions == [1]:
            # Each identifier could only be created once in version 1.
            db.execute("ALTER TABLE record_requests ADD COLUMN created_version INTEGER NOT NULL DEFAULT 1")
            db.execute("DROP TABLE IF EXISTS record_sequences")
            db.execute("UPDATE record_schema SET version=2 WHERE version=1")
        elif not versions:
            db.execute("INSERT INTO record_schema VALUES(2)")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        return db

    def reading(self):
        return closing(self.connect())

    @contextmanager
    def transaction(self):
        try:
            with closing(self.connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                yield db
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise RecordError(503, "数据库正忙，请稍后重试。") from exc
            raise

    @staticmethod
    def row(db, identifier):
        row = db.execute("SELECT * FROM records WHERE id=?", (identifier,)).fetchone()
        if row is None:
            raise RecordError(404, "找不到该记录。")
        return row

    @staticmethod
    def serialize(row):
        base = "/api/records/" + row["id"]
        return dict(json.loads(row["fields"]), id=row["id"], version=row["version"],
                    createdAt=row["created_at"], updatedAt=row["updated_at"],
                    createdBy=row["created_by"], updatedBy=row["updated_by"],
                    imageUrl=base + "/image" if row["image_hash"] else None,
                    thumbUrl=base + "/thumb" if row["thumb_hash"] else None,
                    imageKind=row["image_kind"], imageMime=row["image_mime"], thumbMime=row["thumb_mime"])

    def list_records(self):
        with self.reading() as db:
            return [self.serialize(r) for r in db.execute("SELECT * FROM records ORDER BY created_at DESC,id")]

    def page(self, size, cursor=None):
        if type(size) is not int or not 1 <= size <= 20:
            raise RecordError(422, "每页记录数须为 1 至 20。")
        if cursor is not None and not RECORD_ID.fullmatch(cursor):
            raise RecordError(422, "分页编号无效。")
        with self.reading() as db:
            rows = db.execute("SELECT * FROM records WHERE id>? ORDER BY id LIMIT ?",
                              (cursor or "", size + 1)).fetchall()
        records = [self.serialize(r) for r in rows[:size]]
        return {"records": records, "nextCursor": records[-1]["id"] if len(rows) > size else None}

    def get(self, identifier):
        with self.reading() as db:
            return self.serialize(self.row(db, identifier))

    def publish(self, media):
        if media is None:
            return
        if self.media_backend is not None:
            self.media_backend.publish(media)
            return
        destination = self.uploads / media.digest
        if destination.exists():
            return
        with tempfile.NamedTemporaryFile(dir=self.uploads, prefix=".pending-", delete=False) as tmp:
            temporary = Path(tmp.name)
            try:
                tmp.write(media.data)
                tmp.flush()
                os.fsync(tmp.fileno())
            except BaseException:
                tmp.close()
                temporary.unlink(missing_ok=True)
                raise
        try:
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def audit(db, record, action, actor, at):
        db.execute("INSERT INTO record_history VALUES(?,?,?,?,?,?)",
                   (record["id"], record["version"], action, actor, at, compact(record)))

    def replay(self, db, prior):
        if db.execute("""SELECT 1 FROM record_history WHERE record_id=?
                        AND version>? AND action='delete' LIMIT 1""",
                      (prior["record_id"], prior["created_version"])).fetchone():
            raise RecordError(409, "原请求创建的记录已删除，请刷新登记表。")
        return {"record": self.serialize(self.row(db, prior["record_id"])), "skipped": True}

    def stage_result(self, db, receipt):
        actor, ticket_hash, fingerprint = receipt
        prior = db.execute("SELECT * FROM upload_receipts WHERE actor=? AND ticket_hash=?",
                           (actor, ticket_hash)).fetchone()
        if prior:
            if prior["fingerprint"] != fingerprint:
                raise RecordError(409, "该上传凭据已用于其他登记请求。")
            return self.replay(db, prior)

    def create(self, payload, actor, key=None, importing=False):
        staged = [name for name in ("uploadId", "thumbUploadId") if name in payload]
        if not staged:
            return self._create(payload, actor, key, importing)
        if (self.media_backend is None or len(staged) != 1 or payload.get("image") or payload.get("thumb")):
            raise RecordError(422, "请选择单一、受支持的图片上传方式。")
        stage_field = staged[0]
        ticket = payload[stage_field]
        if not isinstance(ticket, str) or not ticket.isascii() or not 1 <= len(ticket) <= 4096:
            raise RecordError(422, "上传凭据格式无效。")
        try:
            signature = compact([payload.get("record"), stage_field, key, importing]).encode()
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise RecordError(422, "登记内容格式错误。") from exc
        receipt = (actor, hashlib.sha256(ticket.encode()).hexdigest(), hashlib.sha256(signature).hexdigest())
        with self.reading() as db:
            prior = self.stage_result(db, receipt)
        if prior:
            self.media_backend.discard_stage(actor, ticket)
            return prior
        try:
            data, mime = self.media_backend.read_stage(actor, ticket)
        except RecordError:
            # A concurrent copy of this request may have committed and removed the object.
            with self.reading() as db:
                prior = self.stage_result(db, receipt)
            if prior:
                return prior
            raise
        try:
            images = decode_image_bytes(data, mime, thumbnail_only=stage_field == "thumbUploadId")
            result = self._create(payload, actor, key, importing, images, receipt)
        except RecordError as exc:
            if 400 <= exc.status < 500:
                self.media_backend.discard_stage(actor, ticket)
            raise
        self.media_backend.discard_stage(actor, ticket)
        return result

    def _create(self, payload, actor, key, importing, images=None, receipt=None):
        raw = payload.get("record")
        if importing and isinstance(raw, dict) and isinstance(raw.get("ai"), dict) and not raw.get("mode"):
            raw = {**raw, "mode": raw["ai"].get("mode") or "api"}
        fields = fields_from(raw)
        if fields["mode"] != "manual" and not importing and fields["ai"].get("mode") != fields["mode"]:
            raise RecordError(422, "AI 结果必须明确标注真实识别或演示模式。")
        historical_uploader = raw.get("uploader") or raw.get("createdBy")
        fields["uploader"] = text_field(historical_uploader, 256, "上传者") if importing and historical_uploader else actor
        if key is not None and (not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,128}", key)):
            raise RecordError(422, "请求重试标识无效。")
        target = raw.get("id")
        if importing:
            if not isinstance(target, str) or not RECORD_ID.fullmatch(target):
                raise RecordError(422, "备份编号格式无效。")
        elif target is not None:
            raise RecordError(422, "新记录由服务器分配编号。")
        if images is not None:
            image, thumb = images
        elif payload.get("image"):
            image, thumb = decode_image(payload["image"])
        else:
            image, thumb = decode_image(payload.get("thumb"), thumbnail_only=True)
        image_hash = image.digest if image else None
        thumb_hash = thumb.digest if thumb else None
        kind = ("thumbnail-only" if thumb else None)
        if image:
            kind = raw.get("imageKind") or "original"
            if kind not in ("original", "legacy-preview"):
                raise RecordError(422, "图片来源类型无效。")
            if kind == "original":
                fields.update(originalWidth=image.width, originalHeight=image.height, fileSize=len(image.data))
            fields["width"] = fields["width"] or image.width
            fields["height"] = fields["height"] or image.height
        created = raw.get("createdAt") if importing else None
        updated = raw.get("updatedAt") if importing else None
        if created is not None:
            number(created, "createdAt")
        if updated is not None:
            number(updated, "updatedAt")
        fingerprint_fields = dict(fields)
        if importing and not historical_uploader:
            fingerprint_fields.pop("uploader")
        fingerprint = hashlib.sha256(compact([fingerprint_fields, target, created, updated, image_hash,
                                              thumb_hash, kind, importing]).encode()).hexdigest()
        if self.media_backend is not None:
            # Publish immutable objects before taking the shared database write lock.
            self.publish(image)
            self.publish(thumb)
        with self.transaction() as db:
            if receipt:
                prior = self.stage_result(db, receipt)
                if prior:
                    return prior

            def finish(record, skipped):
                if receipt:
                    db.execute("""INSERT INTO upload_receipts(actor,ticket_hash,fingerprint,record_id,created_version)
                               VALUES(?,?,?,?,?)""", (*receipt, record["id"], record["version"]))
                return {"record": record, "skipped": skipped}

            if key:
                prior = db.execute("SELECT * FROM record_requests WHERE actor=? AND key=?", (actor, key)).fetchone()
                if prior:
                    if prior["fingerprint"] != fingerprint:
                        raise RecordError(409, "该重试标识已经用于不同的内容。")
                    return finish(self.replay(db, prior)["record"], True)
            if importing:
                prior = db.execute("SELECT * FROM records WHERE id=?", (target,)).fetchone()
                if prior:
                    matches_export = (
                        fields == json.loads(prior["fields"]) and created == prior["created_at"]
                        and updated == prior["updated_at"] and thumb_hash == prior["thumb_hash"]
                        and (not image or image_hash == prior["image_hash"])
                    )
                    if prior["import_hash"] == fingerprint or matches_export:
                        return finish(self.serialize(prior), True)
                    raise RecordError(409, f"编号 {target} 已存在且与本次导入不一致。")
            if image_hash:
                same = db.execute("SELECT id FROM records WHERE image_hash=?", (image_hash,)).fetchone()
                if same:
                    raise RecordError(409, f"这张图片已登记为 {same['id']}。")
            if not importing:
                prefix = ETHNICITIES[fields["ethnicity"]] + "-" + CATEGORIES[fields["category"]]
                occupied = {int(row["id"].rsplit("-", 1)[1]) for row in
                            db.execute("SELECT id FROM records WHERE id LIKE ?", (prefix + "-%",))}
                serial = 1
                while serial in occupied:
                    serial += 1
                target = f"{prefix}-{serial:03d}"
            version = db.execute("SELECT COALESCE(MAX(version),0)+1 AS next_version FROM record_history WHERE record_id=?",
                                 (target,)).fetchone()["next_version"]
            now = time.time_ns() // 1_000_000
            created = now if created is None else created
            updated = created if updated is None else updated
            if self.media_backend is None:
                self.publish(image)
                self.publish(thumb)
            db.execute("""INSERT INTO records(id, fields, version, created_at, updated_at, created_by,
                       updated_by, image_hash, image_mime, thumb_hash, thumb_mime, image_kind, import_hash)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (target, compact(fields), version, created, updated, actor, actor, image_hash,
                        image.mime if image else None, thumb_hash, thumb.mime if thumb else None,
                        kind, fingerprint if importing else None))
            if key:
                db.execute("INSERT INTO record_requests(actor,key,fingerprint,record_id,created_version) VALUES(?,?,?,?,?)",
                           (actor, key, fingerprint, target, version))
            record = self.serialize(self.row(db, target))
            self.audit(db, record, "import" if importing else "create", actor, now)
            return finish(record, False)

    def checked(self, db, identifier, version):
        if version is None:
            raise RecordError(428, "须提交打开记录时的版本号。")
        number(version, "version")
        row = self.row(db, identifier)
        if row["version"] != version:
            raise RecordError(409, "其他成员已修改该记录，请刷新后重新核对。")
        return row

    def update(self, identifier, patch, version, actor):
        if not isinstance(patch, dict) or patch.get("id", identifier) != identifier:
            raise RecordError(422, "记录编号不可更改。")
        with self.transaction() as db:
            row = self.checked(db, identifier, version)
            current = json.loads(row["fields"])
            for k in current.keys() - EDITABLE:
                if k in patch and patch[k] != current[k]:
                    raise RecordError(422, f"{k} 属于原始登记信息，无法修改。")
            fields = fields_from({**current, **{k: patch[k] for k in EDITABLE if k in patch}})
            fields["uploader"] = current["uploader"]
            now = time.time_ns() // 1_000_000
            db.execute("UPDATE records SET fields=?,version=version+1,updated_at=?,updated_by=? WHERE id=?",
                       (compact(fields), now, actor, identifier))
            record = self.serialize(self.row(db, identifier))
            self.audit(db, record, "update", actor, now)
            return record

    def delete(self, identifier, version, actor):
        with self.transaction() as db:
            record = self.serialize(self.checked(db, identifier, version))
            record["version"] += 1
            self.audit(db, record, "delete", actor, time.time_ns() // 1_000_000)
            db.execute("DELETE FROM records WHERE id=?", (identifier,))

    def media(self, identifier, which, version=None):
        if which not in ("image", "thumb"):
            raise RecordError(404, "未知图片类型。")
        with self.reading() as db:
            row = self.row(db, identifier) if version is None else self.checked(db, identifier, version)
            digest = row[which + "_hash"]
            if not digest:
                raise RecordError(404, "该记录没有此图片。")
            mime = row[which + "_mime"]
        if self.media_backend is not None:
            return self.media_backend.signed_url(digest), mime
        path = self.uploads / digest
        if not path.is_file():
            raise RecordError(503, "图片文件缺失，请管理员核对备份。")
        return path, mime


def records_router(store):
    from fastapi import APIRouter, Body, Request
    from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
    from fastapi.routing import APIRoute

    class CatalogueRoute(APIRoute):
        def get_route_handler(self):
            handle = super().get_route_handler()

            async def request_handler(request):
                try:
                    return await handle(request)
                except RecordError as exc:
                    return JSONResponse({"error": {"message": str(exc)}}, status_code=exc.status)
            return request_handler

    router = APIRouter(prefix="/api/records", route_class=CatalogueRoute)

    def expected(request, body=None):
        header = request.headers.get("If-Match")
        if header is None:
            return (body or {}).get("version")
        match = re.fullmatch(r'(?:"([0-9]{1,15})"|([0-9]{1,15}))', header.strip())
        if not match:
            raise RecordError(422, "If-Match 版本号格式无效。")
        return int(match[1] or match[2])

    @router.get("")
    def list_records(pageSize: int | None = None, cursor: str | None = None):
        if pageSize is not None or cursor is not None:
            return store.page(20 if pageSize is None else pageSize, cursor)
        return {"records": store.list_records()}

    @router.post("")
    def create(request: Request, body: dict = Body(...)):
        return store.create(body, request.state.user["username"], request.headers.get("Idempotency-Key"))

    @router.post("/import")
    def import_one(request: Request, body: dict = Body(...)):
        return store.create(body, request.state.user["username"], request.headers.get("Idempotency-Key"), importing=True)

    @router.get("/{identifier}")
    def get(identifier: str):
        return {"record": store.get(identifier)}

    @router.put("/{identifier}")
    def update(identifier: str, request: Request, body: dict = Body(...)):
        record = store.update(identifier, body.get("record"), expected(request, body), request.state.user["username"])
        return {"record": record}

    @router.delete("/{identifier}")
    def delete(identifier: str, request: Request):
        if not request.state.user["canDelete"]:
            raise RecordError(403, "仅管理员可以删除记录。")
        store.delete(identifier, expected(request), request.state.user["username"])
        return {"deleted": True}

    @router.get("/{identifier}/{which}")
    def media(identifier: str, which: str, version: int | None = None):
        path, mime = store.media(identifier, which, version)
        if isinstance(path, str):
            return RedirectResponse(path, status_code=307, headers={"Cache-Control": "private, no-store",
                                                                     "Referrer-Policy": "no-referrer"})
        return FileResponse(path, media_type=mime, headers={"Cache-Control": "private, no-store",
                                                            "X-Content-Type-Options": "nosniff"})

    return router
