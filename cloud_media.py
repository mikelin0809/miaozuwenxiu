"""Private Supabase Storage for approved media and temporary direct uploads."""
import hashlib
import hmac
from http.client import HTTPException
import json
import re
import secrets
import time
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, HTTPRedirectHandler, Request

from database import MAX_BYTES, MIMES, RecordError


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # urllib otherwise forwards custom headers, including apikey, on redirects.
        return None


class _StorageError(RecordError):
    def __init__(self, http_status, payload):
        super().__init__(503, "云端图片存储暂时不可用。")
        self.http_status = http_status
        self.code = payload.get("code") or payload.get("error")
        self.provider_status = str(payload.get("statusCode", http_status))


class SupabaseMedia:
    STAGE_SECONDS = 7200

    def __init__(self, url, key, bucket):
        if not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?/?", url or ""):
            raise ValueError("Supabase Storage requires an HTTPS project origin.")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", bucket or ""):
            raise ValueError("Invalid Supabase Storage bucket name.")
        if not key or any(c.isspace() for c in key):
            raise ValueError("Supabase Storage requires a server secret key.")
        self._base = url.rstrip("/") + "/storage/v1"
        self._headers = {"apikey": key}
        if not key.startswith("sb_secret_"):
            self._headers["Authorization"] = "Bearer " + key
        self.bucket = bucket
        scope = "workbench-stage-v1:" + self._base + "/" + bucket
        self._ticket_key = hmac.digest(key.encode(), scope.encode(), "sha256")
        self._opener = build_opener(_NoRedirect())
        self._checked_until = 0
        self._next_prune = 0

    def _request(self, method, path, *, data=None, mime=None, limit=128 * 1024):
        headers = dict(self._headers)
        if mime:
            headers["Content-Type"] = mime
        request = Request(self._base + path, data=data, method=method, headers=headers)
        try:
            with self._opener.open(request, timeout=35) as response:
                return response.read(limit + 1)
        except HTTPError as exc:
            with exc:
                try:
                    payload = json.loads(exc.read(4096))
                except (ValueError, UnicodeError):
                    payload = {}
            raise _StorageError(exc.code, payload if isinstance(payload, dict) else {}) from None
        except (URLError, OSError, HTTPException) as exc:
            raise RecordError(503, "无法连接云端图片存储。") from exc

    def _json(self, method, path, payload=None):
        raw = self._request(method, path, data=json.dumps(payload).encode() if payload is not None else None,
                            mime="application/json" if payload is not None else None)
        try:
            return json.loads(raw)
        except (ValueError, UnicodeError):
            raise RecordError(503, "云端图片存储响应无效。") from None

    def check_bucket(self):
        if time.monotonic() < self._checked_until:
            return
        info = self._json("GET", "/bucket/" + self.bucket)
        if not isinstance(info, dict) or info.get("public") is not False:
            raise RecordError(503, "云端图片存储桶必须设为私有。")
        if info.get("file_size_limit") != MAX_BYTES:
            raise RecordError(503, "云端图片存储桶的单文件上限必须设为 30 MiB。")
        self._checked_until = time.monotonic() + 60

    def provision_bucket(self):
        """Create the dedicated bucket on first setup, or validate an existing one."""
        try:
            self.check_bucket()
            return
        except _StorageError as exc:
            if exc.provider_status != "404" and exc.code not in ("NoSuchBucket", "Bucket not found"):
                raise
        try:
            self._json("POST", "/bucket", {"name": self.bucket, "public": False,
                                         "file_size_limit": MAX_BYTES, "allowed_mime_types": sorted(MIMES.values())})
        except _StorageError as exc:
            if exc.code not in ("Duplicate", "ResourceAlreadyExists", "BucketAlreadyExists"):
                raise
        self.check_bucket()

    def _blob(self, digest):
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise RecordError(422, "图片摘要无效。")
        return self.bucket + "/blobs/" + digest

    def publish(self, media):
        if media is None:
            return
        path = self._blob(media.digest)
        if (len(media.data) > MAX_BYTES or media.mime not in MIMES.values()
                or hashlib.sha256(media.data).hexdigest() != media.digest):
            raise RecordError(422, "图片内容与登记信息不一致。")
        self.check_bucket()
        try:
            # The default POST is create-only. Concurrent writers can safely share a digest.
            self._request("POST", "/object/" + path, data=media.data, mime=media.mime)
        except _StorageError as exc:
            if exc.code not in ("Duplicate", "ResourceAlreadyExists", "KeyAlreadyExists"):
                raise
            self.read(media.digest)

    def read(self, digest):
        path = self._blob(digest)
        self.check_bucket()
        data = self._request("GET", "/object/authenticated/" + path, limit=MAX_BYTES)
        if len(data) > MAX_BYTES or hashlib.sha256(data).hexdigest() != digest:
            raise RecordError(503, "云端图片摘要校验失败。")
        return data

    def _sign(self, path, field, payload=None):
        self.check_bucket()
        response = self._json("POST", path, payload)
        value = response.get(field) if isinstance(response, dict) else None
        if not isinstance(value, str) or not re.fullmatch(re.escape(path) + r"\?token=[a-zA-Z0-9._-]+", value):
            raise RecordError(503, "云端图片签名地址无效。")
        return self._base + value

    def signed_url(self, digest):
        return self._sign("/object/sign/" + self._blob(digest), "signedURL", {"expiresIn": 60})

    def _signature(self, actor, claims):
        return hmac.new(self._ticket_key, (actor + "\0" + claims).encode(), "sha256").hexdigest()

    def begin_stage(self, actor, mime, size):
        if mime not in MIMES.values():
            raise RecordError(422, "图片格式不受支持。")
        if type(size) is not int or not 0 < size <= MAX_BYTES:
            raise RecordError(413, "单张图片须介于 1 字节与 30 MiB 之间。")
        expires = int(time.time()) + self.STAGE_SECONDS
        name = f"{expires}-{secrets.token_hex(20)}"
        path = f"/object/upload/sign/{self.bucket}/staging/{name}"
        upload_url = self._sign(path, "url")
        claims = f"{name}.{size}.{mime.split('/')[1]}"
        if time.monotonic() >= self._next_prune:
            self._next_prune = time.monotonic() + 900
            try:
                self.prune_stages()
            except RecordError:
                pass  # The next maintenance pass retries abandoned uploads.
        return {"method": "PUT", "uploadUrl": upload_url, "uploadId": claims + "." + self._signature(actor, claims)}

    def _stage(self, actor, ticket):
        invalid = RecordError(422, "上传凭据无效。")
        if not isinstance(ticket, str) or len(ticket) > 200:
            raise invalid
        match = re.fullmatch(r"(([0-9]{10}-[a-f0-9]{40})\.([0-9]{1,8})\.([a-z0-9]+))\.([a-f0-9]{64})", ticket)
        if not match or not hmac.compare_digest(match[5], self._signature(actor, match[1])):
            raise invalid
        if int(match[2][:10]) <= time.time():
            raise RecordError(410, "上传凭据已过期，请重新上传图片。")
        return "staging/" + match[2], int(match[3]), "image/" + match[4]

    def read_stage(self, actor, upload_id):
        key, size, mime = self._stage(actor, upload_id)
        self.check_bucket()
        try:
            data = self._request("GET", f"/object/authenticated/{self.bucket}/{key}", limit=size)
        except _StorageError as exc:
            if exc.provider_status == "404" or exc.code in ("NoSuchKey", "not_found"):
                raise RecordError(409, "暂未收到上传的图片，请重新上传。") from None
            raise
        if len(data) != size:
            self.discard_stage(actor, upload_id)
            raise RecordError(422, "上传图片大小与登记大小不符。")
        # RecordStore decodes with Pillow, verifies this signed MIME type and derives the thumbnail.
        return data, mime

    def discard_stage(self, actor, upload_id):
        try:
            key, _, _ = self._stage(actor, upload_id)
            self._json("DELETE", "/object/" + self.bucket, {"prefixes": [key]})
        except RecordError:
            pass  # A committed record remains committed. prune_stages retries cleanup.

    def prune_stages(self):
        """Remove one batch of abandoned stage uploads. Approved blobs use a separate prefix."""
        self.check_bucket()
        rows = self._json("POST", "/object/list/" + self.bucket,
                          {"prefix": "staging", "limit": 100, "sortBy": {"column": "name", "order": "asc"}})
        if not isinstance(rows, list):
            raise RecordError(503, "云端暂存目录响应无效。")
        keys = []
        for row in rows:
            name = row.get("name") if isinstance(row, dict) else None
            if isinstance(name, str) and re.fullmatch(r"[0-9]{10}-[a-f0-9]{40}", name):
                # Allow confirmations already running at the ticket expiry to finish.
                if int(name[:10]) < time.time() - 3600:
                    keys.append("staging/" + name)
        if keys:
            self._json("DELETE", "/object/" + self.bucket, {"prefixes": keys})
        return len(keys)
