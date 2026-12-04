"""离线协议联调：仅向随机回环端口发送生成的测试图。没有运行视觉模型。"""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sys
import threading
import time
from unittest.mock import patch

from playwright.sync_api import expect
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import create_app
from vision import PROVIDERS


@contextmanager
def fixture_app(directory):
    requests = []

    class ProviderFixture(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            image = body["messages"][1]["content"][1]["image_url"]["url"]
            requests.append((self.path, body["model"], image.startswith("data:image/jpeg;base64,")))
            # 初次模拟模型输出错误，第二次才提供明确标记的测试 JSON。
            suggestion = {"name": "协议夹具菱形纹", "ethnicity": "待确认", "category": "几何",
                          "features": "离线夹具：矩形图案", "basis": "离线字段示例",
                          "confidence": 41, "alternatives": [], "notes": "仅用于测试接口",
                          "needsVerification": ["人工核对采集地点"]}
            content = "无效的测试回包" if len(requests) == 1 else json.dumps(suggestion, ensure_ascii=False)
            response = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), ProviderFixture) as upstream:
        upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        upstream_thread.start()
        try:
            endpoint = f"http://127.0.0.1:{upstream.server_port}/v1"
            with patch.dict(PROVIDERS, ollama=(endpoint, "fixture-only")):
                app = create_app(directory, vision_env={"PATTERN_VISION_PROVIDER": "ollama"}, public_access=False)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                site = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
                thread = threading.Thread(target=site.run, kwargs={"sockets": [listener]}, daemon=True)
                thread.start()
                try:
                    for _ in range(100):
                        if site.started:
                            break
                        time.sleep(0.05)
                    assert site.started, "临时工作台启动失败"
                    yield f"http://127.0.0.1:{listener.getsockname()[1]}", requests
                finally:
                    site.should_exit = True
                    thread.join(timeout=10)
        finally:
            upstream.shutdown()
            upstream_thread.join(timeout=5)


def check_model_flow(browser, directory, source, login, password):
    with fixture_app(directory) as (url, requests):
        page = browser.new_page()
        try:
            login(page, url, "alice", password)
            page.locator("#filePicker").set_input_files(source)
            card = page.locator(".cap-card")
            expect(card.locator('[data-act="manual"]')).to_be_visible()
            card.locator('[data-act="recognize"]').click()
            name = card.locator('[data-field="name"]')
            expect(name).to_have_value("协议夹具菱形纹")
            expect(card.locator('[data-field="ethnicity"]')).to_have_value("待确认")
            expect(card.locator('[data-field="features"]')).to_have_value("离线夹具：矩形图案")
            expect(card.locator('[data-field="source"]')).to_have_value("")
            name.fill("人工复核名称")
            card.locator('[data-field="source"]').select_option("团队自行拍摄")
            card.locator('[data-act="save"]').click()
            expect(card).to_have_count(0)
            rows = page.request.get(url + "/api/records").json()["records"]
            row = next(r for r in rows if r["name"] == "人工复核名称")
            assert row["ai"]["name"] == "协议夹具菱形纹" and row["ai"]["model"] == "fixture-only"
            assert row["ai"]["basis"] == "离线字段示例"
            assert requests == [("/v1/chat/completions", "fixture-only", True)] * 2
            print("PASS offline wire fixture only: model error -> retry -> validated JSON -> editable form -> shared record")
        finally:
            page.close()

