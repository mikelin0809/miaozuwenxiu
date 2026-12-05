"""Supabase Storage wire contract, tested without credentials or network access."""
import hashlib
import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlparse

from PIL import Image

from cloud_media import SupabaseMedia
from database import MAX_BYTES, Media, RecordError


class FakeStorage:
    def __init__(self):
        self.objects = {}
        self.calls = []
        self.exists = True
        self.public = False
        self.limit = MAX_BYTES

    def open(self, request, timeout):
        self.calls.append(request)
        path = urlparse(request.full_url).path.removeprefix("/storage/v1")
        method = request.method
        def response(value):
            return io.BytesIO(json.dumps(value).encode())
        if path == "/bucket/private":
            if not self.exists:
                raise HTTPError(request.full_url, 400, "Bad request", {},
                                response({"statusCode": "404", "code": "NoSuchBucket"}))
            return response({"public": self.public, "file_size_limit": self.limit})
        if path == "/bucket" and method == "POST":
            body = json.loads(request.data)
            assert body["name"] == "private" and body["public"] is False
            assert body["file_size_limit"] == MAX_BYTES and "image/png" in body["allowed_mime_types"]
            self.exists = True
            return response({"name": "private"})
        if path.startswith("/object/upload/sign/"):
            return response({"url": path + "?token=signed-token"})
        if path.startswith("/object/sign/"):
            assert json.loads(request.data) == {"expiresIn": 60}
            return response({"signedURL": path + "?token=signed-token"})
        if path == "/object/list/private":
            return response([{"name": key.removeprefix("staging/")}
                             for key in sorted(self.objects) if key.startswith("staging/")])
        if method == "DELETE" and path == "/object/private":
            for key in json.loads(request.data)["prefixes"]:
                self.objects.pop(key, None)
            return response([])
        if method == "GET" and path.startswith("/object/authenticated/private/"):
            key = path.removeprefix("/object/authenticated/private/")
            if key not in self.objects:
                raise HTTPError(request.full_url, 400, "Bad request", {},
                                response({"statusCode": "404", "error": "not_found"}))
            return io.BytesIO(self.objects[key])
        if method == "POST" and path.startswith("/object/private/blobs/"):
            key = path.removeprefix("/object/private/")
            if key in self.objects:
                raise HTTPError(request.full_url, 400, "Bad request", {},
                                response({"statusCode": "409", "error": "Duplicate"}))
            self.objects[key] = request.data
            return response({"Key": key})
        raise AssertionError((path, method))


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakeStorage()
        self.storage = SupabaseMedia("https://example.supabase.co", "sb_secret_dummy", "private")
        self.storage._opener = self.backend

    def test_large_stage_is_actor_bound_and_preserves_exact_bytes(self):
        buffer = io.BytesIO()
        Image.new("RGB", (1500, 1200), "navy").save(buffer, format="BMP")
        raw = buffer.getvalue()
        self.assertGreater(len(raw), 5 * 1024 * 1024)
        result = self.storage.begin_stage("甲", "image/bmp", len(raw))
        self.assertEqual(result["method"], "PUT")
        path = urlparse(result["uploadUrl"]).path
        self.assertTrue(path.startswith("/storage/v1/object/upload/sign/private/staging/"))
        key = path.split("/private/")[1]
        self.backend.objects[key] = raw
        token = result["uploadId"]
        for actor, ticket in [("乙", token), ("甲", token+"X"), ("甲", "https://example.invalid/")]:
            with self.assertRaises(RecordError):
                self.storage.read_stage(actor, ticket)
        self.assertEqual(self.storage.read_stage("甲", token), (raw, "image/bmp"))
        self.storage.discard_stage("甲", token)
        self.assertNotIn(key, self.backend.objects)
        self.assertNotIn("sb_secret_dummy", json.dumps(result))
        self.assertTrue(all(c.get_header("Apikey") == "sb_secret_dummy" and
                            c.get_header("Authorization") is None for c in self.backend.calls))

    def test_object_is_immutable_and_download_is_a_scoped_signed_link(self):
        data = b"validated image fixture"
        item = Media.make(data, "image/png", (1, 1))
        self.storage.publish(item)
        self.storage.publish(item)
        self.assertEqual(self.storage.read(item.digest), data)
        self.assertEqual(self.storage.signed_url(item.digest),
                         f"https://example.supabase.co/storage/v1/object/sign/private/blobs/{item.digest}?token=signed-token")
        self.backend.objects["blobs/"+item.digest] = b"wrong"
        with self.assertRaises(RecordError):
            self.storage.publish(item)

    def test_private_bucket_with_hard_upload_limit(self):
        for public, limit in [(True, MAX_BYTES), (False, None), (False, MAX_BYTES*2)]:
            self.backend.public, self.backend.limit = public, limit
            with self.assertRaises(RecordError):
                self.storage.begin_stage("甲", "image/png", 10)
        for mime, size in [("text/html", 123), ("image/png", True), ("image/png", MAX_BYTES+1)]:
            with self.assertRaises(RecordError):
                self.storage.begin_stage("甲", mime, size)

    def test_provisioning_creates_and_checks_private_bucket_once(self):
        self.backend.exists = False
        self.storage.provision_bucket()
        self.storage.provision_bucket()
        self.assertEqual([request.method for request in self.backend.calls], ["GET", "POST", "GET"])

    def test_staged_size_mismatch_missing_upload_and_expiry(self):
        with patch("cloud_media.time.time", return_value=1_800_000_000):
            stage = self.storage.begin_stage("甲", "image/jpeg", 8)
            key = urlparse(stage["uploadUrl"]).path.split("/private/")[1]
            with self.assertRaises(RecordError) as failure:
                self.storage.read_stage("甲", stage["uploadId"])
            self.assertEqual(failure.exception.status, 409)
            self.backend.objects[key] = b"wrong size"
            with self.assertRaises(RecordError) as failure:
                self.storage.read_stage("甲", stage["uploadId"])
            self.assertEqual(failure.exception.status, 422)
        self.backend.objects[key] = b"orphaned"
        other = "blobs/" + hashlib.sha256(b"kept").hexdigest()
        self.backend.objects[other] = b"kept"
        with patch("cloud_media.time.time", return_value=1_800_200_000):
            with self.assertRaises(RecordError) as failure:
                self.storage.read_stage("甲", stage["uploadId"])
            self.assertEqual(failure.exception.status, 410)
            self.assertEqual(self.storage.prune_stages(), 1)
        self.assertEqual(self.backend.objects, {other: b"kept"})

    def test_signer_rejects_unexpected_url_and_blob_identifiers(self):
        self.storage.check_bucket()
        with patch.object(self.backend, "open", return_value=io.BytesIO(
                b'{"signedURL":"https://foreign.example/object/sign?token=bad"}')):
            with self.assertRaises(RecordError):
                self.storage.signed_url("0"*64)
        with self.assertRaises(RecordError):
            self.storage.signed_url("../staging/private")
