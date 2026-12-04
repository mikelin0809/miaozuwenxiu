"""备份 SQLite 一致性快照及不可变图片，恢复到一个全新的目录。"""
from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile

from accounts import Accounts


def checksum(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def check_database(path):
    with closing(sqlite3.connect(path)) as db:
        if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("SQLite 完整性检查失败。")


def inventory(folder):
    files = [folder / "workbench.sqlite3"]
    files.extend(p for p in (folder / "uploads").rglob("*") if p.is_file())
    manifest = {p.relative_to(folder).as_posix(): checksum(p) for p in files}
    with closing(sqlite3.connect(folder / "workbench.sqlite3")) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'").fetchone():
            for (digest,) in db.execute("SELECT image_hash FROM records UNION SELECT thumb_hash FROM records"):
                if digest and manifest.get("uploads/" + digest) != digest:
                    raise ValueError("快照中有登记记录引用缺失或损坏的图片。")
    return manifest


@contextmanager
def fresh_directory(source, target):
    source, target = Path(source).resolve(), Path(target).resolve()
    if target.exists() or target.is_relative_to(source):
        raise ValueError("目标须为源目录之外的全新目录。")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        staging = Path(tmp) / "snapshot"
        staging.mkdir()
        yield staging
        staging.rename(target)


def copy_uploads(source, destination):
    source = source / "uploads"
    destination = destination / "uploads"
    destination.mkdir()
    if source.is_symlink():
        raise ValueError("图片目录包含符号链接。")
    for path in source.rglob("*"):
        if path.is_symlink():
            raise ValueError("图片目录包含符号链接。")
        # 写入中的临时文件不属于已提交的图片。
        if path.is_file() and not path.name.startswith(".") and path.suffix != ".tmp":
            out = destination / path.relative_to(source)
            out.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(path, out)


def backup(source, target):
    source = Path(source)
    path = source / "workbench.sqlite3"
    if not path.is_file():
        raise ValueError("指定目录没有工作台数据库。")
    with fresh_directory(source, target) as staging:
        with closing(sqlite3.connect(path)) as live, closing(sqlite3.connect(staging / path.name)) as snap:
            live.backup(snap)
        check_database(staging / path.name)
        copy_uploads(source, staging)
        (staging / "sha256.json").write_text(json.dumps(inventory(staging), indent=2), encoding="utf8")


def restore(source, target):
    source = Path(source)
    manifest = json.loads((source / "sha256.json").read_text(encoding="utf8"))
    with fresh_directory(source, target) as staging:
        shutil.copyfile(source / "workbench.sqlite3", staging / "workbench.sqlite3")
        copy_uploads(source, staging)
        if manifest != inventory(staging):
            raise ValueError("校验和不符，备份文件可能缺失或损坏。")
        check_database(staging / "workbench.sqlite3")
        Accounts(staging / "workbench.sqlite3").revoke_all()

