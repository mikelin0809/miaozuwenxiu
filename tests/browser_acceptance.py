"""可复现的浏览器验收。在临时目录启动真实服务，使用两个隔离浏览器上下文。
运行 python tests/browser_acceptance.py。可设置 PATTERN_TEST_BROWSER 指定 Chromium 系浏览器。
"""
import base64
from contextlib import contextmanager
from io import BytesIO
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.request import urlopen
import zipfile

from openpyxl import load_workbook
from PIL import Image
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from accounts import Accounts
from browser_model_fixture import check_model_flow


def available_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def server(directory, port):
    env = {**os.environ, "PATTERN_DATA_DIR": str(directory), "PATTERN_SECURE_COOKIE": "0", "PATTERN_PUBLIC_ACCESS": "0",
           "PATTERN_VISION_PROVIDER": "openai", "PATTERN_VISION_API_KEY": "",
           "PYTHONUTF8": "1"}
    proc = subprocess.Popen([sys.executable, "server.py", "--port", str(port)], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(120):
            if proc.poll() is not None:
                raise RuntimeError(f"服务启动失败，退出码 {proc.returncode}")
            try:
                with urlopen(url + "/api/health", timeout=1) as res:
                    if json.load(res)["app"] == "pattern-tool":
                        break
            except URLError:
                time.sleep(0.1)
        else:
            raise RuntimeError("服务未就绪")
        yield url
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def login(page, url, username, password):
    page.goto(url)
    page.locator("[name=username]").fill(username)
    page.locator("[name=password]").fill(password)
    page.locator("#authForm button").click()
    expect(page.locator("#workbench")).to_be_visible()


def choose_export(page, kind, target):
    page.locator("#exportMenu summary").click()
    with page.expect_download() as evt:
        page.locator('[data-export="' + kind + '"]').click()
    evt.value.save_as(target)


def generated(folder):
    files = []
    for i in range(3):
        path = folder / f"test-pattern-{i}.png"
        Image.new("RGB", (64 + i, 48), (32 + i * 31, 89, 123)).save(path)
        files.append(path)
    return files


def main():
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as playwright:
        folder = Path(tmp)
        image_files = generated(folder)
        password = secrets.token_urlsafe(24)
        for name in ["live", "imported", "wire-test"]:
            accounts = Accounts(folder / name / "workbench.sqlite3")
            accounts.set_user("alice", password, "member")
            accounts.set_user("bob", password, "admin")
        executable = os.getenv("PATTERN_TEST_BROWSER")
        edge = Path(os.environ.get("ProgramFiles(x86)", ".")) / "Microsoft/Edge/Application/msedge.exe"
        browser = playwright.chromium.launch(executable_path=executable or (str(edge) if edge.exists() else None))
        a, b = browser.new_context(), browser.new_context()
        alice, bob = a.new_page(), b.new_page()
        errors = []
        alice.on("pageerror", lambda err: errors.append(str(err)))
        bob.on("pageerror", lambda err: errors.append(str(err)))
        port = available_port()
        with server(folder / "live", port) as url:
            login(alice, url, "alice", password)
            login(bob, url, "bob", password)
            bob.locator('[data-view="library"]').click()
            # 默认正式模式，无密钥时可重试，可显式转手工。
            alice.locator("#filePicker").set_input_files(image_files[0])
            card = alice.locator("article.cap-card")
            expect(card.locator('[data-act="manual"]')).to_be_visible()
            card.locator('[data-act="recognize"]').click()
            expect(card.locator('[data-act="manual"]')).to_be_visible()
            card.locator('[data-act="manual"]').click()
            for field, value in [("ethnicity", "待确认"), ("category", "几何"), ("source", "团队自行拍摄")]:
                card.locator(f'[data-field="{field}"]').select_option(value)
            card.locator('[data-field="name"]').fill("手工测试纹")
            card.locator('[data-field="features"]').fill("蓝色矩形")
            card.locator('[data-act="save"]').click()
            expect(card).to_have_count(0)
            expect(bob.locator("#libBody")).to_contain_text("手工测试纹", timeout=24000)
            print("PASS single upload, explicit failure/retry/manual entry, automatic cross-session sync")
            # 另两张明确切换为演示模式，确认 AI 建议可改，原文件可逐字节导出。
            alice.locator("#btnSettings").click()
            alice.locator("#setMode").select_option("demo")
            alice.locator("#btnSaveSettings").click()
            alice.locator("#filePicker").set_input_files(image_files[1:])
            expect(alice.locator("article.cap-card .ai-strip")).to_have_count(2)
            for i, c in enumerate(alice.locator("article.cap-card").all()):
                c.locator('[data-field="source"]').select_option("其他")
                c.locator('[data-field="name"]').fill(f"演示测试纹{i}")
            alice.locator('[data-act="save-all"]').click()
            expect(alice.locator("article.cap-card")).to_have_count(0)
            alice.locator('[data-view="library"]').click()
            bob.locator("#teamBadge").click()
            expect(bob.locator("#libBody tr")).to_have_count(3)
            manual = bob.locator("#libBody tr").filter(has_text="手工测试纹")
            identifier = manual.get_attribute("data-id")
            alice.locator("#libBody tr").filter(has_text="手工测试纹").locator('[data-act="edit"]').click()
            manual.locator('[data-act="edit"]').click()
            bob.locator("#recName").fill("人工修订纹样")
            bob.locator("#btnRecSave").click()
            expect(bob.locator("#libBody")).to_contain_text("人工修订纹样")
            alice.locator("#recName").fill("过期的编辑草稿")
            alice.locator("#btnRecSave").click()
            expect(alice.locator("#btnRecSave")).to_have_text("载入最新记录")
            alice.locator("#btnRecSave").click()
            expect(alice.locator("#recName")).to_have_value("人工修订纹样")
            alice.locator(".modal-f [data-close]").click()
            alice.locator("#teamBadge").click()
            expect(alice.locator("#libBody")).to_contain_text("人工修订纹样")
            alice.locator("#searchInput").fill("人工修订")
            alice.locator("#filterCategory").select_option("几何")
            expect(alice.locator("#libBody tr")).to_have_count(1)
            choose_export(alice, "xlsx", folder / "filtered.xlsx")
            sheet = load_workbook(folder / "filtered.xlsx", read_only=True)
            values = list(sheet.active.values)
            sheet.close()
            assert len(values) == 2 and "人工修订纹样" in values[1] and identifier in values[1]
            alice.locator("#searchInput").fill("")
            alice.locator("#filterCategory").select_option("")
            expect(alice.locator("#libBody tr")).to_have_count(3)
            choose_export(alice, "zip", folder / "images.zip")
            with zipfile.ZipFile(folder / "images.zip") as archive:
                originals = {archive.read(n) for n in archive.namelist() if n.lower().endswith(".png")}
                assert originals == {p.read_bytes() for p in image_files}
                assert any(n.endswith(".csv") for n in archive.namelist())
            choose_export(alice, "json", folder / "records.json")
            rows = json.loads((folder / "records.json").read_text(encoding="utf8"))["records"]
            assert len(rows) == 3 and {r["mode"] for r in rows} == {"demo", "manual"}
            assert {base64.b64decode(r["image"].split(",")[1]) for r in rows} == originals
            alice.locator('[data-view="trial"]').click()
            alice.locator("#btnTrialAll").click()
            with alice.expect_response(lambda r: r.request.method == "PUT" and "/api/records/" in r.url) as review:
                alice.locator("[data-trial-judge]").first.select_option("wrong")
            assert review.value.json()["record"]["review"]["judgement"] == "wrong"
            with alice.expect_popup() as evt:
                alice.locator("#btnReport").click()
            report = evt.value
            expect(report.locator("body")).to_contain_text("演示")
            expect(report.locator("#printReport")).to_be_visible()
            assert report.pdf(format="A4").startswith(b"%PDF-")
            report.close()
            print("PASS batch demo upload, human edit, stale edit recovery, combined filters, Excel/ZIP/JSON, trial judgement and PDF")
            assert a.request.get(url + "/api/records/" + identifier + "/image").body() == image_files[0].read_bytes()
        with server(folder / "live", port) as url:
            bob.reload()
            bob.locator('[data-view="library"]').click()
            expect(bob.locator("#libBody tr")).to_have_count(3)
            assert b.request.get(url + "/api/records/" + identifier + "/image").body() == image_files[0].read_bytes()
            bob.locator("#libBody tr").filter(has_text="人工修订纹样").locator('[data-act="del"]').click()
            bob.locator("#btnConfirmDel").click()
            expect(bob.locator("#libBody tr")).to_have_count(2)
            alice.locator('[data-view="library"]').click()
            alice.locator("#teamBadge").click()
            expect(alice.locator("#libBody tr")).to_have_count(2)
            print("PASS real process restart with images, admin delete and synchronization")
        with server(folder / "imported", available_port()) as url:
            fresh = browser.new_page()
            login(fresh, url, "bob", password)
            fresh.locator('[data-view="library"]').click()
            fresh.locator("#exportMenu summary").click()
            with fresh.expect_file_chooser() as evt:
                fresh.locator("[data-import]").click()
            evt.value.set_files(folder / "records.json")
            fresh.locator("#btnConfirmImport").click()
            expect(fresh.locator("#importStatus")).to_contain_text("新增 3")
            received = fresh.request.get(url + "/api/records").json()["records"]
            assert {r["id"] for r in received} == {r["id"] for r in rows}
            assert fresh.request.get(url + "/api/records/" + identifier + "/image").body() == image_files[0].read_bytes()
            print("PASS browser JSON restore to fresh database")
        check_model_flow(browser, folder / "wire-test", image_files[0], login, password)
        browser.close()
        assert not errors, errors


if __name__ == "__main__":
    main()

