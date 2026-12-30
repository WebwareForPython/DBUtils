"""Mock object for a DB-API 2 module that stores rows.

Contrary to the simple mock object, this one behaves like a real database in
two respects.  The rows are only stored when the transaction is committed, and
the error for closed connections is a ProgrammingError, as with sqlite3, which
does not belong to the errors that trigger the failover mechanism.
"""


class Error(Exception):
    pass


class DatabaseError(Error):
    pass


class OperationalError(DatabaseError):
    pass


class InterfaceError(Error):
    pass


class InternalError(DatabaseError):
    pass


class ProgrammingError(DatabaseError):
    pass


class IntegrityError(DatabaseError):
    pass


class Database:
    """A database that can also be passed as DB-API 2 module."""

    threadsafety = 2

    Error = Error
    DatabaseError = DatabaseError
    OperationalError = OperationalError
    InterfaceError = InterfaceError
    InternalError = InternalError
    ProgrammingError = ProgrammingError
    IntegrityError = IntegrityError

    def __init__(self):
        self.rows = []
        self.available = True
        self.on_connect = None  # function called for the next connection only

    def connect(self):
        on_connect, self.on_connect = self.on_connect, None
        if on_connect:
            on_connect()
        if not self.available:
            raise OperationalError
        return Connection(self)


class Connection:

    def __init__(self, database):
        self.database = database
        self.pending = []
        self.closed = False
        self.failing = ()  # operations that fail on this connection

    def check(self):
        if self.closed:
            raise ProgrammingError("Connection is closed")

    def commit(self):
        self.check()
        self.database.rows.extend(self.pending)
        self.pending = []

    def rollback(self):
        self.check()
        self.pending = []

    def close(self):
        self.closed = True
        self.pending = []

    def cursor(self):
        self.check()
        return Cursor(self)


class Cursor:

    def __init__(self, con):
        self.con = con

    def execute(self, operation, row=None):
        self.con.check()
        if operation in self.con.failing:
            raise OperationalError
        if operation == 'insert':
            self.con.pending.append(row)
        elif operation != 'select':
            raise OperationalError

    def close(self):
        pass
