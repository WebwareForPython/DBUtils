"""Mock object for a slow and unreliable DB-API 2 module."""

from random import Random
from time import sleep

from . import mock_row_db


class SlowDatabase(mock_row_db.Database):
    """A slow and unreliable database."""

    def __init__(self, seed):
        super().__init__()
        self.random = Random(seed)  # noqa: S311
        self.reliable = False

    def work(self, *errors):
        """Take some time and fail sometimes with one of the given errors."""
        sleep(self.random.choice((0, 0, 0.0001, 0.0005)))
        if errors and not self.reliable and self.random.random() < 0.1:
            raise self.random.choice(errors)

    def connect(self):
        self.work(self.OperationalError)
        return SlowConnection(self)


class SlowConnection(mock_row_db.Connection):
    """A slow connection that knows when it must not be shared."""

    def __init__(self, database):
        super().__init__(database)
        self.transaction = None  # a different object for every transaction
        self.endings = set()  # one object for every running commit or rollback

    def begin(self):
        self.check()
        self.database.work(
            self.database.OperationalError, self.database.ProgrammingError)
        self.check()
        self.transaction = object()

    def _end(self, method):
        ending = object()
        self.endings.add(ending)
        try:
            # the transaction stays open if this fails
            self.database.work(
                self.database.OperationalError, self.database.ProgrammingError)
            method()
            self.transaction = None
        finally:
            self.endings.remove(ending)

    def commit(self):
        self._end(super().commit)

    def rollback(self):
        self._end(super().rollback)

    def close(self):
        self.database.work()
        self.transaction = None
        super().close()

    def cursor(self):
        self.check()
        return SlowCursor(self)

    def get_reasons(self):
        """Get all reasons why the connection must not be shared now."""
        reasons = set(self.endings.copy())
        transaction = self.transaction
        if transaction:
            reasons.add(transaction)
        return set() if self.closed else reasons


class SlowCursor(mock_row_db.Cursor):
    """A slow cursor."""

    def execute(self, operation, row=None):
        database = self.con.database
        database.work(database.OperationalError, database.ProgrammingError)
        super().execute(operation, row)
