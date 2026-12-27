"""Test the SteadyPg module.

Note:
We do not test the real PyGreSQL module, but we just
mock the basic connection functionality of that module.
We assume that the PyGreSQL module will detect lost
connections correctly and set the status flag accordingly.

Copyright and credit info:

* This test was contributed by Christoph Zwerschke
"""

import sys

import pg
import pytest

from dbutils.steady_pg import InvalidConnectionError, SteadyPgConnection


def test_version():
    """Check that the module and class versions are in sync."""
    from dbutils import __version__, steady_pg
    assert steady_pg.__version__ == __version__
    assert steady_pg.SteadyPgConnection.version == __version__


def test_mocked_connection():
    """Check that the mocked PyGreSQL connection behaves as expected."""
    db_cls = pg.DB
    db = db_cls(
        'SteadyPgTestDB', user='SteadyPgTestUser')
    assert hasattr(db, 'db')
    assert hasattr(db.db, 'status')
    assert db.db.status
    assert hasattr(db.db, 'query')
    assert hasattr(db.db, 'close')
    assert not hasattr(db.db, 'reopen')
    assert hasattr(db, 'reset')
    assert hasattr(db.db, 'num_queries')
    assert hasattr(db.db, 'session')
    assert not hasattr(db.db, 'get_tables')
    assert hasattr(db.db, 'db')
    assert db.db.db == 'SteadyPgTestDB'
    assert hasattr(db.db, 'user')
    assert db.db.user == 'SteadyPgTestUser'
    assert hasattr(db, 'query')
    assert hasattr(db, 'close')
    assert hasattr(db, 'reopen')
    assert hasattr(db, 'reset')
    assert hasattr(db, 'num_queries')
    assert hasattr(db, 'session')
    assert hasattr(db, 'get_tables')
    assert hasattr(db, 'dbname')
    assert db.dbname == 'SteadyPgTestDB'
    assert hasattr(db, 'user')
    assert db.user == 'SteadyPgTestUser'
    # queries are counted, and reopening the connection resets the counter
    for i in range(3):
        assert db.num_queries == i
        assert db.query(f'select test{i}') == f'test{i}'
    assert db.db.status
    db.reopen()
    assert db.db.status
    assert db.num_queries == 0
    assert db.query('select test4') == 'test4'
    assert db.get_tables() == 'test'
    # a closed connection cannot be used or closed again
    db.close()
    try:
        status = db.db.status
    except AttributeError:
        status = False
    assert not status
    with pytest.raises(pg.InternalError):
        db.close()
    with pytest.raises(pg.InternalError):
        db.query('select test')
    with pytest.raises(pg.InternalError):
        db.get_tables()


def test_broken_connection():
    """Check that errors when opening a connection are reported."""
    with pytest.raises(TypeError):
        SteadyPgConnection('wrong')
    db = SteadyPgConnection(dbname='ok')
    internal_error_cls = sys.modules[db._con.__module__].InternalError
    for _i in range(3):
        db.close()
    del db
    with pytest.raises(internal_error_cls):
        SteadyPgConnection(dbname='error')


@pytest.mark.parametrize("closeable", [False, True])
def test_close(closeable):
    """Check that closing is only allowed when the connection is closeable."""
    db = SteadyPgConnection(closeable=closeable)
    assert db._con.db
    assert db._con.valid is True
    db.close()
    assert closeable ^ (db._con.db is not None and db._con.valid)
    db.close()
    assert closeable ^ (db._con.db is not None and db._con.valid)
    db._close()
    assert not db._con.db
    db._close()
    assert not db._con.db


def test_connection():
    """Check that the connection wraps the PyGreSQL connection."""
    db = SteadyPgConnection(
        0, None, 1, 'SteadyPgTestDB', user='SteadyPgTestUser')
    assert hasattr(db, 'db')
    assert hasattr(db, '_con')
    assert db.db == db._con.db
    assert hasattr(db, '_usage')
    assert db._usage == 0
    assert hasattr(db.db, 'status')
    assert db.db.status
    assert hasattr(db.db, 'query')
    assert hasattr(db.db, 'close')
    assert not hasattr(db.db, 'reopen')
    assert hasattr(db.db, 'reset')
    assert hasattr(db.db, 'num_queries')
    assert hasattr(db.db, 'session')
    assert hasattr(db.db, 'db')
    assert db.db.db == 'SteadyPgTestDB'
    assert hasattr(db.db, 'user')
    assert db.db.user == 'SteadyPgTestUser'
    assert not hasattr(db.db, 'get_tables')
    assert hasattr(db, 'query')
    assert hasattr(db, 'close')
    assert hasattr(db, 'reopen')
    assert hasattr(db, 'reset')
    assert hasattr(db, 'num_queries')
    assert hasattr(db, 'session')
    assert hasattr(db, 'dbname')
    assert db.dbname == 'SteadyPgTestDB'
    assert hasattr(db, 'user')
    assert db.user == 'SteadyPgTestUser'
    assert hasattr(db, 'get_tables')
    # the wrapper keeps its own usage count next to the query count,
    # and get_tables() counts as a use, but not as a query
    for i in range(3):
        assert db._usage == i
        assert db.num_queries == i
        assert db.query(f'select test{i}') == f'test{i}'
    assert db.db.status
    assert db.get_tables() == 'test'
    assert db.db.status
    assert db._usage == 4
    assert db.num_queries == 3
    # reopening the connection resets both counters
    db.reopen()
    assert db.db.status
    assert db._usage == 0
    assert db.num_queries == 0
    assert db.query('select test') == 'test'
    assert db.db.status
    assert hasattr(db._con, 'status')
    assert db._con.status


