"""PooledDB - pooling for DB-API 2 connections.

Implements a pool of steady, thread-safe cached connections
to a database which are transparently reused,
using an arbitrary DB-API 2 compliant database interface module.

This should result in a speedup for persistent applications such as the
application server of "Webware for Python," without loss of robustness.

Robustness is provided by using "hardened" SteadyDB connections.
Even if the underlying database is restarted and all connections
are lost, they will be automatically and transparently reopened.
However, since you don't want this to happen in the middle of a database
transaction, you must explicitly start transactions with the begin()
method so that SteadyDB knows that the underlying connection shall not
be replaced and errors passed on until the transaction is completed.

Measures are taken to make the pool of connections thread-safe.
If the underlying DB-API module is thread-safe at the connection level,
the requested connections may be shared with other threads by default,
but you can also request dedicated connections in case you need them.

For the Python DB-API 2 specification, see:
    https://www.python.org/dev/peps/pep-0249/
For information on Webware for Python, see:
    https://webwareforpython.github.io/w4py/


Usage:

First you need to set up the database connection pool by creating
an instance of PooledDB, passing the following parameters:

    creator: either an arbitrary function returning new DB-API 2
        connection objects or a DB-API 2 compliant database module
    mincached: the initial number of idle connections in the pool
        (the default of 0 means no connections are made at startup)
    maxcached: the maximum number of idle connections in the pool
        (the default value of 0 or None means unlimited pool size)
    maxshared: maximum number of shared connections allowed
        (the default value of 0 or None means all connections are dedicated)
        When this maximum number is reached, connections are
        shared if they have been requested as shareable.
    maxconnections: maximum number of connections generally allowed
        (the default value of 0 or None means any number of connections)
    blocking: determines behavior when exceeding the maximum
        (if this is set to true, block and wait until the number of
        connections decreases, but by default an error will be reported)
    maxusage: maximum number of reuses of a single connection
        (the default of 0 or None means unlimited reuse)
        When this maximum usage number of the connection is reached,
        the connection is automatically reset (closed and reopened).
    setsession: an optional list of SQL commands that may serve to
        prepare the session, e.g. ["set datestyle to german", ...]
    reset: how connections should be reset when returned to the pool
        (False or None to rollback transactions started with begin(),
        the default value True always issues a rollback for safety's sake)
    failures: an optional exception class or a tuple of exception classes
        for which the connection failover mechanism shall be applied,
        if the default (OperationalError, InterfaceError, InternalError)
        is not adequate for the used database module
    isfatal: an optional callable deciding whether a given exception is
        really fatal for the connection and the failover mechanism shall
        be applied (see the steady_db module for details)
    ping: an optional flag controlling when connections are checked
        (0 = None = never, 1 = default = whenever fetched from the pool,
        2 = when a cursor is created, 4 = when a query is executed,
        7 = always, and all other bit combinations of these values)
        By default, connections are checked with the ping() method if
        such a method is available.  You can also pass an SQL statement
        or a callable that shall be used for the check instead, which is
        then made as with ping=1, or a tuple with the flag and one of the
        latter (see the steady_db module for details).

    The creator function or the connect function of the DB-API 2 compliant
    database module specified as the creator will receive any additional
    parameters such as the host, database, user, password etc.  You may
    choose some or all of these parameters in your own creator function,
    allowing for sophisticated failover and load-balancing mechanisms.

For instance, if you are using pgdb as your DB-API 2 database module and
want a pool of at least five connections to your local database 'mydb':

    import pgdb  # import used DB-API 2 module
    from dbutils.pooled_db import PooledDB
    pool = PooledDB(pgdb, 5, database='mydb')

Once you have set up the connection pool you can request
database connections from that pool:

    db = pool.connection()

You can use these connections just as if they were ordinary
DB-API 2 connections.  Actually what you get is the hardened
SteadyDB version of the underlying DB-API 2 connection.

Please note that the connection may be shared with other threads
by default if you set a non-zero maxshared parameter and the DB-API 2
module allows this.  If you want to have a dedicated connection, use:

    db = pool.connection(shareable=False)

You can also use this to get a dedicated connection:

    db = pool.dedicated_connection()

If you don't need it anymore, you should immediately return it to the
pool with db.close().  You can get another connection in the same way.

Warning: In a threaded environment, never do the following:

    pool.connection().cursor().execute(...)

This would release the connection too early for reuse which may be
fatal if the connections are not thread-safe.  Make sure that the
connection object stays alive as long as you are using it, like that:

    db = pool.connection()
    cur = db.cursor()
    cur.execute(...)
    res = cur.fetchone()
    cur.close()  # or del cur
    db.close()  # or del db

You can also use context managers for simpler code:

    with pool.connection() as db:
        with db.cursor as cur:
            cur.execute(...)
            res = cur.fetchone()

Note that you need to explicitly start transactions by calling the
begin() method.  This ensures that the connection will not be shared
with other threads, that the transparent reopening will be suspended
until the end of the transaction, and that the connection will be rolled
back before being given back to the connection pool.


Ideas for improvement:

* Add a thread for monitoring, restarting (or closing) bad or expired
  connections (similar to DBConnectionPool/ResourcePool by Warren Smith).
* Optionally log usage, bad connections and exceeding of limits.


Copyright, credits and license:

* Contributed as supplement for Webware for Python and PyGreSQL
  by Christoph Zwerschke in September 2005
* Based on the code of DBPool, contributed to Webware for Python
  by Dan Green in December 2000

Licensed under the MIT license.
"""

