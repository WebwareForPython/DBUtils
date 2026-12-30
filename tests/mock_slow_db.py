"""Mock object for a slow and unreliable DB-API 2 module."""

from random import Random
from time import sleep

from . import mock_db


class SlowDatabase:
    """A slow and unreliable DB-API 2 module."""

    threadsafety = 2

    Error = mock_db.Error
    OperationalError = mock_db.OperationalError
    InterfaceError = mock_db.InterfaceError
    InternalError = mock_db.InternalError
    ProgrammingError = mock_db.ProgrammingError

    def __init__(self, seed):
        self.random = Random(seed)  # noqa: S311

    def work(self, *errors):
        """Take some time and fail sometimes with one of the given errors."""
        sleep(self.random.choice((0, 0, 0.0001, 0.0005)))
        if errors and self.random.random() < 0.1:
            raise self.random.choice(errors)

    def connect(self):
        self.work(self.OperationalError)
        return SlowConnection(self)


class SlowConnection(mock_db.Connection):
    """A slow connection that knows whether it is in a transaction."""

    def __init__(self, database):
        super().__init__()
        self.slow_database = database
        self.transaction = None  # a different object for every transaction

    def begin(self):
        if not self.valid:
            raise mock_db.InternalError
        self.transaction = object()

    def _end(self, method):
        # the transaction stays open if this fails
        self.slow_database.work(
            mock_db.OperationalError, mock_db.ProgrammingError)
        method()
        self.transaction = None

    def commit(self):
        self._end(super().commit)

    def rollback(self):
        self._end(super().rollback)

    def close(self):
        self.slow_database.work()
        self.transaction = None
        super().close()

    def cursor(self, name=None):
        if not self.valid:
            raise mock_db.InternalError
        return SlowCursor(self, name)


class SlowCursor(mock_db.Cursor):
    """A slow cursor."""

    def execute(self, operation):
        self.con.slow_database.work(
            mock_db.OperationalError, mock_db.ProgrammingError)
        super().execute(operation)
