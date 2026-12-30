"""Stress test for the PooledDB module.

Many threads use a pool in random ways at the same time, with a mock database
module that is slow and sometimes fails.  It keeps track of the transactions
independently of DBUtils, so that the following can be checked:

* A connection is never newly shared while a transaction is open on it,
  or while a commit or rollback is running.
* No thread waits forever for a connection, and the locks are always acquired
  in the same order.
* All connections are returned to the pool, are not in a transaction then,
  and can be used again.

This can only find problems, but not prove that there are none.  A failure
always indicates a real problem, even if it cannot be reproduced every time.
Note that the seeds do not determine how the threads are scheduled.
Most of these tests are only run with "pytest -m slow".
"""

import gc
import sys
from random import Random
from threading import Thread
from time import monotonic, sleep

import pytest

from dbutils import pooled_db, steady_db
from dbutils.pooled_db import PooledDB, SharedDBConnection

from .mock_row_db import Error
from .mock_slow_db import SlowDatabase

NUM_THREADS = 8
NUM_ROUNDS = 40
TIMEOUT = 30  # seconds, only reached when threads are waiting forever


def use_connection(pool, random):
    """Use a connection from the pool in a random way."""
    con = pool.connection(shareable=random.random() < 0.8)
    try:
        for _ in range(random.randint(1, 2)):
            if random.random() < 0.6:
                con.begin()
            try:
                con.cursor().execute('select')
            except Error:
                if random.random() < 0.5:
                    con.rollback()
                raise
            # can also happen without having called begin()
            end = random.choice((con.commit, con.rollback, None))
            if end:
                end()
    finally:
        action = random.random()
        if action < 0.8:
            con.close()
        elif action < 0.9:  # leave this to the garbage collection
            cycle = [con]
            cycle.append(cycle)
            del cycle
        del con


@pytest.fixture
def switch_often():
    """Switch between threads and collect garbage more often than usual."""
    interval, threshold = sys.getswitchinterval(), gc.get_threshold()
    sys.setswitchinterval(1e-5)
    gc.set_threshold(10)
    yield
    gc.set_threshold(*threshold)
    sys.setswitchinterval(interval)


@pytest.mark.usefixtures("switch_often")
@pytest.mark.parametrize("reset", [False, True])
@pytest.mark.parametrize(("maxshared", "maxconnections"), [
    (1, 1), (2, 3), *(pytest.param(*args, marks=pytest.mark.slow)
                      for args in ((1, 2), (2, 2), (2, 0)))])
@pytest.mark.parametrize("seed", [
    0, *(pytest.param(seed, marks=pytest.mark.slow) for seed in range(1, 6))])
def test_stress(monkeypatch, maxshared, maxconnections, reset, seed):
    """Use a pool with shared connections in many threads."""
    problems = []
    share = SharedDBConnection.share

    def checked_share(shared_con):
        con = shared_con.con
        dbapi_con = con._con
        reasons = dbapi_con.get_reasons()
        # DBUtils must know these reasons for as long as they exist
        if (reasons and not con._transaction
                and reasons & dbapi_con.get_reasons()
                and con._con is dbapi_con):
            problems.append("shared in a transaction")
        share(shared_con)

    monkeypatch.setattr(SharedDBConnection, 'share', checked_share)

    class PoolLock(pooled_db.PoolLock):
        """Lock that checks whether a deadlock is possible."""

        def acquire(self, blocking=True):
            # the state of a connection can be locked while the pool is locked,
            # so this must never happen in the reverse order
            if (blocking and steady_db._thread_state.locks
                    and not self._is_owned()):
                problems.append("wrong order of locks")
            return super().acquire(blocking)

    monkeypatch.setattr(pooled_db, 'PoolLock', PoolLock)

    database = SlowDatabase(seed)
    pool = PooledDB(
        database, maxshared=maxshared,
        maxconnections=maxconnections, blocking=True, reset=reset,
        maxusage=5 if seed else None)

    def work(random):
        for _ in range(NUM_ROUNDS):
            try:
                use_connection(pool, random)
            except Error:
                pass  # these errors are expected
            except Exception as error:
                problems.append(repr(error))
                raise

    threads = [
        Thread(target=work, args=(Random(f'{seed}-{i}'),), daemon=True)  # noqa: S311
        for i in range(NUM_THREADS)]
    for thread in threads:
        thread.start()
    deadline = monotonic() + TIMEOUT
    while any(thread.is_alive() for thread in threads):
        # all threads can be waiting for connections that were not closed
        gc.collect()
        if monotonic() > deadline:
            break
        sleep(0.01)

    assert not problems
    assert not any(thread.is_alive() for thread in threads), "still waiting"
    gc.collect()
    assert pool._connections == 0
    assert not pool._shared_cache
    assert not any(con._is_reserved() for con in pool._idle_cache)
    assert not any(con._con.transaction for con in pool._idle_cache)

    # all idle connections must be usable, even after all of these errors
    database.reliable = True
    cons = [pool.dedicated_connection() for _ in pool._idle_cache[:]]
    for con in cons:
        con.cursor().execute('select')
