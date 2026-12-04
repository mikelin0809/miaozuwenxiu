"""本机账户管理。会话表只保留随机令牌的摘要。"""
from contextlib import closing
import hashlib
import hmac
from pathlib import Path
import re
import secrets
import sqlite3
import time


SESSION_SECONDS = 12 * 3600


def password_hash(password, salt):
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**15, r=8, p=1,
                          maxmem=64 * 1024 * 1024, dklen=32)


def digest(token):
    return hashlib.sha256(token.encode("utf-8")).digest()


class Accounts:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS accounts (
                    username TEXT PRIMARY KEY, salt BLOB NOT NULL, password BLOB NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('admin','member'))
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token BLOB PRIMARY KEY, username TEXT NOT NULL REFERENCES accounts(username),
                    expires INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS session_user ON sessions(username);
            """)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def set_user(self, username, password, role):
        if not re.fullmatch(r"[\w.-]{1,64}", username) or role not in {"member", "admin"}:
            raise ValueError("用户名须为 1–64 个字母、汉字、数字、点、下划线或短横线，角色须为 admin 或 member。")
        if not 12 <= len(password) <= 256:
            raise ValueError("密码长度须为 12–256 个字符。")
        salt = secrets.token_bytes(16)
        verifier = password_hash(password, salt)
        with closing(self.connect()) as db, db:
            db.execute("""INSERT INTO accounts VALUES (?,?,?,?)
                ON CONFLICT(username) DO UPDATE SET salt=excluded.salt,
                password=excluded.password,role=excluded.role""",
                       (username, salt, verifier, role))
            db.execute("DELETE FROM sessions WHERE username=?", (username,))

    def has_admin(self):
        with closing(self.connect()) as db:
            return db.execute("SELECT 1 FROM accounts WHERE role='admin' LIMIT 1").fetchone() is not None

    def login(self, username, password):
        with closing(self.connect()) as db, db:
            row = db.execute("SELECT salt,password FROM accounts WHERE username=?",
                             (username,)).fetchone()
            actual = password_hash(password, row[0] if row else bytes(16))
            if row is None or not hmac.compare_digest(actual, row[1]):
                return None
            token = secrets.token_urlsafe(32)
            now = int(time.time())
            db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
            inserted = db.execute("""INSERT INTO sessions(token,username,expires)
                SELECT ?,username,? FROM accounts WHERE username=? AND password=?""",
                                  (digest(token), now + SESSION_SECONDS, username, actual))
            return token if inserted.rowcount else None

    def user(self, token):
        if not token or len(token) > 128:
            return None
        with closing(self.connect()) as db:
            row = db.execute("""SELECT a.username,a.role FROM sessions s
                JOIN accounts a ON s.username=a.username WHERE s.token=? AND s.expires>?""",
                             (digest(token), int(time.time()))).fetchone()
            return {"username": row[0], "role": row[1]} if row else None

    def logout(self, token):
        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM sessions WHERE token=?", (digest(token),))

    def revoke_all(self):
        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM sessions")