from collections import deque
from contextlib import suppress
from functools import total_ordering
from threading import Condition
from weakref import WeakMethod

from . import __version__
from .steady_db import SafeLock, _thread_state, connect, finalize

__all__ = [
    'PooledDB', 'PooledDedicatedDBConnection',
    'SharedDBConnection', 'PooledSharedDBConnection',
    'PooledDBError', 'InvalidConnectionError',
    'NotSupportedError', 'TooManyConnectionsError',
]


class PooledDBError(Exception):
    """General PooledDB error."""


class InvalidConnectionError(PooledDBError):
    """Database connection is invalid."""


class NotSupportedError(PooledDBError):
    """DB-API module not supported by PooledDB."""


class TooManyConnectionsError(PooledDBError):
    """Too many database connections were opened."""


# deprecated alias names for error classes
InvalidConnection = InvalidConnectionError
TooManyConnections = TooManyConnectionsError


class PoolLock(SafeLock):
    """A lock for a pool that is never waited for in finalizers.

    A finalizer can be run while the current thread holds any other lock, for
    instance in the database driver, that another thread is waiting for while
    holding the lock of the pool.  In order to avoid such a deadlock, abandoned
    connections are returned by the other thread when it releases the lock.
    """

    def __init__(self):
        """Create the lock."""
        super().__init__()
        self._abandoned = deque()  # functions that return connections
        self.condition = Condition(self)  # for waiting until notified

    def release(self):
        """Release the lock and return abandoned connections."""
        super().release()
        if self._abandoned:
            self._return_soon()

    def return_later(self, function):
        """Call a function returning a connection as soon as possible."""
        self._abandoned.append(function)
        self._return_soon()

    def _return_soon(self):
        """Return abandoned connections as soon as this is safely possible."""
        state = _thread_state
        if ((state.calls.number or state.locks) and not self._is_owned()
                and self.acquire(blocking=False)):
            # This thread cannot do it now, and it may be running a database
            # operation that takes long, possibly while locking another pool.
            # So let the threads waiting for a connection do it, if any.
            try:
                self.condition.notify_all()
            finally:
                super().release()
        finalize(self._return_abandoned)

    def _return_abandoned(self):
        # If the lock is held by another thread, then that thread will do this,
        # since it checks for abandoned connections after releasing the lock.
        while self._abandoned and self.acquire(blocking=False):
            try:
                with suppress(Exception):
                    self._abandoned.popleft()()
            finally:
                super().release()

    def _release_save(self):
        state = super()._release_save()
        try:
            # this thread will be notified, since it is already registered
            self._return_abandoned()
        except BaseException:  # interrupted, so it will not wait
            self._acquire_restore(state)
            raise
        return state


