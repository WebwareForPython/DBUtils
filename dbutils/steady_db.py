"""SteadyDB - hardened DB-API 2 connections.

Implements steady connections to a database based on an
arbitrary DB-API 2 compliant database interface module.

The connections are transparently reopened when they are
closed or the database connection has been lost or when
they are used more often than an optional usage limit.
Database cursors are transparently reopened as well when
the execution of a database operation cannot be performed
due to a lost connection.  Only if the connection is lost
after the execution, when rows are already fetched from the
database, this will give an error and the cursor will not
be reopened automatically, because there is no reliable way
to recover the state of the cursor in such a situation.
Connections which have been marked as being in a transaction
with a begin() call will not be silently replaced either.

A typical situation where database connections are lost
is when the database server or an intervening firewall is
shutdown and restarted for maintenance reasons.  In such a
case, all database connections would become unusable, even
though the database service may be already available again.

The "hardened" connections provided by this module will
make the database connections immediately available again.

This approach results in a steady database connection that
can be used by PooledDB or PersistentDB to create pooled or
persistent connections to a database in a threaded environment
such as the application server of "Webware for Python."
Note, however, that the connections themselves may not be
thread-safe (depending on the used DB-API module).

For the Python DB-API 2 specification, see:
    https://www.python.org/dev/peps/pep-0249/
For information on Webware for Python, see:
    https://webwareforpython.github.io/w4py/

Usage:

You can use the connection constructor connect() in the same
way as you would use the connection constructor of a DB-API 2
module if you specify the DB-API 2 module to be used as the
first parameter, or alternatively you can specify an arbitrary
constructor function returning new DB-API 2 compliant connection
objects as the first parameter.  Passing just a function allows
implementing failover mechanisms and load balancing strategies.

You may also specify a usage limit as the second parameter
(set it to None if you prefer unlimited usage), an optional
list of commands that may serve to prepare the session as a
third parameter, the exception classes for which the failover
mechanism shall be applied, and you can specify whether is is
allowed to close the connection (by default this is true).
When the connection to the database is lost or has been used
too often, it will be transparently reset in most situations,
without further notice.

    import pgdb  # import used DB-API 2 module
    from dbutils.steady_db import connect
    db = connect(pgdb, 10000, ["set datestyle to german"],
        host=..., database=..., user=..., ...)
    ...
    cursor = db.cursor()
    ...
    cursor.execute('select ...')
    result = cursor.fetchall()
    ...
    cursor.close()
    ...
    db.close()


Ideas for improvement:

* Alternatively to the maximum number of uses,
  implement a maximum time to live for connections.
* Optionally log usage and loss of connection.


Copyright, credits and license:

* Contributed as supplement for Webware for Python and PyGreSQL
  by Christoph Zwerschke in September 2005
* Allowing creator functions as first parameter as in SQLAlchemy
  suggested by Ezio Vernacotola in December 2006

Licensed under the MIT license.
"""

import sys
from contextlib import contextmanager, suppress
from threading import Lock

from . import __version__

__all__ = [
    'connect', 'SteadyDBConnection', 'SteadyDBCursor',
    'SteadyDBError', 'InvalidCursorError',
]


class SteadyDBError(Exception):
    """General SteadyDB error."""


class InvalidCursorError(SteadyDBError):
    """Database cursor is invalid."""


# deprecated alias names for error classes
InvalidCursor = InvalidCursorError


_PING_ERROR = (
    "'ping' must be an integer, an SQL statement, a callable,"
    " or a tuple with an integer and one of the latter.")


def _sql_pinger(sql):
    """Create a check function executing the given SQL statement."""
    def pinger(con):
        """Check the connection by executing an SQL statement."""
        cursor = con.cursor()
        try:
            cursor.execute(sql)
        finally:
            with suppress(Exception):
                cursor.close()

    return pinger