def test_connection_close():
    """Check that closing the connection closes the PyGreSQL connection."""
    db = SteadyPgConnection(
        0, None, 1, 'SteadyPgTestDB', user='SteadyPgTestUser')
    db.query('select test')
    assert db.db.status
    db.close()
    try:
        status = db.db.status
    except AttributeError:
        status = False
    assert not status
    # the underlying connection is still wrapped, but cannot be used any more
    assert hasattr(db._con, 'close')
    assert hasattr(db._con, 'query')
    internal_error_cls = sys.modules[db._con.__module__].InternalError
    with pytest.raises(internal_error_cls):
        db._con.close()
    with pytest.raises(internal_error_cls):
        db._con.query('select test')


def test_connection_reopen_when_broken():
    """Check that the PyGreSQL connection is transparently reopened."""
    db = SteadyPgConnection(
        0, None, 1, 'SteadyPgTestDB', user='SteadyPgTestUser')
    # querying a closed connection reopens it and starts counting anew
    db.close()
    assert db.query('select test') == 'test'
    assert db.db.status
    assert db._usage == 1
    assert db.num_queries == 1
    # the same happens when the connection reports a bad status
    db.db.status = False
    assert not db.db.status
    assert db.query('select test') == 'test'
    assert db.db.status
    assert db._usage == 1
    assert db.num_queries == 1
    # and when it is used through one of the PyGreSQL extension methods
    db.db.status = False
    assert not db.db.status
    assert db.get_tables() == 'test'
    assert db.db.status
    assert db._usage == 1
    assert db.num_queries == 0


def test_connection_context_handler():
    """Check that the context handler commits or rolls back."""
    db = SteadyPgConnection(
        0, None, 1, 'SteadyPgTestDB', user='SteadyPgTestUser')
    assert db.session == []
    with db:
        db.query('select test')
    assert db.session == ['begin', 'commit']
    try:
        with db:
            db.query('error')
    except pg.ProgrammingError:
        error = True
    else:
        error = False
    assert error
    assert db._con.session == ['begin', 'commit', 'begin', 'rollback']


def test_connection_maxusage():
    """Check that the connection is reset when used too often."""
    db = SteadyPgConnection(10)
    # the connection is silently reset after every 10 uses
    for i in range(100):
        r = db.query(f'select test{i}')
        assert r == f'test{i}'
        assert db.db.status
        j = i % 10 + 1
        assert db._usage == j
        assert db.num_queries == j
    # the connection is also reset when a transaction is started, but then
    # the reset is postponed until the transaction has been ended, so the
    # usage count keeps growing beyond the maximum until then
    db.begin()
    assert db._usage == 1
    for i in range(100):
        r = db.get_tables()
        assert r == 'test'
        assert db.db.status
        if i == 49:
            db.commit()
        j = i % 10 + 1 if i > 49 else i + 2
        assert db._usage == j
        assert db.num_queries == 0
    # a connection that breaks in between is reset early,
    # which also restarts the counting of the uses
    for i in range(10):
        if i == 7:
            db.db.status = False
        r = db.query(f'select test{i}')
        assert r == f'test{i}'
        j = i % 7 + 1
        assert db._usage == j
        assert db.num_queries == j
    for i in range(10):
        if i == 5:
            db.db.status = False
        r = db.get_tables()
        assert r == 'test'
        j = (i + (3 if i < 5 else -5)) % 10 + 1
        assert db._usage == j
        j = 3 if i < 5 else 0
        assert db.num_queries == j
    # closing and reopening the connection restart the counting as well
    db.close()
    assert db.query('select test1') == 'test1'
    assert db._usage == 1
    assert db.num_queries == 1
    db.reopen()
    assert db._usage == 0
    assert db.num_queries == 0
    assert db.query('select test2') == 'test2'
    assert db._usage == 1
    assert db.num_queries == 1