class PooledDB:
    """Pool for DB-API 2 connections.

    After you have created the connection pool, you can use
    connection() to get pooled, steady DB-API 2 connections.
    """

    version = __version__

    def __init__(
            self, creator, mincached=0, maxcached=0,
            maxshared=0, maxconnections=0, blocking=False,
            maxusage=None, setsession=None, reset=True,
            failures=None, ping=1, isfatal=None,
            *args, **kwargs):
        """Set up the DB-API 2 connection pool.

        creator: either an arbitrary function returning new DB-API 2
            connection objects or a DB-API 2 compliant database module
        mincached: initial number of idle connections in the pool
            (0 means no connections are made at startup)
        maxcached: maximum number of idle connections in the pool
            (0 or None means unlimited pool size)
        maxshared: maximum number of shared connections
            (0 or None means all connections are dedicated)
            When this maximum number is reached, connections are
            shared if they have been requested as shareable.
        maxconnections: maximum number of connections generally allowed
            (0 or None means an arbitrary number of connections)
        blocking: determines behavior when exceeding the maximum
            (if this is set to true, block and wait until the number of
            connections decreases, otherwise an error will be reported)
        maxusage: maximum number of reuses of a single connection
            (0 or None means unlimited reuse)
            When this maximum usage number of the connection is reached,
            the connection is automatically reset (closed and reopened).
        setsession: optional list of SQL commands that may serve to prepare
            the session, e.g. ["set datestyle to ...", "set time zone ..."]
        reset: how connections should be reset when returned to the pool
            (False or None to rollback transactions started with begin(),
            True to always issue a rollback for safety's sake)
        failures: an optional exception class or a tuple of exception classes
            for which the connection failover mechanism shall be applied,
            if the default (OperationalError, InterfaceError, InternalError)
            is not adequate for the used database module
        isfatal: an optional callable that is passed an exception matching
            the failures and shall return whether that error is really fatal
            for the connection, i.e. whether the failover mechanism shall be
            applied.  Use this to distinguish errors that merely report a
            failed statement (such as a deliberate server side statement
            timeout) from errors that report a broken connection, when the
            database module maps both onto the same exception class.  The
            callable must tolerate arbitrary exception instances, including
            instances without args.
        ping: determines when the connection should be checked
            (0 = None = never, 1 = default = whenever fetched from the pool,
            2 = when a cursor is created, 4 = when a query is executed,
            7 = always, and all other bit combinations of these values)
            By default, the connection is checked with its ping() method.
            Since ping() is not part of the DB-API 2 specification, you
            can also pass an SQL statement such as "select 1" that shall
            be executed instead, or a callable that is passed the
            underlying DB-API 2 connection and shall return whether that
            connection is still alive.  Such a check is made as with
            ping=1, i.e. whenever a connection is fetched from the pool;
            if you want it to be made at other times, pass a tuple with
            one of the integer values above and the SQL statement or the
            callable, e.g. ping=(4, "select 1").
        args, kwargs: the parameters that shall be passed to the creator
            function or the connection constructor of the DB-API 2 module
        """
        try:
            threadsafety = creator.threadsafety
        except AttributeError:
            try:
                threadsafety = creator.dbapi.threadsafety
            except AttributeError:
                try:
                    if not callable(creator.connect):
                        raise AttributeError
                except AttributeError:
                    threadsafety = 1
                else:
                    threadsafety = 0
        if not threadsafety:
            raise NotSupportedError("Database module is not thread-safe.")
        self._creator = creator
        self._args, self._kwargs = args, kwargs
        self._blocking = blocking
        self._maxusage = maxusage
        self._setsession = setsession
        self._reset = reset
        self._failures = failures
        self._isfatal = isfatal
        self._ping = ping
        if mincached is None:
            mincached = 0
        if maxcached is None:
            maxcached = 0
        if maxshared is None:
            maxshared = 0
        if maxconnections is None:
            maxconnections = 0
        if maxcached:
            maxcached = max(maxcached, mincached)
            self._maxcached = maxcached
        else:
            self._maxcached = 0
        if threadsafety > 1 and maxshared:
            self._maxshared = maxshared
            self._shared_cache = []  # the cache for shared connections
        else:
            self._maxshared = 0
        if maxconnections:
            maxconnections = max(maxconnections, maxcached)
            maxconnections = max(maxconnections, maxshared)
            self._maxconnections = maxconnections
        else:
            self._maxconnections = 0
        self._idle_cache = []  # the actual pool of idle connections
        self._pool_lock = PoolLock()
        self._lock = self._pool_lock.condition
        self._connections = 0
        self._waiting = 0  # number of threads waiting for a transaction
        self._finalized = False
        # Establish an initial number of idle database connections:
        idle = [self.dedicated_connection() for i in range(mincached)]
        while idle:
            idle.pop().close()

    def steady_connection(self):
        """Get a steady, unpooled DB-API 2 connection."""
        return connect(
            self._creator, self._maxusage, self._setsession,
            self._failures, self._ping, True, self._isfatal,
            *self._args, **self._kwargs)

    def connection(self, shareable=True):
        """Get a steady, cached DB-API 2 connection from the pool.

        If shareable is set and the underlying DB-API 2 allows it,
        then the connection may be shared with other threads.
        """
        if shareable and self._maxshared:
            with self._lock:
                while True:
                    while (not self._shared_cache and self._maxconnections
                            and self._connections >= self._maxconnections):
                        self._wait_lock()
                    if len(self._shared_cache) < self._maxshared and (
                            not self._maxconnections
                            or self._connections < self._maxconnections):
                        # shared cache is not full and connection limit is
                        # not reached, get a dedicated connection
                        try:  # first try to get it from the idle cache
                            con = self._idle_cache.pop(0)
                        except IndexError:  # else get a fresh connection
                            con = self.steady_connection()
                        else:
                            try:
                                con._ping_check()  # check this connection
                            except BaseException:
                                con._pooled = False  # let it be closed
                                raise
                        # the connection must not keep the pool alive
                        con._shareable_again = WeakMethod(
                            self._transaction_ended)
                        con._pooled = True
                        con = SharedDBConnection(con)
                        self._connections += 1
                        break
                    # shared cache full or no more connections allowed
                    self._shared_cache.sort()  # least shared connection first
                    # only look at it, but leave it in the shared cache
                    # as long as we may still have to wait for it
                    con = self._shared_cache[0]
                    if con.con._is_reserved():
                        # do not share connections which are in a transaction,
                        # wait until the situation has changed and start over,
                        # since by then the connection may have become idle
                        # and been removed from the shared cache altogether
                        self._wait_for_transaction()
                        continue
                    con.con._ping_check()  # check the underlying connection
                    if con.con._is_reserved():
                        # another thread has started a transaction meanwhile
                        continue
                    del self._shared_cache[0]  # get it
                    con.share()  # increase share of this connection
                    break
                # put the connection (back) into the shared cache
                self._shared_cache.append(con)
                self._lock.notify_all()
            con = PooledSharedDBConnection(self, con)
        else:  # try to get a dedicated connection
            with self._lock:
                while (self._maxconnections
                        and self._connections >= self._maxconnections):
                    self._wait_lock()
                # connection limit not reached, get a dedicated connection
                try:  # first try to get it from the idle cache
                    con = self._idle_cache.pop(0)
                except IndexError:  # else get a fresh connection
                    con = self.steady_connection()
                else:
                    try:
                        con._ping_check()  # check connection
                    except BaseException:
                        con._pooled = False  # let it be closed
                        raise
                pooled_con = PooledDedicatedDBConnection(self, con)
                con._pooled = True
                con = pooled_con
                self._connections += 1
        return con

    def dedicated_connection(self):
        """Alias for connection(shareable=False)."""
        return self.connection(False)

    def unshare(self, con):
        """Decrease the share of a connection in the shared cache."""
        with self._lock:
            con.unshare()
            if not con.shared:  # connection has become idle
                # try to remove it from shared cache
                with suppress(ValueError):  # if pool has already been closed
                    self._shared_cache.remove(con)
                self.cache(con.con)  # and add it to the idle cache

    def _transaction_ended(self):
        """Wake up the threads waiting for a shareable connection.

        This is called by the shared connections when they may be shareable.
        """
        # Only lock the pool if this is really necessary, since it can be
        # locked for a long time while another connection is established.
        # No thread is missed, see the _wait_for_transaction() method.
        if self._waiting:
            with self._lock:
                # wake up all threads, since some of them may be waiting
                # for a dedicated connection and cannot make use of this
                self._lock.notify_all()

    def cache(self, con):
        """Put a dedicated connection back into the idle cache."""
        with self._lock:
            if not self._finalized and (
                    not self._maxcached
                    or len(self._idle_cache) < self._maxcached):
                con._reset(force=self._reset)  # rollback possible transaction
                if not con._broken:  # closed since this was not possible
                    # the idle cache is not full, so put it there
                    self._idle_cache.append(con)  # append it to the idle cache
            else:  # if the idle cache is already full or not used any more,
                con.close()  # then close the connection
            self._connections -= 1
            # wake up all threads, since some of them may be waiting for the
            # end of a transaction and cannot make use of this connection
            self._lock.notify_all()

    def close(self):
        """Close all connections in the pool."""
        with self._lock:
            while self._idle_cache:  # close all idle connections
                con = self._idle_cache.pop(0)
                with suppress(Exception):
                    con.close()
            if self._maxshared:  # close all shared connections
                # Note that these connections are still in use, so they must
                # not be subtracted from the number of connections here.
                # This happens as usual when they are returned to the pool.
                while self._shared_cache:
                    con = self._shared_cache.pop(0).con
                    with suppress(Exception):
                        con._discard()
            self._lock.notify_all()

    def __del__(self):
        """Delete the pool."""
        # builtins (including Exceptions) might not exist anymore
        try:
            self._finalized = True
            finalize(self.close)
        except:  # noqa: E722, S110
            pass

    def _wait_for_transaction(self):
        """Wait until a transaction on a shared connection has ended."""
        self._waiting += 1
        try:
            # Check again after announcing that this thread is waiting.
            # When a transaction ends, it is first marked as ended before
            # looking for waiting threads, so either we notice this here,
            # or this thread is noticed there and will be notified.
            if all(con.con._is_reserved()
                    for con in self._shared_cache):
                self._wait_lock()
        finally:
            self._waiting -= 1

    def _wait_lock(self):
        """Wait until notified or report an error.

        This can also return immediately after returning abandoned connections,
        so the caller must always check again whether waiting is necessary.
        """
        if not self._blocking:
            if self._pool_lock._abandoned:
                # connections that could not be returned by their finalizers
                self._pool_lock._return_abandoned()
                return
            raise TooManyConnectionsError
        self._lock.wait()