def connect(
        creator, maxusage=None, setsession=None,
        failures=None, ping=1, closeable=True, isfatal=None,
        *args, **kwargs):
    """Create a "tough" connection.

    A hardened version of the connection function of a DB-API 2 module.

    creator: either an arbitrary function returning new DB-API 2 compliant
        connection objects or a DB-API 2 compliant database module
    maxusage: maximum usage limit for the underlying DB-API 2 connection
        (number of database operations, 0 or None means unlimited usage)
        callproc(), execute() and executemany() count as one operation.
        When the limit is reached, the connection is automatically reset.
    setsession: an optional list of SQL commands that may serve to prepare
        the session, e.g. ["set datestyle to german", "set time zone mez"]
    failures: an optional exception class or a tuple of exception classes
        for which the failover mechanism shall be applied, if the default
        (OperationalError, InternalError, Interface) is not adequate
        for the used database module
    isfatal: an optional callable that is passed an exception matching the
        failures and shall return whether that error is really fatal for
        the connection, i.e. whether the failover mechanism shall be
        applied.  Since the failures can only be specified as exception
        classes, and Python cannot exclude subclasses from an except
        clause, this is the only way to distinguish errors that merely
        report a failed statement (such as a deliberate server side
        statement timeout) from errors that report a broken connection,
        when the database module maps both onto the same exception class.
        The callable must tolerate arbitrary exception instances of the
        classes given as failures, including instances without args.
    ping: determines when and how the connection shall be checked
        (0 = None = never, 1 = default = when _ping_check() is called,
        2 = whenever a cursor is created, 4 = when a query is executed,
        7 = always, and all other bit combinations of these values).
        By default, the connection is checked with its ping() method.
        Since ping() is not part of the DB-API 2 specification and not
        available in every database module, you can also pass an SQL
        statement such as "select 1" that shall be executed instead, or
        a callable that is passed the underlying DB-API 2 connection and
        shall return whether that connection is still alive, where None
        counts as alive and raising an exception counts as not alive.
        Such a check is made as with ping=1, i.e. when _ping_check()
        is called; if you want it to be made at other times, pass a tuple
        with one of the integer values above and the SQL statement or the
        callable, e.g. ping=(4, "select 1").
    closeable: if this is set to false, then closing the connection will
        be silently ignored, but by default the connection can be closed
    args, kwargs: the parameters that shall be passed to the creator
        function or the connection constructor of the DB-API 2 module
    """
    return SteadyDBConnection(
        creator, maxusage, setsession,
        failures, ping, closeable, isfatal, *args, **kwargs)


