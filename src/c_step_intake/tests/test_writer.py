# -*- coding: utf-8 -*-
"""Accepting an application inserts its PostgreSQL row, or is rolled back."""
from unittest import mock

from plone import api
from plone.app.testing import setRoles
from plone.app.testing import TEST_USER_ID
from plone.dexterity.utils import createContentInContainer
from c_step_intake.db import writer
from c_step_intake.db.serializer import to_row
from c_step_intake.testing import C_STEP_INTAKE_FUNCTIONAL_TESTING
from c_step_intake.testing import C_STEP_INTAKE_INTEGRATION_TESTING
from c_step_intake.tests.test_eligibility_rules import step_payload

import os
import transaction
import unittest

DSN = 'postgresql://intake@db.example.edu/step'
SEND_EMAIL = 'c_step_intake.notifications.api.portal.send_email'
CONNECT = 'c_step_intake.db.writer.connect'


class FakeDatabaseError(Exception):
    """Shaped like a psycopg2 error: SQLSTATE and diagnostics."""

    pgcode = '22P02'

    def __init__(self, message, column_name=None):
        super().__init__(message)
        self.diag = mock.Mock(column_name=column_name, constraint_name=None,
                              datatype_name=None)


def fake_connection(rowcount=1):
    connection = mock.MagicMock()
    connection.cursor.return_value.rowcount = rowcount
    return connection


def queued():
    """Applications queued on the current transaction, without queuing."""
    for hook, args, _kwargs in transaction.get().getBeforeCommitHooks():
        if hook is writer.write_rows:
            return args[0]
    return []


class ApplicationMixin(object):

    def make_submitted_application(self):
        self.portal = self.layer['portal']
        setRoles(self.portal, TEST_USER_ID, ['Manager'])
        folder = api.content.create(
            container=self.portal, type='Folder', id='applications')
        self.application = createContentInContainer(
            folder, 'step_application', checkConstraints=False,
            **step_payload())
        self.transition('submit')

    def transition(self, name):
        with mock.patch(SEND_EMAIL):
            api.content.transition(obj=self.application, transition=name)

    def set_dsn(self, value=DSN):
        patcher = mock.patch.dict(os.environ, {writer.DSN_ENV_VAR: value})
        patcher.start()
        self.addCleanup(patcher.stop)


class TestQueueOnAccept(ApplicationMixin, unittest.TestCase):

    layer = C_STEP_INTAKE_INTEGRATION_TESTING

    def setUp(self):
        self.set_dsn()
        self.make_submitted_application()

    def test_submit_queues_nothing(self):
        self.assertEqual('manual_review',
                         api.content.get_state(self.application))
        self.assertEqual([], queued())

    def test_accept_queues_the_application(self):
        self.transition('accept')
        self.assertEqual([self.application], queued())

    def test_other_decisions_queue_nothing(self):
        self.transition('request_info')
        self.transition('reject')
        self.assertEqual([], queued())

    def test_accepting_twice_queues_once(self):
        self.transition('accept')
        self.transition('reopen')
        self.transition('accept')
        self.assertEqual(1, len(queued()))

    def test_unset_dsn_logs_warning_and_queues_nothing(self):
        del os.environ[writer.DSN_ENV_VAR]
        with self.assertLogs('c_step_intake', 'WARNING') as logs:
            self.transition('accept')
        self.assertEqual([], queued())
        self.assertIn(writer.DSN_ENV_VAR, logs.output[0])
        self.assertEqual('accepted', api.content.get_state(self.application))


class TestWriteRows(ApplicationMixin, unittest.TestCase):

    layer = C_STEP_INTAKE_INTEGRATION_TESTING

    def setUp(self):
        self.set_dsn()
        self.make_submitted_application()
        self.transition('accept')
        self.connection = fake_connection()
        self.txn = transaction.get()

    def write(self):
        with mock.patch(CONNECT, return_value=self.connection) as connect, \
                mock.patch.object(self.txn, 'join') as join:
            writer.write_rows(queued())
        return connect, join

    def test_inserts_the_row_and_joins_the_transaction(self):
        connect, join = self.write()
        connect.assert_called_once_with(DSN)
        row = to_row(self.application)
        self.connection.cursor.return_value.execute.assert_called_once_with(
            writer.insert_statement('step_student', tuple(row)),
            tuple(row.values()))
        self.assertIsNotNone(row['accepted_date'])
        [manager], _kwargs = join.call_args
        self.assertIsInstance(manager, writer.RowDataManager)
        # Committed only when the transaction votes.
        self.connection.commit.assert_not_called()

    def test_existing_row_is_left_unchanged(self):
        self.connection.cursor.return_value.rowcount = 0
        with self.assertLogs('c_step_intake', 'INFO') as logs:
            self.write()
        self.assertIn('already exists', logs.output[-1])

    def test_reopened_before_commit_writes_nothing(self):
        self.transition('reopen')
        connect, join = self.write()
        connect.assert_not_called()
        join.assert_not_called()

    def test_failed_insert_raises_and_logs_no_applicant_data(self):
        zip_code = self.application.zip_code
        self.connection.cursor.return_value.execute.side_effect = (
            FakeDatabaseError('invalid input syntax for type integer: "{0}"'
                              .format(zip_code), column_name='zip_code'))
        with self.assertLogs('c_step_intake', 'ERROR') as logs, \
                self.assertRaises(writer.RowNotWritten) as raised:
            self.write()
        self.connection.rollback.assert_called_once_with()
        self.connection.close.assert_called_once_with()
        self.assertIsNone(raised.exception.__cause__)
        self.assertTrue(raised.exception.__suppress_context__)
        output = '\n'.join(logs.output)
        self.assertIn('SQLSTATE 22P02', output)
        self.assertIn('column_name=zip_code', output)
        self.assertNotIn(zip_code, output)
        self.assertNotIn(zip_code, str(raised.exception))

    def test_connect_failure_raises(self):
        with mock.patch(CONNECT, side_effect=OSError('connection refused')), \
                self.assertLogs('c_step_intake', 'ERROR') as logs, \
                self.assertRaises(writer.RowNotWritten):
            writer.write_rows(queued())
        self.assertIn('connection refused', logs.output[0])


