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
# FOR A PARTICULAR PURPOSE
#
##############################################################################
"""Support for database export and import."""

import logging
import os
from io import BytesIO
from tempfile import TemporaryFile

from ZODB._compat import PersistentPickler
from ZODB._compat import Unpickler
from ZODB._compat import _protocol
from ZODB.blob import Blob
from ZODB.interfaces import IBlobStorage
from ZODB.POSException import ExportError
from ZODB.serialize import referencesf
from ZODB.utils import cp
from ZODB.utils import mktemp
from ZODB.utils import p64
from ZODB.utils import u64


logger = logging.getLogger('ZODB.ExportImport')


class ExportImport:

    def exportFile(self, oid, f=None, bufsize=64 * 1024):
        if f is None:
            f = TemporaryFile(prefix="EXP")
        elif isinstance(f, str):
            f = open(f, 'w+b')
        f.write(b'ZEXP')
        oids = [oid]
        done_oids = {}
        load = self._storage.load
        supports_blobs = IBlobStorage.providedBy(self._storage)
        while oids:
            oid = oids.pop(0)
            if oid in done_oids:
                continue
            done_oids[oid] = True
            try:
                p, serial = load(oid)
            except:  # noqa: E722 do not use bare 'except'
                logger.debug("broken reference for oid %s", repr(oid),
                             exc_info=True)
            else:
                referencesf(p, oids)
                f.writelines([oid, p64(len(p)), p])

                if supports_blobs:
                    if not isinstance(self._reader.getGhost(p), Blob):
                        continue  # not a blob

                    blobfilename = self._storage.loadBlob(oid, serial)
                    f.write(blob_begin_marker)
                    f.write(p64(os.stat(blobfilename).st_size))
                    blobdata = open(blobfilename, "rb")
                    cp(blobdata, f, bufsize=bufsize)
                    blobdata.close()

        f.write(export_end_marker)
        return f

    def importFile(self, f, clue='', customImporters=None, *,
                   isolate_failure=False):
        # This is tricky, because we need to work in a transaction!

        if isinstance(f, str):
            if isolate_failure:
                raise ValueError(
                    "isolate_failure requires a binary stream, "
                    "not a file name")
            with open(f, 'rb') as fp:
                return self.importFile(fp, clue=clue,
                                       customImporters=customImporters)

        if isolate_failure:
            return self._importFileIsolated(f, clue, customImporters)

        magic = f.read(4)
        if magic != b'ZEXP':
            if customImporters and magic in customImporters:
                f.seek(0)
                return customImporters[magic](self, f, clue)
            raise ExportError("Invalid export header")

        t = self.transaction_manager.get()
        if clue:
            t.note(clue)

        return_oid_list = []
        self._import = f, return_oid_list
        self._register()
        t.savepoint(optimistic=True)
        # Return the root imported object.
        if return_oid_list:
            return self.get(return_oid_list[0])
        else:
            return None

    def _importFileIsolated(self, f, clue, customImporters):
        """Import an export file, isolating the transaction from failure.

        This is a variant of importFile() for streams whose reads may
        fail, e.g. a stream wrapping a flaky connection feeding a
        trusted export.  If reading f fails partway through (typically
        with an OSError), the exception is delivered to the caller
        without poisoning the current transaction:  changes made so
        far, by this connection and by others joined to the same
        transaction, are kept, savepoints created before the import can
        still be rolled back, and no trace of the partially imported
        objects is left behind in this connection or, later, in the
        database.  The transaction can be used to retry the import with
        a fresh stream and commit.
        """
        if customImporters is not None:
            raise ValueError(
                "customImporters are not supported with isolate_failure")

        # Imported lazily:  ZODB.FileStorage (indirectly) imports from
        # ZODB.Connection, which imports this module.
        from ZODB.FileStorage import FileStorage
        storage = self._db.storage
        if (not isinstance(storage, FileStorage)
                or storage.blob_dir is not None):
            raise ValueError(
                "isolate_failure requires a connection on a FileStorage "
                "without a blob directory")
        if self.opened is None or self.before is not None \
                or self.isReadOnly():
            raise ValueError(
                "isolate_failure requires a writable connection")

        magic = f.read(4)
        if magic != b'ZEXP':
            raise ExportError("Invalid export header")

        t = self.transaction_manager.get()
        if clue:
            t.note(clue)

        self._register()

        # Checkpoint this connection's pending changes, so that the
        # savepoint below performs the import and nothing else.  Note
        # that we deliberately use connection-level savepoints rather
        # than a transaction-level savepoint:  a failing read must not
        # reach the transaction machinery, which would otherwise abort
        # all data managers joined to the transaction.
        self.savepoint()

        # Snapshot the savepoint storage, so that the import can be
        # backed out of if reading the stream fails partway through.
        tmpstore = self._savepoint_storage
        saved = (tmpstore.position, tmpstore.index.copy(),
                 tmpstore.creating.copy())

        return_oid_list = []
        self._import = f, return_oid_list
        try:
            self.savepoint()
        except BaseException:
            # The import did not complete.  Forget that an import is in
            # progress and restore the savepoint storage to its
            # pre-import state, so that the partially imported records
            # can neither be seen through this connection nor be
            # written to the database by a later commit.
            self._import = None
            tmpstore.reset(*saved)
            raise

        # Record the imported objects as created in this transaction,
        # so that aborting the transaction or rolling back to a
        # savepoint made before the import removes them from the cache.
        index = saved[1]
        tmpstore.creating.update(
            (oid, False) for oid in tmpstore.index if oid not in index)

        # Return the root imported object.
        if return_oid_list:
            return self.get(return_oid_list[0])
        else:
            return None

    def _importDuringCommit(self, transaction, f, return_oid_list):
        """Import data during two-phase commit.

        Invoked by the transaction manager mid commit.
        Appends one item, the OID of the first object created,
        to return_oid_list.
        """
        oids = {}

        # IMPORTANT: This code should be consistent with the code in
        # serialize.py. It is currently out of date and doesn't handle
        # weak references.

        def persistent_load(ooid):
            """Remap a persistent id to a new ID and create a ghost for it."""

            klass = None
            if isinstance(ooid, tuple):
                ooid, klass = ooid

            if not isinstance(ooid, bytes):
                assert isinstance(ooid, str)
                # this happens when all bytes in the oid are < 0x80
                ooid = ooid.encode('ascii')

            if ooid in oids:
                oid = oids[ooid]
            else:
                if klass is None:
                    oid = self._storage.new_oid()
                else:
                    oid = self._storage.new_oid(), klass
                oids[ooid] = oid

            return Ghost(oid)

        while 1:
            header = f.read(16)
            if header == export_end_marker:
                break
            if len(header) != 16:
                raise ExportError("Truncated export file")

            # Extract header information
            ooid = header[:8]
            length = u64(header[8:16])
            data = f.read(length)

            if len(data) != length:
                raise ExportError("Truncated export file")

            if oids:
                oid = oids[ooid]
                if isinstance(oid, tuple):
                    oid = oid[0]
            else:
                oids[ooid] = oid = self._storage.new_oid()
                return_oid_list.append(oid)

            if (b'blob' in data and
                    isinstance(self._reader.getGhost(data), Blob)):
                # Blob support

                # Make sure we have a (redundant, overly) blob marker.
                if f.read(len(blob_begin_marker)) != blob_begin_marker:
                    raise ValueError("No data for blob object")

                # Copy the blob data to a temporary file
                # and remember the name
                blob_len = u64(f.read(8))
                blob_filename = mktemp(self._storage.temporaryDirectory())
                blob_file = open(blob_filename, "wb")
                cp(f, blob_file, blob_len)
                blob_file.close()
            else:
                blob_filename = None

            pfile = BytesIO(data)
            unpickler = Unpickler(pfile)
            unpickler.persistent_load = persistent_load

            newp = BytesIO()
            pickler = PersistentPickler(persistent_id, newp, _protocol)

            pickler.dump(unpickler.load())
            pickler.dump(unpickler.load())
            data = newp.getvalue()

            if blob_filename is not None:
                self._storage.storeBlob(oid, None, data, blob_filename,
                                        '', transaction)
            else:
                self._storage.store(oid, None, data, '', transaction)


export_end_marker = b'\377' * 16
blob_begin_marker = b'\000BLOBSTART'


class Ghost:
    __slots__ = ("oid",)

    def __init__(self, oid):
        self.oid = oid


def persistent_id(obj):
    if isinstance(obj, Ghost):
        return obj.oid
