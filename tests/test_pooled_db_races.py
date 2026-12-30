"""Test the PooledDB module with threads running in all possible orders.

Contrary to the stress test, this finds problems systematically and always in
the same way.  See the interleaving module for how this works.

Most of these tests are only run with "pytest -m slow", since they take several
minutes altogether.
"""

from contextlib import suppress
from itertools import count

import pytest

from dbutils import pooled_db, steady_db
from dbutils.pooled_db import PooledDB

from . import mock_row_db
from .interleaving import (
    SwitchingCondition,
    explore,
    switch,
    wait_until,
)

OperationalError = mock_row_db.OperationalError


class Database(mock_row_db.Database):
    """A database that switches threads and fails in a predefined way.

    The failures are given as a set of strings like "insert anna", where the
    operation fails only once for this row, and "break anna", where the
    connection is broken as well.  With "wrong anna", the error does not mean
    that there is a problem with the connection.  With "connect", all attempts
    to reconnect fail until the end of the test.
    """

    def __init__(self, failures=()):
        """Set the initial state."""
        super().__init__()
        self.failures = set(failures)
        self.committed = set()  # transactions that have been committed
        self.unstarted = set()  # rows inserted after losing the transaction
        self.connections = []
        self.started = False

    def connect(self):
        """Create a new connection if possible."""
        switch()
        if self.started and 'connect' in self.failures:
            raise OperationalError
        con = Connection(self)
        self.connections.append(con)
        switch()
        return con


class Connection(mock_row_db.Connection):
    """A connection of this database."""

    def __init__(self, database):
        """Set the initial state."""
        super().__init__(database)
        self.broken = False
        self.ending = 0  # number of running commits and rollbacks
        self.started = set()  # transactions that have not been rolled back

    def fail(self, operation, rows):
        """Fail if this is requested for one of the rows."""
        failures = self.database.failures
        for row in rows:
            for kind in ('', 'break ', 'wrong '):
                failure = f'{kind}{operation} {row}'
                if failure in failures:
                    failures.remove(failure)
                    self.broken = kind == 'break '
                    raise (mock_row_db.ProgrammingError if kind == 'wrong '
                           else OperationalError)

    def check(self):
        """Check whether the connection can be used."""
        super().check()
        if self.broken:
            raise OperationalError

    def begin(self, name):
        """Start a transaction with the given name."""
        switch()
        self.check()
        self.fail('begin', [name])
        self.started.add(name)
        switch()

    def end(self, operation, method):
        """Commit or roll back the transaction."""
        self.ending += 1
        try:
            switch()
            self.check()
            self.fail(operation, self.pending)
            method()
            switch()
        finally:
            self.ending -= 1

    def commit(self):
        """Commit the transaction."""
        self.end('commit', self.commit_now)

    def commit_now(self):
        """Commit the transaction without switching threads."""
        # this ends all of them, as documented, but they are not lost
        self.database.committed.update(self.started)
        super().commit()

    def rollback(self):
        """Roll back the transaction."""
        self.end('rollback', self.rollback_now)

    def rollback_now(self):
        """Roll back the transaction without switching threads."""
        self.started.clear()
        super().rollback()

    def close(self):
        """Close the connection."""
        switch()
        super().close()

    def cursor(self):
        """Create a new cursor."""
        switch()
        self.check()
        return Cursor(self)


class Cursor(mock_row_db.Cursor):
    """A cursor of this database."""

    def execute(self, operation, row=None):
        """Execute an operation."""
        switch()
        self.con.check()
        if row:
            self.con.fail(operation, [row])
            database = self.con.database
            if row not in self.con.started | database.committed:
                database.unstarted.add(row)
        super().execute(operation, row)
        switch()