class TestRollsBackOnCommit(ApplicationMixin, unittest.TestCase):
    """Real commits: the accept and the row succeed or fail together."""

    layer = C_STEP_INTAKE_FUNCTIONAL_TESTING

    def setUp(self):
        self.set_dsn()
        self.make_submitted_application()
        transaction.commit()
        self.connection = fake_connection()

    def accept_and_commit(self):
        self.transition('accept')
        with mock.patch(CONNECT, return_value=self.connection):
            transaction.commit()

    def state_after_commit_attempt(self):
        transaction.abort()
        return api.content.get_state(self.application)

    def test_successful_insert_commits_the_accept(self):
        self.accept_and_commit()
        self.connection.commit.assert_called_once_with()
        self.connection.rollback.assert_not_called()
        self.connection.close.assert_called_once_with()
        self.assertEqual('accepted', self.state_after_commit_attempt())

    def test_failed_insert_rolls_back_the_accept(self):
        self.connection.cursor.return_value.execute.side_effect = (
            FakeDatabaseError('refused'))
        with self.assertLogs('c_step_intake', 'ERROR'), \
                self.assertRaises(writer.RowNotWritten):
            self.accept_and_commit()
        self.connection.commit.assert_not_called()
        self.assertEqual('manual_review', self.state_after_commit_attempt())

    def test_failed_database_commit_rolls_back_the_accept(self):
        self.connection.commit.side_effect = FakeDatabaseError('refused')
        with self.assertLogs('c_step_intake', 'ERROR'), \
                self.assertRaises(writer.RowNotWritten):
            self.accept_and_commit()
        self.connection.rollback.assert_called_once_with()
        self.assertEqual('manual_review', self.state_after_commit_attempt())

    def test_unreachable_database_rolls_back_the_accept(self):
        self.transition('accept')
        with mock.patch(CONNECT, side_effect=OSError('timeout')), \
                self.assertLogs('c_step_intake', 'ERROR'), \
                self.assertRaises(writer.RowNotWritten):
            transaction.commit()
        self.assertEqual('manual_review', self.state_after_commit_attempt())


class TestInsertStatement(unittest.TestCase):

    def test_statement_inserts_and_never_updates(self):
        self.assertEqual(
            'INSERT INTO "step_student" ("student_id", "first_name") '
            'VALUES (%s, %s) ON CONFLICT ("student_id") DO NOTHING',
            writer.insert_statement('step_student',
                                    ('student_id', 'first_name')))

    def test_bad_names_are_refused(self):
        for table, columns in (('step_student; drop', ('student_id',)),
                               ('step_student', ('student_id', 'Bad"Name'))):
            with self.subTest(table=table, columns=columns), \
                    self.assertRaises(ValueError):
                writer.insert_statement(table, columns)

    def test_row_without_student_id_is_refused(self):
        with self.assertRaises(ValueError):
            writer.insert_statement('step_student', ('first_name',))


class TestRowDataManager(unittest.TestCase):

    def setUp(self):
        self.connection = fake_connection()
        self.manager = writer.RowDataManager(self.connection)

    def test_vote_commits_and_finish_closes(self):
        self.manager.tpc_vote(None)
        self.connection.commit.assert_called_once_with()
        self.manager.tpc_finish(None)
        self.connection.rollback.assert_not_called()
        self.connection.close.assert_called_once_with()

    def test_failed_commit_rolls_back_and_raises(self):
        self.connection.commit.side_effect = FakeDatabaseError('refused')
        with self.assertLogs('c_step_intake', 'ERROR'), \
                self.assertRaises(writer.RowNotWritten):
            self.manager.tpc_vote(None)
        self.connection.rollback.assert_called_once_with()
        self.connection.close.assert_called_once_with()
        # The transaction manager then aborts every resource; a second
        # close must be harmless.
        self.manager.tpc_abort(None)
        self.connection.close.assert_called_once_with()

    def test_abort_rolls_back(self):
        self.manager.abort(None)
        self.connection.rollback.assert_called_once_with()
        self.connection.close.assert_called_once_with()

    def test_votes_after_the_zodb(self):
        for storage_key in ('/var/plone/filestorage/Data.fs',
                            'C:\\plone\\Data.fs', 'RelStorage: postgresql',
                            'zzz'):
            self.assertGreater(self.manager.sortKey(), storage_key)
