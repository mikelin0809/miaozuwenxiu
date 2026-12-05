import os
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from server import create_app


class CloudAppTests(unittest.TestCase):
    def test_unconfigured_vercel_never_opens_a_local_database(self):
        with patch.dict(os.environ, {"VERCEL": "1"}, clear=True), patch("server.RecordStore") as local:
            with self.assertRaisesRegex(RuntimeError, "SUPABASE_URL"):
                create_app()
            local.assert_not_called()

    def test_cloud_health_session_staging_and_csp(self):
        env = {"VERCEL": "1", "SUPABASE_URL": "https://example.supabase.co",
               "POSTGRES_URL": "postgresql://example.invalid/db", "SUPABASE_SECRET_KEY": "test-fixture"}
        records, accounts, media = MagicMock(), MagicMock(), MagicMock()
        accounts.user.return_value = None
        media.begin_stage.return_value = {"uploadId": "fixture", "method": "PUT", "uploadUrl": "https://example.supabase.co/stage"}
        with patch.dict(os.environ, env, clear=True), patch("cloud_media.SupabaseMedia", return_value=media), \
                patch("pg_backend.cloud_stores", return_value=(records, accounts)):
            client = TestClient(create_app(public_access=True))
            health = client.get("/api/health")
            self.assertEqual(health.status_code, 200)
            records.check_ready.assert_called_once()
            media.provision_bucket.assert_called_once()
            self.assertIn("https://example.supabase.co", health.headers["Content-Security-Policy"])
            self.assertEqual(client.get("/api/session").json()["uploadMode"], "supabase")
            self.assertEqual(client.post("/api/uploads/stage", json={"mime": "image/png", "size": 80}).status_code, 200)
            media.begin_stage.assert_called_once_with("公开访客", "image/png", 80)
            private = TestClient(create_app(public_access=False))
            self.assertEqual(private.post("/api/uploads/stage", json={"mime": "image/png", "size": 80}).status_code, 401)