class Client:
    """A user of the pool that checks whether everything is as expected."""

    def __init__(self, name, clients):
        """Set the initial state."""
        self.name = name
        self.clients = clients
        clients.append(self)
        self.numbers = count(1)
        self.con = self.steady_con = None
        self.in_transaction = False  # until the client itself has ended it
        self.is_ending = False
        self.joined = []  # clients that got the connection meanwhile
        self.looked_at = None, None, []
        self.disturbed = False  # whether others have ended the transaction
        self.has_worked = False  # whether something can have been lost
        self.rows = []

    def get_others(self):
        """Get all other clients that are using the same connection."""
        return [client for client in self.clients if client is not self
                and client.con and client.steady_con is self.steady_con]

    def connect(self, pool):
        """Get a connection from the pool."""
        self.con = con = pool.connection()
        self.steady_con = con._con

    def look_at(self, steady_con):
        """Check the others when a connection is considered to be shareable.

        If another client starts a transaction after this moment, then this
        client counts as one that was already sharing the connection before.
        """
        problem = None
        if steady_con._con.ending:
            problem = "shared during commit or rollback"
        others = [client for client in self.clients
                  if client.con and client.steady_con is steady_con]
        for other in others:
            if other.in_transaction and not other.is_ending:
                problem = f"{self.name} joined {other.name} in a transaction"
        self.looked_at = steady_con, problem, [
            other.joined for other in others]

    def join(self, steady_con):
        """Check whether the client may really share the connection."""
        looked_at, problem, joined = self.looked_at
        assert looked_at is steady_con, "shared without checking"
        assert not problem, problem
        for names in joined:
            names.append(self.name)

    def begin(self):
        """Start a transaction."""
        self.disturbed = self.has_worked = False
        self.rows = []
        self.database = self.steady_con._creator.__self__
        self.database.committed.discard(self.name)
        self.database.unstarted.discard(self.name)
        # others can still get the connection until this has returned
        self.has_worked = True  # since the driver has a begin() method
        self.con.begin(self.name)
        self.in_transaction = True
        if any(other.is_ending for other in self.get_others()):
            self.disturbed = True

    def insert(self):
        """Insert a row with the name of the client."""
        self.has_worked = True
        row = self.name
        self.cursor = self.con.cursor()
        self.cursor.execute('insert', row)
        self.rows.append(row)

    def end(self, method):
        """End the transaction and check who got the connection."""
        for other in self.get_others():
            other.disturbed = True
        self.joined = []
        self.is_ending = True
        try:
            getattr(self.con, method)()
        except Exception:
            if method == 'commit':
                # this client is expected to call rollback() now
                assert not self.joined or not self.in_transaction, (
                    f"{self.joined} joined {self.name} after an error")
            else:
                self.in_transaction = False
            raise
        else:
            self.in_transaction = False
        finally:
            self.is_ending = False

    def commit(self):
        """Commit and check that the rows have been stored."""
        in_transaction = self.in_transaction
        try:
            self.end('commit')
        except OperationalError as error:
            if 'have been lost' in str(error):
                assert self.has_worked, "there was nothing to be lost"
            raise
        if in_transaction:  # must be noticed even if disturbed by others
            stored = self.steady_con._creator.__self__.rows
            for row in self.rows:
                assert row in stored, f"the row of {row} was lost"
                assert row not in self.database.unstarted, (
                    f"the transaction of {row} was lost before inserting")

    def rollback(self):
        """Roll back and check that the rows have not been stored."""
        in_transaction = self.in_transaction
        self.end('rollback')
        if in_transaction and not self.disturbed:
            stored = self.steady_con._creator.__self__.rows
            for row in self.rows:
                assert row not in stored, f"the row of {row} was stored"

    def close(self):
        """Return the connection to the pool."""
        self.in_transaction = False
        # the connection can already be used by others before this has finished
        con, self.con = self.con, None
        if con:
            con.close()


# Different ways of using a connection

def use_transaction(client):
    """Use a transaction as recommended in the documentation."""
    try:
        try:
            client.begin()  # must also be ended if this fails
            client.insert()
            client.commit()
        except mock_row_db.Error:
            client.rollback()
    except mock_row_db.Error:
        pass  # the rollback can also fail


def roll_back(client):
    """Roll back a transaction."""
    with suppress(mock_row_db.Error):
        client.begin()
        client.insert()
    with suppress(mock_row_db.Error):
        client.rollback()


def forget_to_end(client):
    """Do not end a transaction at all."""
    with suppress(mock_row_db.Error):
        client.begin()
        client.insert()


def use_no_transaction(client):
    """Commit changes without having called begin()."""
    try:
        try:
            client.insert()
            client.commit()
        except mock_row_db.Error:
            client.rollback()
    except mock_row_db.Error:
        pass


def only_roll_back(client):
    """Call rollback() without having called begin()."""
    with suppress(mock_row_db.Error):
        client.rollback()


def do_nothing(_client):
    """Only get and return the connection."""


def roll_back_before(client):
    """Call rollback() before using a transaction."""
    only_roll_back(client)
    use_transaction(client)


