"""Programmed DB-API cursors: unexpected calls fail, no SQL is evaluated."""

import re
from dataclasses import dataclass, field


@dataclass
class Reply:
    pattern: str
    rows: list = field(default_factory=list)
    names: tuple | None = None
    error: BaseException | None = None


class ProgrammingError(Exception):
    """Fake counterpart of a driver's error for operations on closed cursors."""


class Row:
    """Iterable, non-tuple row similar to rows returned by DB-API drivers."""

    def __init__(self, *values):
        self.values = values

    def __iter__(self):
        return iter(self.values)


class Connection:
    def __init__(self, *replies, autocommit=True):
        self.replies = list(replies)
        self.calls = []
        self.events = []
        self.cursors = []
        self.closed = False
        self.autocommit = autocommit

    def cursor(self):
        cursor = Cursor(self)
        self.cursors.append(cursor)
        self.events.append(("cursor", cursor))
        return cursor

    def close(self):
        self.events.append(("connection.close",))
        self.closed = True

    def assert_done(self, expected, *, returned=()):
        assert self.calls == expected
        assert not self.replies, self.replies
        assert not self.closed
        assert all(cursor in self.cursors for cursor in returned)
        assert all(cursor.closed or cursor in returned for cursor in self.cursors)
        assert all(cursor.close_calls <= 1 for cursor in self.cursors)


class Cursor:
    def __init__(self, connection):
        self.connection = connection
        self.closed = False
        self.description = None
        self.rows = []
        self.fetchmany_calls = []
        self.fetchmany_error = None
        self.fetchmany_extra_rows = 0
        self.close_calls = 0
        self.close_error = None

    def execute(self, sql, params=None):
        assert not self.closed
        call = ("execute", sql, params)
        self.connection.calls.append(call)
        self.connection.events.append((*call, self))
        assert self.connection.replies, f"Unexpected execute: {sql}"
        reply = self.connection.replies.pop(0)
        assert re.fullmatch(reply.pattern, sql, flags=re.DOTALL), (reply.pattern, sql)
        if reply.error is not None:
            raise reply.error
        self.rows = list(reply.rows)
        self.description = (
            None
            if reply.names is None
            else [(name, None, None, None, None, None, None) for name in reply.names]
        )
        return self

    def fetchall(self):
        assert not self.closed
        self.connection.events.append(("fetchall", self))
        rows, self.rows = self.rows, []
        return rows

    def fetchone(self):
        assert not self.closed
        self.connection.events.append(("fetchone", self))
        if not self.rows:
            return None
        return self.rows.pop(0)

    def fetchmany(self, limit):
        assert not self.closed
        self.fetchmany_calls.append(limit)
        self.connection.events.append(("fetchmany", limit, self))
        if self.fetchmany_error is not None:
            raise self.fetchmany_error
        count = limit + self.fetchmany_extra_rows
        rows, self.rows = self.rows[:count], self.rows[count:]
        return rows

    def close(self):
        self.close_calls += 1
        self.connection.events.append(("close", self))
        if self.closed:
            raise ProgrammingError("Attempt to close an already closed cursor")
        self.closed = True
        if self.close_error is not None:
            raise self.close_error