# Auxiliary classes for pooled connections

class PooledDedicatedDBConnection:
    """Auxiliary proxy class for pooled dedicated connections."""

    def __init__(self, pool, con):
        """Create a pooled dedicated connection.

        pool: the corresponding PooledDB instance
        con: the underlying SteadyDB connection
        """
        # basic initialization to make finalizer work
        self._con = None
        # proper initialization of the connection
        if not con.threadsafety():
            raise NotSupportedError("Database module is not thread-safe.")
        self._pool = pool
        self._con = con

    def close(self):
        """Close the pooled dedicated connection."""
        # Instead of actually closing the connection,
        # return it to the pool for future reuse.
        if self._con:
            self._pool.cache(self._con)
            self._con = None

    def __getattr__(self, name):
        """Proxy all members of the class."""
        if self._con:
            return getattr(self._con, name)
        raise InvalidConnectionError

    def __del__(self):
        """Delete the pooled connection."""
        # builtins (including Exceptions) might not exist anymore
        try:
            if self._con:
                self._pool._pool_lock.return_later(self.close)
        except:  # noqa: E722, S110
            pass

    def __enter__(self):
        """Enter a runtime context for the connection."""
        return self

    def __exit__(self, *exc):
        """Exit a runtime context for the connection."""
        self.close()


