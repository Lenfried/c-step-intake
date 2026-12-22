# -*- coding: utf-8 -*-
"""Insert the PostgreSQL row when an application is accepted.

The row is ``serializer.to_row(obj)``, written to
``field_map.table_for(obj.program)`` with
``INSERT ... ON CONFLICT (student_id) DO NOTHING``: the database owns a row
once it exists, so a repeated accept (reopen, then accept again) or a retried
request leaves the existing row untouched.

The insert is part of the Zope transaction. It runs in a before-commit hook,
and the PostgreSQL commit happens in this module's ``tpc_vote``, which sorts
after the ZODB so it is the last vote. If the connection, the insert or the
PostgreSQL commit fails, the whole transaction is aborted: the application
stays in its previous state and the staff member sees an error and can try
again. An accepted application therefore always has a row, and an aborted
accept never leaves one behind.

Logs name the object path, the table and the PostgreSQL error code and
column, never the error text or any value: PostgreSQL error messages can
quote the applicant data that was refused.
"""
import logging
import os
import re

from Acquisition import aq_base
from plone import api
from c_step_intake.db import field_map
from c_step_intake.db.serializer import to_row
import transaction


logger = logging.getLogger('c_step_intake')

#: libpq connection string, e.g. ``postgresql://user:pass@host/db``. Kept in
#: the environment, like the webhook token, so the password is never stored
#: in the ZODB. Unset turns the write off, with a warning on every accept.
DSN_ENV_VAR = 'C_STEP_INTAKE_DB_DSN'
#: The insert runs inside the staff member's request, so these bound how long
#: their click can hang if PostgreSQL does not answer.
CONNECT_TIMEOUT_SECONDS = 5
STATEMENT_TIMEOUT_MS = 5000

ACCEPT_TRANSITION = 'accept'
ACCEPTED_STATE = 'accepted'
#: Unique column the insert must never overwrite.
KEY_COLUMN = 'student_id'
#: Sorts after any ZODB storage key, so PostgreSQL votes (commits) last.
SORT_KEY = '~c_step_intake.db.writer'

STAFF_MESSAGE = (
    'The student record could not be saved to the database, so the '
    'application was not accepted. Try again in a few minutes; if it keeps '
    'failing, contact IT.'
)

_IDENTIFIER = re.compile(r'^[a-z_][a-z0-9_]*$')


class RowNotWritten(Exception):
    """The row could not be written, so the accept is rolled back."""


def queue_row_on_accept(obj, event):
    """Arrange for ``obj``'s row to be inserted when this transaction commits.

    Every accepted application in one transaction is written over one
    connection and committed together.
    """
    if event.transition is None or event.transition.id != ACCEPT_TRANSITION:
        return
    if not os.environ.get(DSN_ENV_VAR):
        logger.warning('Database row not written for %s: %s is not set',
                       obj.absolute_url_path(), DSN_ENV_VAR)
        return
    pending = pending_rows(transaction.get())
    if not any(aq_base(queued) is aq_base(obj) for queued in pending):
        pending.append(obj)


def pending_rows(txn):
    """The applications queued on ``txn``, registering the hook if needed."""
    for hook, args, _kwargs in txn.getBeforeCommitHooks():
        if hook is write_rows:
            return args[0]
    pending = []
    txn.addBeforeCommitHook(write_rows, args=(pending,))
    return pending


def write_rows(applications):
    """Before-commit hook: insert a row for each application still accepted.

    Raises :class:`RowNotWritten`, aborting the transaction, if any row cannot
    be inserted.
    """
    # Something later in the same transaction may have moved it on again.
    accepted = [obj for obj in applications
                if api.content.get_state(obj) == ACCEPTED_STATE]
    if not accepted:
        return
    dsn = os.environ.get(DSN_ENV_VAR)
    if not dsn:
        logger.warning('Database rows not written for %s: %s is not set',
                       ', '.join(o.absolute_url_path() for o in accepted),
                       DSN_ENV_VAR)
        return
    try:
        connection = connect(dsn)
    except Exception as error:
        # Connection errors name the server, not applicant data.
        logger.error(
            'Could not connect to PostgreSQL to write the row for %s; '
            'the accept is rolled back: %s',
            ', '.join(o.absolute_url_path() for o in accepted),
            str(error).strip() or type(error).__name__)
        raise RowNotWritten(STAFF_MESSAGE) from None
    manager = RowDataManager(connection)
    try:
        for obj in accepted:
            insert_row(connection, obj)
    except BaseException:
        manager.abort(None)
        raise
    transaction.get().join(manager)


