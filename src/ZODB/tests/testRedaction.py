##############################################################################
#
# Copyright (c) 2001, 2002 Zope Foundation and Contributors.
# All Rights Reserved.
#
# This software is subject to the provisions of the Zope Public License,
# Version 2.1 (ZPL).  A copy of the ZPL should accompany this distribution.
# THIS SOFTWARE IS PROVIDED "AS IS" AND ANY AND ALL EXPRESS OR IMPLIED
# WARRANTIES ARE DISCLAIMED, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
# WARRANTIES OF TITLE, MERCHANTABILITY, AGAINST INFRINGEMENT, AND FITNESS
# FOR A PARTICULAR PURPOSE.
#
##############################################################################
"""Tests for DB.redact_history (sealing object history).

``db.redact_history(oid, through_tid)`` seals the revisions of the
object ``oid`` stored by transactions with tids less than or equal to
``through_tid``::

    db = ZODB.DB('data.fs')
    conn = db.open()
    conn.root()['doc'] = 'sensitive'
    transaction.commit()
    sensitive_tid = conn.root()['doc']._p_serial
    conn.root()['doc'] = 'redacted'
    transaction.commit()
    db.redact_history(conn.root()['doc']._p_oid, sensitive_tid)

Sealed revisions no longer show up in ``db.history``, can't be read
through historical connections (``db.open(at=...)`` or
``db.open(before=...)``) or ``FileStorage.loadSerial``/``loadBefore``,
and transactions involving them can't be undone.  The redaction
survives closing and reopening the storage, and packing the database.
"""
import unittest
from base64 import decodebytes

import transaction
from persistent.mapping import PersistentMapping

import ZODB
import ZODB.MappingStorage
import ZODB.tests.util
from ZODB import POSException
from ZODB.FileStorage import FileStorage
from ZODB.utils import p64


