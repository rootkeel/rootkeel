# SPDX-License-Identifier: AGPL-3.0-only
"""Credential-at-rest contract of the broker's SQLite store."""
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rootkeel.store import Extension, Store, digest


class StoreEncryptionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "data").mkdir()
        self.path = self.root / "data" / "broker.sqlite"
        self.key = self.root / "key"
        self.key.write_text(os.urandom(32).hex())
        self.store = Store(str(self.path), self.key)
        self.secrets = {"machines.secret": "machine-secret-" + "m" * 40,
                        "grants.backend_token": "backend-secret-" + "t" * 40,
                        "cookies.backend_cookie": "cookie-secret-" + "c" * 40}

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def populate(self):
        def value(field, identity):
            return self.store.seal(self.secrets[field], field, identity)
        self.store.execute("INSERT INTO machines(id,secret,owner) VALUES('m_test',?,'owner')", (value("machines.secret", "m_test"),))
        self.store.execute("INSERT INTO grants(id,hash,machine,session,issued,expires,idle,last_input,backend_name,backend_token) "
                           "VALUES('g_test',?,'m_test','main',0,1,900,0,'token_1',?)",
                           (digest("public-grant"), value("grants.backend_token", "g_test")))
        self.store.execute("INSERT INTO cookies(hash,grant_id,kind,backend_cookie,renewed) "
                           "VALUES('cookie-hash','g_test','native',?,0)", (value("cookies.backend_cookie", "cookie-hash"),))

    def assert_credentials(self, store):
        grant = store.grant("g_test")
        self.assertEqual(grant["secret"], self.secrets["machines.secret"])
        self.assertEqual(grant["backend_token"], self.secrets["grants.backend_token"])
        self.assertEqual(store.one("SELECT * FROM cookies")["backend_cookie"], self.secrets["cookies.backend_cookie"])

    def assert_no_plaintext(self):
        for path in self.path.parent.glob("broker.sqlite*"):
            data = path.read_bytes()
            for secret in (*self.secrets.values(), "public-grant"):
                self.assertNotIn(secret.encode(), data, path.name)

    def test_database_copy_has_no_usable_credentials(self):
        self.populate()
        self.assert_credentials(self.store)
        self.store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.assert_no_plaintext()
        # A copied DB with a different key fails closed; no fallback regenerates it.
        copy_dir = self.root / "copy"
        copy_dir.mkdir()
        copied = copy_dir / "broker.sqlite"
        shutil.copyfile(self.path, copied)
        wrong_key = self.root / "wrong-key"
        wrong_key.write_text(os.urandom(32).hex())
        with self.assertRaisesRegex(ValueError, "authentication failed"):
            Store(str(copied), wrong_key)
        raw = sqlite3.connect(copied)
        try:
            self.assertEqual(raw.execute("SELECT count(*) FROM machines").fetchone()[0], 1)
        finally:
            raw.close()
        second = Store(str(copied), self.key)
        self.assert_credentials(second)
        second.db.close()
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(ValueError, "required"):
            Store(str(copied))

    def test_a_new_database_is_stamped_and_an_unknown_one_refused(self):
        self.assertEqual(self.store.db.execute("PRAGMA user_version").fetchone()[0], Store.SCHEMA_VERSION)
        self.populate()
        self.store.db.close()
        raw = sqlite3.connect(self.path)
        try:
            # Rows without a schema version: not a database this broker wrote.
            raw.execute("PRAGMA user_version=0")
            raw.commit()
        finally:
            raw.close()
        with self.assertRaisesRegex(ValueError, "no schema version"):
            Store(str(self.path), self.key)
        raw = sqlite3.connect(self.path)
        try:
            raw.execute("PRAGMA user_version=99")
            raw.commit()
        finally:
            raw.close()
        with self.assertRaisesRegex(ValueError, "Unsupported broker database version"):
            Store(str(self.path), self.key)
        raw = sqlite3.connect(self.path)
        try:
            raw.execute(f"PRAGMA user_version={Store.SCHEMA_VERSION}")
            raw.commit()
        finally:
            raw.close()
        self.store = Store(str(self.path), self.key)
        self.assert_credentials(self.store)

    def test_an_older_database_gains_the_columns_added_since(self):
        self.populate()
        self.store.execute("INSERT INTO relay_logins(run_id,machine,protocol) VALUES('run-1','m_test',1)")
        self.store.db.close()

        def columns():
            raw = sqlite3.connect(self.path)
            try:
                return [row[1] for row in raw.execute("PRAGMA table_info(relay_logins)")]
            finally:
                raw.close()

        def change(*statements):
            raw = sqlite3.connect(self.path)
            try:
                for statement in statements:
                    raw.execute(statement)
                raw.commit()
            finally:
                raw.close()
        # As a broker that predates the column wrote it; a database of an unknown version is refused untouched.
        change("ALTER TABLE relay_logins DROP COLUMN capabilities", "PRAGMA user_version=99")
        with self.assertRaisesRegex(ValueError, "Unsupported broker database version"):
            Store(str(self.path), self.key)
        self.assertEqual(columns(), ["run_id", "machine", "protocol"])
        change(f"PRAGMA user_version={Store.SCHEMA_VERSION}")
        # Nor is one opened with the wrong key changed.
        wrong_key = self.root / "wrong-key"
        wrong_key.write_text(os.urandom(32).hex())
        with self.assertRaisesRegex(ValueError, "authentication failed"):
            Store(str(self.path), wrong_key)
        self.assertEqual(columns(), ["run_id", "machine", "protocol"])
        self.store = Store(str(self.path), self.key)
        self.assertEqual(columns(), ["run_id", "machine", "protocol", "capabilities"])
        self.assertEqual(self.store.one("SELECT * FROM relay_logins"),
                         {"run_id": "run-1", "machine": "m_test", "protocol": 1, "capabilities": None})
        self.assert_credentials(self.store)

    def test_a_column_added_by_another_process_meanwhile_is_accepted(self):
        self.populate()
        self.store.db.close()
        # Another broker or admin process adds the column between this one's check and its ALTER.
        real = Store.columns
        calls = []

        def columns(store, table):
            calls.append(table)
            return set() if len(calls) == 1 else real(store, table)
        with patch.object(Store, "columns", columns):
            self.store = Store(str(self.path), self.key)
        # Each added column is checked; the first, whose ALTER failed, once more.
        self.assertEqual(calls, ["relay_logins", "relay_logins", "grants", "audit"])
        self.assert_credentials(self.store)

    def test_grants_name_their_machine(self):
        self.populate()
        self.assertIsNone(self.store.grant("g_test")["machine_name"])
        self.store.execute("UPDATE machines SET name='laptop' WHERE id='m_test'")
        self.assertEqual(self.store.grant("g_test")["machine_name"], "laptop")
        self.assertEqual(self.store.grant("g_test")["owner"], "owner")

    def test_tampering_and_swapping_values_is_rejected(self):
        sealed = self.store.seal("secret", "machines.secret", "m_a")
        for field, identity in (("machines.secret", "m_b"), ("grants.backend_token", "m_a")):
            with self.assertRaisesRegex(ValueError, "authentication failed"):
                self.store.unseal(sealed, field, identity)
        with self.assertRaisesRegex(ValueError, "authentication failed"):
            self.store.unseal(sealed[:-2] + "AA", "machines.secret", "m_a")
        with self.assertRaisesRegex(ValueError, "authentication failed"):
            self.store.unseal("plaintext", "machines.secret", "m_a")

    def test_key_must_be_separate_and_correct_size(self):
        with self.assertRaisesRegex(ValueError, "outside"):
            Store(str(self.path), self.path.parent / "key")
        self.key.write_text("ab")
        with self.assertRaisesRegex(ValueError, "32-byte"):
            Store(str(self.path), self.key)
        self.key.write_text("not hex")
        with self.assertRaisesRegex(ValueError, "32-byte"):
            Store(str(self.path), self.key)


