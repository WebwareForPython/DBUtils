"""Test the PooledDB module.

Note:
We don't test performance here, so the test does not predicate
whether PooledDB actually will help in improving performance or not.
We also assume that the underlying SteadyDB connections are tested.

Copyright and credit info:

* This test was contributed by Christoph Zwerschke
"""

import gc
from queue import Empty, Queue
from threading import Event, Thread
from time import sleep

import pytest

from dbutils import steady_db
from dbutils.pooled_db import (
    InvalidConnectionError,
    NotSupportedError,
    PooledDB,
    PoolLock,
    SharedDBConnection,
    TooManyConnectionsError,
)
from dbutils.steady_db import SteadyDBConnection

from . import mock_row_db


def test_version():
    """Check that the module and class versions are in sync."""
    from dbutils import __version__, pooled_db
    assert pooled_db.__version__ == __version__
    assert PooledDB.version == __version__


@pytest.mark.parametrize("threadsafety", [None, 0])
def test_no_threadsafety(dbapi, threadsafety):
    """Check that a database module that is not thread-safe is rejected."""
    dbapi.threadsafety = threadsafety
    with pytest.raises(NotSupportedError):
        PooledDB(dbapi)


def test_creator_function(dbapi):
    """Check that a creator function can be used instead of a module."""
    pool = PooledDB(dbapi.connect, 1, database='ok')
    # the threadsafety cannot be determined from a plain creator function,
    # so the connections are optimistically assumed to be thread-safe,
    # but not safe enough to be shared between several threads
    assert pool._maxshared == 0
    db = pool.connection()
    assert db.threadsafety() == dbapi.threadsafety
    cursor = db.cursor()
    cursor.execute('select test')
    assert cursor.fetchone() == 'test'


def test_creator_without_threadsafety(dbapi):
    """Check that a creator that hides its threadsafety is rejected."""

    class Creator:
        """A database module that does not report its threadsafety."""

        connect = staticmethod(dbapi.connect)

    with pytest.raises(NotSupportedError):
        PooledDB(Creator)


def test_creator_with_unsafe_connections(dbapi, monkeypatch):
    """Check that connections that are not thread-safe are rejected."""
    monkeypatch.delattr(dbapi, 'threadsafety')
    # the pool optimistically assumes that a creator function provides
    # thread-safe connections, but the connections themselves know better
    pool = PooledDB(dbapi.connect, 0)
    with pytest.raises(NotSupportedError):
        pool.connection()


@pytest.mark.parametrize("threadsafety", [1, 2, 3])
def test_threadsafety(dbapi, threadsafety):
    """Check that connections are only shared when they may be."""
    dbapi.threadsafety = threadsafety
    pool = PooledDB(dbapi, 0, 0, 1)
    assert hasattr(pool, '_maxshared')
    if threadsafety > 1:
        assert pool._maxshared == 1
        assert hasattr(pool, '_shared_cache')
    else:
        assert pool._maxshared == 0
        assert not hasattr(pool, '_shared_cache')


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_create_connection(dbapi, threadsafety):
    """Check that the pool creates connections with the given parameters."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(
        dbapi, 1, 1, 1, 0, False, None, None, True, None, None, None,
        'PooledDBTestDB', user='PooledDBTestUser')
    # mincached=1, so one connection has been created up front
    assert hasattr(pool, '_idle_cache')
    assert len(pool._idle_cache) == 1
    if shareable:
        assert hasattr(pool, '_shared_cache')
        assert len(pool._shared_cache) == 0
    else:
        assert not hasattr(pool, '_shared_cache')
    assert hasattr(pool, '_maxusage')
    assert pool._maxusage is None
    assert hasattr(pool, '_setsession')
    assert pool._setsession is None
    # the cached connection is a steady connection without extra settings
    con = pool._idle_cache[0]
    assert isinstance(con, SteadyDBConnection)
    assert hasattr(con, '_maxusage')
    assert con._maxusage == 0
    assert hasattr(con, '_setsession_sql')
    assert con._setsession_sql is None
    # taking it out of the pool moves it from the idle to the shared cache
    db = pool.connection()
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 1
    assert hasattr(db, '_con')
    assert db._con == con
    assert hasattr(db, 'cursor')
    assert hasattr(db, '_usage')
    assert db._usage == 0
    # the connect parameters have been passed down to the DB-API 2 connection
    assert hasattr(con, '_con')
    db_con = con._con
    assert hasattr(db_con, 'database')
    assert db_con.database == 'PooledDBTestDB'
    assert hasattr(db_con, 'user')
    assert db_con.user == 'PooledDBTestUser'
    assert hasattr(db_con, 'open_cursors')
    assert db_con.open_cursors == 0
    assert hasattr(db_con, 'num_uses')
    assert db_con.num_uses == 0
    assert hasattr(db_con, 'num_queries')
    assert db_con.num_queries == 0
    # a query opens and closes a cursor and counts as one query and one use
    cursor = db.cursor()
    assert db_con.open_cursors == 1
    cursor.execute('select test')
    r = cursor.fetchone()
    cursor.close()
    assert db_con.open_cursors == 0
    assert r == 'test'
    assert db_con.num_queries == 1
    assert db._usage == 1
    # two cursors can be open at the same time on the same connection,
    # and a "set" command is recorded in the session instead of as a query
    cursor = db.cursor()
    assert db_con.open_cursors == 1
    cursor.execute('set sessiontest')
    cursor2 = db.cursor()
    assert db_con.open_cursors == 2
    cursor2.close()
    assert db_con.open_cursors == 1
    cursor.close()
    assert db_con.open_cursors == 0
    assert db_con.num_queries == 1
    assert db._usage == 2
    assert db_con.session == ['rollback', 'sessiontest']


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_dedicated_connection(dbapi, threadsafety):
    """Check the difference between shared and dedicated connections."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(dbapi, 1, 1, 1)
    assert len(pool._idle_cache) == 1
    if shareable:
        assert len(pool._shared_cache) == 0
    # connection() defaults to a shared connection
    db = pool.connection()
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 1
    db.close()
    assert len(pool._idle_cache) == 1
    if shareable:
        assert len(pool._shared_cache) == 0
    # asking for a shared connection explicitly does the same
    db = pool.connection(True)
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 1
    db.close()
    assert len(pool._idle_cache) == 1
    if shareable:
        assert len(pool._shared_cache) == 0
    # a dedicated connection never enters the shared cache
    db = pool.connection(False)
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 0
    assert db._usage == 0
    db_con = db._con._con
    assert db_con.database is None
    assert db_con.user is None
    db.close()
    assert len(pool._idle_cache) == 1
    if shareable:
        assert len(pool._shared_cache) == 0
    # dedicated_connection() is a shortcut for connection(False)
    db = pool.dedicated_connection()
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 0
    assert db._usage == 0
    db_con = db._con._con
    assert db_con.database is None
    assert db_con.user is None
    db.close()
    assert len(pool._idle_cache) == 1
    if shareable:
        assert len(pool._shared_cache) == 0


def test_create_connection_with_settings(dbapi):
    """Check that maxusage and setsession are passed on to the connections."""
    pool = PooledDB(dbapi, 0, 0, 0, 0, False, 3, ('set datestyle',))
    assert pool._maxusage == 3
    assert pool._setsession == ('set datestyle',)
    con = pool.connection()._con
    assert con._maxusage == 3
    assert con._setsession_sql == ('set datestyle',)


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_close_connection(dbapi, threadsafety):
    """Check that a closed connection is returned to the pool."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(
        dbapi, 0, 1, 1, 0, False, None, None, True, None, None, None,
        'PooledDBTestDB', user='PooledDBTestUser')
    assert hasattr(pool, '_idle_cache')
    assert len(pool._idle_cache) == 0
    # take a connection out of the pool and note its underlying connection
    db = pool.connection()
    assert hasattr(db, '_con')
    con = db._con
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 1
        assert hasattr(db, '_shared_con')
        shared_con = db._shared_con
        assert pool._shared_cache[0] == shared_con
        assert hasattr(shared_con, 'shared')
        assert shared_con.shared == 1
        assert hasattr(shared_con, 'con')
        assert shared_con.con == con
    assert isinstance(con, SteadyDBConnection)
    assert hasattr(con, '_con')
    db_con = con._con
    assert hasattr(db_con, 'num_queries')
    assert db._usage == 0
    assert db_con.num_queries == 0
    db.cursor().execute('select test')
    assert db._usage == 1
    assert db_con.num_queries == 1
    # closing the pooled connection invalidates it, but returns the
    # underlying connection to the idle cache instead of closing it
    db.close()
    assert db._con is None
    if shareable:
        assert db._shared_con is None
        assert shared_con.shared == 0
    with pytest.raises(InvalidConnectionError):
        assert db._usage
    assert not hasattr(db_con, '_num_queries')
    assert len(pool._idle_cache) == 1
    assert pool._idle_cache[0]._con == db_con
    if shareable:
        assert len(pool._shared_cache) == 0
    # closing it a second time is a no-op
    db.close()
    if shareable:
        assert shared_con.shared == 0
    # the next request gets the same underlying connection back,
    # with its usage counters and connect parameters still intact
    db = pool.connection()
    assert db._con == con
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 1
        shared_con = db._shared_con
        assert pool._shared_cache[0] == shared_con
        assert shared_con.con == con
        assert shared_con.shared == 1
    assert db._usage == 1
    assert db_con.num_queries == 1
    assert hasattr(db_con, 'database')
    assert db_con.database == 'PooledDBTestDB'
    assert hasattr(db_con, 'user')
    assert db_con.user == 'PooledDBTestUser'
    db.cursor().execute('select test')
    assert db_con.num_queries == 2
    db.cursor().execute('select test')
    assert db_con.num_queries == 3
    db.close()
    assert len(pool._idle_cache) == 1
    assert pool._idle_cache[0]._con == db_con
    if shareable:
        assert len(pool._shared_cache) == 0
    # a dedicated connection is returned to the idle cache as well
    db = pool.connection(False)
    assert db._con == con
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 0
    db.close()
    assert len(pool._idle_cache) == 1
    if shareable:
        assert len(pool._shared_cache) == 0


def test_close_all(dbapi):
    """Check that closing the pool empties the idle cache."""
    pool = PooledDB(dbapi, 10)
    assert len(pool._idle_cache) == 10
    pool.close()
    assert len(pool._idle_cache) == 0


def test_close_all_when_pool_is_deleted(dbapi):
    """Check that deleting the pool closes the cached connections."""
    pool = PooledDB(dbapi, 10)
    closed = ['no']

    def close(what=closed):
        what[0] = 'yes'

    pool._idle_cache[7]._con.close = close
    assert closed == ['no']
    del pool
    assert closed == ['yes']


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_close_all_shared(dbapi, threadsafety):
    """Check that closing the pool empties the shared cache as well."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(dbapi, 10, 10, 5)
    assert len(pool._idle_cache) == 10
    if shareable:
        assert len(pool._shared_cache) == 0
    cache = []
    for _i in range(5):
        cache.append(pool.connection())
    assert len(pool._idle_cache) == 5
    if shareable:
        assert len(pool._shared_cache) == 5
    pool.close()
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 0


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_close_all_shared_when_pool_is_deleted(dbapi, threadsafety):
    """Check that deleting the pool closes idle and shared connections."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(dbapi, 10, 10, 5)
    closed = []

    def close_idle(what=closed):
        what.append('idle')

    def close_shared(what=closed):
        what.append('shared')

    # spy on one idle and one shared connection (or, when connections
    # cannot be shared, on a second idle connection closed after the first)
    if shareable:
        cache = []
        for _i in range(5):
            cache.append(pool.connection())
        pool._shared_cache[3].con.close = close_shared
    else:
        pool._idle_cache[7]._con.close = close_shared
    pool._idle_cache[3]._con.close = close_idle
    assert closed == []
    del pool
    if shareable:
        del cache
    assert closed == ['idle', 'shared']


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_shareable_connection(dbapi, threadsafety):
    """Check that connections are shared when the maximum is reached."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(dbapi, 0, 1, 2)
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 0
    # the first two requests get connections of their own
    db1 = pool.connection()
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 1
    db2 = pool.connection()
    assert db1._con != db2._con
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 2
    # maxshared is reached now, so the next requests share those connections
    db3 = pool.connection()
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 2
        assert db3._con == db1._con
        assert db1._shared_con.shared == 2
        assert db2._shared_con.shared == 1
    else:
        assert db3._con != db1._con
        assert db3._con != db2._con
    db4 = pool.connection()
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 2
        assert db4._con == db2._con
        assert db1._shared_con.shared == 2
        assert db2._shared_con.shared == 2
    else:
        assert db4._con != db1._con
        assert db4._con != db2._con
        assert db4._con != db3._con
    # a dedicated connection is never taken from the shared cache
    db5 = pool.connection(False)
    assert db5._con != db1._con
    assert db5._con != db2._con
    assert db5._con != db3._con
    assert db5._con != db4._con
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 2
        assert db1._shared_con.shared == 2
        assert db2._shared_con.shared == 2
    # and once returned it stays in the idle cache,
    # since a shareable request prefers to share an existing connection
    db5.close()
    assert len(pool._idle_cache) == 1
    db5 = pool.connection()
    if shareable:
        assert len(pool._idle_cache) == 1
        assert len(pool._shared_cache) == 2
        assert db5._shared_con.shared == 3
    else:
        assert len(pool._idle_cache) == 0


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_unshare_connection(dbapi, threadsafety):
    """Check that a shared connection is cached again when fully unshared."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(dbapi, 0, 0, 1)
    assert len(pool._idle_cache) == 0
    db1 = pool.connection(False)
    if shareable:
        assert len(pool._shared_cache) == 0
    db2 = pool.connection()
    if shareable:
        assert len(pool._shared_cache) == 1
    db3 = pool.connection()
    if shareable:
        assert len(pool._shared_cache) == 1
        assert db2._con == db3._con
    else:
        assert db2._con != db3._con
    # dropping one of the two sharers leaves the connection shared once,
    # so it is not cached as idle yet
    del db3
    if shareable:
        assert len(pool._idle_cache) == 0
        assert len(pool._shared_cache) == 1
    else:
        assert len(pool._idle_cache) == 1
    # dropping the last sharer moves it back to the idle cache
    del db2
    if shareable:
        assert len(pool._idle_cache) == 1
        assert len(pool._shared_cache) == 0
    else:
        assert len(pool._idle_cache) == 2
    del db1
    if shareable:
        assert len(pool._idle_cache) == 2
        assert len(pool._shared_cache) == 0
    else:
        assert len(pool._idle_cache) == 3


@pytest.mark.parametrize("threadsafety", [1, 2])
@pytest.mark.parametrize(("mincached", "maxcached", "cached", "rounds"), [
    # every round takes the given number of connections out of the pool
    # and expects the given number of idle connections after releasing them
    (3, 0, 3, [(3, 3), (6, 6)]),  # unlimited cache grows with the demand
    (3, None, 3, [(3, 3), (6, 6)]),  # None is the same as zero here
    (None, None, 0, [(3, 3), (6, 6)]),  # and also when nothing is cached
    (0, 3, 0, [(3, 3), (6, 3)]),  # cache fills up to maxcached
    (3, 3, 3, [(3, 3), (6, 3)]),  # cache stays at the common bound
    (3, 2, 3, [(4, 3)]),  # mincached wins when it exceeds maxcached
    (2, 5, 2, [(10, 5)]),  # cache grows from mincached to maxcached
])
def test_min_max_cached(dbapi, threadsafety,
                        mincached, maxcached, cached, rounds):
    """Check that the idle cache is kept between the given bounds."""
    dbapi.threadsafety = threadsafety
    pool = PooledDB(dbapi, mincached, maxcached)
    assert len(pool._idle_cache) == cached
    for taken, cached_again in rounds:
        cache = [pool.connection() for _i in range(taken)]
        assert len(pool._idle_cache) == 0
        assert cache
        del cache
        assert len(pool._idle_cache) == cached_again


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_min_max_cached_with_shared(dbapi, threadsafety):
    """Check the idle cache bounds when connections can also be shared."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(dbapi, 1, 2, 3)
    assert len(pool._idle_cache) == 1
    # dedicated connections are cached up to maxcached when released
    cache = [pool.connection(False) for _i in range(4)]
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 0
    assert cache
    del cache
    assert len(pool._idle_cache) == 2
    # shared connections do not touch the idle cache while they are in use
    cache = [pool.connection() for _i in range(10)]
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 3
    assert cache
    del cache
    assert len(pool._idle_cache) == 2
    if shareable:
        assert len(pool._shared_cache) == 0


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_min_max_cached_with_fewer_shared(dbapi, threadsafety):
    """Check the idle cache bounds when maxshared is below maxcached."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(dbapi, 1, 3, 2)
    assert len(pool._idle_cache) == 1
    cache = [pool.connection(False) for _i in range(4)]
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 0
    assert cache
    del cache
    assert len(pool._idle_cache) == 3
    # only maxshared connections are needed, so one stays in the idle cache
    cache = [pool.connection() for _i in range(10)]
    if shareable:
        assert len(pool._idle_cache) == 1
        assert len(pool._shared_cache) == 2
    else:
        assert len(pool._idle_cache) == 0
    assert cache
    del cache
    assert len(pool._idle_cache) == 3
    if shareable:
        assert len(pool._shared_cache) == 0


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_max_shared(dbapi, threadsafety):
    """Check that the maximum number of shared connections is not exceeded."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(dbapi)
    assert len(pool._idle_cache) == 0
    cache = [pool.connection() for _i in range(10)]
    assert len(cache) == 10
    assert len(pool._idle_cache) == 0
    pool = PooledDB(dbapi, 1, 1, 0)
    assert len(pool._idle_cache) == 1
    cache = [pool.connection() for _i in range(10)]
    assert len(cache) == 10
    assert len(pool._idle_cache) == 0
    pool = PooledDB(dbapi, 0, 0, 1)
    cache = [pool.connection() for _i in range(10)]
    assert len(cache) == 10
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 1
    pool = PooledDB(dbapi, 1, 1, 1)
    assert len(pool._idle_cache) == 1
    cache = [pool.connection() for _i in range(10)]
    assert len(cache) == 10
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 1
    pool = PooledDB(dbapi, 0, 0, 7)
    cache = [pool.connection(False) for _i in range(3)]
    assert len(cache) == 3
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 0
    cache = [pool.connection() for _i in range(10)]
    assert len(cache) == 10
    assert len(pool._idle_cache) == 3
    if shareable:
        assert len(pool._shared_cache) == 7


