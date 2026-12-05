##############################################################################
#
# Copyright (c) 2026 Zope Foundation and Contributors.
# All Rights Reserved.
#
# This software is subject to the provisions of the Zope Public License,
# Version 2.1 (ZPL).  A copy of the ZPL should accompany this distribution.
# THIS SOFTWARE IS PROVIDED "AS IS" AND ANY AND ALL EXPRESS OR IMPLIED
# WARRANTIES ARE DISCLAIMED, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
# WARRANTIES OF TITLE, MERCHANTABILITY, AGAINST INFRINGEMENT, AND FITNESS
# FOR A PARTICULAR PURPOSE
#
##############################################################################
"""Tests for the ``isolated_exports`` option of ``ZODB.DB``.

A database opened with ``ZODB.DB(storage, isolated_exports=(a, b))``
treats the objects reachable from each of two existing root objects
(through ordinary in-database strong references; weak references don't
count) as two groups that must stay disjoint and free of dangling
strong references.  The groups are validated when the database is
opened and again after every transaction, including the transactions
arranged by ``db.undo``/``db.undoMultiple``.  The two roots can then be
exported separately with ``Connection.exportFile``.
"""
import io
import threading
import unittest
from base64 import decodebytes

import transaction
from persistent.mapping import PersistentMapping
from persistent.wref import WeakRef

import ZODB
import ZODB.MappingStorage
import ZODB.tests.util
from ZODB import POSException
from ZODB.Connection import TransactionMetaData
from ZODB.FileStorage import FileStorage
from ZODB.serialize import referencesf
from ZODB.utils import p64