class RedactionTests(ZODB.tests.util.TestCase):

    def setUp(self):
        ZODB.tests.util.TestCase.setUp(self)
        self.db = ZODB.DB('redaction.fs')

    def tearDown(self):
        self.db.close()
        ZODB.tests.util.TestCase.tearDown(self)

    def _make_revisions(self, name='obj', values=list(range(5))):
        # Store an object and give it a number of revisions, one
        # transaction per value.  Return its oid and the list of the
        # transaction tids of its revisions, oldest first.
        conn = self.db.open()
        root = conn.root()
        root[name] = PersistentMapping()
        transaction.commit()
        oid = root[name]._p_oid
        tids = []
        for value in values:
            root[name]['v'] = value
            transaction.commit()
            tids.append(root[name]._p_serial)
        conn.close()
        return oid, tids

    def _undo_id(self, tid):
        # Find the undo id of the transaction with the given tid.
        for entry in self.db.undoLog():
            if decodebytes(entry['id'] + b'\n') == tid:
                return entry['id']
        self.fail('no undoable transaction with tid %r' % (tid,))

    def test_usage(self):
        # db.redact_history(oid, through_tid) seals the revisions of
        # oid with tids not later than through_tid.
        oid, tids = self._make_revisions()
        self.assertEqual(self.db.redact_history(oid, tids[2]), None)

        # Sealed revisions are left out of db.history and don't count
        # toward the requested size.
        h = self.db.history(oid, size=5)
        self.assertEqual([d['tid'] for d in h], tids[3:][::-1])
        h = self.db.history(oid, size=2)
        self.assertEqual([d['tid'] for d in h], tids[3:][::-1][:2])

        storage = self.db.storage

        # Sealed revisions can't be loaded by serial; loadBefore
        # returns None when it would return one of them.
        for tid in tids[:3]:
            self.assertRaises(POSException.POSKeyError,
                              storage.loadSerial, oid, tid)
        self.assertEqual(storage.loadBefore(oid, tids[3]), None)

        # Historical connections can't see sealed revisions, whether
        # opened with at= or with before=.
        for kw in dict(at=tids[2]), dict(before=tids[3]):
            conn = self.db.open(**kw)
            try:
                self.assertRaises(POSException.POSKeyError,
                                  conn.get, oid)
            finally:
                conn.close()

        # The current revision and revisions newer than the sealed
        # range are unaffected.
        conn = self.db.open()
        self.assertEqual(conn.root()['obj']['v'], 4)
        conn.close()
        self.assertEqual(storage.loadSerial(oid, tids[4]),
                         storage.load(oid)[0])
        self.assertEqual(storage.loadBefore(oid, tids[4])[1], tids[3])

    def test_other_objects_unaffected(self):
        # Objects stored by the very same transactions as the sealed
        # revisions can still be looked up, historically and currently.
        conn = self.db.open()
        root = conn.root()
        root['obj'] = PersistentMapping()
        root['other'] = PersistentMapping()
        transaction.commit()
        oid = root['obj']._p_oid
        other_oid = root['other']._p_oid
        tids = []
        for i in range(5):
            root['obj']['v'] = root['other']['v'] = i
            transaction.commit()
            tids.append(root['obj']._p_serial)
        conn.close()
        self.db.redact_history(oid, tids[2])

        conn = self.db.open(at=tids[1])
        try:
            self.assertRaises(POSException.POSKeyError, conn.get, oid)
            self.assertEqual(conn.get(other_oid)['v'], 1)
        finally:
            conn.close()

        conn = self.db.open()
        self.assertEqual(conn.root()['other']['v'], 4)
        conn.close()
        h = self.db.history(other_oid, size=10)
        self.assertEqual(len(h), 6)  # creation + 5 updates

    def test_cached_historical_connection(self):
        # A historical connection that cached an object before its
        # revision was sealed can't serve it anymore either.
        oid, tids = self._make_revisions()
        conn = self.db.open(at=tids[1])
        self.assertEqual(conn.get(oid)['v'], 1)  # now it's cached
        self.db.redact_history(oid, tids[1])
        try:
            self.assertRaises(POSException.POSKeyError, conn.get, oid)
        finally:
            conn.close()

    def test_invalid_arguments(self):
        oid, tids = self._make_revisions()
        self.db.redact_history(oid, tids[1])
        redactions = dict(self.db.storage._redactions)

        # The arguments must be 8-byte byte strings.
        for bad_oid in b'short', b'too-long-oid', 1, None:
            self.assertRaises(ValueError,
                              self.db.redact_history, bad_oid, tids[0])
        for bad_tid in b'short', b'too-long-tid', 1, None:
            self.assertRaises(ValueError,
                              self.db.redact_history, oid, bad_tid)
        # The oid must exist.
        self.assertRaises(ValueError,
                          self.db.redact_history, p64(1 << 40), tids[0])
        # through_tid must be less than the tid of the current revision.
        self.assertRaises(ValueError,
                          self.db.redact_history, oid, tids[-1])
        self.assertRaises(ValueError,
                          self.db.redact_history, oid,
                          b'\xff' * 8)
        # The failed calls left the sealed range unchanged.
        self.assertEqual(self.db.storage._redactions, redactions)

    def test_invalid_storage(self):
        oid, tids = self._make_revisions()

        # Only writable FileStorages without blobs are supported.
        db = ZODB.MappingStorage.DB()
        try:
            self.assertRaises(ValueError,
                              db.redact_history, oid, tids[0])
        finally:
            db.close()

        fs = FileStorage('blobs.fs', create=True, blob_dir='blobs')
        db = ZODB.DB(fs)
        try:
            self.assertRaises(ValueError,
                              db.redact_history, oid, tids[0])
        finally:
            db.close()

        self.db.close()
        fs = FileStorage('redaction.fs', read_only=True)
        db = ZODB.DB(fs)
        try:
            self.assertRaises(ValueError,
                              db.redact_history, oid, tids[0])
        finally:
            db.close()
        # Reopen for tearDown.
        self.db = ZODB.DB('redaction.fs')

    def test_max_cutoff(self):
        # Repeated calls keep the widest (newest) sealed range.
        oid, tids = self._make_revisions()
        self.db.redact_history(oid, tids[2])
        self.db.redact_history(oid, tids[1])
        self.assertEqual(self.db.storage._redactions[oid], tids[2])
        self.db.redact_history(oid, tids[3])
        self.assertEqual(self.db.storage._redactions[oid], tids[3])
        h = self.db.history(oid, size=5)
        self.assertEqual([d['tid'] for d in h], [tids[4]])

    def test_undo(self):
        # Undoing a transaction that recorded a sealed revision, or
        # that builds directly on one, raises UndoError and has no
        # effect.
        oid, tids = self._make_revisions()
        self.db.redact_history(oid, tids[2])

        # tids[0..2] recorded sealed revisions; tids[3] builds on a
        # sealed revision.
        for tid in tids[:4]:
            self.db.undo(self._undo_id(tid))
            self.assertRaises(POSException.UndoError, transaction.commit)
            transaction.abort()
            conn = self.db.open()
            self.assertEqual(conn.root()['obj']['v'], 4)
            conn.close()

        # Undoing the newest transaction still works.
        self.db.undo(self._undo_id(tids[4]))
        transaction.commit()
        conn = self.db.open()
        self.assertEqual(conn.root()['obj']['v'], 3)
        conn.close()

    def test_undo_multiple(self):
        # A single sealed record poisons a whole multi-transaction undo.
        oid, tids = self._make_revisions()
        other_oid, other_tids = self._make_revisions('other')
        self.db.redact_history(oid, tids[1])

        last_transaction = self.db.storage.lastTransaction()
        self.db.undoMultiple([self._undo_id(other_tids[4]),
                              self._undo_id(tids[0])])
        self.assertRaises(POSException.UndoError, transaction.commit)
        transaction.abort()

        # Nothing was undone at all.
        self.assertEqual(self.db.storage.lastTransaction(),
                         last_transaction)
        conn = self.db.open()
        self.assertEqual(conn.root()['obj']['v'], 4)
        self.assertEqual(conn.root()['other']['v'], 4)
        conn.close()

        # Without the poisoned transaction, the undo goes through.
        self.db.undoMultiple([self._undo_id(other_tids[4])])
        transaction.commit()
        conn = self.db.open()
        self.assertEqual(conn.root()['other']['v'], 3)
        conn.close()

    def test_undo_transaction_with_mixed_records(self):
        # A transaction storing both sealed and unsealed objects can't
        # be undone at all.
        conn = self.db.open()
        root = conn.root()
        root['obj'] = PersistentMapping()
        root['other'] = PersistentMapping()
        transaction.commit()
        oid = root['obj']._p_oid
        tids = []
        for i in range(3):
            root['obj']['v'] = root['other']['v'] = i
            transaction.commit()
            tids.append(root['obj']._p_serial)
        conn.close()

        # Seal obj's first revision.  The transaction with tid tids[0]
        # recorded both obj (now sealed) and other (not sealed).
        self.db.redact_history(oid, tids[0])
        self.db.undo(self._undo_id(tids[0]))
        self.assertRaises(POSException.UndoError, transaction.commit)
        transaction.abort()

        # Nothing was undone, but other can still be read historically.
        conn = self.db.open()
        self.assertEqual(conn.root()['obj']['v'], 2)
        self.assertEqual(conn.root()['other']['v'], 2)
        conn.close()
        conn = self.db.open(at=tids[0])
        try:
            self.assertEqual(conn.root()['other']['v'], 0)
        finally:
            conn.close()

    def test_survives_reopen(self):
        oid, tids = self._make_revisions()
        self.db.redact_history(oid, tids[2])
        self.db.close()

        self.db = ZODB.DB('redaction.fs')
        self.assertEqual(self.db.storage._redactions[oid], tids[2])
        h = self.db.history(oid, size=5)
        self.assertEqual([d['tid'] for d in h], tids[3:][::-1])
        self.assertRaises(POSException.POSKeyError,
                          self.db.storage.loadSerial, oid, tids[2])
        conn = self.db.open(at=tids[2])
        try:
            self.assertRaises(POSException.POSKeyError, conn.get, oid)
        finally:
            conn.close()

    def test_survives_pack(self):
        oid, tids = self._make_revisions()
        self.db.redact_history(oid, tids[2])
        ZODB.tests.util.pack(self.db)
        self.assertEqual(self.db.storage._redactions[oid], tids[2])

        # The redactions also survive the pack on disk.
        self.db.close()
        self.db = ZODB.DB('redaction.fs')
        self.assertEqual(self.db.storage._redactions[oid], tids[2])
        self.assertRaises(POSException.POSKeyError,
                          self.db.storage.loadSerial, oid, tids[2])
        conn = self.db.open()
        self.assertEqual(conn.root()['obj']['v'], 4)
        conn.close()


def test_suite():
    return unittest.defaultTestLoader.loadTestsFromTestCase(RedactionTests)