def test_sort_shared(dbapi):
    """Check that shared connections are sorted by transaction and shares."""
    pool = PooledDB(dbapi, 0, 4, 4)
    cache = []
    for _i in range(6):
        db = pool.connection()
        db.cursor().execute('select test')
        cache.append(db)
    for i, db in enumerate(cache):
        assert db._shared_con.shared == 1 if 2 <= i < 4 else 2
    cache[2].begin()
    cache[3].begin()
    db = pool.connection()
    assert db._con is cache[0]._con
    db.close()
    cache[3].rollback()
    db = pool.connection()
    assert db._con is cache[3]._con


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_equally_shared(dbapi, threadsafety):
    """Check that the load is spread equally over the connections."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(dbapi, 5, 5, 5)
    assert len(pool._idle_cache) == 5
    for _i in range(15):
        db = pool.connection(False)
        db.cursor().execute('select test')
        db.close()
    assert len(pool._idle_cache) == 5
    for i in range(5):
        con = pool._idle_cache[i]
        assert con._usage == 3
        assert con._con.num_queries == 3
    cache = []
    for _i in range(35):
        db = pool.connection()
        db.cursor().execute('select test')
        cache.append(db)
        del db
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 5
        for i in range(5):
            con = pool._shared_cache[i]
            assert con.shared == 7
            con = con.con
            assert con._usage == 10
            assert con._con.num_queries == 10
    del cache
    assert len(pool._idle_cache) == 5
    if shareable:
        assert len(pool._shared_cache) == 0


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_many_shared(dbapi, threadsafety):
    """Check that many shared connections are counted correctly."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(dbapi, 0, 0, 5)
    # 35 requests are spread evenly over the 5 shareable connections,
    # each of which then carries 7 shares and 3 uses per share
    cache = []
    for _i in range(35):
        db = pool.connection()
        db.cursor().execute('select test1')
        db.cursor().execute('select test2')
        db.cursor().callproc('test3')
        cache.append(db)
        del db
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 5
        for i in range(5):
            con = pool._shared_cache[i]
            assert con.shared == 7
            con = con.con
            assert con._usage == 21
            assert con._con.num_queries == 14
        # dropping 6 of the requests unshares the connections unevenly,
        # and re-sorts the cache so that the least shared one comes first
        cache[3] = cache[8] = cache[33] = None
        cache[12] = cache[17] = cache[34] = None
        assert len(pool._shared_cache) == 5
        assert pool._shared_cache[0].shared == 7
        assert pool._shared_cache[1].shared == 7
        assert pool._shared_cache[2].shared == 5
        assert pool._shared_cache[3].shared == 4
        assert pool._shared_cache[4].shared == 6
        # 6 new requests fill up the gaps, so the load is balanced again
        for db in cache:
            if db:
                db.cursor().callproc('test4')
        for _i in range(6):
            db = pool.connection()
            db.cursor().callproc('test4')
            cache.append(db)
            del db
        for i in range(5):
            con = pool._shared_cache[i]
            assert con.shared == 7
            con = con.con
            assert con._usage == 28
            assert con._con.num_queries == 14
    del cache
    if shareable:
        assert len(pool._idle_cache) == 5
        assert len(pool._shared_cache) == 0
    else:
        assert len(pool._idle_cache) == 35


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_rollback(dbapi, threadsafety):
    """Check that connections are rolled back when returned to the pool."""
    dbapi.threadsafety = threadsafety
    pool = PooledDB(dbapi, 0, 1)
    assert len(pool._idle_cache) == 0
    db = pool.connection(False)
    assert len(pool._idle_cache) == 0
    assert db._con._con.open_cursors == 0
    cursor = db.cursor()
    assert db._con._con.open_cursors == 1
    cursor.execute('set doit1')
    db.commit()
    cursor.execute('set dont1')
    cursor.close()
    assert db._con._con.open_cursors == 0
    del db
    assert len(pool._idle_cache) == 1
    db = pool.connection(False)
    assert len(pool._idle_cache) == 0
    assert db._con._con.open_cursors == 0
    cursor = db.cursor()
    assert db._con._con.open_cursors == 1
    cursor.execute('set doit2')
    cursor.close()
    assert db._con._con.open_cursors == 0
    db.commit()
    session = db._con._con.session
    db.close()
    assert session == [
        'doit1', 'commit', 'dont1', 'rollback',
        'doit2', 'commit', 'rollback']


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_maxconnections(dbapi, threadsafety):
    """Check that the maximum number of connections is enforced."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(dbapi, 1, 2, 2, 3)
    assert hasattr(pool, '_maxconnections')
    assert pool._maxconnections == 3
    assert hasattr(pool, '_connections')
    assert pool._connections == 0
    assert len(pool._idle_cache) == 1
    # three dedicated connections exhaust the pool
    cache = []
    for _i in range(3):
        cache.append(pool.connection(False))
    assert pool._connections == 3
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 0
    with pytest.raises(TooManyConnectionsError):
        pool.connection(False)
    with pytest.raises(TooManyConnectionsError):
        pool.connection()
    # releasing them frees the pool again (only maxcached=2 are kept)
    cache = []
    assert pool._connections == 0
    assert len(pool._idle_cache) == 2
    if shareable:
        assert len(pool._shared_cache) == 0
    # three shareable connections only need maxshared=2 connections,
    # which leaves room for one more dedicated connection
    for _i in range(3):
        cache.append(pool.connection())
    assert len(pool._idle_cache) == 0
    if shareable:
        assert pool._connections == 2
        assert len(pool._shared_cache) == 2
        cache.append(pool.connection(False))
        assert pool._connections == 3
        assert len(pool._shared_cache) == 2
    else:
        assert pool._connections == 3
    with pytest.raises(TooManyConnectionsError):
        pool.connection(False)
    # further shareable requests are always served by sharing
    if shareable:
        cache.append(pool.connection(True))
        assert pool._connections == 3
    else:
        with pytest.raises(TooManyConnectionsError):
            pool.connection()
    del cache
    assert pool._connections == 0
    assert len(pool._idle_cache) == 2


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_maxconnections_one(dbapi, threadsafety):
    """Check that a pool can be limited to a single connection."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(dbapi, 0, 1, 1, 1)
    assert pool._maxconnections == 1
    assert pool._connections == 0
    assert len(pool._idle_cache) == 0
    # while the one connection is used exclusively, nothing else is served
    db = pool.connection(False)
    assert pool._connections == 1
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 0
    with pytest.raises(TooManyConnectionsError):
        pool.connection(False)
    with pytest.raises(TooManyConnectionsError):
        pool.connection()
    assert db
    del db
    assert pool._connections == 0
    assert len(pool._idle_cache) == 1
    # when it is used as a shared connection, it can serve any number
    # of shareable requests, but still no dedicated one
    cache = [pool.connection()]
    assert pool._connections == 1
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 1
        cache.append(pool.connection())
        assert pool._connections == 1
        assert len(pool._shared_cache) == 1
        assert pool._shared_cache[0].shared == 2
    else:
        with pytest.raises(TooManyConnectionsError):
            pool.connection()
    with pytest.raises(TooManyConnectionsError):
        pool.connection(False)
    if shareable:
        cache.append(pool.connection(True))
        assert pool._connections == 1
        assert len(pool._shared_cache) == 1
        assert pool._shared_cache[0].shared == 3
    else:
        with pytest.raises(TooManyConnectionsError):
            pool.connection(True)
    del cache
    assert pool._connections == 0
    assert len(pool._idle_cache) == 1
    if shareable:
        assert len(pool._shared_cache) == 0
    # afterwards the connection can be used exclusively again
    db = pool.connection(False)
    assert pool._connections == 1
    assert len(pool._idle_cache) == 0
    assert db
    del db
    assert pool._connections == 0
    assert len(pool._idle_cache) == 1


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_maxconnections_raised_to_maxcached(dbapi, threadsafety):
    """Check that maxconnections is raised to the value of maxcached."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(dbapi, 1, 2, 2, 1)
    assert pool._maxconnections == 2
    assert pool._connections == 0
    assert len(pool._idle_cache) == 1
    cache = [pool.connection(False)]
    assert pool._connections == 1
    assert len(pool._idle_cache) == 0
    cache.append(pool.connection(False))
    assert pool._connections == 2
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 0
    with pytest.raises(TooManyConnectionsError):
        pool.connection(False)
    with pytest.raises(TooManyConnectionsError):
        pool.connection()


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_maxconnections_raised_to_mincached(dbapi, threadsafety):
    """Check that maxconnections is raised to the value of mincached."""
    dbapi.threadsafety = threadsafety
    pool = PooledDB(dbapi, 4, 3, 2, 1, False)
    assert pool._maxconnections == 4
    assert pool._connections == 0
    assert len(pool._idle_cache) == 4
    cache = []
    for _i in range(4):
        cache.append(pool.connection(False))
    assert pool._connections == 4
    assert len(pool._idle_cache) == 0
    with pytest.raises(TooManyConnectionsError):
        pool.connection(False)
    with pytest.raises(TooManyConnectionsError):
        pool.connection()


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_maxconnections_above_maxshared(dbapi, threadsafety):
    """Check that shared connections leave room for dedicated ones."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(dbapi, 1, 2, 3, 4, False)
    assert pool._maxconnections == 4
    assert pool._connections == 0
    assert len(pool._idle_cache) == 1
    # four shareable requests only need maxshared=3 connections
    cache = []
    for _i in range(4):
        cache.append(pool.connection())
    assert len(pool._idle_cache) == 0
    if shareable:
        assert pool._connections == 3
        assert len(pool._shared_cache) == 3
        cache.append(pool.connection())
        assert pool._connections == 3
        # so the fourth connection is still available as a dedicated one
        cache.append(pool.connection(False))
        assert pool._connections == 4
    else:
        assert pool._connections == 4
        with pytest.raises(TooManyConnectionsError):
            pool.connection()
    with pytest.raises(TooManyConnectionsError):
        pool.connection(False)


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_maxconnections_equal_to_maxshared(dbapi, threadsafety):
    """Check that all connections may be shared when maxshared allows it."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(dbapi, 0, 0, 3, 3, False)
    assert pool._maxconnections == 3
    assert pool._connections == 0
    # used exclusively, the three connections are exhausted right away
    cache = []
    for _i in range(3):
        cache.append(pool.connection(False))
    assert pool._connections == 3
    with pytest.raises(TooManyConnectionsError):
        pool.connection(False)
    with pytest.raises(TooManyConnectionsError):
        pool.connection(True)
    # used as shared connections, they can serve any number of requests
    cache = []
    assert pool._connections == 0
    for _i in range(3):
        cache.append(pool.connection())
    assert pool._connections == 3
    if shareable:
        for _i in range(3):
            cache.append(pool.connection())
        assert pool._connections == 3
    else:
        with pytest.raises(TooManyConnectionsError):
            pool.connection()
    with pytest.raises(TooManyConnectionsError):
        pool.connection(False)


@pytest.mark.parametrize("threadsafety", [1, 2])
@pytest.mark.parametrize("maxconnections", [0, None])
def test_maxconnections_unlimited(dbapi, threadsafety, maxconnections):
    """Check that the number of connections is unlimited by default."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(dbapi, 0, 0, 3, maxconnections)
    assert pool._maxconnections == 0
    assert pool._connections == 0
    cache = []
    for _i in range(10):
        cache.append(pool.connection(False))
        cache.append(pool.connection())
    assert cache
    if shareable:
        # the ten shareable requests need only maxshared=3 connections
        assert pool._connections == 13
        assert len(pool._shared_cache) == 3
    else:
        assert pool._connections == 20


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_maxconnections_blocking(dbapi, threadsafety):
    """Check that a thread waits for a connection when blocking is set."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(dbapi, 1, 1, 1, 1, True)
    assert pool._maxconnections == 1
    assert pool._connections == 0
    assert len(pool._idle_cache) == 1
    db = pool.connection(False)
    assert pool._connections == 1
    assert len(pool._idle_cache) == 0

    def connection():
        db = pool.connection()
        cursor = db.cursor()
        cursor.execute('set thread')
        cursor.close()
        db.close()

    # the thread cannot get a connection and blocks instead of failing
    thread = Thread(target=connection, daemon=True)
    thread.start()
    thread.join(0.1)
    assert thread.is_alive()
    assert pool._connections == 1
    assert len(pool._idle_cache) == 0
    if shareable:
        assert len(pool._shared_cache) == 0
    session = db._con._con.session
    assert session == ['rollback']
    # releasing the connection unblocks the thread, which then runs to the end
    del db
    thread.join(0.1)
    assert not thread.is_alive()
    assert pool._connections == 0
    assert len(pool._idle_cache) == 1
    if shareable:
        assert len(pool._shared_cache) == 0
    db = pool.connection(False)
    assert pool._connections == 1
    assert len(pool._idle_cache) == 0
    assert session == ['rollback', 'rollback', 'thread', 'rollback']
    assert db
    del db


@pytest.mark.parametrize("threadsafety", [1, 2])
@pytest.mark.parametrize("maxusage", [0, 3, 7])
def test_maxusage(dbapi, threadsafety, maxusage):
    """Check that connections are reset when used too often."""
    dbapi.threadsafety = threadsafety
    pool = PooledDB(dbapi, 0, 0, 0, 1, False, maxusage)
    assert pool._maxusage == maxusage
    assert len(pool._idle_cache) == 0
    db = pool.connection(False)
    assert db._con._maxusage == maxusage
    assert len(pool._idle_cache) == 0
    assert db._con._con.open_cursors == 0
    assert db._usage == 0
    assert db._con._con.num_uses == 0
    assert db._con._con.num_queries == 0
    for i in range(20):
        cursor = db.cursor()
        assert db._con._con.open_cursors == 1
        cursor.execute(f'select test{i}')
        r = cursor.fetchone()
        assert r == f'test{i}'
        cursor.close()
        assert db._con._con.open_cursors == 0
        j = i % maxusage + 1 if maxusage else i + 1
        assert db._usage == j
        assert db._con._con.num_uses == j
        assert db._con._con.num_queries == j
    db.cursor().callproc('test')
    assert db._con._con.open_cursors == 0
    assert db._usage == j + 1
    assert db._con._con.num_uses == j + 1
    assert db._con._con.num_queries == j


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_setsession(dbapi, threadsafety):
    """Check that the session is prepared after every reopening."""
    dbapi.threadsafety = threadsafety
    setsession = ('set time zone', 'set datestyle')
    pool = PooledDB(dbapi, 0, 0, 0, 1, False, None, setsession)
    assert pool._setsession == setsession
    db = pool.connection(False)
    assert db._setsession_sql == setsession
    assert db._con._con.session == ['time zone', 'datestyle']
    db.cursor().execute('select test')
    db.cursor().execute('set test1')
    assert db._usage == 2
    assert db._con._con.num_uses == 4
    assert db._con._con.num_queries == 1
    assert db._con._con.session == ['time zone', 'datestyle', 'test1']
    db.close()
    db = pool.connection(False)
    assert db._setsession_sql == setsession
    assert db._con._con.session == \
        ['time zone', 'datestyle', 'test1', 'rollback']
    db._con._con.close()
    db.cursor().execute('select test')
    db.cursor().execute('set test2')
    assert db._con._con.session == ['time zone', 'datestyle', 'test2']


@pytest.mark.parametrize("threadsafety", [1, 2])
@pytest.mark.parametrize("pool_args", [
    (2,),  # two idle connections are cached up front
    (0, 0, 2),  # two connections may be shared
])
def test_one_thread_two_connections(dbapi, threadsafety, pool_args):
    """Check that one thread can use two connections at once."""
    dbapi.threadsafety = threadsafety
    pool = PooledDB(dbapi, *pool_args)
    # both connections are distinct and count their queries separately
    db1 = pool.connection()
    for _i in range(5):
        db1.cursor().execute('select test')
    db2 = pool.connection()
    assert db1 != db2
    assert db1._con != db2._con
    for _i in range(7):
        db2.cursor().execute('select test')
    assert db1._con._con.num_queries == 5
    assert db2._con._con.num_queries == 7
    # releasing the first one and taking it again keeps them distinct
    del db1
    db1 = pool.connection()
    assert db1 != db2
    assert db1._con != db2._con
    for _i in range(3):
        db1.cursor().execute('select test')
    assert db1._con._con.num_queries == 8
    db2.cursor().execute('select test')
    assert db2._con._con.num_queries == 8


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_one_thread_two_shared_connections(dbapi, threadsafety):
    """Check that one thread can use the same connection twice."""
    dbapi.threadsafety = threadsafety
    shareable = threadsafety > 1
    pool = PooledDB(dbapi, 0, 0, 1)
    # only one connection may be shared, so both requests get the same one
    db1 = pool.connection()
    db2 = pool.connection()
    assert db1 != db2
    if shareable:
        assert db1._con == db2._con
    else:
        assert db1._con != db2._con
    # but a dedicated connection is always a separate one
    del db1
    db1 = pool.connection(False)
    assert db1 != db2
    assert db1._con != db2._con


@pytest.mark.parametrize("threadsafety", [1, 2])
def test_three_threads_two_connections(dbapi, threadsafety):
    """Check that a third thread must wait for a free connection."""
    dbapi.threadsafety = threadsafety
    pool = PooledDB(dbapi, 2, 2, 0, 2, True)
    queue = Queue(3)

    def connection():
        queue.put(pool.connection(), timeout=1)

    for _i in range(3):
        Thread(target=connection, daemon=True).start()
    db1 = queue.get(timeout=1)
    db2 = queue.get(timeout=1)
    assert db1 != db2
    db1_con = db1._con
    db2_con = db2._con
    assert db1_con != db2_con
    with pytest.raises(Empty):
        queue.get(timeout=0.1)
    del db1
    db1 = queue.get(timeout=1)
    assert db1 != db2
    assert db1._con != db2._con
    assert db1._con == db1_con
    pool = PooledDB(dbapi, 2, 2, 1, 2, True)
    db1 = pool.connection(False)
    db2 = pool.connection(False)
    assert db1 != db2
    db1_con = db1._con
    db2_con = db2._con
    assert db1_con != db2_con
    Thread(target=connection, daemon=True).start()
    with pytest.raises(Empty):
        queue.get(timeout=0.1)
    del db1
    db1 = queue.get(timeout=1)
    assert db1 != db2
    assert db1._con != db2._con
    assert db1._con == db1_con


def test_ping_check_never_dedicated(dbapi, ping_con_cls):
    """Check that dedicated connections are not pinged when ping is 0."""
    pool = PooledDB(dbapi, 1, 1, 0, 0, False, None, None, True, None, 0)
    db = pool.connection()
    assert db._con._con.valid
    assert ping_con_cls.num_pings == 0
    # the broken connection is returned to the pool and handed out again
    # without being pinged, so the breakage goes unnoticed
    db._con.close()
    db.close()
    db = pool.connection()
    assert not db._con._con.valid
    assert ping_con_cls.num_pings == 0


def test_ping_check_never_shared(dbapi, ping_con_cls):
    """Check that shared connections are not pinged when ping is 0."""
    pool = PooledDB(dbapi, 1, 1, 1, 0, False, None, None, True, None, 0)
    db = pool.connection()
    assert db._con._con.valid
    assert ping_con_cls.num_pings == 0
    db._con.close()
    db = pool.connection()
    assert not db._con._con.valid
    assert ping_con_cls.num_pings == 0


def test_ping_check_when_fetched_dedicated(dbapi, ping_con_cls):
    """Check that dedicated connections are pinged when ping is 1."""
    pool = PooledDB(dbapi, 1, 1, 0, 0, False, None, None, True, None, 1)
    db = pool.connection()
    assert db._con._con.valid
    assert ping_con_cls.num_pings == 1
    # the broken connection is pinged when fetched from the pool again,
    # so it is transparently reopened
    db._con.close()
    db.close()
    db = pool.connection()
    assert db._con._con.valid
    assert ping_con_cls.num_pings == 2


def test_ping_check_when_fetched_shared(dbapi, ping_con_cls):
    """Check that shared connections are pinged when ping is 1."""
    pool = PooledDB(dbapi, 1, 1, 1, 0, False, None, None, True, None, 1)
    db = pool.connection()
    assert db._con._con.valid
    assert ping_con_cls.num_pings == 1
    db._con.close()
    db = pool.connection()
    assert db._con._con.valid
    assert ping_con_cls.num_pings == 2


def test_ping_check_with_sql_when_fetched(dbapi, con_cls):
    """Check that connections can be checked with an SQL statement."""
    pool = PooledDB(
        dbapi, 1, 1, 0, 0, False, None, None, True, None, 'select 1')
    db = pool.connection()
    assert db._con._con.valid
    # the statement has been executed instead of using the ping method
    assert db._con._con.num_queries == 1
    assert con_cls.num_pings == 0
    # the broken connection is checked when fetched from the pool again,
    # so it is transparently reopened
    db._con.close()
    db.close()
    db = pool.connection()
    assert db._con._con.valid
    assert con_cls.num_pings == 0


def test_ping_check_when_cursor_created(dbapi, ping_con_cls):
    """Check that connections are pinged when ping is 2."""
    pool = PooledDB(dbapi, 1, 1, 1, 0, False, None, None, True, None, 2)
    db = pool.connection()
    assert db._con._con.valid
    assert ping_con_cls.num_pings == 0
    # fetching the broken connection does not ping it yet
    db._con.close()
    db = pool.connection()
    assert not db._con._con.valid
    assert ping_con_cls.num_pings == 0
    # but creating a cursor does, which reopens the connection
    db.cursor()
    assert db._con._con.valid
    assert ping_con_cls.num_pings == 1


def test_ping_check_when_query_executed(dbapi, ping_con_cls):
    """Check that connections are pinged when ping is 4."""
    pool = PooledDB(dbapi, 1, 1, 1, 0, False, None, None, True, None, 4)
    db = pool.connection()
    assert db._con._con.valid
    assert ping_con_cls.num_pings == 0
    # neither fetching the broken connection nor creating a cursor pings it
    db._con.close()
    db = pool.connection()
    assert not db._con._con.valid
    assert ping_con_cls.num_pings == 0
    cursor = db.cursor()
    db._con.close()
    assert not db._con._con.valid
    assert ping_con_cls.num_pings == 0
    # only executing a query does, which reopens the connection
    cursor.execute('select test')
    assert db._con._con.valid
    assert ping_con_cls.num_pings == 1


@pytest.mark.parametrize("pool_args", [
    (0, 1, 1),  # one connection that may be shared
    (1, 1, 0),  # one cached connection that is always dedicated
])
def test_failed_transaction(dbapi, pool_args):
    """Check that a failed transaction is reported and recovered from."""
    pool = PooledDB(dbapi, *pool_args)
    db = pool.connection()
    cursor = db.cursor()
    # outside of a transaction, a broken connection is silently reopened
    db._con._con.close()
    cursor.execute('select test')
    # inside a transaction, the failure must be reported instead
    db.begin()
    db._con._con.close()
    with pytest.raises(dbapi.InternalError):
        cursor.execute('select test')
    # but the connection is usable again afterwards
    cursor.execute('select test')
    # cancelling does not end the transaction
    db.begin()
    db.cancel()
    db._con._con.close()
    with pytest.raises(dbapi.InternalError):
        cursor.execute('select test')
    cursor.execute('select test')


def test_shared_in_transaction(dbapi):
    """Check that a connection in a transaction is not shared."""
    pool = PooledDB(dbapi, 0, 1, 1)
    db = pool.connection()
    db.begin()
    # the only connection is in a transaction now, so it cannot be shared
    # and no other connection may be created either
    pool.connection(False)
    with pytest.raises(TooManyConnectionsError):
        pool.connection()


def test_shared_in_transaction_blocking(dbapi):
    """Check that a thread waits for a shared connection in a transaction."""
    pool = PooledDB(dbapi, 0, 0, 1, 0, True)
    db = pool.connection()
    con = db._con
    db.begin()
    # the only connection that may be shared is in a transaction now
    shared = []

    def connection():
        shared.append(pool.connection())

    thread = Thread(target=connection, daemon=True)
    thread.start()
    thread.join(0.1)
    # the thread cannot share that connection and blocks instead of failing
    assert thread.is_alive()
    assert not shared
    db.commit()
    # the thread is woken up and finds the connection shareable again
    thread.join(5)
    assert not thread.is_alive()
    assert len(shared) == 1
    assert shared[0]._con is con


def signal_waiting(pool):
    """Get an event that is set when a thread waits for a connection."""
    is_waiting = Event()
    wait_lock = pool._wait_lock

    def signal_and_wait():
        # the pool is still locked here, and is only unlocked by waiting
        is_waiting.set()
        wait_lock()

    pool._wait_lock = signal_and_wait
    return is_waiting


@pytest.mark.parametrize("method", ["commit", "rollback"])
@pytest.mark.parametrize("fails", [False, True])
def test_shared_when_transaction_has_ended(dbapi, method, fails):
    """Check that a connection is shared as soon as its transaction ended."""
    pool = PooledDB(dbapi, maxshared=1, maxconnections=1, blocking=True)
    is_waiting = signal_waiting(pool)
    db = pool.connection()
    con = db._con
    is_ending, may_end = Event(), Event()
    shared, errors = [], []

    def end_slowly():
        is_ending.set()
        may_end.wait(5)
        if fails:
            raise dbapi.OperationalError

    setattr(con._con, method, end_slowly)

    def end_transaction():
        try:
            getattr(db, method)()
        except dbapi.OperationalError as error:
            errors.append(error)

    def connection():
        shared.append(pool.connection())

    db.begin()
    ending = Thread(target=end_transaction, daemon=True)
    ending.start()
    assert is_ending.wait(5)
    waiting = Thread(target=connection, daemon=True)
    waiting.start()
    # the connection is not shared while the transaction is being ended
    assert is_waiting.wait(5)
    assert not shared
    may_end.set()
    ending.join(5)
    assert not ending.is_alive()
    assert len(errors) == fails
    if fails and method == 'commit':
        # the first thread is still expected to call rollback()
        waiting.join(0.1)
        assert waiting.is_alive()
        assert not shared
        db.rollback()
    # then it is shared, although the first thread has not closed it
    waiting.join(5)
    assert not waiting.is_alive()
    assert len(shared) == 1
    assert shared[0]._con is con


@pytest.mark.parametrize("method", ["commit", "rollback"])
def test_end_transaction_on_closed_shared_connection(dbapi, method):
    """Check that a closed shared connection cannot end a transaction."""
    pool = PooledDB(dbapi, maxshared=1)
    db = pool.connection()
    db.close()
    with pytest.raises(InvalidConnectionError):
        getattr(db, method)()


@pytest.mark.parametrize("method", ["commit", "rollback"])
@pytest.mark.parametrize("already_shared", [False, True])
def test_begin_while_other_transaction_is_ending(
        dbapi, method, already_shared):
    """Check that ending a transaction does not end a newer one."""
    pool = PooledDB(dbapi, maxshared=1, maxconnections=1, blocking=True)
    is_waiting = signal_waiting(pool)
    db1 = pool.connection()
    con = db1._con
    db2 = pool.connection() if already_shared else None
    is_ending, may_end, has_begun = Event(), Event(), Event()

    def end_slowly():
        is_ending.set()
        may_end.wait(5)

    setattr(con._con, method, end_slowly)
    dbs = [db2]

    def begin():
        if not already_shared:
            dbs[0] = pool.connection()
        dbs[0].begin()
        has_begun.set()

    # the first thread ends a transaction without having called begin()
    ending = Thread(target=getattr(db1, method), daemon=True)
    ending.start()
    assert is_ending.wait(5)
    beginning = Thread(target=begin, daemon=True)
    beginning.start()
    if already_shared:
        assert has_begun.wait(5)
    else:  # must wait until the connection can be shared
        assert is_waiting.wait(5)
        assert not has_begun.is_set()
    may_end.set()
    ending.join(5)
    beginning.join(5)
    assert not ending.is_alive()
    assert not beginning.is_alive()
    assert dbs[0]._con is con
    # the transaction of the second thread is still protected
    assert con._transaction
    pool._blocking = False
    with pytest.raises(TooManyConnectionsError):
        pool.connection()
    delattr(con._con, method)
    dbs[0].rollback()
    assert not con._transaction
    assert pool.connection()._con is con


@pytest.mark.parametrize("method", ["commit", "rollback"])
def test_transaction_ends_just_before_waiting(dbapi, method):
    """Check that a thread does not wait when a transaction has just ended."""
    pool = PooledDB(dbapi, maxshared=1, maxconnections=1)
    db = pool.connection()
    db.begin()
    wait_for_transaction = pool._wait_for_transaction

    def end_transaction_and_wait():
        # nobody is notified, since no thread is known to be waiting yet
        getattr(db, method)()
        wait_for_transaction()

    pool._wait_for_transaction = end_transaction_and_wait
    # this would raise an error if it tried to wait
    assert pool.connection()._con is db._con


@pytest.mark.parametrize("method", ["commit", "rollback"])
def test_end_transaction_while_pool_is_locked(dbapi, method):
    """Check that ending a transaction does not wait for the pool."""
    is_connecting, may_connect = Event(), Event()

    def creator():
        if db:  # the second connection is established slowly
            is_connecting.set()
            may_connect.wait(5)
        return dbapi.connect()

    creator.dbapi = dbapi
    db = None
    pool = PooledDB(creator, maxshared=1)
    db = pool.connection()
    db.begin()
    connecting = Thread(target=pool.dedicated_connection, daemon=True)
    connecting.start()
    assert is_connecting.wait(5)
    ending = Thread(target=getattr(db, method), daemon=True)
    ending.start()
    ending.join(2)
    has_ended = not ending.is_alive()
    may_connect.set()
    connecting.join(5)
    assert has_ended
    assert not db._con._transaction


def test_returned_connection_wakes_up_the_right_thread(dbapi):
    """Check that a thread is woken up that can use the connection."""
    pool = PooledDB(dbapi, maxshared=1, maxconnections=2, blocking=True)
    is_waiting = signal_waiting(pool)
    shared = pool.connection()
    shared.begin()
    dedicated = pool.dedicated_connection()
    got_shared, got_dedicated = [], []
    threads = []
    # the first thread waits for the end of the transaction,
    # the second one waits until any connection has been returned
    for shareable, got in ((True, got_shared), (False, got_dedicated)):
        is_waiting.clear()
        thread = Thread(
            target=lambda shareable=shareable, got=got: got.append(
                pool.connection(shareable)), daemon=True)
        thread.start()
        assert is_waiting.wait(5)
        threads.append(thread)
    # the first thread cannot use this connection, but the second one can
    dedicated.close()
    threads[1].join(2)
    assert not threads[1].is_alive()
    assert got_dedicated
    assert not got_shared
    shared.commit()
    threads[0].join(5)
    assert not threads[0].is_alive()
    assert got_shared[0]._con is shared._con


@pytest.mark.parametrize("maxshared", [0, 1])
def test_connection_that_cannot_be_reset_is_not_reused(dbapi, maxshared):
    """Check that a connection is dropped if it cannot be rolled back."""
    pool = PooledDB(dbapi, maxshared=maxshared, maxconnections=1)
    db = pool.connection()
    con = db._con

    def fail():
        raise dbapi.ProgrammingError

    con._con.rollback = fail
    db.begin()
    db.close()
    assert not con._con.valid
    assert not pool._idle_cache
    assert pool._connections == 0
    db = pool.connection()
    assert db._con is not con
    db.cursor().execute('select test')


def fail_with(error):
    """Get a function that raises the given error."""
    def fail(*_args):
        raise error
    return fail


@pytest.mark.parametrize("method", ["commit", "rollback"])
def test_changes_are_kept_separate_while_transaction_is_ending(method):
    """Check that no changes are lost or stored by mistake (issue #59)."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1, blocking=True)
    is_waiting = signal_waiting(pool)
    first = pool.connection()
    con = first._con._con
    is_ending, may_end = Event(), Event()
    end = getattr(con, method)

    def end_slowly():
        delattr(con, method)  # only the first time
        is_ending.set()
        may_end.wait(5)
        end()

    setattr(con, method, end_slowly)
    first.begin()
    first.cursor().execute('insert', 'first')

    def use_second():
        second = pool.connection()
        second.begin()
        second.cursor().execute('insert', 'second')
        if method == 'commit':
            second.rollback()
        else:
            second.commit()

    ending = Thread(target=getattr(first, method), daemon=True)
    ending.start()
    assert is_ending.wait(5)
    using = Thread(target=use_second, daemon=True)
    using.start()
    assert is_waiting.wait(5)
    may_end.set()
    for thread in (ending, using):
        thread.join(5)
        assert not thread.is_alive()
    assert database.rows == ['first' if method == 'commit' else 'second']


@pytest.mark.parametrize("has_begun", [True, False])
@pytest.mark.parametrize("end", ["repair", "rollback", "close"])
def test_failed_commit_on_shared_connection(has_begun, end):
    """Check that others cannot commit changes when a commit has failed."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1, reset=False)
    db = pool.connection()
    con = db._con._con
    if has_begun:
        db.begin()
    db.cursor().execute('insert', 'first')
    con.commit = fail_with(database.IntegrityError)
    with pytest.raises(database.IntegrityError):
        db.commit()
    del con.commit
    # the transaction is still open, so the connection cannot be shared
    with pytest.raises(TooManyConnectionsError):
        pool.connection()
    if end == 'repair':
        db.commit()
    else:
        getattr(db, end)()
    other = pool.connection()
    assert other._con._con is con
    other.cursor().execute('insert', 'second')
    other.commit()
    assert database.rows == (
        ['first', 'second'] if end == 'repair' else ['second'])


@pytest.mark.parametrize("has_begun", [True, False])
@pytest.mark.parametrize("reset", [True, False])
def test_failed_commit_on_dedicated_connection(has_begun, reset):
    """Check that a failed commit is rolled back when returned to the pool."""
    database = mock_row_db.Database()
    pool = PooledDB(database, reset=reset)
    db = pool.connection()
    con = db._con._con
    if has_begun:
        db.begin()
    db.cursor().execute('insert', 'first')
    con.commit = fail_with(database.IntegrityError)
    with pytest.raises(database.IntegrityError):
        db.commit()
    del con.commit
    db.close()
    db = pool.connection()
    assert db._con._con is con
    db.cursor().execute('insert', 'second')
    db.commit()
    assert database.rows == ['second']


def test_not_shared_when_transaction_begins_during_ping(dbapi):
    """Check that a transaction started during the ping check is noticed."""
    dbs = []

    def ping(_con):
        # simulate that the first thread starts a transaction at this moment
        if dbs:
            dbs[0].begin()

    pool = PooledDB(dbapi, maxshared=1, maxconnections=1, ping=ping)
    dbs.append(pool.connection())
    with pytest.raises(TooManyConnectionsError):
        pool.connection()
    dbs[0].rollback()
    con = dbs.pop()._con
    assert pool.connection()._con is con


def test_not_shared_while_transaction_is_abandoned():
    """Check that a rollback after a failed statement is also protected."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    con = first._con._con
    is_ending, may_end = Event(), Event()
    rollback = con.rollback

    def rollback_slowly():
        is_ending.set()
        may_end.wait(5)
        rollback()

    con.rollback = rollback_slowly
    first.begin()
    cursor = first.cursor()
    database.available = False
    errors = []

    def fail():
        try:
            cursor.execute('fail')
        except database.OperationalError as error:
            errors.append(error)

    failing = Thread(target=fail, daemon=True)
    failing.start()
    assert is_ending.wait(5)
    # the rollback is still running and would affect a third user
    with pytest.raises(TooManyConnectionsError):
        pool.connection()
    may_end.set()
    failing.join(5)
    assert not failing.is_alive()
    assert len(errors) == 1
    # the first thread is still expected to call rollback()
    with pytest.raises(TooManyConnectionsError):
        pool.connection()
    first.rollback()
    third = pool.connection()
    third.cursor().execute('insert', 'third')
    third.commit()
    assert database.rows == ['third']


@pytest.mark.parametrize("maxshared", [0, 1])
@pytest.mark.parametrize("reuse", ["return", "execute", "cursor", "begin"])
def test_recover_when_connection_had_to_be_closed(maxshared, reuse):
    """Check that a connection is usable again after a database outage."""
    database = mock_row_db.Database()
    pool = PooledDB(
        database, maxshared=maxshared, maxconnections=1,
        isfatal=lambda _error: False)  # must not matter here
    db = pool.connection()
    con = db._con._con
    cursor = db.cursor()
    db.begin()
    cursor.execute('insert', 'first')
    database.available = False
    con.rollback = fail_with(database.OperationalError)
    with pytest.raises(database.OperationalError):
        db.rollback()
    assert con.closed
    db.rollback()  # there is nothing left to roll back
    with pytest.raises(database.OperationalError):
        db.commit()  # but the changes have not been stored
    with pytest.raises(database.OperationalError):
        db.cursor()
    database.available = True
    if reuse == 'return':
        db.close()
        assert not pool._idle_cache
        db = pool.connection()
    elif reuse == 'begin':
        db.begin()
    if reuse != 'execute':
        cursor = db.cursor()
    cursor.execute('insert', 'second')
    db.commit()
    assert database.rows == ['second']


@pytest.mark.parametrize(("reason", "action"), [
    ("broken", "cursor"), ("broken", "execute"), ("broken", "begin"),
    ("overused", "cursor"), ("overused", "execute"),
    ("ping", "cursor"), ("ping", "execute"),
    ("error", "cursor"), ("error", "execute")])
def test_do_not_replace_connection_used_in_new_transaction(reason, action):
    """Check that a new transaction survives a concurrent replacement."""
    database = mock_row_db.Database()
    dead_cons = []
    pool = PooledDB(
        database, maxshared=1, maxconnections=1,
        maxusage=1 if reason == 'overused' else None,
        ping=(6, lambda con: con not in dead_cons))
    first = pool.connection()
    second = pool.connection()
    con = first._con._con
    cursor = second.cursor()
    if reason == 'broken':
        con.rollback = fail_with(database.OperationalError)
        database.available = False
        with pytest.raises(database.OperationalError):
            first.rollback()
        assert con.closed
        database.available = True
    elif reason == 'overused':
        cursor.execute('select')
    elif reason == 'ping':
        dead_cons.append(con)
    elif action == 'execute':
        con.failing = ('select',)
    else:
        get_cursor = con.cursor

        def fail_once():
            con.cursor = get_cursor
            raise database.OperationalError

        con.cursor = fail_once

    def begin():
        # simulate that the first thread starts a new transaction
        # while the second thread is still trying to reconnect
        first.begin()
        first.cursor().execute('insert', 'first')

    database.on_connect = begin
    if reason == 'error' and action == 'execute':
        # it has only succeeded on a connection that cannot be used
        with pytest.raises(database.OperationalError):
            cursor.execute('select')
    elif action == 'execute':
        cursor.execute('select')
    else:
        getattr(second, action)()
    assert database.on_connect is None
    first.commit()
    assert database.rows == ['first']


def test_other_error_after_reconnecting_too_late():
    """Check the error if a new connection cannot be used in the end."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    cursor = second.cursor()
    con = first._con._con
    con.failing = ('select',)
    set_input_sizes = []

    def set_sizes(_cursor):
        # simulate that the first thread starts a transaction while the
        # statement fails with another error on the new connection
        set_input_sizes.append(True)
        first.begin()
        first.cursor().execute('insert', 'first')
        raise database.ProgrammingError

    def connect():
        cursor._setsizes = set_sizes

    database.on_connect = connect
    with pytest.raises(database.OperationalError):
        cursor.execute('select')
    assert set_input_sizes
    first.commit()
    assert database.rows == ['first']


def test_do_not_roll_back_connection_of_another_thread():
    """Check that only the connection with the error is rolled back."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    con = second._con._con
    con.commit = fail_with(database.OperationalError)

    def reconnect_and_fail():
        # simulate that the first thread could reconnect at this moment
        first._con._replace(con, database.connect(), first._con._begun)
        first.begin()
        first.cursor().execute('insert', 'first')
        raise database.OperationalError

    database.on_connect = reconnect_and_fail
    with pytest.raises(database.OperationalError):
        second.commit()
    assert first._con._transaction
    first.commit()
    assert database.rows == ['first']


def fail_in_transaction(database, db, failing):
    """Let an operation in a transaction fail on the given connection."""
    con = db._con._con
    db.begin()
    cursor = db.cursor()
    cursor.execute('insert', 'lost')
    if failing == 'execute':
        con.failing = ('select',)
        with pytest.raises(database.OperationalError):
            cursor.execute('select')
    else:
        setattr(con, failing, fail_with(database.OperationalError))
        with pytest.raises(database.OperationalError):
            getattr(db, failing)()


@pytest.mark.parametrize("end", ["rollback", "commit", "close"])
@pytest.mark.parametrize("state", ["replaced", "kept", "broken"])
@pytest.mark.parametrize("failing", ["execute", "cursor", "commit"])
def test_not_shared_until_error_in_transaction_is_handled(
        failing, state, end):
    """Check that a rollback after an error affects no other transaction."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1, ping=0)
    first = pool.connection()
    con = first._con._con
    if state != 'replaced':
        database.available = False
    if state == 'broken':
        con.rollback = fail_with(database.OperationalError)
    fail_in_transaction(database, first, failing)
    assert (first._con._con is con) == (state != 'replaced')
    assert con.closed == (state != 'kept')
    database.available = True
    # the first thread can still react to the error with a rollback
    with pytest.raises(TooManyConnectionsError):
        pool.connection()
    con.failing = ()
    if failing == 'commit':
        con.commit = lambda: None
    if end == 'commit' and state == 'broken':
        with pytest.raises(database.OperationalError):
            first.commit()
        with pytest.raises(TooManyConnectionsError):
            pool.connection()
        first.rollback()
    else:
        getattr(first, end)()
    # now it can be shared again
    second = pool.connection()
    con = second._con._con
    if failing == 'cursor' and state == 'kept':
        del con.cursor
    elif failing == 'commit' and state == 'kept':
        del con.commit
    second.begin()
    second.cursor().execute('insert', 'second')
    second.commit()
    assert database.rows == ['second']


def test_failed_commit_without_begin():
    """Check that a rollback is also expected without having called begin()."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    db = pool.connection()
    db._con._con.commit = fail_with(database.OperationalError)

    def check():
        # simulate that this happens while the connection is being replaced
        with pytest.raises(TooManyConnectionsError):
            pool.connection()

    database.on_connect = check
    with pytest.raises(database.OperationalError):
        db.commit()
    assert database.on_connect is None
    check()
    db.rollback()
    pool.connection()


def test_failed_commit_after_failed_statement():
    """Check that a rollback is expected after any error."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    db = pool.connection()
    fail_in_transaction(database, db, 'execute')
    db._con._con.commit = fail_with(database.OperationalError)
    with pytest.raises(database.OperationalError):
        db.commit()
    with pytest.raises(TooManyConnectionsError):
        pool.connection()
    db.rollback()
    pool.connection()


@pytest.mark.parametrize("method", ["rollback", "commit"])
def test_not_shared_when_other_user_has_ended_transaction(method):
    """Check that every user must have ended their own transaction."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    first.begin()
    first.cursor().execute('insert', 'first')
    getattr(second, method)()
    with pytest.raises(TooManyConnectionsError):
        pool.connection()
    first.rollback()
    third = pool.connection()
    third.begin()
    third.cursor().execute('insert', 'third')
    third.commit()
    assert database.rows[-1] == 'third'


@pytest.mark.parametrize("reason", [
    "rollback", "replaced", "abandoned", "closed", "overused", "pool"])
def test_commit_fails_when_transaction_was_lost(reason):
    """Check that a commit does not pretend that something was stored."""
    database = mock_row_db.Database()
    pool = PooledDB(
        database, maxshared=1, maxconnections=1, ping=0,
        maxusage=3 if reason == 'overused' else None)
    first = pool.connection()
    second = pool.connection()
    con = first._con._con
    first.begin()
    first.cursor().execute('insert', 'first')
    if reason == 'rollback':
        second.rollback()
    elif reason == 'overused':
        second.commit()
        first.cursor().execute('insert', 'lost')
        for _ in range(3):
            second.cursor().execute('select')
        assert con.closed
    elif reason == 'pool':
        pool.close()
    else:
        database.available = reason == 'replaced'
        if reason == 'closed':
            con.rollback = fail_with(database.OperationalError)
        cursor = second.cursor()
        con.failing = ('select',)
        with pytest.raises(database.OperationalError):
            cursor.execute('select')
        con.failing = ()
        assert con.closed == (reason != 'abandoned')
        database.available = True
    rows = database.rows[:]
    for _ in range(2):
        with pytest.raises(database.OperationalError):
            first.commit()
    assert database.rows == rows
    first.rollback()
    # everything works again after that
    first.begin()
    first.cursor().execute('insert', 'again')
    first.commit()
    assert database.rows == [*rows, 'again']


def test_connection_replaced_while_starting_transaction():
    """Check that a transaction is not started on a replaced connection."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    first.begin()
    cursor = first.cursor()
    con = first._con._con
    names = []

    def begin(name):
        names.append(name)
        con.failing = ('select',)
        with pytest.raises(database.OperationalError):
            cursor.execute('select')

    con.begin = begin
    with pytest.raises(database.OperationalError, match="replaced"):
        second.begin('second')
    assert names == ['second']
    assert con.closed
    assert first._con._con is not con
    first.rollback()
    second.rollback()
    assert not first._con._is_reserved()
    second.begin()
    second.cursor().execute('insert', 'again')
    second.commit()
    assert database.rows == ['again']


@pytest.mark.parametrize("during_begin", [False, True])
@pytest.mark.parametrize("reason", ["rollback", "error"])
def test_transaction_lost_before_first_statement(reason, during_begin):
    """Check that a transaction started by the driver is not lost silently."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    con = first._con._con

    def lose():
        if reason == 'rollback':
            first.rollback()
        else:
            con.failing = ('select',)
            database.available = not during_begin
            with pytest.raises(database.OperationalError):
                cursor.execute('select')
            database.available = True

    cursor = first.cursor()
    if during_begin:
        first.begin()
        con.begin = lose
        second.begin()
    else:
        con.begin = lambda: None
        second.begin()
        lose()
    second.cursor().execute('insert', 'second')
    with pytest.raises(database.OperationalError, match="have been lost"):
        second.commit()
    second.rollback()


def test_transaction_can_be_stored_although_reported_as_lost():
    """Check the error if a statement and a rollback overlap.

    We cannot know which one was executed first, so this must be reported,
    but the error must not claim that nothing has been stored.
    """
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    first.begin()
    cursor = first.cursor()
    execute = cursor._cursor.execute

    def roll_back_and_execute(*args):
        second.rollback()
        execute(*args)

    cursor._cursor.execute = roll_back_and_execute
    cursor.execute('insert', 'first')
    second.commit()
    assert database.rows == ['first']
    with pytest.raises(database.OperationalError, match="may have been lost"):
        first.commit()


@pytest.mark.parametrize("in_transaction", [False, True])
@pytest.mark.parametrize("shareable", [False, True])
def test_isfatal_is_asked_once_for_cursor(shareable, in_transaction):
    """Check that errors when creating a cursor are only checked once."""
    database = mock_row_db.Database()
    errors = []
    pool = PooledDB(database, maxshared=1, isfatal=errors.append)
    db = pool.connection(shareable)
    if in_transaction:
        db.begin()
    db._con._con.cursor = fail_with(database.OperationalError)
    with pytest.raises(database.OperationalError):
        db.cursor()
    assert len(errors) == 1


@pytest.mark.parametrize("shareable", [False, True])
def test_customized_cursor_method(shareable):
    """Check that a cursor method of a subclass is used."""

    class Connection(SteadyDBConnection):
        def cursor(self, *args, **kwargs):
            cursor = super().cursor(*args, **kwargs)
            cursor.customized = True
            return cursor

    class Pool(PooledDB):
        def steady_connection(self):
            return Connection(self._creator)

    pool = Pool(mock_row_db.Database(), maxshared=1, maxconnections=1)
    db = pool.connection(shareable)
    cursor = db.cursor()
    assert cursor.customized
    assert cursor._user == (id(db) if shareable else None)


@pytest.mark.parametrize("fatal", [None, False])
def test_other_error_does_not_hide_lost_transaction(fatal):
    """Check that only errors about the connection count as information."""
    database = mock_row_db.Database()
    error = (database.ProgrammingError if fatal is None
             else database.OperationalError)
    pool = PooledDB(
        database, maxshared=1, maxconnections=1,
        isfatal=None if fatal is None else lambda _error: fatal)
    first = pool.connection()
    second = pool.connection()
    first.begin()
    first.cursor().execute('insert', 'first')
    second.rollback()
    con = first._con._con
    con.cursor = fail_with(error)
    with pytest.raises(error):
        first.cursor()
    del con.cursor
    with pytest.raises(database.OperationalError):
        first.commit()
    assert not database.rows


@pytest.mark.parametrize("ending", [("rollback",), ("commit", "rollback")])
def test_commit_succeeds_when_nothing_was_lost(ending):
    """Check that others can end a transaction when it does no harm."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    first.begin()
    if ending[0] == 'commit':
        first.cursor().execute('insert', 'before')
    for method in ending:
        getattr(second, method)()
    first.cursor().execute('insert', 'after')
    first.commit()
    assert database.rows == ['before', 'after'][-len(ending):]


def test_shareable_when_changes_were_committed_by_others():
    """Check that a user can leave when nothing is left to be done."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    first.begin()
    first.cursor().execute('insert', 'first')
    second.commit()
    first.close()
    assert pool.connection()._con is second._con


@pytest.mark.parametrize("rolled_back_by", ["user", "database"])
def test_transaction_lost_after_failed_commit_of_others(rolled_back_by):
    """Check that a failed commit is not mistaken for a successful one."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    first.begin()
    first.cursor().execute('insert', 'first')
    con = first._con._con
    con.commit = fail_with(database.IntegrityError)
    with pytest.raises(database.IntegrityError):
        second.commit()
    del con.commit
    if rolled_back_by == 'user':
        second.rollback()
    else:
        con.pending = []  # e.g. because of a deferred constraint
    with pytest.raises(database.OperationalError):
        first.commit()
    assert not database.rows


def test_transaction_kept_when_commit_is_not_supported():
    """Check that nothing is lost by a commit that does nothing."""
    database = mock_row_db.Database()
    database.NotSupportedError = type('NotSupportedError', (Exception,), {})
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    first.begin()
    first.cursor().execute('insert', 'first')
    con = first._con._con
    con.commit = fail_with(database.NotSupportedError)
    with pytest.raises(database.NotSupportedError):
        second.commit()
    del con.commit
    first.commit()
    assert database.rows == ['first']
    first.begin()
    first.cursor().execute('insert', 'second')
    con.commit = fail_with(database.NotSupportedError)
    with pytest.raises(database.NotSupportedError):
        second.commit()
    del con.commit
    second.rollback()
    with pytest.raises(database.OperationalError):
        first.commit()


def test_transaction_lost_after_statement_has_partly_failed():
    """Check that a failed statement can also have made changes."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    first.begin()
    cursor = first.cursor()
    execute = cursor._cursor.execute

    def execute_partly(*args):
        execute(*args)
        raise database.ProgrammingError

    cursor._cursor.execute = execute_partly
    with pytest.raises(database.ProgrammingError):
        cursor.execute('insert', 'row')
    second.rollback()
    with pytest.raises(database.OperationalError):
        first.commit()


def test_transaction_lost_by_statement_during_failed_commit():
    """Check that a failed commit also affects changes made meanwhile."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    first.begin()
    cursor = first.cursor()
    con = first._con._con

    def fail():
        cursor.execute('insert', 'row')
        con.pending = []  # simulate that the database has rolled back
        raise database.IntegrityError

    con.commit = fail
    with pytest.raises(database.IntegrityError):
        second.commit()
    del con.commit
    with pytest.raises(database.OperationalError):
        first.commit()


def test_new_transaction_after_failed_commit_is_not_lost():
    """Check that changes made after a failed commit are not affected."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    first.begin()
    first.cursor().execute('insert', 'lost')
    con = first._con._con
    con.commit = fail_with(database.OperationalError)

    def begin_again():
        # simulate that this happens while trying to reconnect
        del con.commit
        first.rollback()
        first.begin()
        first.cursor().execute('insert', 'row')
        raise database.OperationalError

    database.on_connect = begin_again
    with pytest.raises(database.OperationalError):
        second.commit()
    first.commit()
    assert database.rows == ['row']


def test_changes_on_new_connection_are_not_lost_by_old_commit():
    """Check that a failed commit does not affect another connection."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    con = first._con._con

    def replace_and_fail():
        # simulate that the first user could reconnect during the commit
        first._con._replace(con, database.connect(), first._con._begun)
        first.begin()
        first.cursor().execute('insert', 'row')
        raise database.ProgrammingError

    con.commit = replace_and_fail
    with pytest.raises(database.ProgrammingError):
        second.commit()
    first.commit()
    assert database.rows == ['row']


def test_transaction_lost_after_interrupted_commit():
    """Check that changes are tracked if a commit is interrupted."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    first.begin()
    first.cursor().execute('insert', 'row')
    con = first._con._con
    con.commit = fail_with(KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        second.commit()
    del con.commit
    second.rollback()
    with pytest.raises(database.OperationalError):
        first.commit()


@pytest.mark.parametrize("retry", [False, True])
def test_statement_on_connection_that_was_just_replaced(retry):
    """Check that a statement on the old connection is reported as lost."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    first.begin()
    steady_con = first._con
    con = steady_con._con
    if retry:
        second.commit()  # so that the statement will be repeated
    cursor = first.cursor()
    con.commit = fail_with(database.OperationalError)
    con.close = lambda: None  # simulate that this has not yet happened
    get_losses = steady_con._get_losses
    calls = []

    def fail_and_get_losses(used_con):
        calls.append(used_con)
        if len(calls) == 1 + retry:
            # simulate that another commit fails at this moment
            steady_con._get_losses = get_losses
            with pytest.raises(database.OperationalError):
                second.commit()
        elif retry:
            con.failing = ('insert',)
        return get_losses(used_con)

    steady_con._get_losses = fail_and_get_losses
    if retry:
        execute = mock_row_db.Cursor.execute

        def execute_once(self, *args):
            try:
                execute(self, *args)
            finally:
                con.failing = ()

        cursor._cursor.execute = execute_once.__get__(cursor._cursor)
    cursor.execute('insert', 'row')
    assert steady_con._con is not con
    with pytest.raises(database.OperationalError):
        first.commit()
    assert not database.rows


@pytest.mark.parametrize("reason", ["unsafe", "ping", "ping shared"])
def test_close_connection_that_cannot_be_returned(reason):
    """Check that no connection is left open in this case."""
    database = mock_row_db.Database()
    cons = []
    connect = database.connect

    def tracked_connect():
        cons.append(connect())
        return cons[-1]

    database.connect = tracked_connect

    def interrupt(_con):
        raise KeyboardInterrupt

    pool = PooledDB(database, maxshared=1, ping=interrupt)
    if reason == 'unsafe':
        database.threadsafety = 0
        with pytest.raises(NotSupportedError):
            pool.dedicated_connection()
    else:
        pool.dedicated_connection().close()
        with pytest.raises(KeyboardInterrupt):
            pool.connection(shareable=reason == 'ping shared')
    gc.collect()
    assert len(cons) == 1
    assert cons[0].closed


@pytest.mark.parametrize("failing", ["statement", "cursor"])
def test_own_reconnection_is_no_loss(failing):
    """Check that a statement repeated on a new connection is not lost."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    first.begin()
    first.cursor().execute('insert', 'first')
    second.commit()  # also ends the transaction of the first user
    cursor = first.cursor()
    con = first._con._con
    con.failing = ('insert',)
    if failing == 'cursor':
        con.cursor = fail_with(database.OperationalError)
    cursor.execute('insert', 'second')
    assert first._con._con is not con
    first.commit()
    assert database.rows == ['first', 'second']


def test_no_loss_when_replaced_after_commit():
    """Check that only the result of a commit is relevant."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    third = pool.connection()
    first.begin()
    first.cursor().execute('insert', 'first')
    cursor = third.cursor()
    con = first._con._con
    commit = con.commit

    def commit_and_fail():
        commit()
        # simulate that the statement fails before the commit has returned
        con.failing = ('select',)
        with pytest.raises(database.OperationalError):
            cursor.execute('select')

    con.commit = commit_and_fail
    second.commit()
    assert first._con._con is not con
    first.commit()
    assert database.rows == ['first']


def test_changes_before_begin_are_not_tracked():
    """Check that only changes after calling begin() are relevant."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    first.cursor().execute('insert', 'before')
    first.begin()
    second.rollback()
    first.commit()
    assert not database.rows


@pytest.mark.parametrize("method", ["commit", "rollback", "both"])
def test_commit_when_others_end_transaction_during_statement(method):
    """Check that changes are tracked while they are being made."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    first.begin()
    cursor = first.cursor()
    execute = cursor._cursor.execute

    def execute_slowly(*args):
        if method != 'rollback':
            second.commit()
        execute(*args)
        if method != 'commit':
            second.rollback()

    cursor._cursor.execute = execute_slowly
    cursor.execute('insert', 'row')
    if method == 'commit':
        second.rollback()
    with pytest.raises(database.OperationalError):
        first.commit()
    assert not database.rows


@pytest.mark.parametrize("state", ["replaced", "kept", "broken"])
def test_wake_up_when_abandoned_transaction_fails(state):
    """Check that threads are notified if a user has left a transaction."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1, blocking=True)
    is_waiting = signal_waiting(pool)
    first = pool.connection()
    second = pool.connection()
    first.begin()
    first.close()  # forgets to end the transaction
    shared = []
    waiting = Thread(
        target=lambda: shared.append(pool.connection()), daemon=True)
    waiting.start()
    assert is_waiting.wait(5)
    con = second._con._con
    database.available = state == 'replaced'
    if state == 'broken':
        con.rollback = fail_with(database.OperationalError)
    cursor = second.cursor()
    con.failing = ('select',)
    with pytest.raises(database.OperationalError):
        cursor.execute('select')
    database.available = True
    # the second thread keeps the connection, but has no transaction
    waiting.join(5)
    assert not waiting.is_alive()
    assert shared[0]._con is second._con


@pytest.mark.parametrize("again", [True, False])
def test_commit_succeeds_after_user_was_told_about_loss(again):
    """Check that the same loss is not reported twice."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    db = pool.connection()
    fail_in_transaction(database, db, 'execute')
    if again:
        db.begin()
    db.cursor().execute('insert', 'row')
    db.commit()
    assert database.rows == ['row']


@pytest.mark.parametrize("shareable", [True, False])
def test_connection_closed_with_pool_is_not_reused(shareable):
    """Check that a connection closed with the pool is not cached."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1, ping=0)
    db = pool.connection()
    pool.close()
    db.close()
    pool.connection(shareable).cursor().execute('select')


@pytest.mark.parametrize("reaction", [
    "rollback", "begin", "execute", "execute with old cursor"])
def test_connection_breaks_while_other_user_begins(reaction):
    """Check that a connection does not stay reserved in this case."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    con = first._con._con

    def begin():
        # simulate that the first thread gets an error at this moment
        del con.begin
        database.available = False
        con.rollback = fail_with(database.OperationalError)
        first.begin()
        cursor = first.cursor()
        con.failing = ('select',)
        with pytest.raises(database.OperationalError):
            cursor.execute('select')
        first.rollback()
        database.available = True

    old_cursor = second.cursor()
    con.begin = begin
    second.begin()
    assert con.closed
    if reaction == 'execute':
        with pytest.raises(database.OperationalError):
            second.cursor()
    elif reaction == 'execute with old cursor':
        with pytest.raises(database.OperationalError):
            old_cursor.execute('insert', 'lost')
    if reaction != 'begin':
        second.rollback()
        pool.connection().close()
    second.begin()
    second.cursor().execute('insert', 'second')
    second.commit()
    assert database.rows == ['second']
    pool.connection()


@pytest.mark.parametrize("method", ["commit", "rollback"])
def test_unfinished_changes_are_not_passed_on(method):
    """Check changes made after another user has ended the transaction."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1, reset=False)
    first = pool.connection()
    second = pool.connection()
    first.begin()
    getattr(second, method)()
    first.cursor().execute('insert', 'unfinished')
    first.close()
    with pytest.raises(TooManyConnectionsError):
        pool.connection()
    second.close()
    third = pool.connection()
    third.begin()
    third.cursor().execute('insert', 'third')
    third.commit()
    assert database.rows == ['third']


def test_finalizer_while_state_is_locked():
    """Check that garbage collection at any time cannot cause a deadlock."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=2)
    shared, dedicated = pool.connection(), pool.dedicated_connection()
    other = steady_db.connect(database)
    with other._transaction_lock:
        with other._transaction_lock:
            del shared, dedicated
        # another thread could hold the lock of the pool and wait for this one
        assert pool._connections == 2
    assert pool._connections == 0
    assert len(pool._idle_cache) == 2


@pytest.mark.parametrize("shareable", [True, False])
@pytest.mark.parametrize("waiting", [True, False])
def test_finalizer_does_not_wait_for_pool(shareable, waiting):
    """Check that a finalizer cannot wait for a thread that waits for it."""
    pool = PooledDB(
        mock_row_db.Database(), maxshared=1, maxconnections=2, blocking=True)
    db = pool.connection(shareable)
    other = pool.dedicated_connection()
    is_locked, may_continue = Event(), Event()
    got = []

    def use_pool():
        with pool._lock:
            is_locked.set()
            # simulate waiting for a lock that the other thread is holding
            assert may_continue.wait(5)
            if waiting:
                got.append(pool.dedicated_connection())

    thread = Thread(target=use_pool, daemon=True)
    thread.start()
    assert is_locked.wait(5)
    del db  # must not wait for the pool
    assert pool._connections == 2
    may_continue.set()
    thread.join(5)
    assert not thread.is_alive()
    assert len(got) == waiting
    assert pool._connections == 1 + waiting
    other.close()


class LockingDatabase(mock_row_db.Database):
    """A database with a driver that uses one lock for all connections."""

    def __init__(self):
        """Set the initial state."""
        super().__init__()
        self.is_locked = False
        self.problems = []
        self.on_call = {}  # functions called while the lock is held

    def lock(self, name, function):
        """Let a function of the driver hold the lock."""
        def locked(*args):
            if self.is_locked:  # would be a deadlock with a real lock
                self.problems.append(name)
            self.is_locked = True
            try:
                if name in self.on_call:
                    self.on_call.pop(name)()
                return function(*args)
            finally:
                self.is_locked = False

        return locked

    def connect(self):
        """Create a connection while holding the lock."""
        return self.lock('connect', self.connect_now)()

    def connect_now(self):
        """Create a connection with methods that hold the lock."""
        database, con = self, super().connect()
        get_cursor = con.cursor
        con.begin = con.ping = con.cancel = lambda: None

        class Cursor:
            def __init__(self):
                self.cursor = get_cursor()
                for name in 'execute', 'close':
                    setattr(self, name, database.lock(
                        name, getattr(self.cursor, name)))
                for name in 'fetchone', 'fetchall', 'nextset', 'callproc':
                    setattr(self, name, database.lock(name, lambda: None))

            def __iter__(self):
                return database.lock('iter', lambda: self)()

            def __next__(self):
                database.lock('next', lambda: None)()
                raise StopIteration

        con.cursor = Cursor
        for name in ('begin', 'commit', 'rollback', 'close', 'cursor',
                     'ping', 'cancel'):
            setattr(con, name, self.lock(name, getattr(con, name)))
        return con


@pytest.mark.parametrize("shareable", [True, False])
@pytest.mark.parametrize("name", [
    'connect', 'begin', 'commit', 'rollback', 'close', 'cursor', 'ping',
    'cancel', 'execute', 'close cursor', 'fetchone', 'fetchall', 'nextset',
    'callproc', 'iter', 'next'])
def test_finalizers_do_not_call_driver_recursively(name, shareable):
    """Check that nothing is finalized while the driver can hold a lock."""
    database = LockingDatabase()
    pool = PooledDB(database, maxshared=9, maxconnections=9)
    other_pool = PooledDB(database, mincached=1)
    con = steady_db.connect(database)
    cursor = con.cursor()
    abandoned = [pool.connection(shareable), other_pool,
                 steady_db.connect(database), con.cursor()]
    abandoned[0].begin()
    abandoned[0].cursor().execute('insert', 'abandoned')
    del other_pool
    numbers = []

    def collect():
        abandoned.clear()
        numbers.append(pool._connections)

    database.on_call[name.split()[0]] = collect
    if name == 'connect':
        steady_db.connect(database).close()
    elif name == 'close cursor':
        cursor.close()
    elif name in ('iter', 'next'):
        assert list(cursor) == []
    elif name == 'execute':
        cursor.execute('select')
    elif hasattr(con, name):
        getattr(con, name)()
    else:
        getattr(cursor, name)()
    assert not database.problems
    assert numbers == [1]
    # everything has been finalized immediately afterwards
    assert pool._connections == 0
    assert len(pool._idle_cache) == 1
    assert not steady_db._thread_state.finalizers


@pytest.mark.parametrize("shareable", [True, False])
@pytest.mark.parametrize("nested", [True, False])
def test_get_abandoned_connection_while_connecting(shareable, nested):
    """Check that nobody waits for another pool that is just connecting."""
    pool = PooledDB(
        mock_row_db.Database(), maxshared=1, maxconnections=1, blocking=True)
    abandoned = [pool.connection(shareable)]
    abandoned[0].begin()
    got = Event()

    def connect():
        db = pool.connection(shareable)
        got.set()
        db.close()

    waiting = Thread(target=connect, daemon=True)
    waiting.start()
    while not pool._lock._waiters:
        sleep(0.001)
    results = []

    def collect():
        if nested:  # it can only be returned after releasing the lock
            with pool._lock:
                abandoned.clear()
        else:
            abandoned.clear()
        results.append(got.wait(5))

    database = mock_row_db.Database()
    database.on_connect = collect
    PooledDB(database).connection()
    assert results == [True]
    waiting.join(5)
    assert not waiting.is_alive()


@pytest.mark.parametrize("shareable", [True, False])
@pytest.mark.parametrize("locked", [True, False])
def test_get_abandoned_connection_during_long_statement(shareable, locked):
    """Check that nobody waits for a statement of the finalizing thread."""
    pool = PooledDB(
        mock_row_db.Database(), maxshared=1, maxconnections=1, blocking=True)
    abandoned = [pool.connection(shareable)]
    abandoned[0].begin()
    con = steady_db.connect(mock_row_db.Database())
    cursor = con.cursor()
    got = Event()

    def connect():
        db = pool.connection(shareable)
        got.set()
        db.close()

    waiting = Thread(target=connect, daemon=True)
    waiting.start()
    while not pool._lock._waiters:
        sleep(0.001)
    results = []

    def execute(_operation):
        if locked:
            is_locked, may_continue = Event(), Event()

            def lock_pool():
                with pool._lock:
                    is_locked.set()
                    assert may_continue.wait(5)

            thread = Thread(target=lock_pool, daemon=True)
            thread.start()
            assert is_locked.wait(5)
            abandoned.clear()
            may_continue.set()
        else:
            abandoned.clear()
        results.append(got.wait(5))

    cursor._cursor.execute = execute
    cursor.execute('select')
    assert results == [True]
    waiting.join(5)
    assert not waiting.is_alive()


@pytest.mark.parametrize("shareable", [True, False])
@pytest.mark.parametrize("blocking", [True, False])
def test_get_connection_that_was_abandoned(shareable, blocking):
    """Check that a connection is available that has not been returned yet."""
    pool = PooledDB(
        mock_row_db.Database(), maxshared=1, maxconnections=1,
        blocking=blocking)
    db = pool.dedicated_connection()
    # simulate that another thread has just released the lock,
    # but could not yet return the connection
    pool._pool_lock._abandoned.append(db.close)
    db = pool.connection(shareable)
    assert not pool._pool_lock._abandoned
    # the same if the connection is still in a transaction
    db.begin()
    pool._pool_lock._abandoned.append(db.close)
    pool.connection(shareable)


@pytest.mark.parametrize("own_thread", [True, False])
def test_many_abandoned_connections(own_thread):
    """Check that all connections are returned without a deep recursion."""
    number = 1000
    pool = PooledDB(mock_row_db.Database())
    cons = [pool.connection() for _ in range(number)]
    is_locked, may_continue = Event(), Event()

    def use_pool():
        with pool._lock:
            is_locked.set()
            assert may_continue.wait(5)

    if own_thread:
        with pool._lock:
            cons.clear()
    else:
        thread = Thread(target=use_pool, daemon=True)
        thread.start()
        assert is_locked.wait(5)
        cons.clear()
        may_continue.set()
        thread.join(5)
    assert pool._connections == 0
    assert len(pool._idle_cache) == number


def test_late_finalizer_of_connection_in_use():
    """Check that a connection is not closed when it is used again."""
    database = mock_row_db.Database()
    steady_cons = []

    def pinger(_con):
        # simulate that the finalizer of the connection is only run now,
        # although that of its former user has already returned it
        steady_cons[0].__del__()
        return True

    pool = PooledDB(database, maxshared=1, ping=pinger)
    steady_cons.append(pool.dedicated_connection()._con)
    for shareable in (False, True):
        db = pool.connection(shareable)
        assert db._con is steady_cons[0]
        assert not db._con._con.closed
        db.cursor().execute('select')
        db.close()


def test_late_finalizer_does_not_prevent_notification():
    """Check that waiting threads are still notified in this case."""
    pool = PooledDB(
        mock_row_db.Database(), maxshared=1, maxconnections=1, blocking=True)
    is_waiting = signal_waiting(pool)
    db = pool.connection()
    db.begin()
    db._con.__del__()  # simulate that the finalizer is only run now
    shared = []
    waiting = Thread(
        target=lambda: shared.append(pool.connection()), daemon=True)
    waiting.start()
    assert is_waiting.wait(5)
    db.commit()
    waiting.join(5)
    assert not waiting.is_alive()
    assert shared[0]._con is db._con


def test_errors_when_returning_abandoned_connections():
    """Check that all connections are returned in spite of an error."""
    lock = PoolLock()
    returned = []
    with lock:
        lock.return_later(fail_with(ValueError))
        lock.return_later(lambda: returned.append(True))
        assert not returned
        steady_db._thread_state.finalizers.clear()  # let the lock do this
    assert returned == [True]
    assert not lock._is_owned()
    assert steady_db._thread_state.locks == 0


def test_interrupted_when_returning_abandoned_connections():
    """Check that the lock is still held after an interrupt when waiting."""
    lock = PoolLock()
    with lock:
        lock.return_later(fail_with(KeyboardInterrupt))
        steady_db._thread_state.finalizers.clear()  # do this only at the end
        with pytest.raises(KeyboardInterrupt):
            lock._release_save()
        assert lock._is_owned()
        assert steady_db._thread_state.locks == 1
    assert not lock._is_owned()
    assert steady_db._thread_state.locks == 0


def test_collect_shared_connection_after_closing_pool():
    """Check that no closed connection gets into the pool."""

    class Holder:
        pass

    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1, ping=0)
    holder = Holder()
    holder.con, holder.itself = pool.connection(), holder
    pool.close()
    holder.con.cursor()  # opens the connection again
    con = holder.con._con._con
    gc.disable()
    try:
        del holder
        gc.collect()
    finally:
        gc.enable()
    assert not con.closed
    assert [idle._con for idle in pool._idle_cache] == [con]
    pool.connection().cursor().execute('select')


def test_finalizer_does_not_notify_pool():
    """Check that a finalized connection does not use the lock of the pool."""
    database = mock_row_db.Database()
    con = steady_db.connect(database)
    raw_con = con._con
    notified = []
    con._shareable_again = lambda: lambda: notified.append(True)
    con.begin()
    con.rollback()
    assert notified
    notified.clear()
    del con
    gc.collect()
    assert raw_con.closed
    assert not notified


def test_finalizer_while_pool_is_locked():
    """Check that garbage collection cannot change the pool while in use."""
    collecting = []

    def pinger(_con):
        if collecting:
            gc.collect()
        return True

    class Holder:
        pass

    pool = PooledDB(
        mock_row_db.Database(), maxshared=2, maxconnections=2,
        ping=(1, pinger))
    gc.disable()
    try:
        first = pool.connection()
        holder = Holder()
        holder.con, holder.itself = pool.connection(), holder
        del holder
        second = pool.connection()
        assert second._con is first._con
        collecting.append(True)
        third = pool.connection()
        collecting.clear()
    finally:
        gc.enable()
    # the third user has got the connection that was finalized meanwhile
    assert third._con is not first._con
    assert third._shared_con.shared == 1
    with pytest.raises(TooManyConnectionsError):
        pool.dedicated_connection()
    assert pool._connections == 2
    for con in (first, second, third):
        con.close()
    assert pool._connections == 0
    assert len(pool._idle_cache) == 2


def test_finalizer_while_waiting():
    """Check that a waiting thread can finalize a connection itself."""
    pool = PooledDB(
        mock_row_db.Database(), maxconnections=1, blocking=True)
    cons = [pool.connection()]
    wait_lock = pool._wait_lock

    def collect_and_wait():
        cons.clear()  # simulate garbage collection at this moment
        assert pool._connections == 1
        wait_lock()

    pool._wait_lock = collect_and_wait
    locks = []

    def connect():
        cons.append(pool.connection())
        locks.append(steady_db._thread_state.locks)

    waiting = Thread(target=connect, daemon=True)
    waiting.start()
    waiting.join(5)
    assert not waiting.is_alive()
    assert pool._connections == 1
    assert locks == [0]


@pytest.mark.parametrize("interrupted", [False, True])
def test_safe_lock_that_cannot_be_acquired(monkeypatch, interrupted):
    """Check that finalizers are not postponed forever in this case."""
    finalized = []

    class BusyLock:
        def acquire(self):
            steady_db.finalize(lambda: finalized.append(True))
            assert not finalized
            if interrupted:
                raise KeyboardInterrupt
            return False

    monkeypatch.setattr(steady_db, 'RLock', BusyLock)
    lock = steady_db.SafeLock()
    if interrupted:
        with pytest.raises(KeyboardInterrupt):
            lock.acquire()
    else:
        assert not lock.acquire()
    assert finalized
    assert steady_db._thread_state.locks == 0


def test_interrupted_when_starting_to_wait():
    """Check that the state is correct if a finalizer is interrupted."""
    condition = steady_db.SafeLock()

    def interrupt():
        raise KeyboardInterrupt

    with condition:
        steady_db.finalize(interrupt)
        with pytest.raises(KeyboardInterrupt):
            condition._release_save()
        assert steady_db._thread_state.locks == 1
    assert steady_db._thread_state.locks == 0


@pytest.mark.parametrize("shareable", [True, False])
@pytest.mark.parametrize("pool_first", [True, False])
def test_collect_connection_in_cycle(shareable, pool_first):
    """Check that a collected connection is not closed in the pool."""

    class Holder:
        pass

    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1, ping=0)
    gc.disable()
    try:
        holder = Holder()
        holder.con, holder.itself = pool.connection(shareable), holder
        con = holder.con._con._con
        if pool_first:  # the pool is not used any more as well
            holder.pool = pool
            del pool
        del holder
        gc.collect()
    finally:
        gc.enable()
    assert con.closed == pool_first
    if not pool_first:
        db = pool.connection(shareable)
        assert db._con._con is con
        db.cursor().execute('select')


@pytest.mark.parametrize("method", ["rollback", "commit"])
def test_wait_until_error_in_transaction_is_handled(method):
    """Check that waiting threads get the connection after the reaction."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1, blocking=True)
    is_waiting = signal_waiting(pool)
    first = pool.connection()
    fail_in_transaction(database, first, 'execute')
    shared = []
    waiting = Thread(
        target=lambda: shared.append(pool.connection()), daemon=True)
    waiting.start()
    assert is_waiting.wait(5)
    getattr(first, method)()
    waiting.join(5)
    assert not waiting.is_alive()
    assert shared[0]._con is first._con


def test_prefer_connection_without_error_in_transaction():
    """Check that another connection is shared after such an error."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=2, maxconnections=2)
    first = pool.connection()
    second = pool.connection()
    assert first._con is not second._con
    fail_in_transaction(database, first, 'execute')
    # even if it is then shared more often than the other connection
    others = [pool.connection() for _ in range(3)]
    assert all(other._con is second._con for other in others)


@pytest.mark.parametrize("reset", [False, True])
def test_shareable_after_returning_connection_with_error(reset):
    """Check that a returned connection does not stay reserved."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1, reset=reset)
    db = pool.connection()
    fail_in_transaction(database, db, 'execute')
    db.close()
    first = pool.connection()
    assert pool.connection()._con is first._con


def test_error_during_rollback_of_another_thread():
    """Check that only a later rollback counts as reaction to an error."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    con = first._con._con
    rollback = con.rollback

    def fail_and_rollback():
        # simulate that a statement of the first thread fails meanwhile
        con.rollback = rollback
        cursor = first.cursor()
        con.failing = ('select',)
        with pytest.raises(database.OperationalError):
            cursor.execute('select')
        rollback()

    con.rollback = fail_and_rollback
    first.begin()
    with pytest.raises(database.ProgrammingError):
        # the connection has been replaced in the meantime
        second.rollback()
    with pytest.raises(TooManyConnectionsError):
        pool.connection()
    first.rollback()
    pool.connection()


def test_wake_up_when_failed_transaction_ends_after_other_rollback():
    """Check that no waiting thread is missed after an error."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1, blocking=True)
    is_waiting = signal_waiting(pool)
    first = pool.connection()
    second = pool.connection()
    first_con = first._con
    con = first_con._con
    rollback = con.rollback
    shared = []
    waiting = Thread(
        target=lambda: shared.append(pool.connection()), daemon=True)

    def rollback_slowly():
        # simulate that the second thread calls rollback() at this moment,
        # and that another thread then starts to wait for the connection
        con.rollback = rollback
        second.rollback()
        waiting.start()
        assert is_waiting.wait(5)
        rollback()

    first.begin()
    cursor = first.cursor()
    con.failing = ('select',)
    con.rollback = rollback_slowly
    database.available = False
    with pytest.raises(database.OperationalError):
        cursor.execute('select')
    assert not shared
    first.close()  # without calling rollback()
    waiting.join(5)
    assert not waiting.is_alive()
    assert shared[0]._con is first_con


@pytest.mark.parametrize("failing", ["execute", "cursor", "commit"])
@pytest.mark.parametrize("available", [True, False])
def test_not_shared_during_recovery_after_other_rollback(failing, available):
    """Check that another thread cannot cancel the recovery from an error."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()

    def rollback():
        # simulate that this happens while the first thread is reconnecting
        second.rollback()
        with pytest.raises(TooManyConnectionsError):
            pool.connection()
        database.available = available

    database.on_connect = rollback
    fail_in_transaction(database, first, failing)
    assert database.on_connect is None
    database.available = True
    # the first thread is still expected to call rollback()
    with pytest.raises(TooManyConnectionsError):
        pool.connection()
    first.rollback()
    pool.connection()


@pytest.mark.parametrize("failing", ["execute", "cursor", "commit"])
@pytest.mark.parametrize("available", [True, False])
def test_recovery_keeps_new_transaction_of_other_thread(failing, available):
    """Check that a transaction started during the recovery is not lost."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    con = first._con._con
    methods = {name: getattr(con, name) for name in ('cursor', 'commit')}

    def begin():
        # simulate that this happens while the first thread is reconnecting
        for name, method in methods.items():
            setattr(con, name, method)
        second.rollback()
        second.begin()
        second.cursor().execute('insert', 'second')
        database.available = available

    database.on_connect = begin
    fail_in_transaction(database, first, failing)
    assert database.on_connect is None
    assert first._con._con is con
    assert first._con._transaction
    second.commit()
    assert not first._con._transaction
    assert database.rows == ['second']


@pytest.mark.parametrize("failing", ["execute", "cursor", "commit"])
@pytest.mark.parametrize("available", [True, False])
def test_recovery_keeps_connection_of_other_thread(failing, available):
    """Check that a connection replaced during the recovery is kept."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    steady_con = first._con
    con = steady_con._con
    rollbacks = []
    con.rollback = lambda: rollbacks.append(con)
    new_con = database.connect()

    def replace():
        # simulate that the second thread could reconnect at this moment,
        # and that it then makes changes without having called begin()
        steady_con._replace(con, new_con, steady_con._begun)
        new_con.cursor().execute('insert', 'second')
        database.available = available

    database.on_connect = replace
    fail_in_transaction(database, first, failing)
    assert database.on_connect is None
    assert steady_con._con is new_con
    assert not rollbacks
    second.commit()
    assert database.rows == ['second']


@pytest.mark.parametrize("operation", ["execute", "cursor"])
@pytest.mark.parametrize("available", [True, False])
def test_no_recovery_when_transaction_was_ended_by_other_thread(
        operation, available):
    """Check that a late error does not affect another transaction."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    con = first._con._con
    get_cursor = con.cursor
    first.begin()
    cursor = first.cursor()

    def fail(*_args):
        # simulate that this happens while the operation is still running
        con.cursor = get_cursor
        second.rollback()
        with pytest.raises(TooManyConnectionsError):
            pool.connection()  # the first thread can still call rollback()
        second.begin()
        second.cursor().execute('insert', 'second')
        database.available = available
        raise database.OperationalError

    if operation == 'execute':
        cursor._cursor.execute = fail
        with pytest.raises(database.OperationalError):
            cursor.execute('select')
    else:
        con.cursor = fail
        with pytest.raises(database.OperationalError):
            first.cursor()
    assert first._con._con is con
    second.commit()
    assert database.rows == ['second']


def test_rollback_expected_when_transaction_was_ended_by_other_thread():
    """Check that a late error also reserves the connection."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    first.begin()
    cursor = first.cursor()

    def fail(*_args):
        second.rollback()
        raise database.OperationalError

    cursor._cursor.execute = fail
    with pytest.raises(database.OperationalError):
        cursor.execute('select')
    with pytest.raises(TooManyConnectionsError):
        pool.connection()
    first.rollback()
    pool.connection()


def test_no_recovery_while_other_thread_is_only_committing():
    """Check that a commit without begin() is not disturbed by an error."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    # an earlier transaction must not make a difference
    first.begin()
    first.commit()
    con = first._con._con
    cursor = second.cursor()
    commit = con.commit

    def fail_and_commit():
        # simulate an error in the second thread during the commit
        con.failing = ('select',)
        with pytest.raises(database.OperationalError):
            cursor.execute('select')
        commit()

    con.commit = fail_and_commit
    first.cursor().execute('insert', 'first')
    first.commit()
    assert database.rows == ['first']
    pool.connection()  # no rollback is expected here


def test_not_shared_when_error_in_transaction_during_ping():
    """Check that the reaction to an error is also expected after a ping."""
    database = mock_row_db.Database()
    actions = []
    pool = PooledDB(
        database, maxshared=1, maxconnections=1,
        ping=lambda _con: actions.pop()() if actions else True)
    first = pool.connection()
    actions.append(lambda: fail_in_transaction(database, first, 'execute'))
    with pytest.raises(TooManyConnectionsError):
        pool.connection()
    assert not actions
    assert not first._con._transaction
    first.rollback()
    pool.connection()


def test_do_not_repeat_statement_when_connection_was_replaced(monkeypatch):
    """Check that nothing is stored if the statement is reported as failed."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    cursor = second.cursor()
    con = first._con._con
    con.failing = ('insert',)
    execute = mock_row_db.Cursor.execute

    def execute_with_autocommit(self, *args):
        execute(self, *args)
        self.con.commit()

    monkeypatch.setattr(
        mock_row_db.Cursor, 'execute', execute_with_autocommit)
    # simulate that the first thread could reconnect at this moment
    database.on_connect = lambda: first._con._replace(con, database.connect())
    with pytest.raises(database.OperationalError):
        cursor.execute('insert', 'second')
    assert first._con._con is not con
    assert database.rows == []


def test_do_not_end_transaction_after_late_replacement():
    """Check that another thread can replace the connection at any time."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1, blocking=False)
    first = pool.connection()
    second = pool.connection()
    steady_con = second._con
    con = steady_con._con
    con.commit = con.rollback = fail_with(database.OperationalError)
    start_change = steady_con._start_change

    def replace_and_start_change(*args):
        # simulate that the first thread could reconnect at this moment
        steady_con._start_change = start_change
        with pytest.raises(database.OperationalError):
            first.rollback()
        first.begin()
        first.cursor().execute('insert', 'first')
        return start_change(*args)

    def fail_to_connect():
        # the next change will be made when abandoning the transaction
        steady_con._start_change = replace_and_start_change
        raise database.OperationalError

    database.on_connect = fail_to_connect
    with pytest.raises(database.OperationalError):
        second.commit()
    assert steady_con._con is not con
    assert steady_con._transaction
    with pytest.raises(TooManyConnectionsError):
        pool.connection()
    assert database.rows == []
    first.commit()
    assert database.rows == ['first']


def test_do_not_repeat_statement_when_connection_is_in_use(monkeypatch):
    """Check that nothing is stored if the statement is reported as failed."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    cursor = second.cursor()
    first._con._con.failing = ('insert',)
    execute = mock_row_db.Cursor.execute

    def execute_with_autocommit(self, *args):
        execute(self, *args)
        self.con.commit()

    monkeypatch.setattr(
        mock_row_db.Cursor, 'execute', execute_with_autocommit)
    database.on_connect = first.begin
    with pytest.raises(database.OperationalError):
        cursor.execute('insert', 'second')
    assert database.on_connect is None
    assert database.rows == []
    assert first._con._transaction


def test_do_not_replace_new_connection_after_error_in_transaction():
    """Check that an error in a transaction affects only its connection."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=1, maxconnections=1)
    first = pool.connection()
    second = pool.connection()
    con = second._con._con
    second.begin()
    cursor = second.cursor()
    con.failing = ('select',)

    def replace_and_begin():
        # simulate that the first thread could reconnect at this moment
        first._con._replace(con, database.connect(), first._con._begun)
        first.begin()
        first.cursor().execute('insert', 'first')

    database.on_connect = replace_and_begin
    with pytest.raises(database.OperationalError):
        cursor.execute('select')
    first.commit()
    assert database.rows == ['first']


def test_old_cursor_in_new_transaction():
    """Check that a cursor from before can be used inside a transaction."""
    database = mock_row_db.Database()
    db = PooledDB(database, maxusage=1, ping=0).connection()
    old_cursor = db.cursor()
    old_cursor.execute('select')
    con = db._con._con
    db.cursor()  # replaces the overused connection
    assert db._con._con is not con
    db.begin()
    old_cursor.execute('insert', 'row')
    db.commit()
    assert database.rows == ['row']


@pytest.mark.parametrize("method", ["commit", "rollback"])
def test_end_of_transaction_wakes_up_all_threads(dbapi, method):
    """Check that a thread is woken up that can use the connection."""
    pool = PooledDB(dbapi, maxshared=1, maxconnections=1, blocking=True)
    is_waiting = signal_waiting(pool)
    db = pool.connection()
    db.begin()
    got_shared = []
    threads = []
    # only the second thread can make use of the end of the transaction
    for shareable in (False, True):
        is_waiting.clear()
        thread = Thread(
            target=lambda shareable=shareable: got_shared.append(
                pool.connection(shareable)) if shareable
            else pool.connection(shareable), daemon=True)
        thread.start()
        assert is_waiting.wait(5)
        threads.append(thread)
    getattr(db, method)()
    threads[1].join(5)
    assert not threads[1].is_alive()
    assert got_shared[0]._con is db._con
    assert threads[0].is_alive()


@pytest.mark.parametrize("maxshared", [0, 1])
def test_recover_when_pool_was_closed_meanwhile(maxshared):
    """Check that broken connections are not reused after closing the pool."""
    database = mock_row_db.Database()
    pool = PooledDB(database, maxshared=maxshared, ping=0)
    db = pool.connection()
    con = db._con._con
    con.rollback = fail_with(database.OperationalError)
    database.available = False
    with pytest.raises(database.OperationalError):
        db.rollback()
    pool.close()
    db.close()
    database.available = True
    assert not pool._idle_cache
    pool.connection().cursor().execute('select')


@pytest.mark.parametrize("ping", [0, (4, lambda con: not con.closed)])
@pytest.mark.parametrize("other_cursor", [True, False])
def test_old_cursor_after_connection_had_to_be_closed(ping, other_cursor):
    """Check that old cursors can be used with the new connection."""
    database = mock_row_db.Database()
    db = PooledDB(database, ping=ping).connection()
    cursor = db.cursor()
    con = db._con._con
    con.rollback = fail_with(database.OperationalError)
    database.available = False
    with pytest.raises(database.OperationalError):
        db.rollback()
    database.available = True
    if other_cursor:
        db.cursor()
    cursor.execute('insert', 'row')
    db.commit()
    assert database.rows == ['row']


def test_shared_in_transaction_becoming_idle(dbapi):
    """Check that a thread waiting for a shared connection survives unshare."""
    pool = PooledDB(dbapi, 0, 0, 1, 0, True)
    db = pool.connection()
    con = db._con
    db.begin()
    # the only connection that may be shared is in a transaction now
    shared = []
    errors = []

    def connection():
        try:
            shared.append(pool.connection())
        except Exception as error:
            errors.append(error)

    thread = Thread(target=connection, daemon=True)
    thread.start()
    thread.join(0.1)
    # the thread cannot share that connection and blocks instead of failing
    assert thread.is_alive()
    assert not shared
    # closing the connection takes it out of the shared cache completely,
    # so the waiting thread is woken up to find an empty shared cache;
    # it must then get the connection from the idle cache instead of
    # trying to share a connection that is no longer there
    db.close()
    thread.join(5)
    assert not thread.is_alive()
    assert not errors
    assert len(shared) == 1
    assert shared[0]._con is con


def test_shared_in_transaction_with_two_connections(dbapi):
    """Check that sharing prefers connections without a transaction."""
    pool = PooledDB(dbapi, 0, 2, 2)
    # the first two requests use the two connections that may be shared
    db1 = pool.connection()
    db2 = pool.connection()
    assert db2._con is not db1._con
    db2.close()
    db2 = pool.connection()
    assert db2._con is not db1._con
    # the third request shares the least used one
    db = pool.connection()
    assert db._con is db1._con
    db.close()
    # when that one is in a transaction, the other one is shared instead
    db1.begin()
    db = pool.connection()
    assert db._con is db2._con
    db.close()
    # when both are in a transaction, nothing can be shared any more
    db2.begin()
    pool.connection(False)
    with pytest.raises(TooManyConnectionsError):
        pool.connection()
    # ending one of the transactions makes that connection shareable again
    db1.rollback()
    db = pool.connection()
    assert db._con is db1._con


def test_reset_transaction(dbapi):
    """Check how connections are reset when returned to the pool."""
    pool = PooledDB(dbapi, 1, 1, 0)
    db = pool.connection()
    db.begin()
    con = db._con
    assert con._transaction
    assert con._con.session == ['rollback']
    db.close()
    assert pool.connection()._con is con
    assert not con._transaction
    assert con._con.session == ['rollback'] * 3
    pool = PooledDB(dbapi, 1, 1, 0, reset=False)
    db = pool.connection()
    db.begin()
    con = db._con
    assert con._transaction
    assert con._con.session == []
    db.close()
    assert pool.connection()._con is con
    assert not con._transaction
    assert con._con.session == ['rollback']


def test_context_manager(dbapi):
    """Check that connection and cursor can be used as context managers."""
    pool = PooledDB(dbapi, 1, 1, 1)
    con = pool._idle_cache[0]._con
    with pool.connection() as db:
        assert hasattr(db, '_shared_con')
        assert not pool._idle_cache
        assert con.valid
        with db.cursor() as cursor:
            assert con.open_cursors == 1
            cursor.execute('select test')
            r = cursor.fetchone()
        assert con.open_cursors == 0
        assert r == 'test'
        assert con.num_queries == 1
    assert pool._idle_cache
    with pool.dedicated_connection() as db:
        assert not hasattr(db, '_shared_con')
        assert not pool._idle_cache
        with db.cursor() as cursor:
            assert con.open_cursors == 1
            cursor.execute('select test')
            r = cursor.fetchone()
        assert con.open_cursors == 0
        assert r == 'test'
        assert con.num_queries == 2
    assert pool._idle_cache


def test_shared_db_connection_create(dbapi):
    """Check that a shared connection starts with one share."""
    db_con = dbapi.connect()
    con = SharedDBConnection(db_con)
    assert con.con == db_con
    assert con.shared == 1


def test_shared_db_connection_share_and_unshare(dbapi):
    """Check that the number of shares is counted correctly."""
    con = SharedDBConnection(dbapi.connect())
    assert con.shared == 1
    con.share()
    assert con.shared == 2
    con.share()
    assert con.shared == 3
    con.unshare()
    assert con.shared == 2
    con.unshare()
    assert con.shared == 1


def test_shared_db_connection_compare(dbapi):
    """Check that shared connections are ordered by transaction and shares."""
    con1 = SharedDBConnection(SteadyDBConnection(dbapi))
    con2 = SharedDBConnection(SteadyDBConnection(dbapi))
    # connections with the same number of shares are ranked equally
    assert not con1 < con2
    assert not con2 < con1
    # the connection with fewer shares is preferred
    con2.share()
    assert con1 < con2
    assert not con2 < con1
    assert con1 <= con2
    assert not con1 >= con2
    # but connections in a transaction always come last
    con1.con.begin()
    assert not con1 < con2
    assert con2 < con1
    assert con1 > con2
    assert not con1 <= con2


def test_shared_db_connection_equality(dbapi):
    """Check that shared connections are only equal to themselves."""
    con1 = SharedDBConnection(dbapi.connect())
    con1.con._transaction = False
    con2 = SharedDBConnection(dbapi.connect())
    con2.con._transaction = False
    same_as_con1 = con1
    # the ordering only serves to pick the least shared connection,
    # it does not make equally ranked connections interchangeable
    assert con1 == same_as_con1
    assert con1 != con2
    # equal connections must therefore also have equal hash values
    # (this used to be violated, since the equality was based on the
    # values while the hash value was based on the identity)
    assert hash(con1) == hash(same_as_con1)
    assert len({con1, con2, same_as_con1}) == 2
    # and removing one connection from a list of connections
    # must not remove another connection that is ranked the same
    cache = [con1, con2]
    cache.remove(con2)
    assert len(cache) == 1
    assert cache[0] is con1


def test_shared_db_connection_hash(dbapi):
    """Check that shared connections stay hashable."""
    # defining __eq__ would otherwise make the class unhashable
    con = SharedDBConnection(dbapi.connect())
    hashed = hash(con)
    assert hash(con) == hashed
    # the hash is based on the identity, so it does not change
    # when the number of shares of the connection changes
    con.share()
    assert hash(con) == hashed
    con.unshare()
    assert hash(con) == hashed


def timeout_is_not_fatal(error):
    """Treat a deliberate server side timeout as not fatal."""
    return not error.args or error.args[0] != 3024


def test_isfatal_default(dbapi):
    """Check that no error check is configured by default."""
    pool = PooledDB(dbapi, 1)
    assert pool._isfatal is None
    db = pool.connection()
    assert db._con._isfatal is None


def test_isfatal(dbapi):
    """Check that isfatal is passed on and can veto the failover."""
    pool = PooledDB(dbapi, 1, isfatal=timeout_is_not_fatal)
    assert pool._isfatal is timeout_is_not_fatal
    db = pool.connection()
    assert db._con._isfatal is timeout_is_not_fatal
    dbapi.Connection.num_timeouts = 0
    cursor = db.cursor()
    with pytest.raises(dbapi.OperationalError):
        cursor.execute('timeout')
    assert dbapi.Connection.num_timeouts == 1
    # the failover mechanism still applies to other failures
    db._con._con.close()
    cursor.execute('select test')
    assert cursor.fetchone() == 'test'


def test_no_failover(dbapi):
    """Check that no_failover() suspends the failover mechanism."""
    pool = PooledDB(dbapi, 1)
    dbapi.Connection.num_timeouts = 0
    with pool.connection() as db, db.cursor() as cursor:
        with cursor.no_failover(), pytest.raises(dbapi.OperationalError):
            cursor.execute('timeout')
        assert dbapi.Connection.num_timeouts == 1
        cursor.execute('select test')  # connection is still usable
        assert cursor.fetchone() == 'test'


def test_dbapi_connection(dbapi):
    """Check that the underlying DB-API 2 objects are accessible."""
    pool = PooledDB(dbapi, 1)
    db = pool.connection()
    con = db.dbapi_connection
    assert isinstance(con, dbapi.Connection)
    assert con is db._con._con
    cursor = db.cursor()
    assert cursor.dbapi_cursor is cursor._cursor


def test_none_as_maxshared(dbapi):
    """Check that None can be passed as the number of shared connections."""
    pool = PooledDB(dbapi, 0, 0, None, 1)
    assert pool._maxshared == 0
    assert pool._maxconnections == 1
    with pool.connection() as db:
        assert not hasattr(db, '_shared_con')


def test_close_pool_with_shared_connection_in_use(dbapi):
    """Check that closing the pool keeps the connection count correct."""
    pool = PooledDB(dbapi, 0, 0, 1, 1)
    db = pool.connection()
    assert pool._connections == 1
    pool.close()
    assert pool._connections == 1  # still in use
    db.close()
    assert pool._connections == 0
    db = pool.dedicated_connection()
    with pytest.raises(TooManyConnectionsError):
        pool.dedicated_connection()
    db.close()


def test_shared_connections_respect_maxconnections(dbapi):
    """Check that a shared connection is used when the limit is reached."""
    pool = PooledDB(dbapi, 0, 0, 2, 2)
    dedicated = pool.dedicated_connection()
    shared1 = pool.connection()
    assert pool._connections == 2
    shared2 = pool.connection()
    assert pool._connections == 2
    assert shared2._con is shared1._con
    for db in (shared1, shared2, dedicated):
        db.close()
    assert pool._connections == 0
