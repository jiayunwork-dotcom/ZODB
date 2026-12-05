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
import io

import transaction
from BTrees.OOBTree import OOBTree
from persistent import Persistent
from persistent.mapping import PersistentMapping

import ZODB
import ZODB.FileStorage
import ZODB.MappingStorage
import ZODB.tests.util
from ZODB.POSException import ExportError
from ZODB.POSException import POSKeyError
from ZODB.POSException import TransactionFailedError
from ZODB.utils import p64
from ZODB.utils import u64


class P(Persistent):
    pass


class FailingExportStream:
    """A binary export stream that fails with OSError partway through.

    Reads behave like those of a file until the read position would go
    past ``fail_after`` bytes;  from then on every read raises the same
    OSError instance, simulating a trusted export stream that breaks
    halfway through an import.
    """

    def __init__(self, data, fail_after):
        self._data = data
        self._fail_after = fail_after
        self._pos = 0
        self.exception = OSError("simulated export stream failure")

    def read(self, n=-1):
        if n < 0:
            n = len(self._data) - self._pos
        if self._pos + n > self._fail_after:
            raise self.exception
        chunk = self._data[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk


class ZODBTests(ZODB.tests.util.TestCase):

    def setUp(self):
        ZODB.tests.util.TestCase.setUp(self)
        self._storage = ZODB.FileStorage.FileStorage(
            'ZODBTests.fs', create=1)
        self._db = ZODB.DB(self._storage)

    def tearDown(self):
        self._db.close()
        ZODB.tests.util.TestCase.tearDown(self)

    def populate(self):
        transaction.begin()
        conn = self._db.open()
        root = conn.root()
        root['test'] = pm = PersistentMapping()
        for n in range(100):
            pm[n] = PersistentMapping({0: 100 - n})
        transaction.get().note('created test data')
        transaction.commit()
        conn.close()

    def testExportImport(self, abort_it=False):
        self.populate()
        conn = self._db.open()
        try:
            self.duplicate(conn, abort_it)
        finally:
            conn.close()
        conn = self._db.open()
        try:
            self.verify(conn, abort_it)
        finally:
            conn.close()

    def duplicate(self, conn, abort_it):
        transaction.begin()
        transaction.get().note('duplication')
        root = conn.root()
        ob = root['test']
        assert len(ob) > 10, 'Insufficient test data'
        try:
            import tempfile
            with tempfile.TemporaryFile(prefix="DUP") as f:
                ob._p_jar.exportFile(ob._p_oid, f)
                assert f.tell() > 0, 'Did not export correctly'
                f.seek(0)
                new_ob = ob._p_jar.importFile(f)
                self.assertEqual(new_ob, ob)
                root['dup'] = new_ob
            if abort_it:
                transaction.abort()
            else:
                transaction.commit()
        except:  # noqa: E722 do not use bare 'except'
            transaction.abort()
            raise

    def verify(self, conn, abort_it):
        transaction.begin()
        root = conn.root()
        ob = root['test']
        try:
            ob2 = root['dup']
        except KeyError:
            if abort_it:
                # Passed the test.
                return
            else:
                raise
        else:
            self.assertTrue(not abort_it, 'Did not abort duplication')
        l1 = list(ob.items())
        l1.sort()
        l2 = list(ob2.items())
        l2.sort()
        l1 = list(map(lambda k_v: (k_v[0], k_v[1][0]), l1))
        l2 = list(map(lambda k_v1: (k_v1[0], k_v1[1][0]), l2))
        self.assertEqual(l1, l2)
        self.assertNotEqual(ob._p_oid, ob2._p_oid)
        self.assertEqual(ob._p_jar, ob2._p_jar)
        oids = {}
        for v in ob.values():
            oids[v._p_oid] = 1
        for v in ob2.values():
            assert v._p_oid not in oids, (
                'Did not fully separate duplicate from original')
        transaction.commit()

    def testExportImportAborted(self):
        self.testExportImport(abort_it=True)

    def exportTestData(self, conn):
        # Export the multi-object graph created by populate() and
        # return the export data.
        ob = conn.root()['test']
        f = io.BytesIO()
        ob._p_jar.exportFile(ob._p_oid, f)
        return f.getvalue()

    def testImportFileIsolatedFailureRetriesAndCommits(self):
        # A stream failing halfway through the import reports the
        # failure to the caller without breaking the transaction:
        # uncommitted changes are kept, savepoints made before the
        # import can still be rolled back, and the import can be
        # retried with a complete stream and committed.
        self.populate()
        conn = self._db.open()
        try:
            transaction.begin()
            root = conn.root()
            data = self.exportTestData(conn)

            # Uncommitted changes, before and after a savepoint.
            root['before'] = P()
            root['before'].value = 'keep me'

            # A connection of another database joined to the same
            # transaction, with its own uncommitted change.
            db2 = ZODB.DB(ZODB.FileStorage.FileStorage('Other.fs',
                                                       create=True))
            try:
                conn_same_txn = db2.open()
                conn_same_txn.root()['x'] = 'from the same transaction'

                sp = transaction.savepoint()
                root['after_savepoint'] = P()

                # A connection in another transaction, to check that the
                # import only becomes visible once it is committed.
                tm2 = transaction.TransactionManager()
                conn_other_txn = self._db.open(transaction_manager=tm2)
                try:
                    stream = FailingExportStream(data, len(data) // 2)
                    try:
                        conn.importFile(stream, isolate_failure=True)
                    except OSError as e:
                        # The very exception raised by the stream is
                        # delivered to the caller.
                        self.assertIs(e, stream.exception)
                    else:
                        self.fail('importFile did not propagate the OSError')

                    # The transaction is still usable and the changes made
                    # before the import, by this connection and by others
                    # joined to the same transaction, are intact.
                    self.assertEqual(transaction.get().status, 'Active')
                    self.assertEqual(root['before'].value, 'keep me')
                    self.assertIn('after_savepoint', root)
                    self.assertEqual(conn_same_txn.root()['x'],
                                     'from the same transaction')

                    # The savepoint made before the import still works.
                    sp.rollback()
                    self.assertNotIn('after_savepoint', root)
                    self.assertEqual(root['before'].value, 'keep me')
                    self.assertEqual(conn_same_txn.root()['x'],
                                     'from the same transaction')

                    # Retry the import with a complete stream.
                    new_ob = conn.importFile(io.BytesIO(data),
                                             isolate_failure=True)
                    self.assertEqual(new_ob, root['test'])
                    root['dup'] = new_ob

                    # Not visible to other transactions before the commit.
                    self.assertNotIn('dup', conn_other_txn.root())
                    transaction.commit()

                    # Visible once committed.
                    conn_other_txn.sync()
                    self.assertIn('dup', conn_other_txn.root())
                finally:
                    conn_other_txn.close()
                conn_same_txn.close()
            finally:
                db2.close()
        finally:
            conn.close()
        conn = self._db.open()
        try:
            self.verify(conn, False)
            transaction.begin()
            root = conn.root()
            self.assertEqual(root['before'].value, 'keep me')
            self.assertNotIn('after_savepoint', root)
            transaction.abort()
        finally:
            conn.close()

        # The other database's change was committed, too.
        db2 = ZODB.DB(ZODB.FileStorage.FileStorage('Other.fs'))
        try:
            conn2 = db2.open()
            try:
                transaction.begin()
                self.assertEqual(conn2.root()['x'],
                                 'from the same transaction')
                transaction.abort()
            finally:
                conn2.close()
        finally:
            db2.close()

    def testImportFileIsolatedFailureLeavesNoTrace(self):
        # Objects created by a failed import can neither be found
        # through the connection nor be written to the database by a
        # later commit, and they do not appear when the database is
        # reopened.
        self.populate()
        conn = self._db.open()
        try:
            transaction.begin()
            root = conn.root()
            data = self.exportTestData(conn)

            root['touched'] = 1
            n_objects = len(self._storage)
            last_oid = self._storage._oid

            # A stream that fails on the very first read.
            stream = FailingExportStream(data, 0)
            self.assertRaises(OSError, conn.importFile, stream,
                              isolate_failure=True)
            self.assertEqual(transaction.get().status, 'Active')

            # A stream that fails halfway through the import.
            stream = FailingExportStream(data, len(data) // 2)
            self.assertRaises(OSError, conn.importFile, stream,
                              isolate_failure=True)

            # The oids allocated by the failed import cannot be found
            # through the connection.
            allocated = u64(self._storage._oid) - u64(last_oid)
            self.assertGreater(allocated, 0)
            for n in range(u64(last_oid) + 1, u64(self._storage._oid) + 1):
                self.assertRaises(POSKeyError, conn.get, p64(n))

            # The transaction can be committed;  it does not write
            # records for the failed import.
            transaction.commit()
            self.assertEqual(len(self._storage), n_objects)
            self.assertEqual(root['touched'], 1)
        finally:
            conn.close()

        conn = self._db.open()
        try:
            transaction.begin()
            root = conn.root()
            self.assertEqual(root['touched'], 1)
            self.assertEqual(len(self._storage), n_objects)
            for n in range(u64(last_oid) + 1, u64(self._storage._oid) + 1):
                self.assertRaises(POSKeyError, conn.get, p64(n))
            transaction.abort()
        finally:
            conn.close()

    def testImportFileIsolatedRollbackToSavepoint(self):
        # Rolling back to a savepoint made before a successful import
        # removes the imported objects from the connection, and they do
        # not appear later, either.
        self.populate()
        conn = self._db.open()
        try:
            transaction.begin()
            root = conn.root()
            data = self.exportTestData(conn)

            sp = transaction.savepoint()
            new_ob = conn.importFile(io.BytesIO(data), isolate_failure=True)
            new_oid = new_ob._p_oid
            root['dup'] = new_ob
            self.assertIs(conn.get(new_oid), new_ob)

            sp.rollback()
            self.assertRaises(POSKeyError, conn.get, new_oid)
            self.assertNotIn('dup', root)
            transaction.commit()
        finally:
            conn.close()

        conn = self._db.open()
        try:
            transaction.begin()
            self.assertNotIn('dup', conn.root())
            self.assertRaises(POSKeyError, conn.get, new_oid)
            transaction.abort()
        finally:
            conn.close()

    def testImportFileIsolatedAbort(self):
        # Aborting the transaction removes the objects of a successful
        # import from the connection, and later commits or reopening
        # the database do not make them appear.
        self.populate()
        conn = self._db.open()
        try:
            transaction.begin()
            root = conn.root()
            data = self.exportTestData(conn)

            new_ob = conn.importFile(io.BytesIO(data), isolate_failure=True)
            new_oid = new_ob._p_oid
            root['dup'] = new_ob
            transaction.abort()

            self.assertRaises(POSKeyError, conn.get, new_oid)
            self.assertNotIn('dup', conn.root())

            transaction.begin()
            conn.root()['touched'] = 1
            transaction.commit()
        finally:
            conn.close()

        conn = self._db.open()
        try:
            transaction.begin()
            root = conn.root()
            self.assertNotIn('dup', root)
            self.assertEqual(root['touched'], 1)
            self.assertRaises(POSKeyError, conn.get, new_oid)
            transaction.abort()
        finally:
            conn.close()

    def testImportFileIsolatedPreservesReferences(self):
        # Shared and cyclic references are preserved:  every reference
        # to the same exported object points to the same new object.
        # The imported objects can be edited and linked right away and
        # survive reopening the database once committed.
        conn = self._db.open()
        try:
            transaction.begin()
            root = conn.root()
            shared = P()
            shared.value = 'shared'
            a = P()
            b = P()
            a.peer = b
            b.peer = a
            a.shared = shared
            b.shared = shared
            root['a'] = a
            root['b'] = b
            transaction.commit()

            transaction.begin()
            f = io.BytesIO()
            a._p_jar.exportFile(a._p_oid, f)
            f.seek(0)
            new_a = conn.importFile(f, isolate_failure=True)
            new_b = new_a.peer
            self.assertIsNot(new_a, a)
            self.assertIsNot(new_b, b)
            self.assertIs(new_a.peer.peer, new_a)
            self.assertIs(new_b.peer, new_a)
            self.assertIs(new_a.shared, new_b.shared)
            self.assertIsNot(new_a.shared, shared)
            self.assertEqual(new_a.shared.value, 'shared')

            new_a.value = 'edited'
            root['new_a'] = new_a
            transaction.commit()
            new_a_oid = new_a._p_oid
        finally:
            conn.close()

        conn = self._db.open()
        try:
            transaction.begin()
            new_a = conn.root()['new_a']
            self.assertEqual(new_a._p_oid, new_a_oid)
            self.assertEqual(new_a.value, 'edited')
            self.assertIs(new_a.peer.peer, new_a)
            self.assertIs(new_a.shared, new_a.peer.shared)
            self.assertEqual(new_a.shared.value, 'shared')
            transaction.abort()
        finally:
            conn.close()

    def testImportFileIsolatedValidation(self):
        self.populate()
        conn = self._db.open()
        try:
            transaction.begin()
            data = self.exportTestData(conn)

            # A file name is not accepted in isolated mode, ...
            self.assertRaises(ValueError, conn.importFile, 'export.zexp',
                              isolate_failure=True)
            # ... but is still accepted otherwise.
            with open('export.zexp', 'wb') as f:
                f.write(data)
            conn.importFile('export.zexp')
            transaction.abort()
            transaction.begin()
            conn.importFile('export.zexp', isolate_failure=False)
            transaction.abort()
            transaction.begin()

            # customImporters are not accepted in isolated mode.
            self.assertRaises(
                ValueError, conn.importFile, io.BytesIO(data),
                customImporters={}, isolate_failure=True)

            # An invalid export header is still an ExportError.
            self.assertRaises(
                ExportError, conn.importFile, io.BytesIO(b'junk'),
                isolate_failure=True)
            transaction.abort()
        finally:
            conn.close()

        # A connection on a storage that is not a FileStorage.
        mdb = ZODB.DB(ZODB.MappingStorage.MappingStorage('m'))
        try:
            mconn = mdb.open()
            try:
                self.assertRaises(
                    ValueError, mconn.importFile, io.BytesIO(data),
                    isolate_failure=True)
            finally:
                mconn.close()
        finally:
            mdb.close()

        # A connection on a FileStorage with a blob directory.
        blob_storage = ZODB.FileStorage.FileStorage(
            'blobtest.fs', blob_dir='blobtest.blobs', create=True)
        bdb = ZODB.DB(blob_storage)
        try:
            bconn = bdb.open()
            try:
                self.assertRaises(
                    ValueError, bconn.importFile, io.BytesIO(data),
                    isolate_failure=True)
            finally:
                bconn.close()
        finally:
            bdb.close()

        # A historical (before=) connection.
        tid = self._db.storage.lastTransaction()
        hconn = self._db.open(before=tid)
        try:
            self.assertRaises(
                ValueError, hconn.importFile, io.BytesIO(data),
                isolate_failure=True)
        finally:
            hconn.close()

        # A connection on a read-only storage.
        ro_storage = ZODB.FileStorage.FileStorage(
            'ZODBTests.fs', read_only=True)
        rdb = ZODB.DB(ro_storage)
        try:
            rconn = rdb.open()
            try:
                self.assertRaises(
                    ValueError, rconn.importFile, io.BytesIO(data),
                    isolate_failure=True)
            finally:
                rconn.close()
        finally:
            rdb.close()

    def testResetCache(self):
        # The cache size after a reset should be 0.  Note that
        # _resetCache is not a public API, but the resetCaches()
        # function is, and resetCaches() causes _resetCache() to be
        # called.
        self.populate()
        conn = self._db.open()
        conn.root()
        self.assertGreater(len(conn._cache), 0)  # Precondition
        conn._resetCache()
        self.assertEqual(len(conn._cache), 0)

    def testResetCachesAPI(self):
        # Checks the resetCaches() API.
        # (resetCaches used to be called updateCodeTimestamp.)
        self.populate()
        conn = self._db.open()
        conn.root()
        self.assertGreater(len(conn._cache), 0)  # Precondition
        ZODB.Connection.resetCaches()
        conn.close()
        self.assertGreater(len(conn._cache), 0)  # Still not flushed
        conn.open()  # simulate the connection being reopened
        self.assertEqual(len(conn._cache), 0)

    def testExplicitTransactionManager(self):
        # Test of transactions that apply to only the connection,
        # not the thread.
        tm1 = transaction.TransactionManager()
        conn1 = self._db.open(transaction_manager=tm1)
        tm2 = transaction.TransactionManager()
        conn2 = self._db.open(transaction_manager=tm2)
        try:
            r1 = conn1.root()
            r2 = conn2.root()
            if 'item' in r1:
                del r1['item']
                tm1.get().commit()
            r1.get('item')
            r2.get('item')
            r1['item'] = 1
            tm1.get().commit()
            self.assertEqual(r1['item'], 1)
            # r2 has not seen a transaction boundary,
            # so it should be unchanged.
            self.assertEqual(r2.get('item'), None)
            conn2.sync()
            # Now r2 is updated.
            self.assertEqual(r2['item'], 1)

            # Now, for good measure, send an update in the other direction.
            r2['item'] = 2
            tm2.get().commit()
            self.assertEqual(r1['item'], 1)
            self.assertEqual(r2['item'], 2)
            conn1.sync()
            conn2.sync()
            self.assertEqual(r1['item'], 2)
            self.assertEqual(r2['item'], 2)
        finally:
            conn1.close()
            conn2.close()

    def testSavepointDoesntGetInvalidations(self):
        # Prior to ZODB 3.2.9 and 3.4, Connection.tpc_finish() processed
        # invalidations even for a subtxn commit.  This could make
        # inconsistent state visible after a subtxn commit.  There was a
        # suspicion that POSKeyError was possible as a result, but I wasn't
        # able to construct a case where that happened.
        # Subtxns are deprecated now, but it's good to check that the
        # same kind of thing doesn't happen when making savepoints either.

        # Set up the database, to hold
        # root --> "p" -> value = 1
        #      --> "q" -> value = 2
        tm1 = transaction.TransactionManager()
        conn = self._db.open(transaction_manager=tm1)
        r1 = conn.root()
        p = P()
        p.value = 1
        r1["p"] = p
        q = P()
        q.value = 2
        r1["q"] = q
        tm1.commit()

        # Now txn T1 changes p.value to 3 locally (subtxn commit).
        p.value = 3
        tm1.savepoint()

        # Start new txn T2 with a new connection.
        tm2 = transaction.TransactionManager()
        cn2 = self._db.open(transaction_manager=tm2)
        r2 = cn2.root()
        p2 = r2["p"]
        self.assertEqual(p._p_oid, p2._p_oid)
        # T2 shouldn't see T1's change of p.value to 3, because T1 didn't
        # commit yet.
        self.assertEqual(p2.value, 1)
        # Change p.value to 4, and q.value to 5.  Neither should be visible
        # to T1, because T1 is still in progress.
        p2.value = 4
        q2 = r2["q"]
        self.assertEqual(q._p_oid, q2._p_oid)
        self.assertEqual(q2.value, 2)
        q2.value = 5
        tm2.commit()

        # Back to T1.  p and q still have the expected values.
        rt = conn.root()
        self.assertEqual(rt["p"].value, 3)
        self.assertEqual(rt["q"].value, 2)

        # Now make another savepoint in T1.  This shouldn't change what
        # T1 sees for p and q.
        rt["r"] = P()
        tm1.savepoint()

        # Making that savepoint in T1 should not process invalidations
        # from T2's commit.  p.value should still be 3 here (because that's
        # what T1 savepointed earlier), and q.value should still be 2.
        # Prior to ZODB 3.2.9 and 3.4, q.value was 5 here.
        rt = conn.root()
        try:
            self.assertEqual(rt["p"].value, 3)
            self.assertEqual(rt["q"].value, 2)
        finally:
            tm1.abort()

    def testTxnBeginImpliesAbort(self):
        # begin() should do an abort() first, if needed.
        cn = self._db.open()
        rt = cn.root()
        rt['a'] = 1

        transaction.begin()  # should abort adding 'a' to the root
        rt = cn.root()
        self.assertRaises(KeyError, rt.__getitem__, 'a')

        transaction.begin()
        rt = cn.root()
        self.assertRaises(KeyError, rt.__getitem__, 'a')

        # One more time.
        transaction.begin()
        rt = cn.root()
        rt['a'] = 3

        transaction.begin()
        rt = cn.root()
        self.assertRaises(KeyError, rt.__getitem__, 'a')
        self.assertRaises(KeyError, rt.__getitem__, 'b')

        # That used methods of the default transaction *manager*.  Alas,
        # that's not necessarily the same as using methods of the current
        # transaction, and, in fact, when this test was written,
        # Transaction.begin() didn't do anything (everything from here
        # down failed).
        # Later (ZODB 3.6):  Transaction.begin() no longer exists, so the
        # rest of this test was tossed.

    def testFailingCommitSticks(self):
        # See also checkFailingSavepointSticks.
        cn = self._db.open()
        rt = cn.root()
        rt['a'] = 1

        # Arrange for commit to fail during tpc_vote.
        poisoned_jar = PoisonedJar(break_tpc_vote=True)
        PoisonedObject(poisoned_jar)
        transaction.get().join(poisoned_jar)

        self.assertRaises(PoisonedError, transaction.get().commit)
        # Trying to commit again fails too.
        self.assertRaises(TransactionFailedError, transaction.commit)
        self.assertRaises(TransactionFailedError, transaction.commit)
        self.assertRaises(TransactionFailedError, transaction.commit)

        # The change to rt['a'] is lost.
        self.assertRaises(KeyError, rt.__getitem__, 'a')

        # Trying to modify an object also fails, because Transaction.join()
        # also raises TransactionFailedError.
        self.assertRaises(TransactionFailedError, rt.__setitem__, 'b', 2)

        # Clean up via abort(), and try again.
        transaction.abort()
        rt['a'] = 1
        transaction.commit()
        self.assertEqual(rt['a'], 1)

        # Cleaning up via begin() should also work.
        rt['a'] = 2
        transaction.get().join(poisoned_jar)
        self.assertRaises(PoisonedError, transaction.commit)
        self.assertRaises(TransactionFailedError, transaction.commit)
        # The change to rt['a'] is lost.
        self.assertEqual(rt['a'], 1)
        # Trying to modify an object also fails.
        self.assertRaises(TransactionFailedError, rt.__setitem__, 'b', 2)
        # Clean up via begin(), and try again.
        transaction.begin()
        rt['a'] = 2
        transaction.commit()
        self.assertEqual(rt['a'], 2)

        cn.close()

    def testSavepointRollbackAndReadCurrent(self):
        '''
        savepoint rollback after readcurrent was called on a new object
        should not raise POSKeyError
        '''
        cn = self._db.open()
        try:
            transaction.begin()
            root = cn.root()
            added_before_savepoint = P()
            root['added_before_savepoint'] = added_before_savepoint
            sp = transaction.savepoint()
            added_before_savepoint.btree = new_btree = OOBTree()
            cn.add(new_btree)
            new_btree['change_to_trigger_read_current'] = P()
            sp.rollback()
            transaction.commit()
            self.assertIn('added_before_savepoint', root)
        finally:
            transaction.abort()
            cn.close()

    def testFailingSavepointSticks(self):
        cn = self._db.open()
        rt = cn.root()
        rt['a'] = 1
        transaction.savepoint()
        self.assertEqual(rt['a'], 1)

        rt['b'] = 2

        # Make a jar that raises PoisonedError when making a savepoint.
        poisoned = PoisonedJar(break_savepoint=True)
        transaction.get().join(poisoned)
        self.assertRaises(PoisonedError, transaction.savepoint)
        # Trying to make a savepoint again fails too.
        self.assertRaises(TransactionFailedError, transaction.savepoint)
        self.assertRaises(TransactionFailedError, transaction.savepoint)
        # Top-level commit also fails.
        self.assertRaises(TransactionFailedError, transaction.commit)

        # The changes to rt['a'] and rt['b'] are lost.
        self.assertRaises(KeyError, rt.__getitem__, 'a')
        self.assertRaises(KeyError, rt.__getitem__, 'b')

        # Trying to modify an object also fails, because Transaction.join()
        # also raises TransactionFailedError.
        self.assertRaises(TransactionFailedError, rt.__setitem__, 'b', 2)

        # Clean up via abort(), and try again.
        transaction.abort()
        rt['a'] = 1
        transaction.commit()
        self.assertEqual(rt['a'], 1)

        # Cleaning up via begin() should also work.
        rt['a'] = 2
        transaction.get().join(poisoned)
        self.assertRaises(PoisonedError, transaction.savepoint)
        # Trying to make a savepoint again fails too.
        self.assertRaises(TransactionFailedError, transaction.savepoint)

        # The change to rt['a'] is lost.
        self.assertEqual(rt['a'], 1)
        # Trying to modify an object also fails.
        self.assertRaises(TransactionFailedError, rt.__setitem__, 'b', 2)

        # Clean up via begin(), and try again.
        transaction.begin()
        rt['a'] = 2
        transaction.savepoint()
        self.assertEqual(rt['a'], 2)
        transaction.commit()

        cn2 = self._db.open()
        rt = cn.root()
        self.assertEqual(rt['a'], 2)

        cn.close()
        cn2.close()

    def testMultipleUndoInOneTransaction(self):
        # Verify that it's possible to perform multiple undo
        # operations within a transaction.  If ZODB performs the undo
        # operations in a nondeterministic order, this test will often
        # fail.

        conn = self._db.open()
        try:
            root = conn.root()

            # Add transactions that set root["state"] to (0..5)
            for state_num in range(6):
                transaction.begin()
                root['state'] = state_num
                transaction.get().note('root["state"] = %d' % state_num)
                transaction.commit()

            # Undo all but the first.  Note that no work is actually
            # performed yet.
            transaction.begin()
            log = self._db.undoLog()
            self._db.undoMultiple([log[i]['id'] for i in range(5)])

            transaction.get().note('undo states 1 through 5')

            # Now attempt all those undo operations.
            transaction.commit()

            # Sanity check: we should be back to the first state.
            self.assertEqual(root['state'], 0)
        finally:
            transaction.abort()
            conn.close()


class PoisonedError(Exception):
    pass

# PoisonedJar arranges to raise PoisonedError from interesting places.


class PoisonedJar:
    def __init__(self, break_tpc_begin=False, break_tpc_vote=False,
                 break_savepoint=False):
        self.break_tpc_begin = break_tpc_begin
        self.break_tpc_vote = break_tpc_vote
        self.break_savepoint = break_savepoint

    def sortKey(self):
        return str(id(self))

    def tpc_begin(self, *args):
        if self.break_tpc_begin:
            raise PoisonedError("tpc_begin fails")

    # A way to poison a top-level commit.
    def tpc_vote(self, *args):
        if self.break_tpc_vote:
            raise PoisonedError("tpc_vote fails")

    # A way to poison a savepoint -- also a way to poison a subtxn commit.
    def savepoint(self):
        if self.break_savepoint:
            raise PoisonedError("savepoint fails")

    def commit(*args):
        pass

    def abort(*self):
        pass


class PoisonedObject:
    def __init__(self, poisonedjar):
        self._p_jar = poisonedjar