class SteadyDBConnection:
    """A hardened version of DB-API 2 connections."""

    version = __version__

    def __init__(
            self, creator, maxusage=None, setsession=None,
            failures=None, ping=1, closeable=True, isfatal=None,
            *args, **kwargs):
        """Create a "tough" DB-API 2 connection."""
        # basic initialization to make finalizer work
        self._con = None
        self._closed = True
        # state of the transaction, needed by the finalizer as well
        self._transaction = False  # whether in a transaction (or ending it)
        self._transaction_lock = Lock()  # protects this state
        self._begun = 0  # number of transactions that have been started
        self._ended = 0  # the last of these that has been ended
        self._changing = 0  # number of threads starting or ending one now
        self._broken = False  # whether it had to be closed after an error
        # whether a rollback can still follow after an error in a transaction
        self._unresolved = False
        # proper initialization of the connection
        try:
            self._creator = creator.connect
            try:
                if creator.dbapi.connect:
                    self._dbapi = creator.dbapi
            except AttributeError:
                self._dbapi = creator
        except AttributeError:
            # try finding the DB-API 2 module via the connection creator
            self._creator = creator
            try:
                self._dbapi = creator.dbapi
            except AttributeError:
                try:
                    self._dbapi = sys.modules[creator.__module__]
                    if self._dbapi.connect != creator:
                        raise AttributeError
                except (AttributeError, KeyError):
                    self._dbapi = None
        try:
            self._threadsafety = creator.threadsafety
        except AttributeError:
            try:
                self._threadsafety = self._dbapi.threadsafety
            except AttributeError:
                self._threadsafety = None
        if not callable(self._creator):
            raise TypeError(f"{creator!r} is not a connection provider.")
        if maxusage is None:
            maxusage = 0
        if not isinstance(maxusage, int):
            raise TypeError("'maxusage' must be an integer value.")
        self._maxusage = maxusage
        self._setsession_sql = setsession
        if failures is not None and not isinstance(
                failures, tuple) and not issubclass(failures, Exception):
            raise TypeError("'failures' must be a tuple of exceptions.")
        self._failures = failures
        if isfatal is not None and not callable(isfatal):
            raise TypeError("'isfatal' must be a callable.")
        self._isfatal = isfatal
        self._ping, self._pinger = self._parse_ping(ping)
        self._closeable = closeable
        self._args, self._kwargs = args, kwargs
        self._store(self._create())

    @staticmethod
    def _parse_ping(ping):
        """Split the ping parameter into a flag and a check function.

        The ping parameter determines when the connection shall be checked
        and can also determine how it shall be checked, by passing an SQL
        statement or a callable instead of or together with the flag.
        """
        if isinstance(ping, tuple):
            try:
                ping, pinger = ping
            except ValueError:
                raise TypeError(_PING_ERROR) from None
        elif isinstance(ping, str) or callable(ping):
            ping, pinger = 1, ping
        else:
            pinger = None
        if isinstance(pinger, str):
            pinger = _sql_pinger(pinger)
        elif pinger is not None and not callable(pinger):
            raise TypeError(_PING_ERROR)
        return ping if isinstance(ping, int) else 0, pinger

    def __enter__(self):
        """Enter the runtime context for the connection object."""
        return self

    def __exit__(self, *exc):
        """Exit the runtime context for the connection object.

        This does not close the connection, but it ends a transaction.
        """
        if exc[0] is None and exc[1] is None and exc[2] is None:
            self.commit()
        else:
            self.rollback()

    def _create(self):
        """Create a new connection using the creator function."""
        con = self._creator(*self._args, **self._kwargs)
        try:
            try:
                if self._dbapi.connect != self._creator:
                    raise AttributeError
            except AttributeError:
                # try finding the DB-API 2 module via the connection itself
                try:
                    mod = con.__module__
                except AttributeError:
                    mod = None
                while mod:
                    try:
                        self._dbapi = sys.modules[mod]
                        if not callable(self._dbapi.connect):
                            raise AttributeError
                    except (AttributeError, KeyError):
                        pass
                    else:
                        break
                    i = mod.rfind('.')
                    mod = None if i < 0 else mod[:i]
                else:
                    try:
                        mod = con.OperationalError.__module__
                    except AttributeError:
                        mod = None
                    while mod:
                        try:
                            self._dbapi = sys.modules[mod]
                            if not callable(self._dbapi.connect):
                                raise AttributeError
                        except (AttributeError, KeyError):
                            pass
                        else:
                            break
                        i = mod.rfind('.')
                        mod = None if i < 0 else mod[:i]
                    else:
                        self._dbapi = None
            if self._threadsafety is None:
                try:
                    self._threadsafety = self._dbapi.threadsafety
                except AttributeError:
                    with suppress(AttributeError):
                        self._threadsafety = con.threadsafety
            if self._failures is None:
                try:
                    self._failures = (
                        self._dbapi.OperationalError,
                        self._dbapi.InterfaceError,
                        self._dbapi.InternalError)
                except AttributeError:
                    try:
                        self._failures = (
                            self._creator.OperationalError,
                            self._creator.InterfaceError,
                            self._creator.InternalError)
                    except AttributeError:
                        try:
                            self._failures = (
                                con.OperationalError,
                                con.InterfaceError,
                                con.InternalError)
                        except AttributeError as error:
                            raise AttributeError(
                                "Could not determine failure exceptions"
                                " (please set failures or creator.dbapi).",
                            ) from error
            if isinstance(self._failures, tuple):
                self._failure = self._failures[0]
            else:
                self._failure = self._failures
            self._setsession(con)
        except Exception as error:
            # the database module could not be determined
            # or the session could not be prepared
            with suppress(Exception):
                con.close()  # close the connection first
            raise error  # re-raise the original error again
        return con

    def _setsession(self, con=None):
        """Execute the SQL commands for session preparation."""
        if con is None:
            con = self._con
        if self._setsession_sql:
            cursor = con.cursor()
            for sql in self._setsession_sql:
                cursor.execute(sql)
            cursor.close()

    def _store(self, con):
        """Store a database connection for subsequent use."""
        with self._transaction_lock:
            self._set_con(con)

    def _set_con(self, con):
        """Set a new database connection (while holding the lock)."""
        self._con = con
        self._closed = False
        self._broken = False
        self._usage = 0
        self._ended = self._begun
        self._transaction = self._changing > 0

    def _replace(self, old_con, con, begun=None):
        """Replace the old database connection with the given new one.

        Other threads can share this connection and may already have replaced
        the old one.  In this case, their connection must be kept, since it can
        already be in use.  The old connection must also be kept if it is in
        a transaction, unless this is the given one that has failed.

        Returns whether the connection has been replaced.  If this is not the
        case, then the new connection has been closed.
        """
        with self._transaction_lock:
            replace = self._con is old_con and (
                not self._transaction if begun is None
                else self._begun == begun)
            if replace:
                self._set_con(con)
        with suppress(Exception):
            (old_con if replace else con).close()
        return replace

    def _is_replaceable(self, old_con):
        """Check whether the old database connection can still be replaced.

        This is not possible any more if another thread has already replaced
        it or has started a transaction on it.
        """
        with self._transaction_lock:
            return self._con is old_con and not self._transaction

    def _close(self, con=None, broken=False):
        """Close the tough connection.

        You can always close a tough connection with this method,
        and it will not complain if you close it more than once.

        If the connection is closed because of an error, it must be marked as
        broken, so that it will be reopened before it is used again.  We cannot
        rely on the failover mechanism here, since some database modules raise
        an error for closed connections that does not belong to the failures.
        """
        if con is None:
            con = self._con
        if not self._closed:
            with suppress(Exception):
                con.close()
        # begin() can also have been called on a closed connection
        with self._transaction_lock:
            # another thread can have replaced the connection in the meantime
            if self._con is con:
                self._ended = self._begun
                self._transaction = self._changing > 0
                self._closed = True
                self._broken = self._broken or broken

    def _reset(self, force=False):
        """Reset a tough connection.

        Rollback if forced or the connection was in a transaction.
        If the transaction cannot be ended, the connection is closed.
        """
        if not self._closed and (force or self._transaction):
            with suppress(Exception):
                self.rollback()
        if self._transaction:
            self._close(broken=True)
        with self._transaction_lock:
            self._unresolved = False  # nobody uses the connection any more

    def _ping_check(self, ping=1, reconnect=True):
        """Check whether the connection is still alive.

        The connection is checked with the check function that has been
        derived from the ping parameter, or with the ping() method of the
        underlying connection if no such function has been specified.

        If the underlying connection is not active and the ping
        parameter is set accordingly, the connection will be recreated
        unless the connection is currently inside a transaction.
        """
        if ping & self._ping:
            old_con = self._con
            if self._pinger is None:
                try:  # if possible, ping the connection
                    try:  # pass a reconnect=False flag if this is supported
                        alive = old_con.ping(False)
                    except TypeError:  # the reconnect flag is not supported
                        alive = old_con.ping()
                except (AttributeError, IndexError, TypeError, ValueError):
                    self._ping = 0  # ping() is not available
                    return None  # the connection cannot be checked
                except Exception:
                    alive = False
            else:
                try:  # check the connection with the given check function
                    alive = self._pinger(old_con)
                except Exception:
                    alive = False
            if alive is None:
                alive = True
            if alive:
                reconnect = False
            if reconnect and not self._transaction:
                try:  # try to reopen the connection
                    con = self._create()
                except Exception:  # noqa: S110
                    pass
                else:
                    alive = (self._replace(old_con, con)
                             or self._con is not old_con)
            return alive
        return None

    def dbapi(self):
        """Return the underlying DB-API 2 module of the connection."""
        if self._dbapi is None:
            raise AttributeError(
                "Could not determine DB-API 2 module"
                " (please set creator.dbapi).")
        return self._dbapi

    @property
    def dbapi_connection(self):
        """Return the underlying DB-API 2 connection.

        Note that operations executed directly on this connection are
        not covered by the failover mechanism and are not counted
        towards the maximum usage limit of the steady connection.
        """
        return self._con

    def _fatal_check(self, error):
        """Check whether the error is fatal for the connection."""
        return self._isfatal is None or self._isfatal(error)

    def threadsafety(self):
        """Return the thread safety level of the connection."""
        if self._threadsafety is None:
            if self._dbapi is None:
                raise AttributeError(
                    "Could not determine threadsafety"
                    " (please set creator.dbapi or creator.threadsafety).")
            return 0
        return self._threadsafety

    def close(self):
        """Close the tough connection.

        You are allowed to close a tough connection by default,
        and it will not complain if you close it more than once.

        You can disallow closing connections by setting
        the closeable parameter to something false.  In this case,
        closing tough connections will be silently ignored.
        """
        if self._closeable:
            self._close()
        elif self._transaction:
            self._reset()

    def begin(self, *args, **kwargs):
        """Indicate the beginning of a transaction.

        During a transaction, connections won't be transparently
        replaced, and all errors will be raised to the application.

        You should always end the transaction with commit() or rollback(),
        particularly also after an error, even if the connection has been
        replaced.  PooledDB does not share the connection until then.

        If the underlying driver supports this method, it will be called
        with the given parameters (e.g. for distributed transactions).
        """
        old_con = self._con
        if self._broken:
            self._replace(old_con, self._create())
        # The connection stays marked while the transaction is being started,
        # even if another thread sharing it ends a transaction meanwhile.
        self._start_change()
        try:
            try:
                begin = self._con.begin
            except AttributeError:
                pass
            else:
                begin(*args, **kwargs)
        finally:
            with self._transaction_lock:
                self._changing -= 1
                self._begun += 1
                self._transaction = True

    def _is_reserved(self):
        """Check whether the connection must not be shared with other threads.

        This is the case while it is in a transaction, and also after an error
        in a transaction until the application has reacted to it.

        Contrary to only reading the marks, this guarantees that everything
        done by the current thread before is visible to a thread that changes
        the marks afterwards, even if Python is running without the GIL.
        """
        with self._transaction_lock:
            return self._transaction or self._unresolved

    def _get_begun(self):
        """Get the last transaction that was started if it is still open.

        Returns 0 if there is no such transaction, particularly also if the
        connection is only marked because another thread is ending one.
        """
        with self._transaction_lock:
            return self._begun if self._begun > self._ended else 0

    def _start_change(self, con=None, begun=None):
        """Mark the connection while a transaction is started or ended.

        Returns the last transaction that has been started until now.  If a
        connection and transaction are given, but another thread has already
        replaced the connection or started another transaction, then nothing
        is changed and None is returned.
        """
        with self._transaction_lock:
            if con is not None and (
                    self._con is not con or self._begun != begun):
                return None
            self._changing += 1
            self._transaction = True
            return self._begun

    def _finish_ending(self, begun, has_ended=True, unresolved=False):
        """Update the marks after trying to end the given transaction.

        If unresolved is set, the application must still react to an error.
        It will usually call rollback(), even if we have already ended the
        transaction.  Therefore, the connection must not be shared until then.
        Otherwise, this could roll back a transaction that another thread has
        started meanwhile.  This does not suspend the failover mechanism.
        """
        with self._transaction_lock:
            if unresolved:
                self._unresolved = True
            self._changing -= 1
            if has_ended:
                self._ended = max(self._ended, begun)
            elif self._begun == self._ended:
                # not started with begin(), but still open
                self._begun += 1
            self._transaction = (
                self._changing > 0 or self._begun > self._ended)

    def _end_transaction(self, method):
        """End a transaction with the given method of the connection.

        The connection stays marked as being in a transaction until the
        method has finished.  Otherwise, PooledDB could already share it with
        other threads while the transaction is still being ended.  This also
        holds if the transaction was not started with begin().

        If the method fails and the connection is not replaced, then the
        transaction can still be open.  In this case, the connection also
        stays marked, until the transaction is ended or it is closed.

        If another thread that already shares the connection calls begin()
        in the meantime, then the connection stays marked afterwards as well.
        """
        if self._broken:  # the transaction has already been lost
            if method == 'commit':
                raise self._failure
            with self._transaction_lock:
                self._unresolved = False
            return
        begun = self._start_change()
        has_ended = unresolved = False
        old_con = self._con
        try:
            with self._transaction_lock:
                self._unresolved = False
            try:
                getattr(old_con, method)()
            except self._failures as error:  # cannot end the transaction
                unresolved = method == 'commit'  # expect a rollback
                try:  # try to reopen the connection
                    con = self._create()
                except Exception:
                    self._abandon_transaction(old_con, begun)
                    has_ended = True
                else:
                    has_ended = True  # even if this is interrupted
                    self._replace(old_con, con, begun)
                raise error  # re-raise the original error
            except Exception as error:
                # there is nothing to end if transactions are not supported
                # or if another thread has replaced the connection
                has_ended = (
                    self._is_unsupported(error, method)
                    or self._con is not old_con)
                raise
            has_ended = True
        finally:
            self._finish_ending(begun, has_ended, unresolved)

    def _is_unsupported(self, error, method):
        """Check whether the error means that the method is not supported."""
        if isinstance(error, AttributeError):
            return not hasattr(self._con, method)
        unsupported = getattr(self._dbapi, 'NotSupportedError', None)
        return unsupported is not None and isinstance(error, unsupported)

    def commit(self):
        """Commit any pending transaction.

        If this fails, you should call rollback() or close the connection.
        Until then, it can still be in the transaction and is treated so,
        and PooledDB does not share it with other threads.
        """
        self._end_transaction('commit')

    def rollback(self):
        """Rollback pending transaction."""
        self._end_transaction('rollback')

    def cancel(self):
        """Cancel a long-running transaction.

        If the underlying driver supports this method, it will be called.
        Note that this does not end the transaction, you still need to
        roll it back.
        """
        try:
            cancel = self._con.cancel
        except AttributeError:
            pass
        else:
            cancel()

    def _abandon_transaction(self, con, begun):
        """End a transaction after an error if reconnecting has failed.

        The old connection stays in use in this case.  If it is still alive,
        then the transaction is still open on it, so it must be rolled back.
        If this is not possible either, then the connection is closed.
        Nothing must be done if another thread has already replaced it or
        has started another transaction on it.
        """
        if self._start_change(con, begun) is None:
            return
        has_ended = False
        try:
            try:
                con.rollback()
            except Exception:
                self._close(con, broken=True)
            has_ended = True
        finally:
            self._finish_ending(begun, has_ended)

    def _recover(self, old_con, begun, args, kwargs):
        """Recover from an error in the given transaction.

        The connection is replaced if this is possible, otherwise the
        transaction is ended.  If another thread sharing the connection has
        already ended it, then nothing is done, since the connection can now
        be used in another transaction.  This is checked again at the end,
        since reconnecting can take some time.

        The connection stays marked while this is running, even if another
        thread sharing it calls rollback() meanwhile, and it is also not shared
        with further threads afterwards until the application has reacted.

        Returns a new cursor and its connection, or None if not replaced.
        """
        with self._transaction_lock:
            if begun <= self._ended:
                if begun:  # the application can still call rollback()
                    self._unresolved = True
                return None
            self._changing += 1
        try:
            try:  # try to reopen the connection
                con = self._create()
            except Exception:  # noqa: S110
                pass
            else:
                try:  # and try to get a cursor
                    cursor = con.cursor(*args, **kwargs)
                except Exception:
                    with suppress(Exception):
                        con.close()
                else:
                    if self._replace(old_con, con, begun):
                        return cursor, con
                    return None
            self._abandon_transaction(old_con, begun)
            return None
        finally:
            with self._transaction_lock:
                self._changing -= 1
                self._unresolved = True
                self._transaction = (
                    self._changing > 0 or self._begun > self._ended)

    def ping(self, *args, **kwargs):
        """Ping connection."""
        return self._con.ping(*args, **kwargs)

    def _cursor(self, *args, **kwargs):
        """Create a "tough" cursor.

        This is a hardened version of the method cursor().

        Returns the cursor and the database connection it belongs to.
        """
        # The args and kwargs are not part of the standard,
        # but some database modules seem to use these.
        transaction = self._transaction
        if transaction:
            begun = self._get_begun()
        else:
            self._ping_check(2)
        overused = False
        old_con = self._con
        try:
            # check whether the connection has been used too often or is broken
            if not transaction and (self._broken or (
                    self._maxusage and self._usage >= self._maxusage)):
                overused = True
                raise self._failure
            cursor = old_con.cursor(*args, **kwargs)  # try to get a cursor
        except self._failures as error:  # error in getting cursor
            # the connection must always be reset when it is overused,
            # otherwise the application can veto the failover mechanism
            if not overused and not self._fatal_check(error):
                raise
            if transaction:
                self._recover(old_con, begun, args, kwargs)
                raise
            try:  # try to reopen the connection
                con = self._create()
            except Exception:  # noqa: S110
                pass
            else:
                try:  # and try one more time to get a cursor
                    cursor = con.cursor(*args, **kwargs)
                except Exception:  # noqa: S110
                    pass
                else:
                    if not self._replace(old_con, con):
                        # use the connection of another thread
                        con = self._con
                        cursor = con.cursor(*args, **kwargs)
                    return cursor, con
                with suppress(Exception):
                    con.close()
            raise error  # re-raise the original error again
        return cursor, old_con

    def cursor(self, *args, **kwargs):
        """Return a new Cursor Object using the connection."""
        return SteadyDBCursor(self, *args, **kwargs)

    def __del__(self):
        """Delete the steady connection."""
        # builtins (including Exceptions) might not exist anymore
        try:  # noqa: SIM105
            self._close()  # make sure the connection is closed
        except:  # noqa: E722, S110
            pass