class IsolatedExportsTests(ZODB.tests.util.TestCase):

    def _make_storage(self, name=None):
        if name is None:
            name = 'iso-%s.fs' % self._testMethodName
        return FileStorage(name, create=True)

    def _populate(self, db):
        # Build two disjoint groups rooted at root['a'] and root['b'].
        conn = db.open()
        root = conn.root()
        root['a'] = PersistentMapping()
        root['b'] = PersistentMapping()
        root['a']['child'] = PersistentMapping({'x': 1})
        root['a']['child']['sub'] = PersistentMapping({'deep': True})
        root['b']['child'] = PersistentMapping({'y': 2})
        transaction.commit()
        oid_a = root['a']._p_oid
        oid_b = root['b']._p_oid
        conn.close()
        return oid_a, oid_b

    def _open(self, fs_name=None, oids=None):
        if oids is None:
            oids = self._oids
        if fs_name is None:
            fs_name = self._fs_name
        return ZODB.DB(FileStorage(fs_name), isolated_exports=oids)

    def setUp(self):
        ZODB.tests.util.TestCase.setUp(self)
        self._fs_name = 'iso-%s.fs' % self._testMethodName
        db = ZODB.DB(self._make_storage(self._fs_name))
        self._oids = self._populate(db)
        db.close()
        self.db = self._open()

    def tearDown(self):
        if self.db is not None:
            self.db.close()
        ZODB.tests.util.TestCase.tearDown(self)

    def _undo_id(self, tid):
        for entry in self.db.undoLog():
            if decodebytes(entry['id'] + b'\n') == tid:
                return entry['id']
        self.fail('no undoable transaction with tid %r' % (tid,))

    # ------------------------------------------------------------------
    # Configuration validation
    # ------------------------------------------------------------------

    def test_usage_and_exports(self):
        # The two roots export separately and each export contains
        # exactly its own group.
        conn = self.db.open()
        oid_a, oid_b = self._oids
        fa = io.BytesIO()
        self.assertIs(conn.exportFile(oid_a, fa), fa)
        fb = io.BytesIO()
        conn.exportFile(oid_b, fb)
        data_a, data_b = fa.getvalue(), fb.getvalue()
        self.assertTrue(data_a.startswith(b'ZEXP'))
        self.assertTrue(data_b.startswith(b'ZEXP'))
        self.assertNotEqual(data_a, data_b)

        # The group-a export reaches its child but not group b.
        a_child = conn.root()['a']['child']._p_oid
        b_child = conn.root()['b']['child']._p_oid
        self.assertIn(a_child, data_a)
        self.assertNotIn(b_child, data_a)
        self.assertIn(b_child, data_b)
        self.assertNotIn(a_child, data_b)

        # With no stream, a temporary stream is created and returned.
        f = conn.exportFile(oid_a)
        f.seek(0)
        self.assertEqual(f.read(4), b'ZEXP')
        conn.close()

    def test_requires_filestorage(self):
        ms = ZODB.MappingStorage.MappingStorage()
        with self.assertRaises(ValueError):
            ZODB.DB(ms, isolated_exports=self._oids)

    def test_rejects_dangling_reference_at_construction(self):
        # A group whose committed graph contains a strong reference to a
        # missing object cannot be opened with isolation.
        self.db.close()
        plain = ZODB.DB(FileStorage(self._fs_name))
        conn = plain.open()
        holder = PersistentMapping()
        victim = PersistentMapping({'gone': 1})
        conn.root()['a']['holder'] = holder
        holder['v'] = victim
        transaction.commit()
        holder_oid, victim_oid = holder._p_oid, victim._p_oid
        conn.close()
        plain.close()

        missing = b'\xde\xad\xbe\xef\xde\xad\xbe\xef'
        fs = FileStorage(self._fs_name)
        try:
            real = fs.load(holder_oid)[0]
            dangle = real.replace(victim_oid, missing)
            self.assertIn(missing, referencesf(dangle))
            from ZODB import mvccadapter as mvcc
            adapter = mvcc.MVCCAdapter(fs)
            inst = adapter.new_instance()
            meta = TransactionMetaData(b'', 'dangle at construction', {})
            inst.tpc_begin(meta)
            old = fs.load(holder_oid)[1]
            inst.store(holder_oid, old, dangle, b'', meta)
            inst.tpc_vote(meta)
            inst.tpc_finish(meta)
            inst.release()
        finally:
            fs.close()

        fs = FileStorage(self._fs_name)
        try:
            with self.assertRaises(ValueError):
                ZODB.DB(fs, isolated_exports=self._oids)
        finally:
            fs.close()
        self.db = None

    def test_requires_writable_storage(self):
        self.db.close()
        fs = FileStorage(self._fs_name, read_only=True)
        try:
            with self.assertRaises(ValueError):
                ZODB.DB(fs, isolated_exports=self._oids)
        finally:
            fs.close()
        self.db = self._open()  # reopen for tearDown

    def test_requires_no_blobs(self):
        blob_name = 'blobs-%s' % self._testMethodName
        fs = FileStorage(blob_name + '.fs', create=True, blob_dir=blob_name)
        try:
            with self.assertRaises(ValueError):
                ZODB.DB(fs, isolated_exports=self._oids)
        finally:
            fs.close()

    def test_rejects_bad_oid_shapes(self):
        oid_a, oid_b = self._oids
        for bad in (oid_a,
                    (b'short', oid_b),
                    (oid_a, b'short'),
                    (oid_a, 7),
                    (oid_a,)):
            self.db.close()
            fs = FileStorage(self._fs_name)
            try:
                with self.assertRaises(ValueError):
                    ZODB.DB(fs, isolated_exports=bad)
            finally:
                fs.close()
            self.db = self._open()

    def test_rejects_missing_root(self):
        self.db.close()
        fs = FileStorage(self._fs_name)
        try:
            with self.assertRaises(ValueError):
                ZODB.DB(fs, isolated_exports=(p64(1 << 50),
                                              self._oids[1]))
        finally:
            fs.close()
        self.db = self._open()

    def test_rejects_overlapping_groups_at_construction(self):
        # Make the groups overlap through a database that has no
        # isolation configured, then an isolated database must refuse to
        # open on the same storage.
        self.db.close()
        plain = ZODB.DB(FileStorage(self._fs_name))
        conn = plain.open()
        conn.root()['a']['shared'] = conn.root()['b']['child']
        transaction.commit()
        conn.close()
        plain.close()

        fs = FileStorage(self._fs_name)
        try:
            with self.assertRaises(ValueError):
                ZODB.DB(fs, isolated_exports=self._oids)
        finally:
            fs.close()
        self.db = None  # the graph is now overlapping; keep it closed

    def test_failed_construction_leaves_storage_usable(self):
        # After a refused configuration, the same storage still opens
        # with the correct configuration once the graph is fine.
        self.db.close()
        fs = FileStorage(self._fs_name)
        try:
            with self.assertRaises(ValueError):
                ZODB.DB(fs, isolated_exports=(p64(99), self._oids[1]))
        finally:
            fs.close()
        self.db = self._open()
        conn = self.db.open()
        self.assertEqual(conn.root()['a']['child']['x'], 1)
        conn.close()

    # ------------------------------------------------------------------
    # Graph semantics
    # ------------------------------------------------------------------

    def test_weak_references_do_not_count(self):
        conn = self.db.open()
        target = conn.root()['b']['child']
        conn.root()['a']['w'] = WeakRef(target)
        transaction.commit()  # legal: weak refs are not followed
        conn.close()
        conn = self.db.open()
        self.assertEqual(conn.root()['a']['w']()['y'], 2)
        conn.close()

    def test_cycles_and_multiple_paths_are_fine(self):
        conn = self.db.open()
        root = conn.root()
        root['a']['child']['back'] = root['a']
        root['a']['again'] = root['a']['child']
        transaction.commit()
        conn.close()

    def test_move_object_with_descendants_between_groups(self):
        conn = self.db.open()
        moved = conn.root()['b'].pop('child')
        conn.root()['a']['moved'] = moved
        transaction.commit()
        conn.close()
        conn = self.db.open()
        self.assertEqual(dict(conn.root()['b']), {})
        self.assertEqual(conn.root()['a']['moved']['y'], 2)
        conn.close()

    # ------------------------------------------------------------------
    # Transaction-time enforcement
    # ------------------------------------------------------------------

    def test_overlap_transaction_rejected_and_not_stored(self):
        ltid = self.db.storage.lastTransaction()
        conn = self.db.open()
        conn.root()['a']['alias'] = conn.root()['b']['child']
        with self.assertRaises(POSException.ConflictError):
            transaction.commit()
        transaction.abort()
        conn.close()
        # Nothing landed in the storage.
        self.assertEqual(self.db.storage.lastTransaction(), ltid)
        conn = self.db.open()
        self.assertNotIn('alias', conn.root()['a'])
        conn.close()

    def test_dangling_reference_transaction_rejected(self):
        # Rewrite a real pickle to point at an oid that doesn't exist and
        # store it through an MVCC instance; the enforcer must reject.
        conn = self.db.open()
        holder = PersistentMapping()
        victim = PersistentMapping({'gone': 1})
        conn.root()['a']['holder'] = holder
        holder['v'] = victim
        transaction.commit()
        holder_oid, victim_oid = holder._p_oid, victim._p_oid
        conn.close()

        real = self.db.storage.load(holder_oid)[0]
        missing = b'\xde\xad\xbe\xef\xde\xad\xbe\xef'
        dangle = real.replace(victim_oid, missing)
        self.assertIn(missing, referencesf(dangle))

        inst = self.db._mvcc_storage.new_instance()
        meta = TransactionMetaData(b'', 'dangle', {})
        inst.tpc_begin(meta)
        old = self.db.storage.load(holder_oid)[1]
        inst.store(holder_oid, old, dangle, b'', meta)
        try:
            with self.assertRaises(POSException.ConflictError):
                inst.tpc_vote(meta)
            inst.tpc_abort(meta)
        finally:
            inst.release()

        conn = self.db.open()
        self.assertEqual(conn.root()['a']['holder']['v']['gone'], 1)
        conn.close()

    def test_removing_group_root_is_rejected(self):
        # An undo record that un-creates a group root must be rejected.
        oid_a, _ = self._oids
        raw = self.db.storage
        enforcer = self.db._isolated_exports_enforcer
        from ZODB.FileStorage.format import DataHeader
        inst = self.db._mvcc_storage.undo_instance()
        meta = TransactionMetaData(b'', 'uncreate root', {})
        inst.tpc_begin(meta)
        here = raw._pos + raw._tfile.tell() + raw._thl
        raw._tindex[oid_a] = here
        header = DataHeader(oid_a, raw._tid,
                            raw._index_get(oid_a, 0), raw._pos, 0, 0)
        raw._tfile.write(header.asString())
        raw._tfile.write(b'\x00' * 8)  # zero backpointer
        raw.tpc_vote(meta)
        try:
            with self.assertRaises(POSException.ConflictError):
                enforcer.vote(meta)
            inst.tpc_abort(meta)
        finally:
            inst.close()

    def test_concurrent_connections_second_overlap_rejected(self):
        c1 = self.db.open()
        c2 = self.db.open()
        # First connection legally moves b's child into a.
        moved = c1.root()['b'].pop('child')
        c1.root()['a']['moved'] = moved
        transaction.commit()
        c1.close()
        # Second connection still has the old view; its change is legal
        # from that view but overlaps once c1's commit is considered.
        c2.root()['b']['stale'] = c2.root()['a']['moved']
        with self.assertRaises(POSException.ConflictError):
            transaction.commit()
        transaction.abort()
        c2.close()
        conn = self.db.open()
        self.assertNotIn('stale', conn.root()['b'])
        conn.close()

    # ------------------------------------------------------------------
    # Undo
    # ------------------------------------------------------------------

    def test_legal_undo(self):
        conn = self.db.open()
        moved = conn.root()['b'].pop('child')
        conn.root()['a']['undo_me'] = moved
        transaction.commit()
        move_tid = self.db.storage.lastTransaction()
        conn.close()
        self.db.undo(self._undo_id(move_tid))
        transaction.commit()
        conn = self.db.open()
        self.assertNotIn('undo_me', conn.root()['a'])
        self.assertEqual(conn.root()['b']['child']['y'], 2)
        conn.close()

    def test_undo_multiple_illegal_is_rejected(self):
        # Create child2 in b, move it into a, then undo the creation.
        conn = self.db.open()
        conn.root()['b']['child2'] = PersistentMapping({'z': 3})
        transaction.commit()
        setup_tid = self.db.storage.lastTransaction()
        moved = conn.root()['b'].pop('child2')
        conn.root()['a']['c2'] = moved
        transaction.commit()
        conn.close()
        ltid = self.db.storage.lastTransaction()
        self.db.undoMultiple([self._undo_id(setup_tid)])
        # Either the storage rejects the undo outright, or it accepts
        # the records and the isolated-export enforcer rejects them; in
        # both cases nothing may land.
        try:
            transaction.commit()
        except (POSException.ConflictError, POSException.UndoError):
            transaction.abort()
        else:
            self.fail('undo was not rejected')
        self.assertEqual(self.db.storage.lastTransaction(), ltid)
        conn = self.db.open()
        self.assertEqual(conn.root()['a']['c2']['z'], 3)
        conn.close()

    # ------------------------------------------------------------------
    # Reopen / persistence of the committed graph
    # ------------------------------------------------------------------

    def test_reopen_validates_committed_graph(self):
        # Move an object, close, reopen with the same configuration.
        conn = self.db.open()
        moved = conn.root()['b'].pop('child')
        conn.root()['a']['moved'] = moved
        transaction.commit()
        conn.close()
        self.db.close()
        self.db = ZODB.DB(FileStorage(self._fs_name),
                          isolated_exports=self._oids)
        conn = self.db.open()
        self.assertEqual(conn.root()['a']['moved']['y'], 2)
        f = io.BytesIO()
        conn.exportFile(self._oids[0], f)
        self.assertTrue(f.getvalue().startswith(b'ZEXP'))
        conn.close()

    # ------------------------------------------------------------------
    # Export semantics
    # ------------------------------------------------------------------

    def test_export_ignores_uncommitted_and_savepoint_changes(self):
        conn = self.db.open()
        before = io.BytesIO()
        conn.exportFile(self._oids[0], before)
        committed = before.getvalue()

        conn.root()['a']['uncommitted'] = PersistentMapping({'n': 1})
        sp = conn.transaction_manager.get().savepoint()
        after = io.BytesIO()
        conn.exportFile(self._oids[0], after)
        self.assertEqual(after.getvalue(), committed)

        sp.rollback()
        after2 = io.BytesIO()
        conn.exportFile(self._oids[0], after2)
        self.assertEqual(after2.getvalue(), committed)
        transaction.abort()
        conn.close()

    def test_export_rejects_other_oid_and_historical_connection(self):
        conn = self.db.open()
        root_oid = conn.root()._p_oid
        # Other oid on a normal connection -> ExportError, stream
        # untouched.
        stream = io.BytesIO(b'KEEP')
        with self.assertRaises(POSException.ExportError):
            conn.exportFile(root_oid, stream)
        self.assertEqual(stream.getvalue(), b'KEEP')
        conn.close()

        historical = self.db.open(before=self.db.lastTransaction())
        try:
            stream = io.BytesIO(b'KEEP')
            with self.assertRaises(POSException.ExportError):
                historical.exportFile(self._oids[0], stream)
            self.assertEqual(stream.getvalue(), b'KEEP')
        finally:
            historical.close()

    def test_export_blocked_in_stream_write_allows_concurrent_commit(self):
        started = threading.Event()
        release = threading.Event()
        errors = []

        class BlockingStream:
            def __init__(self):
                self.parts = []

            def write(self, data):
                self.parts.append(data)
                if data == b'ZEXP':
                    started.set()
                    if not release.wait(10):
                        raise RuntimeError('timeout')
                return len(data)

            def writelines(self, items):
                for item in items:
                    self.write(item)

        def do_export():
            conn = self.db.open()
            try:
                stream = BlockingStream()
                conn.exportFile(self._oids[0], stream)
                self._exported = b''.join(stream.parts)
            except Exception as exc:  # pragma: no cover - debugging
                errors.append(exc)
            finally:
                conn.close()

        thread = threading.Thread(target=do_export)
        thread.start()
        self.assertTrue(started.wait(10))
        # While the export is stuck inside the caller's write, a
        # different connection can still commit a legal change.
        other = self.db.open()
        other.root()['a']['note'] = 'concurrent'
        transaction.commit()
        other.close()
        release.set()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(self._exported.startswith(b'ZEXP'))

    # ------------------------------------------------------------------
    # Configuration file
    # ------------------------------------------------------------------

    def test_zconfig_option(self):
        from ZODB.config import (
            databaseFromString, isolated_exports_from_string)
        oid_a, oid_b = self._oids
        self.assertEqual(
            isolated_exports_from_string('1 2'),
            (p64(1), p64(2)))
        self.assertEqual(
            isolated_exports_from_string('0x03 0x04'),
            (p64(3), p64(4)))
        with self.assertRaises(ValueError):
            isolated_exports_from_string('1')
        conf = """
        <zodb>
          <filestorage>
            path %s
          </filestorage>
          isolated-exports %d %d
        </zodb>
        """ % (self._fs_name,
               int.from_bytes(oid_a, 'big'),
               int.from_bytes(oid_b, 'big'))
        self.db.close()
        configured = databaseFromString(conf)
        try:
            conn = configured.open()
            f = io.BytesIO()
            conn.exportFile(oid_a, f)
            self.assertTrue(f.getvalue().startswith(b'ZEXP'))
            conn.close()
        finally:
            configured.close()
        self.db = None  # already closed


def test_suite():
    return unittest.defaultTestLoader.loadTestsFromTestCase(
        IsolatedExportsTests)