class StoreExtensionTests(unittest.TestCase):
    """Tables an extension keeps in the broker's database, with their own versioned migrations."""
    NOTES = ["CREATE TABLE notes (id TEXT PRIMARY KEY, body TEXT NOT NULL)",
             ["ALTER TABLE notes ADD COLUMN at REAL", "CREATE INDEX notes_at ON notes(at)"]]

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        (root / "data").mkdir()
        self.path = root / "data" / "broker.sqlite"
        self.key = root / "key"
        self.key.write_text(os.urandom(32).hex())

    def open(self, *extensions, key=None):
        store = Store(str(self.path), key or self.key, extensions=extensions)
        self.addCleanup(store.db.close)
        return store

    def notes(self, count=2):
        return Extension("notes", self.NOTES[:count], [("notes", "body", "id")])

    def version(self, store):
        row = store.one("SELECT version FROM extension_versions WHERE name='notes'")
        return row["version"] if row else 0

    def test_migrations_apply_once_each_and_in_order(self):
        store = self.open(self.notes(1))
        self.assertEqual(self.version(store), 1)
        store.execute("INSERT INTO notes(id,body) VALUES('n1',?)", (store.seal("private note", "notes.body", "n1"),))
        store.db.close()
        # A later release adds a migration: only that one runs.
        store = self.open(self.notes(2))
        self.assertEqual(self.version(store), 2)
        self.assertEqual(store.columns("notes"), {"id", "body", "at"})
        self.assertIsNotNone(store.one("SELECT name FROM sqlite_master WHERE type='index' AND name='notes_at'"))
        self.assertEqual(store.unseal(store.one("SELECT body FROM notes")["body"], "notes.body", "n1"), "private note")
        store.db.close()
        # Opening it again runs none (the first would fail: its table exists).
        self.assertEqual(self.version(self.open(self.notes(2))), 2)

    def test_a_newer_database_or_another_key_is_refused(self):
        store = self.open(self.notes(2))
        store.execute("INSERT INTO notes(id,body) VALUES('n1',?)", (store.seal("private note", "notes.body", "n1"),))
        store.db.close()
        with self.assertRaisesRegex(ValueError, r"notes tables are newer \(version 2\) than this broker knows \(1\)"):
            self.open(self.notes(1))
        # The extension's sealed values are checked with the key, as the broker's own are.
        other = Path(self.temp.name) / "other-key"
        other.write_text(os.urandom(32).hex())
        with self.assertRaisesRegex(ValueError, "authentication failed"):
            self.open(self.notes(2), key=other)
        # Without the extension, the broker's own tables still open.
        self.open()

    def test_a_failing_migration_changes_nothing(self):
        self.open(self.notes(1)).db.close()
        broken = Extension("notes", [self.NOTES[0], ["ALTER TABLE notes ADD COLUMN at REAL", "CREATE TABLE notes (x)"]])
        with self.assertRaises(sqlite3.OperationalError):
            self.open(broken)
        store = self.open()
        self.assertEqual((self.version(store), store.columns("notes")), (1, {"id", "body"}))

    def test_a_sealed_column_may_hold_null(self):
        optional = Extension("notes", ["CREATE TABLE notes (id TEXT PRIMARY KEY, body TEXT)"], [("notes", "body", "id")])
        store = self.open(optional)
        store.execute("INSERT INTO notes(id,body) VALUES('n1',NULL)")
        store.execute("INSERT INTO notes(id,body) VALUES('n2',?)", (store.seal("private note", "notes.body", "n2"),))
        store.db.close()
        store = self.open(optional)
        self.assertEqual(store.unseal(store.one("SELECT body FROM notes WHERE id='n2'")["body"], "notes.body", "n2"),
                         "private note")

    def test_extension_names_are_plain_and_distinct(self):
        for name in ("Notes", "1notes", "my-notes", "", None):
            with self.assertRaises(ValueError, msg=name):
                self.open(Extension(name, []))
        with self.assertRaisesRegex(ValueError, "its own name"):
            self.open(Extension("notes", []), Extension("notes", []))

    def test_a_migration_is_one_statement_or_a_list(self):
        trigger = "CREATE TRIGGER t_mark AFTER INSERT ON t BEGIN UPDATE t SET a = a || ';'; END"
        store = self.open(Extension("marks", [["CREATE TABLE t (a TEXT DEFAULT 'x;y')", trigger]]))
        store.execute("INSERT INTO t DEFAULT VALUES")
        self.assertEqual(store.one("SELECT a FROM t")["a"], "x;y;")
        store.db.close()
        # Several statements in one string are refused, and nothing of them is kept.
        with self.assertRaises(sqlite3.ProgrammingError):
            self.open(Extension("more", ["CREATE TABLE u (a); CREATE TABLE v (a)"]))
        self.assertNotIn("u", {row["name"] for row in self.open().all("SELECT name FROM sqlite_master")})
