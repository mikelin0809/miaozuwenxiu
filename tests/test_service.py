"""同一应用的独立 HTTP 会话，真实临时库；不访问模型商。"""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
import base64
import tempfile
import unittest

from fastapi.testclient import TestClient
from PIL import Image

from accounts import Accounts
from server import create_app


def test_image(color):
    out = BytesIO()
    Image.new("RGB", (17, 13), (color, 70, 40)).save(out, "PNG")
    image = out.getvalue()
    return image, "data:image/png;base64," + base64.b64encode(image).decode()


# pytest should not collect the fixture builder as a test.
test_image.__test__ = False


class ServiceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        self.app = create_app(self.path, vision_env={}, public_access=False)
        accounts = Accounts(self.path / "workbench.sqlite3")
        self.password = "temporary-test-password"
        for role in ["member", "admin"]:
            accounts.set_user(role, self.password, role)
        self.admin = self.client("admin")
        self.member = self.client("member")

    def client(self, role):
        c = TestClient(self.app)
        self.addCleanup(c.close)
        response = c.post("/api/login", json={"username": role, "password": self.password})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["user"]["role"], role)
        return c

    def create(self, n):
        _, image = test_image(n)
        r = self.member.post("/api/records", json={"record": {
            "name": f"测试几何纹 {n}", "ethnicity": "待确认", "category": "几何",
            "mode": "manual", "source": "其他", "reviewStatus": "待复核"
        }, "image": image})
        self.assertIn(r.status_code, (200, 201), r.text)
        return r.json()["record"]

    def test_authentication_and_model_error(self):
        with TestClient(self.app) as guest:
            self.assertEqual(guest.get("/api/health").json()["app"], "pattern-tool")
            for url in ["/api/session", "/api/records", "/api/records/MI-GE-001/image"]:
                self.assertEqual(guest.get(url).status_code, 401)
            self.assertEqual(guest.post("/api/vision", json={}).status_code, 401)
            self.assertEqual(guest.get("/.env").status_code, 404)
        self.assertEqual(self.admin.post("/api/logout", json={},
                                       headers={"Origin": "https://example.invalid"}).status_code, 403)
        response = self.admin.post("/api/vision", json={"image": test_image(2)[1]})
        self.assertEqual(response.status_code, 503, response.text)
        self.assertIn("message", response.json()["error"])
        self.assertEqual(self.admin.post("/api/logout", json={}).status_code, 200)
        self.assertEqual(self.admin.get("/api/records").status_code, 401)

    def test_public_visitors_share_records_without_admin_rights(self):
        public = create_app(self.path, vision_env={}, public_access=True)
        with TestClient(public) as guest, TestClient(public) as other:
            user = guest.get("/api/session").json()["user"]
            self.assertTrue(user["guest"])
            self.assertEqual(user["role"], "member")
            response = guest.post("/api/records", json={"record": {"name": "公开测试", "category": "几何",
                "ethnicity": "待确认", "mode": "manual", "source": "其他", "reviewStatus": "待复核"}, "image": test_image(11)[1]})
            self.assertIn(response.status_code, (200, 201), response.text)
            record = response.json()["record"]
            self.assertEqual(other.get("/api/records").json()["records"][0]["id"], record["id"])
            self.assertEqual(other.get(record["imageUrl"]).status_code, 200)
            route = "/api/records/" + record["id"]
            headers = {"If-Match": str(record["version"])}
            self.assertTrue(user["canDelete"])
            updated = other.put(route, headers=headers, json={"record": {**record, "name": "已修改"}})
            self.assertEqual(updated.status_code, 200)
            self.assertEqual(guest.delete(route, headers=headers).status_code, 409)
            current = {"If-Match": str(updated.json()["record"]["version"])}
            self.assertEqual(guest.delete(route, headers={**current, "Origin":"https://example.invalid"}).status_code, 403)
            self.assertEqual(guest.delete(route, headers=current).status_code, 200)
            self.assertEqual(other.get("/api/records").json()["records"], [])
            self.assertEqual(guest.post("/api/vision", json={"image": test_image(11)[1]}).status_code, 503)
            self.assertEqual(guest.post("/api/logout", json={}).status_code, 200)
            self.assertEqual(guest.get("/.env").status_code, 404)

    def test_concurrent_creation_two_sessions_and_restart(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            records = list(pool.map(self.create, range(8)))
        ids = {r["id"] for r in records}
        self.assertEqual(len(ids), 8)
        self.assertEqual({r["id"] for r in self.admin.get("/api/records").json()["records"]}, ids)
        r = records[0]
        route = "/api/records/" + r["id"]
        headers = {"If-Match": f'"{r["version"]}"'}
        updated = self.admin.put(route, headers=headers, json={"record": {**r, "name": "人工修订"}})
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(self.member.put(route, headers=headers,
                                       json={"record": {**r, "name": "过时修改"}}).status_code, 409)
        self.assertEqual(self.member.delete(route, headers=headers).status_code, 403)
        self.app = create_app(self.path, vision_env={}, public_access=False)
        restarted = self.client("admin")
        self.assertEqual(restarted.get(r["imageUrl"]).content, test_image(0)[0])
        self.assertEqual(restarted.get(r["thumbUrl"]).status_code, 200)
        latest = updated.json()["record"]
        self.assertEqual(restarted.delete(route, headers={"If-Match": f'"{latest["version"]}"'}).status_code, 200)
        listed = self.member.get("/api/records").json()["records"]
        self.assertNotIn(r["id"], [item["id"] for item in listed])

    def test_delete_and_replace_image_under_the_same_number(self):
        first = self.create(1)
        route = "/api/records/" + first["id"]
        headers = {"If-Match": str(first["version"])}
        self.assertEqual(self.admin.delete(route, headers=headers).status_code, 200)
        second = self.create(2)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(self.member.get(route + "/image?version=1").status_code, 409)
        self.assertEqual(self.member.get(route + "/image?version=" + str(second["version"])).content,
                         test_image(2)[0])
        self.assertEqual(self.admin.delete(route, headers=headers).status_code, 409)

