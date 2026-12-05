"""同源工作台，只对外提供首页、已声明的 API 和鉴权图片。"""
import argparse
import asyncio
import base64
from binascii import Error as Base64Error
from collections import deque
import hashlib
import os
import re
from threading import BoundedSemaphore, Lock
import time

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from accounts import Accounts, SESSION_SECONDS
from database import RecordError, RecordStore, records_router
from settings import ROOT, data_dir, public_access_enabled
from vision import VisionError, VisionService


COOKIE = "pattern_session"
MIB = 1024 * 1024


def problem(status, message):
    return JSONResponse({"error": {"message": message}}, status_code=status,
                        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class VisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image: str = Field(min_length=1, max_length=7 * MIB)


class StageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mime: str = Field(max_length=64)
    size: int = Field(strict=True, gt=0, le=30 * MIB)


class LoginWindow:
    """短时窗口，限制同一地址和整个进程并行发起的口令校验。"""
    def __init__(self):
        self.times = deque()
        self.lock = Lock()

    def admit(self, address):
        now = time.monotonic()
        with self.lock:
            while self.times and self.times[0][0] < now - 60:
                self.times.popleft()
            if len(self.times) >= 100 or sum(ip == address for _, ip in self.times) >= 15:
                return False
            self.times.append((now, address))
            return True


def create_app(folder=None, vision_env=None, public_access=None):
    if public_access is None:
        public_access = public_access_enabled()
    cloud = folder is None and (os.getenv("VERCEL") == "1" or os.getenv("PATTERN_BACKEND") == "supabase")
    media = None
    storage_origin = ""
    if cloud:
        from cloud_media import SupabaseMedia
        from pg_backend import cloud_stores

        storage_origin = os.getenv("SUPABASE_URL", "").rstrip("/")
        key = os.getenv("SUPABASE_SECRET_KEY") or os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        dsn = os.getenv("POSTGRES_URL") or os.getenv("DATABASE_URL")
        if not all((storage_origin, key, dsn)):
            raise RuntimeError("请在部署环境中配置 SUPABASE_URL、SUPABASE_SECRET_KEY 和 POSTGRES_URL。")
        media = SupabaseMedia(storage_origin, key, os.getenv("PATTERN_BUCKET", "pattern-media"))
        records, accounts = cloud_stores(dsn, media)
    else:
        folder = data_dir() if folder is None else folder
        records = RecordStore(folder)
        accounts = Accounts(folder / "workbench.sqlite3")
    model = VisionService(vision_env)
    logins = LoginWindow()
    upload_slots = BoundedSemaphore(2)
    login_slots = BoundedSemaphore(3)
    secure_cookie = cloud or os.getenv("PATTERN_SECURE_COOKIE", "0").lower() in {"1", "true", "yes"}
    html = (ROOT / "index.html").read_text(encoding="utf-8-sig")
    scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.S | re.I)
    hashes = ["'sha256-" + base64.b64encode(hashlib.sha256(s.encode()).digest()).decode() + "'"
              for s in scripts]
    csp = ("default-src 'none'; script-src " + " ".join(hashes) +
           f"; style-src 'unsafe-inline'; img-src 'self' data: blob: {storage_origin}; "
           f"connect-src 'self' blob: data: {storage_origin}; "
           "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def with_permissions(user):
        return {**user, "canDelete": public_access or user["role"] == "admin"}

    def session_data(user):
        result = {"user": user, "vision": model.status()}
        if cloud:
            result["uploadMode"] = "supabase"
        return result

    @app.middleware("http")
    async def security(request: Request, call_next):
        path = request.url.path
        if path.startswith("/api/") and path not in {"/api/health", "/api/login"}:
            user = await run_in_threadpool(accounts.user, request.cookies.get(COOKIE))
            if not user and public_access:
                user = {"username": "公开访客", "role": "member", "guest": True}
            if not user:
                return problem(401, "请先登录团队工作台。")
            request.state.user = with_permissions(user)
        if request.method in {"POST", "PUT", "DELETE", "PATCH"}:
            origin = request.headers.get("origin")
            if ((origin and origin != str(request.base_url).rstrip("/")) or
                    request.headers.get("sec-fetch-site") == "cross-site"):
                return problem(403, "操作来源与工作台网址不一致。")
            if request.method in {"POST", "PUT", "PATCH"}:
                if request.headers.get("content-type", "").split(";")[0].lower() != "application/json":
                    return problem(415, "请提交 JSON。")
                # 拒绝无长度的上传。HTTP 服务器负责帧边界和 Content-Length 一致性。
                size = request.headers.get("content-length", "")
                if not size.isascii() or not size.isdecimal() or len(size) > 12 or "transfer-encoding" in request.headers:
                    return problem(411, "请求需要声明有效的内容长度。")
                limit = (43 * MIB if request.method == "POST" and path in {"/api/records", "/api/records/import"}
                         else 7 * MIB if path == "/api/vision" else 512 * 1024)
                if int(size) > limit:
                    return problem(413, "请求过大，请缩小图片或分批提交。")
        slots = None
        if request.method == "POST":
            if path in {"/api/records", "/api/records/import"}:
                slots = upload_slots
            elif path == "/api/login":
                slots = login_slots
        if slots is not None:
            deadline = time.monotonic() + 10
            while not slots.acquire(blocking=False):
                if time.monotonic() >= deadline:
                    return problem(429, "服务器正在处理其他请求，请稍后重试。")
                await asyncio.sleep(0.05)
        try:
            response = await call_next(request)
        finally:
            if slots is not None:
                slots.release()
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = csp
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid(request, error):
        return problem(422, "请求字段缺失、类型错误或超出长度限制。")

    @app.exception_handler(RecordError)
    async def storage_error(request, error):
        return problem(error.status, str(error))

    @app.exception_handler(HTTPException)
    async def http_error(request, error):
        detail = error.detail
        if isinstance(detail, dict):
            detail = detail.get("error", detail)
            if isinstance(detail, dict):
                detail = detail.get("message")
        return problem(error.status_code, str(detail or "请求失败。"))

    @app.get("/", response_class=HTMLResponse)
    @app.get("/index.html", response_class=HTMLResponse)
    def index():
        return html

    @app.get("/api/health")
    def health():
        if cloud:
            records.check_ready()
            media.provision_bucket()
        return {"app": "pattern-tool", "status": "ok"}

    @app.post("/api/login")
    def login(credentials: Login, request: Request):
        address = request.client.host if request.client else "local"
        if not logins.admit(address):
            return problem(429, "登录过于频繁，请稍后再试。")
        token = accounts.login(credentials.username, credentials.password)
        if not token:
            return problem(401, "用户名或密码错误。")
        response = JSONResponse(session_data(with_permissions(accounts.user(token))))
        response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True,
                            samesite="strict", secure=secure_cookie)
        return response

    @app.get("/api/session")
    def session(request: Request):
        if cloud:
            media.provision_bucket()
        return session_data(request.state.user)

    if cloud:
        @app.post("/api/uploads/stage")
        def stage_upload(body: StageInput, request: Request):
            return media.begin_stage(request.state.user["username"], body.mime, body.size)

    @app.post("/api/logout")
    def logout(request: Request):
        if token := request.cookies.get(COOKIE):
            accounts.logout(token)
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE, secure=secure_cookie, httponly=True, samesite="strict")
        return response

    @app.post("/api/vision")
    def vision(body: VisionInput, request: Request):
        header, sep, encoded = body.image.partition(",")
        if not sep or header not in {"data:image/jpeg;base64", "data:image/png;base64", "data:image/webp;base64"}:
            return problem(422, "请上传 JPEG、PNG 或 WebP 格式的图片。")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (Base64Error, ValueError):
            return problem(422, "图片编码无效。")
        if not raw or len(raw) > 5 * MIB:
            return problem(413, "识别预览图需小于等于 5 MiB。")
        try:
            if cloud and model.status()["configured"] and not records.admit_vision(request.state.user["username"]):
                return problem(429, "识别请求已达本时段限额，请稍后再试。")
            ai = model.recognize(raw, header[5:-7], request.state.user["username"])
        except VisionError as exc:
            return problem(exc.status, str(exc))
        return {"ai": ai}

    app.include_router(records_router(records))
    return app


if __name__ == "__main__":
    import uvicorn
    parser = argparse.ArgumentParser(description="纹样识图团队工作台")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8765, type=int)
    args = parser.parse_args()
    uvicorn.run(create_app(), host=args.host, port=args.port, limit_concurrency=40,
                proxy_headers=True, forwarded_allow_ips="127.0.0.1,::1")

