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
"""Isolated export groups.

A database opened with ``isolated_exports=(a, b)`` keeps track of two
disjoint groups of objects.  Each group consists of one of the given
root objects and every object reachable from it by following ordinary
in-database strong references (the same notion of "reference" used by
``ZODB.serialize.referencesf``: weak and cross-database references are
not followed).

The groups are validated when the database is opened and again after
every transaction, including undo transactions.  A transaction that
would leave a dangling strong reference inside a group, or put an
object into both groups, is rejected with a
:class:`~ZODB.POSException.ConflictError` before anything is committed.

Only writable :class:`~ZODB.FileStorage.FileStorage.FileStorage`
storages without blob support are supported.
"""
import logging

from ZODB.POSException import ConflictError
from ZODB.POSException import POSKeyError
from ZODB.serialize import referencesf
from ZODB.utils import oid_repr


logger = logging.getLogger('ZODB.isolated')


def validate_configuration(storage, roots):
    """Validate the ``isolated_exports`` configuration.

    `roots` must be a pair of distinct 8-byte byte strings naming
    objects that already exist in `storage`.  The object graph reached
    from each root through ordinary strong references must contain no
    dangling strong references, and the two reachable sets must be
    disjoint.

    Raises :class:`ValueError` (leaving the storage untouched) if any
    of these conditions fails.
    """
    from ZODB.FileStorage.FileStorage import FileStorage

    if not isinstance(storage, FileStorage):
        raise ValueError(
            "isolated_exports requires a FileStorage, got %r" % (storage,))
    if storage.isReadOnly():
        raise ValueError(
            "isolated_exports requires a writable storage")
    if storage.blob_dir is not None:
        raise ValueError(
            "isolated_exports doesn't support storages with blobs")

    if (not isinstance(roots, (tuple, list)) or len(roots) != 2):
        raise ValueError(
            "isolated_exports must be a pair of OIDs, got %r" % (roots,))

    root_a, root_b = roots
    for oid in roots:
        if not isinstance(oid, bytes) or len(oid) != 8:
            raise ValueError(
                "isolated_exports OIDs must be 8-byte byte strings, "
                "got %r" % (oid,))
    if root_a == root_b:
        raise ValueError(
            "isolated_exports OIDs must be different, got %s twice"
            % oid_repr(root_a))

    # Both roots must name existing objects.
    for oid in roots:
        try:
            storage.load(oid)
        except POSKeyError:
            raise ValueError(
                "isolated_exports root %s does not exist" % oid_repr(oid))

    group_a, dangling_a = reachable_set(storage, root_a)
    group_b, dangling_b = reachable_set(storage, root_b)

    if dangling_a or dangling_b:
        dangling = sorted(set(dangling_a) | set(dangling_b))
        raise ValueError(
            "isolated_exports groups contain dangling strong references "
            "to: %s" % ", ".join(map(oid_repr, dangling)))

    overlap = group_a & group_b
    if overlap:
        raise ValueError(
            "isolated_exports groups overlap on: %s"
            % ", ".join(sorted(map(oid_repr, overlap))))


def reachable_set(storage, root):
    """Return ``(oids, dangling)`` for the strong-ref closure of `root`.

    `oids` is the set of OIDs reachable from `root` by following the
    ordinary in-database strong references found in object pickles
    (weak and cross-database references are ignored).  `dangling` is
    the list of OIDs referenced from a reached object but missing from
    the storage.

    `storage.load` is used to read pickles, so it may be an MVCC view
    or a :class:`TransactionOverlay` representing a not-yet-committed
    transaction.
    """
    reached = set()
    dangling = []
    pending = [root]
    while pending:
        oid = pending.pop()
        if oid in reached:
            continue
        try:
            pickle = storage.load(oid)[0]
        except POSKeyError:
            if oid != root:
                dangling.append(oid)
            continue
        reached.add(oid)
        for ref in referencesf(pickle):
            if ref not in reached:
                pending.append(ref)
    return reached, dangling