def test_connection_setsession():
    """Check that the session is prepared after every reopening."""
    db = SteadyPgConnection(3, ('set time zone', 'set datestyle'))
    assert hasattr(db, 'num_queries')
    assert db.num_queries == 0
    assert hasattr(db, 'session')
    assert tuple(db.session) == ('time zone', 'datestyle')
    for _i in range(11):
        db.query('select test')
    assert db.num_queries == 2
    assert db.session == ['time zone', 'datestyle']
    db.query('set test')
    assert db.num_queries == 2
    assert db.session == ['time zone', 'datestyle', 'test']
    db.query('select test')
    assert db.num_queries == 1
    assert db.session == ['time zone', 'datestyle']
    db.close()
    db.query('set test')
    assert db.num_queries == 0
    assert db.session == ['time zone', 'datestyle', 'test']


@pytest.mark.parametrize("closeable", [False, True])
def test_begin(closeable):
    """Check that transparent reopening is suspended after begin()."""
    db = SteadyPgConnection(closeable=closeable)
    db.begin()
    assert db.session == ['begin']
    db.query('select test')
    assert db.num_queries == 1
    db.close()
    db.query('select test')
    assert db.num_queries == 1
    db.begin()
    assert db.session == ['begin']
    db.db.close()
    with pytest.raises(pg.InternalError):
        db.query('select test')
    assert db.num_queries == 0
    db.query('select test')
    assert db.num_queries == 1
    assert db.begin('select sql:begin') == 'sql:begin'
    assert db.num_queries == 2


def test_query_error_when_connection_is_healthy():
    """Check that a query error is propagated when the connection is fine."""
    db = SteadyPgConnection()
    db.query('select test')
    assert db._usage == 1
    # the statement is bad, but the connection is not, so it is not reset
    with pytest.raises(pg.ProgrammingError):
        db.query('error')
    assert db.db.status
    assert db._usage == 1
    assert db.query('select test') == 'test'
    assert db._usage == 2


def test_query_retried_when_connection_is_lost():
    """Check that a query is retried when the connection was lost."""
    db = SteadyPgConnection()
    query = db._con.query
    queries = []

    def failing_query(qstr):
        """Lose the connection while the first query is running."""
        queries.append(qstr)
        if len(queries) == 1:
            db._con.db.status = False
            raise pg.InternalError
        return query(qstr)

    db._con.query = failing_query
    # the connection looked healthy before the query, so it is only
    # reset afterwards, and the query is then run a second time
    assert db.query('select test') == 'test'
    assert queries == ['select test', 'select test']
    assert db.db.status
    assert db._usage == 1


def test_reopen_when_broken_in_transaction():
    """Check that a transaction is ended when reopening fails."""
    db = SteadyPgConnection()
    db.begin()
    assert db._transaction
    # the connection cannot even be closed properly any more
    db._con.db.valid = False
    db.reopen()
    assert not db._transaction


def test_reset_when_reopening_fails():
    """Check that a rollback is attempted when a reset is impossible."""
    db = SteadyPgConnection()
    db.begin()
    # the connection can neither be reset nor have its session prepared
    db._setsession_sql = ('error',)
    db._con.db = None
    db.reset()
    assert not db._transaction
    assert db.session == ['rollback']


def test_invalid_connection():
    """Check that the members of an invalid connection are not accessible."""
    db = SteadyPgConnection()
    assert db.query('select test') == 'test'
    db._con = None
    with pytest.raises(InvalidConnectionError):
        db.query  # noqa: B018
    with pytest.raises(InvalidConnectionError):
        db.session  # noqa: B018


@pytest.fixture
def pg_with_transaction_methods(monkeypatch):
    """Add the transaction methods that real PyGreSQL connections have.

    These methods have the same signatures as in the real DB class.
    """
    def begin(self, mode=None):
        """Begin a transaction."""
        return self.query(f'begin {mode}' if mode else 'begin')

    def commit(self):
        """Commit the current transaction."""
        return self.query('commit')

    def end(self):
        """Commit the current transaction."""
        return self.query('end')

    def rollback(self, name=None):
        """Roll back the current transaction."""
        return self.query(f'rollback to {name}' if name else 'rollback')

    for method in (begin, commit, end, rollback):
        monkeypatch.setattr(pg.DB, method.__name__, method, raising=False)


@pytest.mark.usefixtures("pg_with_transaction_methods")
@pytest.mark.parametrize("end", ["end", "commit", "rollback"])
def test_transaction_methods_of_driver(end):
    """Check that the transaction methods of the driver are used."""
    db = SteadyPgConnection()
    db.begin()
    assert db._transaction
    assert db.session == ['begin']
    db.query('select test')
    assert db.num_queries == 1
    getattr(db, end)()
    assert not db._transaction
    assert db.session == ['begin', end]