def connect(dsn):
    """Open a PostgreSQL connection with bounded connect and query times."""
    import psycopg2
    return psycopg2.connect(
        dsn,
        connect_timeout=CONNECT_TIMEOUT_SECONDS,
        options='-c statement_timeout={0}'.format(STATEMENT_TIMEOUT_MS),
        application_name='c_step_intake',
    )


def insert_row(connection, obj):
    """Insert ``obj``'s row; an existing row with its student_id is kept."""
    path = obj.absolute_url_path()
    table = field_map.table_for(obj.program)
    row = to_row(obj)
    statement = insert_statement(table, tuple(row))
    try:
        cursor = connection.cursor()
        try:
            cursor.execute(statement, tuple(row.values()))
            inserted = cursor.rowcount
        finally:
            cursor.close()
    except Exception as error:
        logger.error('Could not insert the %s row for %s; the accept is '
                     'rolled back: %s', table, path, describe_error(error))
        raise RowNotWritten(STAFF_MESSAGE) from None
    if inserted:
        logger.info('Inserted the %s row for %s', table, path)
    else:
        logger.info('The %s row for %s already exists; left unchanged',
                    table, path)


def insert_statement(table, columns):
    """Return the parameterised INSERT for ``columns`` of ``table``.

    Names come from ``field_map``, not from users, but are still checked and
    quoted so a mistyped mapping fails loudly instead of producing bad SQL.
    """
    names = (table, KEY_COLUMN) + tuple(columns)
    for name in names:
        if not _IDENTIFIER.match(name):
            raise ValueError('Not a valid column or table name: {0!r}'
                             .format(name))
    if KEY_COLUMN not in columns:
        raise ValueError('The row has no {0} column'.format(KEY_COLUMN))
    return 'INSERT INTO {0} ({1}) VALUES ({2}) ON CONFLICT ({3}) DO NOTHING'.format(
        _quote(table),
        ', '.join(_quote(c) for c in columns),
        ', '.join(['%s'] * len(columns)),
        _quote(KEY_COLUMN),
    )


def _quote(name):
    return '"{0}"'.format(name)


def describe_error(error):
    """Name a database error by class, SQLSTATE and column, without its text."""
    parts = [type(error).__name__]
    code = getattr(error, 'pgcode', None)
    if code:
        parts.append('SQLSTATE ' + code)
    diag = getattr(error, 'diag', None)
    for attribute in ('column_name', 'constraint_name', 'datatype_name'):
        value = getattr(diag, attribute, None) if diag is not None else None
        if value:
            parts.append('{0}={1}'.format(attribute, value))
    return ', '.join(parts)


class RowDataManager(object):
    """Commit the inserts as the last vote of the Zope transaction.

    The ZODB votes first. If it fails, this manager rolls back. If the
    PostgreSQL commit fails here, the ZODB has not committed yet, so the
    transaction manager aborts it too.
    """

    def __init__(self, connection):
        self.connection = connection
        self.transaction_manager = transaction.manager

    def sortKey(self):
        return SORT_KEY

    def abort(self, txn):
        self._close(rollback=True)

    def tpc_begin(self, txn):
        pass

    def commit(self, txn):
        pass

    def tpc_vote(self, txn):
        try:
            self.connection.commit()
        except Exception as error:
            logger.error('Could not commit the application rows to '
                         'PostgreSQL; the accept is rolled back: %s',
                         describe_error(error))
            self._close(rollback=True)
            raise RowNotWritten(STAFF_MESSAGE) from None

    def tpc_finish(self, txn):
        self._close(rollback=False)

    def tpc_abort(self, txn):
        self._close(rollback=True)

    def _close(self, rollback):
        connection, self.connection = self.connection, None
        if connection is None:
            return
        try:
            if rollback:
                connection.rollback()
        except Exception as error:
            logger.warning('Could not roll back the PostgreSQL insert: %s',
                           describe_error(error))
        finally:
            try:
                connection.close()
            except Exception:
                pass