def check_transaction(storage, roots, pending):
    """Validate the object graph a transaction is about to commit.

    `pending` maps OID to pickle for every object the transaction is
    writing; objects not in `pending` are read from the committed
    `storage`.  Raises :class:`ConflictError` if the graph that would
    be committed leaves a dangling strong reference inside a group or
    makes the two groups overlap.
    """
    overlay = TransactionOverlay(storage, pending)
    groups = []
    for root in roots:
        # The group roots must keep existing; a transaction that
        # deletes a root (for example by undoing its creation) leaves
        # the group without an origin.
        try:
            overlay.load(root)
        except POSKeyError:
            raise ConflictError(
                "transaction removes an isolated export group root: %s"
                % oid_repr(root))
        reached, dangling = reachable_set(overlay, root)
        if dangling:
            raise ConflictError(
                "transaction leaves a dangling strong reference in an "
                "isolated export group: %s"
                % ", ".join(sorted(map(oid_repr, set(dangling)))))
        groups.append(reached)

    overlap = groups[0] & groups[1]
    if overlap:
        raise ConflictError(
            "transaction makes the isolated export groups overlap on: %s"
            % ", ".join(sorted(map(oid_repr, overlap))))


class TransactionOverlay:
    """A read-only view of a storage plus the pickles of one pending
    transaction.

    Only ``load`` is provided: OIDs in `pending` resolve to their
    not-yet-committed pickles, everything else is read from the wrapped
    storage.  An empty pickle means the pending transaction deletes the
    object (an undone creation), so loading it raises
    :class:`~ZODB.POSException.POSKeyError`, matching the post-commit
    state.
    """

    def __init__(self, storage, pending):
        self._storage = storage
        self._pending = pending

    def load(self, oid, version=''):
        if oid in self._pending:
            pickle = self._pending[oid]
            if not pickle:
                # Undone creation: the object won't exist after commit.
                raise POSKeyError(oid)
            return pickle, b''
        return self._storage.load(oid)


class IsolatedExports:
    """Validation state shared by all storage instances of one DB."""

    def __init__(self, storage, roots):
        validate_configuration(storage, roots)
        self._storage = storage
        self.roots = tuple(roots)

    def pending_pickles(self, transaction):
        """Read the pickles the current transaction has written.

        Works for ordinary stores and for the backpointer records
        written by transactional undo.  Returns an OID -> pickle map.
        A backpointer record is resolved to the pickle it restores
        (read from the committed data file), while a zero backpointer
        (an undone object creation) maps to an empty pickle, which
        :class:`TransactionOverlay` treats as "the object will not
        exist".
        """
        storage = self._storage
        # FileStorage keeps the not-yet-committed records of the
        # current transaction in its temp file.  _tindex stores each
        # record's position in main-file coordinates; subtracting the
        # position of the in-progress transaction gives the offset in
        # the temp file.
        tfile = storage._tfile
        base = storage._pos + storage._thl
        saved_pos = tfile.tell()
        pending = {}
        try:
            for oid, pos in storage._tindex.items():
                tfile.seek(pos - base)
                # _read_data_header also consumes the 8-byte backpointer
                # of a zero-length record into header.back.
                header = storage._tfmt._read_data_header(pos - base, oid)
                if header.plen:
                    pending[oid] = tfile.read(header.plen)
                else:
                    # Backpointer (undo) or undone-creation record.
                    # Resolve it now to the pickle the object will have
                    # once the transaction finishes: the record named by
                    # the backpointer, or no object for a zero
                    # backpointer (undone creation).
                    back_pos = header.back
                    if back_pos:
                        # The backpointer names a position in the main
                        # data file (not the temp file); read the
                        # pickle the undo record restores from there.
                        pending[oid] = storage._loadBack_impl(
                            oid, back_pos, _file=storage._file)[0]
                    else:
                        pending[oid] = b''
        finally:
            tfile.seek(saved_pos)
        return pending

    def vote(self, transaction):
        """Run the isolated-export checks for a voting transaction.

        Called after the storage's own ``tpc_vote`` has staged the
        transaction's records, so the raw storage already exposes the
        pre-finish view (committed records plus the staged records),
        which is exactly the object graph that would exist if the
        transaction finished.
        """
        pending = self.pending_pickles(transaction)
        check_transaction(self._storage, self.roots, pending)
