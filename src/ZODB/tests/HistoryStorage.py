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
"""Run the history() related tests for a storage.

Any storage that supports the history() method should be able to pass
all these tests.
"""

import sys
from time import sleep
from time import time

from ZODB.POSException import POSKeyError
from ZODB.tests.MinPO import MinPO
from ZODB.tests.StorageTestBase import zodb_unpickle
from ZODB.utils import load_current


class HistoryStorage:
    def testSimpleHistory(self):
        self._checkHistory((11, 12, 13))

    def _checkHistory(self, data):
        start = time()
        # Store a couple of revisions of the object
        oid = self._storage.new_oid()
        self.assertRaises(KeyError, self._storage.history, oid)
        revids = [None]
        for data in data:
            if sys.platform == 'win32':
                # time.time() has a precision of 1ms on Windows.
                sleep(0.002)
            revids.append(self._dostore(oid, revids[-1], MinPO(data)))
        revids.reverse()
        del revids[-1]
        # Now get various snapshots of the object's history
        for i in range(1, 1 + len(revids)):
            h = self._storage.history(oid, size=i)
            self.assertEqual([d['tid'] for d in h], revids[:i])
        # Check results are sorted by timestamp, in descending order.
        if sys.platform == 'win32':
            # Same as above. This is also required in case this method is
            # called several times for the same storage.
            sleep(0.002)
        a = time()
        for d in h:
            b = a
            a = d['time']
            self.assertLess(a, b)
        self.assertLess(start, a)

    def testRedactedHistory(self):
        # Redacting (sealing) a range of an object's history removes the
        # redacted revisions from history() results, and they don't count
        # toward the requested size.
        if not hasattr(self._storage, 'redact_history'):
            self.skipTest("storage doesn't support redact_history")
        oid = self._storage.new_oid()
        revids = [None]
        for data in (11, 12, 13, 14, 15):
            revids.append(self._dostore(oid, revids[-1], MinPO(data)))
        revids.reverse()
        del revids[-1]
        # revids now holds the revision tids, newest first.

        # Seal the two oldest revisions.
        self._storage.redact_history(oid, revids[3])

        # The redacted revisions are omitted from the history and don't
        # occupy any of the requested size slots.
        h = self._storage.history(oid, size=5)
        self.assertEqual([d['tid'] for d in h], revids[:3])
        h = self._storage.history(oid, size=2)
        self.assertEqual([d['tid'] for d in h], revids[:2])

        # Redacted revisions can't be loaded by serial, and loadBefore
        # returns None when it would return one of them.
        self.assertRaises(POSKeyError,
                          self._storage.loadSerial, oid, revids[3])
        self.assertRaises(POSKeyError,
                          self._storage.loadSerial, oid, revids[4])
        self.assertEqual(self._storage.loadBefore(oid, revids[2]), None)

        # The current revision and revisions newer than the redacted
        # range are unaffected.
        data, tid = load_current(self._storage, oid)
        self.assertEqual(zodb_unpickle(data), MinPO(15))
        self.assertEqual(tid, revids[0])
        self.assertEqual(zodb_unpickle(
            self._storage.loadSerial(oid, revids[1])), MinPO(14))
        self.assertEqual(
            zodb_unpickle(self._storage.loadBefore(oid, revids[1])[0]),
            MinPO(13))

        # Redacting again with an older cutoff changes nothing, while a
        # newer cutoff widens the redacted range.
        self._storage.redact_history(oid, revids[4])
        self.assertEqual([d['tid'] for d in self._storage.history(oid, 5)],
                         revids[:3])
        self._storage.redact_history(oid, revids[2])
        self.assertEqual([d['tid'] for d in self._storage.history(oid, 5)],
                         revids[:2])

        # The arguments must be 8-byte byte strings, the oid must exist,
        # and the cutoff must be older than the current revision.
        self.assertRaises(ValueError,
                          self._storage.redact_history, b'bad', revids[0])
        self.assertRaises(ValueError,
                          self._storage.redact_history, oid, b'bad')
        self.assertRaises(ValueError,
                          self._storage.redact_history,
                          self._storage.new_oid(), revids[0])
        self.assertRaises(ValueError,
                          self._storage.redact_history, oid, revids[0])
        # The failed calls didn't change the redacted range.
        self.assertEqual([d['tid'] for d in self._storage.history(oid, 5)],
                         revids[:2])