def run_scenario(
        monkeypatch, sharing, joining, failures=(), max_preemptions=2,
        modules=(), keep=False, **options):
    """Run the given clients in all orders.

    The sharing clients already share a connection from the beginning,
    while the joining ones still have to get one from the pool.
    If keep is set, the sharing clients only return the connection when all
    others have finished, which must not let these wait forever.
    """
    monkeypatch.setattr(steady_db, 'RLock', SwitchingCondition)
    monkeypatch.setattr(pooled_db, 'Condition', SwitchingCondition)
    options = {'maxshared': 1, 'maxconnections': 1, 'ping': 0, **options}

    share = pooled_db.SharedDBConnection.share
    is_reserved = steady_db.SteadyDBConnection._is_reserved

    def run(scheduler):

        def checked_is_reserved(steady_con):
            with steady_con._transaction_lock:
                reserved = is_reserved(steady_con)
                if not reserved and scheduler.running is not None:
                    clients[scheduler.running].look_at(steady_con)
                return reserved

        def checked_share(shared_con):
            if scheduler.running is not None:
                clients[scheduler.running].join(shared_con.con)
            share(shared_con)

        monkeypatch.setattr(
            pooled_db.SharedDBConnection, 'share', checked_share)
        monkeypatch.setattr(
            steady_db.SteadyDBConnection, '_is_reserved', checked_is_reserved)
        database = Database(failures)
        pool = PooledDB(database, blocking=True, **options)
        clients = []
        joined = []

        def get_function(number, use, is_joining):
            client = Client("abcd"[number], clients)
            if not is_joining:
                client.connect(pool)

            def function():
                if is_joining:
                    try:
                        client.connect(pool)
                    except mock_row_db.Error:
                        # can happen if reconnecting is not possible
                        joined.append(client)
                        return
                try:
                    use(client)
                    if keep and not is_joining:
                        wait_until(lambda: len(joined) == len(joining))
                finally:
                    client.close()
                    if is_joining:
                        joined.append(client)

            return function

        functions = [
            get_function(number, use, number >= len(sharing))
            for number, use in enumerate([*sharing, *joining])]
        database.started = True
        errors = scheduler.run(functions)
        try:
            for error in errors:
                raise error
            assert not scheduler.aborted, "threads are waiting forever"
            assert pool._connections == 0
            assert not pool._shared_cache
            idle = [con._con for con in pool._idle_cache]
            for con in database.connections:
                assert con.closed or con in idle, "connection was leaked"
                assert not con.pending or con.closed, "still in transaction"
            for con in pool._idle_cache:
                assert not con._is_reserved()
            database.failures.clear()
            pool.connection().cursor().execute('select')
        except Exception as error:
            # can be repeated by passing this order to the scheduler
            order = [step[2] for step in scheduler.steps]
            raise AssertionError(f"{error!r} with order {order}") from error

    return explore(run, max_preemptions, modules)


USES = [use_transaction, roll_back, forget_to_end, use_no_transaction,
        only_roll_back, roll_back_before, do_nothing]

FAILURES = [
    (), ('insert a',), ('insert a', 'connect'),
    ('break insert a',), ('break insert a', 'connect'),
    ('break begin a',),
    ('commit a',), ('commit a', 'connect'),
    ('break commit a',), ('break commit a', 'connect'),
    ('rollback a',), ('rollback a', 'connect'),
    ('insert a', 'rollback a', 'connect'),
    ('commit a', 'rollback a', 'connect'),
    ('wrong insert a',), ('wrong commit a',),
    ('wrong insert a', 'break commit b'), ('wrong rollback a', 'commit b')]


@pytest.mark.parametrize("failures", [
    (), ('break insert a', 'connect'), ('commit a',)], ids=", ".join)
def test_two_users(monkeypatch, failures):
    """Check that a new user cannot get into a transaction (quick test)."""
    run_scenario(
        monkeypatch, [use_transaction], [use_transaction],
        failures, max_preemptions=1, keep=True)


@pytest.mark.slow
@pytest.mark.parametrize("failures", FAILURES, ids=", ".join)
@pytest.mark.parametrize("second", USES)
def test_transactions(monkeypatch, second, failures):
    """Check that a new user cannot get into a transaction of others."""
    run_scenario(
        monkeypatch, [use_transaction, second], [use_transaction],
        failures, max_preemptions=1)


@pytest.mark.slow
@pytest.mark.parametrize("failures", [
    # after such a rollback, the transaction can still be open
    failures for failures in FAILURES if 'wrong rollback a' not in failures],
    ids=", ".join)
@pytest.mark.parametrize("first", [roll_back, use_no_transaction])
def test_nobody_waits_forever(monkeypatch, first, failures):
    """Check that others can use the connection if it is not returned."""
    run_scenario(
        monkeypatch, [first, roll_back_before], [use_transaction],
        failures, max_preemptions=1, keep=True)


@pytest.mark.slow
@pytest.mark.parametrize("options", [
    {'maxshared': 2, 'maxconnections': 2}, {'maxusage': 1}, {'reset': False},
    {'ping': (7, lambda con: not con.broken)}],
    ids=["two connections", "maxusage", "no reset", "ping"])
@pytest.mark.parametrize("failures", [
    ('break insert a', 'connect'), ('commit a',)], ids=", ".join)
def test_other_options(monkeypatch, failures, options):
    """Check that these options do not cause additional problems."""
    run_scenario(
        monkeypatch, [use_transaction, use_no_transaction],
        [use_transaction], failures, max_preemptions=1, **options)


@pytest.mark.slow
@pytest.mark.parametrize("failures", [
    ('insert b',), ('insert b', 'connect'), ('break insert b', 'connect')],
    ids=", ".join)
def test_wake_up_after_abandoned_transaction(monkeypatch, failures):
    """Check that others are notified if an error ends the transaction."""

    def leave(client):
        forget_to_end(client)
        client.close()

    def fail(client):
        wait_until(lambda: not client.clients[0].con)
        with suppress(mock_row_db.Error):
            client.insert()

    run_scenario(
        monkeypatch, [leave, fail], [use_transaction],
        failures, max_preemptions=1, keep=True)


def test_unprotected_connection_is_detected(monkeypatch):
    """Check that these tests can really find a problem."""
    monkeypatch.setattr(
        steady_db.SteadyDBConnection, '_is_reserved', lambda _self: False)
    with pytest.raises(AssertionError):
        run_scenario(
            monkeypatch, [roll_back], [use_transaction], max_preemptions=1)
