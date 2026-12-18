"""Stress test for the DB driver: many concurrent tasks mixing write
transactions, savepoint stacks (with rollbacks) and readers on one connection.

Exercises the transaction-slot locking that replaced the poll-a-field wait loops
in phase 3 of the gevent removal migration (docs/designs/gevent_to_asyncio.md),
running on real preemptive threads since the phase-6 flip.
"""
import subprocess  # noqa: S404  # a regression freezes the whole interpreter
import sys
import time

import pytest

from rotkehlchen.concurrency import Task, spawn, wait
from rotkehlchen.db.drivers.sqlite import DBConnection, DBConnectionType

WORKERS = 5
ITERATIONS = 20

# Runs a long statement on the shared user connection while another thread opens
# transactions and garbage collections pause all the threads.
LONG_STATEMENT_SCRIPT = """
import gc
import sys
import threading
import time

from rotkehlchen.db.drivers.sqlite import DBConnection, DBConnectionType
from rotkehlchen.logging import TRACE, add_logging_level

add_logging_level('TRACE', TRACE)
conn = DBConnection(
    path=':memory:',
    connection_type=DBConnectionType.USER,
    sql_vm_instructions_cb=10000,
)
with conn.write_ctx() as cursor:
    cursor.execute('CREATE TABLE t(id INTEGER PRIMARY KEY)')

started, finished = threading.Event(), threading.Event()
errors = []
writes_during_statement = 0
threading.excepthook = lambda args: errors.append(repr(args.exc_value))


def run_long_statement():
    try:
        with conn.read_ctx() as cursor:
            started.set()
            cursor.execute(
                'WITH RECURSIVE c(x) AS '
                '(SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 2000000) '
                'SELECT COUNT(*) FROM c',
            ).fetchone()
    finally:  # also stops the writer when the statement fails
        started.set()
        finished.set()


def write():
    global writes_during_statement
    started.wait()
    while True:
        last_write = finished.is_set()
        with getattr(conn, sys.argv[1])() as cursor:
            cursor.execute('INSERT INTO t DEFAULT VALUES')
        if last_write:
            return
        writes_during_statement += 1


threads = [threading.Thread(target=target, daemon=True) for target in (run_long_statement, write)]
for thread in threads:
    thread.start()
while any(thread.is_alive() for thread in threads):
    gc.collect()
    time.sleep(0.01)  # let the long statement make progress between pauses
if errors:
    sys.exit(f'a thread failed: {errors}')
if writes_during_statement == 0:
    sys.exit('no transaction was opened while the long statement ran')
print('finished')
"""


@pytest.fixture(name='conn')
def fixture_conn():
    conn = DBConnection(
        path=':memory:',
        connection_type=DBConnectionType.GLOBAL,
        sql_vm_instructions_cb=100,
    )
    with conn.write_ctx() as cursor:
        cursor.execute('CREATE TABLE t(id INTEGER PRIMARY KEY AUTOINCREMENT, worker INTEGER)')
    yield conn
    conn.close()


def test_concurrent_writers_savepoints_and_readers(conn: DBConnection):
    """Soak the transaction slot: writers, savepoint stacks with partial rollbacks
    and readers all interleave and the connection state stays consistent"""
    def writer(worker: int) -> None:
        for _ in range(ITERATIONS):
            with conn.write_ctx() as cursor:
                cursor.execute('INSERT INTO t(worker) VALUES (?)', (worker,))
            time.sleep(0)  # yield so tasks interleave

    def savepointer(worker: int) -> None:
        for i in range(ITERATIONS):
            try:
                with conn.savepoint_ctx() as cursor:
                    cursor.execute('INSERT INTO t(worker) VALUES (?)', (worker,))
                    with conn.savepoint_ctx() as nested_cursor:  # nested savepoint
                        nested_cursor.execute('INSERT INTO t(worker) VALUES (?)', (worker,))
                        if i % 3 == 0:  # roll back BOTH inserts every third iteration
                            raise ValueError('rollback the whole stack')
            except ValueError:
                pass
            time.sleep(0)

    def mixer(worker: int) -> None:
        """A savepoint with a write_ctx nested inside it, like upgrade/import code does"""
        for _ in range(ITERATIONS):
            with conn.savepoint_ctx() as cursor:
                cursor.execute('INSERT INTO t(worker) VALUES (?)', (worker,))
                with conn.write_ctx() as write_cursor:  # becomes a savepoint internally
                    write_cursor.execute('INSERT INTO t(worker) VALUES (?)', (worker,))
            time.sleep(0)

    def reader() -> None:
        for _ in range(ITERATIONS):
            with conn.read_ctx() as cursor:
                count = cursor.execute('SELECT COUNT(*) FROM t').fetchone()[0]
                assert count >= 0
            time.sleep(0)

    tasks: list[Task] = []
    for worker in range(WORKERS):
        tasks.extend((
            spawn(writer, worker),
            spawn(savepointer, WORKERS + worker),
            spawn(mixer, 2 * WORKERS + worker),
            spawn(reader),
        ))
    wait(tasks)
    assert [task.exception for task in tasks] == [None] * len(tasks)

    # every worker's committed rows must all be there:
    # writers commit ITERATIONS rows; savepointers commit 2 rows per iteration
    # except every third which rolls back both; mixers commit 2 rows per iteration
    rolled_back = len(range(0, ITERATIONS, 3))
    expected_savepointer_rows = 2 * (ITERATIONS - rolled_back)
    with conn.read_ctx() as cursor:
        rows = dict(cursor.execute('SELECT worker, COUNT(*) FROM t GROUP BY worker'))
    for worker in range(WORKERS):
        assert rows[worker] == ITERATIONS
        assert rows[WORKERS + worker] == expected_savepointer_rows
        assert rows[2 * WORKERS + worker] == 2 * ITERATIONS

    # and the connection's transaction slot must be fully released
    assert len(conn.savepoints) == 0
    assert conn.savepoint_task_ident is None
    assert conn.write_task_ident is None
    assert conn.transaction_lock.locked() is False
    assert conn._conn.in_transaction is False


@pytest.mark.parametrize('context', ['write_ctx', 'savepoint_ctx'])
def test_transaction_during_long_statement_does_not_deadlock(context: str) -> None:
    """Regression test for the whole backend freezing while a DB backup was made.

    Opening a transaction read in_transaction while another thread ran a statement. See
    DBConnection._in_transaction for why that blocked every thread.
    """
    result = subprocess.run(  # noqa: S603  # runs our own script
        [sys.executable, '-c', LONG_STATEMENT_SCRIPT, context],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert result.stdout.strip() == 'finished'