class SteadyDBCursor:
    """A hardened version of DB-API 2 cursors."""

    def __init__(self, con, *args, **kwargs):
        """Create a "tough" DB-API 2 cursor."""
        # basic initialization to make finalizer work
        self._cursor = None
        self._cursor_con = None  # the database connection of the cursor
        self._closed = True
        # nesting level of no_failover() contexts
        self._no_failover = 0
        # proper initialization of the cursor
        self._con = con
        self._args, self._kwargs = args, kwargs
        self._clearsizes()
        try:
            self._cursor, self._cursor_con = con._cursor(*args, **kwargs)
        except AttributeError as error:
            raise TypeError(f"{con!r} is not a SteadyDBConnection.") from error
        self._closed = False

    def __enter__(self):
        """Enter the runtime context for the cursor object."""
        return self

    def __exit__(self, *exc):
        """Exit the runtime context for the cursor object."""
        self.close()

    def __iter__(self):
        """Make cursor compatible to the iteration protocol."""
        cursor = self._cursor
        try:  # use iterator provided by original cursor
            return iter(cursor)
        except TypeError:  # create iterator if not provided
            return iter(cursor.fetchone, None)

    @property
    def dbapi_cursor(self):
        """Return the underlying DB-API 2 cursor.

        Note that operations executed directly on this cursor are not
        covered by the failover mechanism and are not counted towards
        the maximum usage limit of the underlying steady connection.
        Consider using no_failover() instead, which keeps the bookkeeping
        of the steady connection intact.
        """
        cursor = self._cursor
        if not cursor:
            raise InvalidCursorError
        return cursor

    @contextmanager
    def no_failover(self):
        """Suspend the failover mechanism inside this context.

        Statements that are executed on this cursor inside the context
        are not retried when they fail, but the error is raised to the
        application immediately.  Everything else, particularly the ping
        check and the usage bookkeeping of the underlying steady
        connection, is left untouched.

        This is useful for statements that are expected to fail in a
        controlled way, e.g. when a deliberate server side timeout has
        been requested, where a retry would multiply the runtime.
        """
        self._no_failover += 1
        try:
            yield self
        finally:
            self._no_failover -= 1

    def setinputsizes(self, sizes):
        """Store input sizes in case cursor needs to be reopened."""
        self._inputsizes = sizes

    def setoutputsize(self, size, column=None):
        """Store output sizes in case cursor needs to be reopened."""
        self._outputsizes[column] = size

    def _clearsizes(self):
        """Clear stored input and output sizes."""
        self._inputsizes = []
        self._outputsizes = {}

    def _setsizes(self, cursor=None):
        """Set stored input and output sizes for cursor execution."""
        if cursor is None:
            cursor = self._cursor
        if self._inputsizes:
            cursor.setinputsizes(self._inputsizes)
        for column, size in self._outputsizes.items():
            if column is None:
                cursor.setoutputsize(size)
            else:
                cursor.setoutputsize(size, column)

    def close(self):
        """Close the tough cursor.

        It will not complain if you close it more than once.
        """
        if not self._closed:
            with suppress(Exception):
                self._cursor.close()
            self._closed = True

    def _set_cursor(self, cursor, con):
        """Replace the underlying cursor with one of the given connection."""
        self.close()
        self._cursor, self._cursor_con = cursor, con
        self._closed = False

    def _check_con(self):
        """Check the connection before the cursor is used."""
        con = self._con
        con._ping_check(4)
        if con._broken or self._cursor_con is not con._con:
            # the connection must be or has already been replaced
            self._set_cursor(*con._cursor(*self._args, **self._kwargs))

    def _execute(self, cursor, name, args, kwargs):
        """Call the method with the given name on the given cursor."""
        execute = name.startswith('execute')
        if execute:
            self._setsizes(cursor)
        result = getattr(cursor, name)(*args, **kwargs)
        if execute:
            self._clearsizes()
        return result

    def _get_tough_method(self, name):
        """Return a "tough" version of the given cursor method."""
        def tough_method(*args, **kwargs):
            con = self._con
            transaction = con._transaction
            if transaction:
                begun = con._get_begun()
                if self._cursor_con is not con._con:
                    # it was replaced before the transaction started
                    self._set_cursor(
                        *con._cursor(*self._args, **self._kwargs))
            else:
                self._check_con()
            old_con = self._cursor_con
            overused = False
            try:
                # check whether the connection has been used too often
                if (con._maxusage and con._usage >= con._maxusage
                        and not transaction):
                    overused = True
                    raise con._failure
                # try to execute
                result = self._execute(self._cursor, name, args, kwargs)
            except con._failures as error:  # execution error
                # the connection must always be reset when it is overused,
                # otherwise the application can veto the failover mechanism
                if not overused and (
                        self._no_failover or not con._fatal_check(error)):
                    raise
                if transaction:
                    recovered = con._recover(
                        old_con, begun, self._args, self._kwargs)
                    if recovered:
                        self._set_cursor(*recovered)
                    raise
                try:
                    cursor2, old_con = con._cursor(
                        *self._args, **self._kwargs)  # open new cursor
                except Exception:  # noqa: S110
                    pass
                else:
                    try:  # and try one more time to execute
                        result = self._execute(
                            cursor2, name, args, kwargs)
                    except Exception:  # noqa: S110
                        pass
                    else:
                        self._set_cursor(cursor2, old_con)
                        con._usage += 1
                        return result
                    with suppress(Exception):
                        cursor2.close()
                try:  # try to reopen the connection
                    con2 = con._create()
                except Exception:  # noqa: S110
                    pass
                else:
                    try:
                        # do not execute anything on the new connection if we
                        # already know that it cannot be used afterwards
                        if not con._is_replaceable(old_con):
                            raise error
                        cursor2 = con2.cursor(
                            *self._args, **self._kwargs)  # open new cursor
                    except Exception:  # noqa: S110
                        pass
                    else:
                        error2 = None
                        try:  # try one more time to execute
                            # if the following call hangs,
                            # you may have forgotten to call begin()
                            result = self._execute(
                                cursor2, name, args, kwargs)
                        except error.__class__:  # same execution error
                            use2 = False
                            error2 = error
                        except Exception as other_error:
                            use2 = True  # other execution errors
                            error2 = other_error
                        else:
                            use2 = True
                        if use2:
                            if not con._replace(old_con, con2):
                                # another thread has just replaced the old
                                # connection or started a transaction on it,
                                # so the new one had to be closed, and the
                                # statement has only taken effect if the
                                # database is in autocommit mode
                                raise error
                            self._set_cursor(cursor2, con2)
                            con._usage += 1
                            if error2:
                                raise error2  # raise the other error
                            return result
                        with suppress(Exception):
                            cursor2.close()
                    with suppress(Exception):
                        con2.close()
                raise error  # re-raise the original error again
            else:
                con._usage += 1
                return result
        return tough_method

    def __getattr__(self, name):
        """Inherit methods and attributes of underlying cursor."""
        if self._cursor:
            if name.startswith(('execute', 'call')):
                # make execution methods "tough"
                return self._get_tough_method(name)
            return getattr(self._cursor, name)
        raise InvalidCursorError

    def __del__(self):
        """Delete the steady cursor."""
        # builtins (including Exceptions) might not exist anymore
        try:  # noqa: SIM105
            self.close()  # make sure the cursor is closed
        except:  # noqa: E722, S110
            pass
