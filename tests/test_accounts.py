import tempfile
import unittest
from pathlib import Path

from accounts import Accounts


class AccountTests(unittest.TestCase):
    def test_session_invalidation_and_roles(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Accounts(Path(folder) / "test.sqlite3")
            self.assertFalse(store.has_admin())
            store.set_user("researcher", "example-password-for-tests", "member")
            self.assertIsNone(store.login("researcher", "incorrect"))
            token = store.login("researcher", "example-password-for-tests")
            self.assertEqual(store.user(token), {"username": "researcher", "role": "member"})
            store.logout(token)
            self.assertIsNone(store.user(token))
            token = store.login("researcher", "example-password-for-tests")
            store.set_user("researcher", "a-second-example-password", "admin")
            self.assertTrue(store.has_admin())
            self.assertIsNone(store.user(token))
            self.assertIsNone(store.login("researcher", "example-password-for-tests"))

