import tempfile
import unittest
from pathlib import Path
from contextlib import closing
import sqlite3

from accounts import Accounts
from maintenance import backup, restore


class BackupTests(unittest.TestCase):
    def test_fresh_destination_and_revoke_sessions(self):
        with tempfile.TemporaryDirectory() as temp:
            r = Path(temp)
            db = Accounts(r / "live" / "workbench.sqlite3")
            db.set_user("tester", "temporary-password", "member")
            session = db.login("tester", "temporary-password")
            media = r / "live" / "uploads" / "test.jpg"
            media.parent.mkdir()
            media.write_bytes(b"backup fixture")
            backup(r / "live", r / "snapshot")
            restore(r / "snapshot", r / "recovered")
            recovered = Accounts(r / "recovered" / "workbench.sqlite3")
            self.assertIsNone(recovered.user(session))
            self.assertIsNotNone(recovered.login("tester", "temporary-password"))
            self.assertEqual((r / "recovered" / "uploads" / "test.jpg").read_bytes(), media.read_bytes())
            with self.assertRaises(ValueError):
                restore(r / "snapshot", r / "live")
            (r / "snapshot" / "uploads" / "test.jpg").write_bytes(b"damaged")
            with self.assertRaises(ValueError):
                restore(r / "snapshot", r / "corrupt")
            self.assertFalse((r / "corrupt").exists())

    def test_incomplete_source_photos_cannot_produce_successful_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            live = directory / "live"
            live.mkdir()
            with closing(sqlite3.connect(live / "workbench.sqlite3")) as db, db:
                db.execute("CREATE TABLE records(image_hash TEXT, thumb_hash TEXT)")
                db.execute("INSERT INTO records VALUES (?,NULL)", ("a" * 64,))
            with self.assertRaises(ValueError):
                backup(live, directory / "snapshot")
            self.assertFalse((directory / "snapshot").exists())