def test_alias_names_for_transaction_methods():
    """Check that the alias names of PyGreSQL are tracked as well."""
    db = SteadyPgConnection()
    db.start()
    assert db._transaction
    db.abort()
    assert not db._transaction
    assert db.session == ['begin', 'rollback']


@pytest.mark.usefixtures("pg_with_transaction_methods")
def test_begin_of_driver_with_mode():
    """Check that the transaction mode is passed on to the driver."""
    db = SteadyPgConnection()
    db.begin('read only')
    assert db._transaction
    assert db.session == ['begin read only']


@pytest.mark.usefixtures("pg_with_transaction_methods")
@pytest.mark.parametrize("end", ["end", "commit"])
def test_commit_with_sql(end):
    """Check that an explicit SQL command can be used for the commit."""
    db = SteadyPgConnection()
    db.begin()
    getattr(db, end)(f'{end} work')
    assert not db._transaction
    assert db.session == ['begin', f'{end} work']


@pytest.mark.usefixtures("pg_with_transaction_methods")
def test_rollback_of_driver_to_savepoint():
    """Check that the transaction stays open after a partial rollback."""
    db = SteadyPgConnection()
    db.begin()
    db.rollback('sp')
    assert db._transaction
    assert db.session == ['begin', 'rollback to sp']
    db.rollback()
    assert not db._transaction
    assert db.session == ['begin', 'rollback to sp', 'rollback']


@pytest.mark.parametrize("closeable", [False, True])
@pytest.mark.parametrize("end", ["end", "commit", "rollback"])
def test_end(closeable, end):
    """Check that end(), commit() and rollback() finish the transaction."""
    db = SteadyPgConnection(closeable=closeable)
    db.begin()
    db.query('select test')
    getattr(db, end)()
    assert db.session == ['begin', end]
    # the transaction is over, so the connection is reopened transparently
    db.db.close()
    db.query('select test')
    assert db.num_queries == 1
    # a transaction can also be ended with an explicit SQL command
    db.begin()
    assert db._transaction
    assert getattr(db, end)(f'select sql:{end}') == f'sql:{end}'
    assert not db._transaction
    assert db.num_queries == 2


def test_error_in_transaction_when_connection_is_healthy():
    """Check that a failed statement does not end the transaction."""
    db = SteadyPgConnection()
    db.begin()
    with pytest.raises(pg.ProgrammingError):
        db.query('error')
    # the transaction is still open on the server and must stay marked
    assert db._transaction
    assert db.query('select test') == 'test'
    assert db._transaction
    db.rollback()
    assert not db._transaction
    assert db.session == ['begin', 'rollback']


def test_error_in_transaction_when_connection_is_lost():
    """Check that losing the connection ends the transaction."""
    db = SteadyPgConnection()
    db.begin()
    db._con.db.status = False
    with pytest.raises(pg.ProgrammingError):
        db.query('error')
    assert not db._transaction
    # so the connection is transparently reset with the next query
    assert db.query('select test') == 'test'
    assert db.db.status


def test_error_in_transaction_when_connection_is_closed():
    """Check that a transaction is ended when the connection is gone."""
    db = SteadyPgConnection()
    db.begin()
    db._con.close()
    with pytest.raises(pg.InternalError):
        db.query('select test')
    assert not db._transaction
    assert db.query('select test') == 'test'


def test_no_reset_after_error_in_transaction():
    """Check that the connection is not reset inside a failed transaction."""
    db = SteadyPgConnection(2)
    db.begin()
    assert db.query('select test') == 'test'
    with pytest.raises(pg.ProgrammingError):
        db.query('error')
    # the usage limit must not replace the connection, since this
    # would silently continue outside of the transaction
    for _i in range(5):
        assert db.query('select test') == 'test'
    assert db.session == ['begin']
    assert db._usage == 7
    db.commit()
    assert db.query('select test') == 'test'
    assert db._usage == 1


def test_begin_when_connection_is_lost():
    """Check that a lost connection is reopened when a transaction starts."""
    db = SteadyPgConnection()
    query = db._con.query
    queries = []

    def failing_query(qstr):
        """Notice the loss of the connection with the first query."""
        queries.append(qstr)
        if len(queries) == 1:
            db._con.db.status = False
            raise pg.InternalError
        return query(qstr)

    db._con.query = failing_query
    db.begin()
    assert queries == ['begin', 'begin']
    assert db._transaction
    assert db.db.status
    assert db.session == ['begin']


def test_begin_when_connection_cannot_be_reopened():
    """Check that a failing begin still marks the transaction."""
    db = SteadyPgConnection()
    db._con.db.valid = False
    with pytest.raises(pg.InternalError):
        db.begin()
    # a failed begin can also mean that a transaction is already open
    assert db._transaction
