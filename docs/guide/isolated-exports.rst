.. _isolated-exports-label:

==============================
Isolated export groups
==============================

Sometimes a single ZODB database holds two collections of objects that
have to be handed out separately, even though objects in the database
may reference each other.  Opening the database with the
``isolated_exports`` option names the roots of the two collections and
asks ZODB to keep them apart.

Configuration
=============

``isolated_exports`` takes a pair of existing object ids (OIDs), each an
8-byte byte string.  Each group consists of its root object and every
object reachable from it by following ordinary in-database *strong*
references.  Weak references are not followed, cycles and several paths
to the same object are fine, and the two groups must not share an
object or contain a strong reference to an object that doesn't exist::

    import ZODB
    from ZODB.FileStorage import FileStorage

    db = ZODB.DB(
        FileStorage('data.fs'),
        isolated_exports=(oid_a, oid_b),
    )

Only a writable :class:`~ZODB.FileStorage.FileStorage.FileStorage`
without a blob directory supports the option.  If the storage is of the
wrong kind, an OID is malformed or missing, a group contains a dangling
strong reference, or the two groups already overlap, the constructor
raises :class:`ValueError` and the storage is left unchanged.

The same pair can be given in a ZConfig database section::

    <zodb>
      <filestorage>
        path data.fs
      </filestorage>
      isolated-exports 1 2
    </zodb>

Each OID may be written as an integer or as a base-16 string (for
example ``0x01``).

Moving objects between groups
=============================

The groups are defined by the reachable object graph, so a transaction
may move an object together with everything it references from one
group to the other simply by changing the references around it::

    conn = db.open()
    root = conn.root()

    # Move 'child' (and its own descendants) out of group b and into
    # group a.  After the commit the groups are still disjoint.
    moved = root['b'].pop('child')
    root['a']['child'] = moved
    import transaction
    transaction.commit()

Every transaction -- including the undo transactions arranged by
:meth:`~ZODB.DB.DB.undo` and :meth:`~ZODB.DB.DB.undoMultiple` -- is
validated against the object graph it would actually commit.  If the
committed graph would leave a dangling strong reference inside a group
or make the two groups overlap, the commit raises
:class:`ZODB.POSException.ConflictError` and the whole transaction is
aborted, so nothing is written.  Two connections that each make a
legal change from the same old view therefore serialize correctly: the
first commit that would cause an overlap succeeds, and the later one is
rejected.  Closing the database and reopening it with the same
configuration re-validates the committed graph.

Exporting the groups separately
===============================

On an ordinary (non-historical) connection, the two roots can be
exported to a writable binary stream with
:meth:`~ZODB.Connection.Connection.exportFile`::

    import io

    conn = db.open()
    stream_a = io.BytesIO()
    conn.exportFile(oid_a, stream_a)
    stream_b = io.BytesIO()
    conn.exportFile(oid_b, stream_b)

If the stream is omitted a temporary file is created and returned, as
with the regular ``exportFile``.  Passing any other OID, or exporting
from a historical connection (``db.open(at=...)``/``before=...``),
raises :class:`ZODB.POSException.ExportError` without touching the
stream.

The export always reflects the *committed* state visible to the
transaction: uncommitted changes -- including changes already captured
in a savepoint -- never enter an export.  An export that blocks while
calling the stream's ``write`` method does not hold any database lock,
so other connections can keep committing legal changes meanwhile.

Omitting ``isolated_exports`` leaves all of this behavior off and the
database behaves exactly as before.