@total_ordering
class SharedDBConnection:
    """Auxiliary class for shared connections."""

    def __init__(self, con):
        """Create a shared connection.

        con: the underlying SteadyDB connection
        """
        self.con = con
        self.shared = 1

    def __lt__(self, other):
        """Check whether this connection should come before the other one."""
        reserved = self.con._is_reserved()
        if reserved == other.con._is_reserved():
            return self.shared < other.shared
        return not reserved

    def __eq__(self, other):
        """Check whether this connection is the same as the other one."""
        # The ordering above only serves to pick the least shared connection,
        # it does not make different connections interchangeable.  Therefore
        # equality is identity, so that the shared cache can be searched for
        # one particular connection (see the unshare method of the pool).
        return self is other

    def __hash__(self):
        """Get hash value of this connection."""
        # must be based on identity as well, and must stay constant even
        # though the number of shares of the connection can change
        return id(self)

    def share(self):
        """Increase the share of this connection."""
        self.shared += 1

    def unshare(self):
        """Decrease the share of this connection."""
        self.shared -= 1


class PooledSharedDBConnection:
    """Auxiliary proxy class for pooled shared connections."""

    def __init__(self, pool, shared_con):
        """Create a pooled shared connection.

        pool: the corresponding PooledDB instance
        con: the underlying SharedDBConnection
        """
        # basic initialization to make finalizer work
        self._con = None
        # proper initialization of the connection
        con = shared_con.con
        if not con.threadsafety() > 1:
            raise NotSupportedError("Database connection is not thread-safe.")
        self._pool = pool
        self._shared_con = shared_con
        self._con = con

    def close(self):
        """Close the pooled shared connection."""
        # Instead of actually closing the connection,
        # unshare it and/or return it to the pool.
        if self._con:
            self._con._leave(id(self))
            self._pool.unshare(self._shared_con)
            self._shared_con = self._con = None

    def begin(self, *args, **kwargs):
        """Indicate the beginning of a transaction.

        The connection is not shared with further threads until this user
        calls commit() or rollback() or closes the pooled connection.
        This raises an error if another user replaces it in the meantime.
        """
        self._get_con()._begin(id(self), args, kwargs)

    def cursor(self, *args, **kwargs):
        """Return a new Cursor Object using the connection."""
        return self._get_con()._shared_cursor(id(self), args, kwargs)

    def commit(self):
        """Commit any pending transaction.

        This raises an error if the transaction may have been lost because of
        another user who was already sharing the connection at the beginning.
        """
        self._end_transaction('commit')

    def rollback(self):
        """Rollback pending transaction."""
        self._end_transaction('rollback')

    def _end_transaction(self, method):
        """End a transaction so that the connection can be shared again."""
        con = self._get_con()
        # reserve the connection even if begin() has not been called
        con._add_user(id(self))
        has_ended = True
        try:
            con._end_transaction(method, id(self))
        except Exception as error:
            # after a failed commit, a rollback can be expected to follow
            has_ended = method != 'commit' or con._is_unsupported(
                error, method)
            raise
        finally:
            if has_ended:
                con._remove_user(id(self))

    def _get_con(self):
        """Get the underlying SteadyDB connection."""
        if not self._con:
            raise InvalidConnectionError
        return self._con

    def __getattr__(self, name):
        """Proxy all members of the class."""
        if self._con:
            return getattr(self._con, name)
        raise InvalidConnectionError

    def __del__(self):
        """Delete the pooled connection."""
        # builtins (including Exceptions) might not exist anymore
        try:
            if self._con:
                self._pool._pool_lock.return_later(self.close)
        except:  # noqa: E722, S110
            pass

    def __enter__(self):
        """Enter a runtime context for the connection."""
        return self

    def __exit__(self, *exc):
        """Exit a runtime context for the connection."""
        self.close()
