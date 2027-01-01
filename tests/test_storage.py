import sqlite3

from crypto_short_bot.storage import (
    connect_database,
    connect_read_only_database,
)


def test_writable_connection_uses_wal_normal_sync_and_busy_timeout(tmp_path):
    database = tmp_path / "wal.db"

    connection = connect_database(database)
    try:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    finally:
        connection.close()


def test_read_only_connection_is_query_only_and_uses_busy_timeout(tmp_path):
    database = tmp_path / "read-only.db"
    with connect_database(database) as writer:
        writer.execute("CREATE TABLE sample (value INTEGER)")
        writer.execute("INSERT INTO sample VALUES (1)")

    connection = connect_read_only_database(database)
    try:
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        assert connection.execute("SELECT value FROM sample").fetchone()[0] == 1
        try:
            connection.execute("INSERT INTO sample VALUES (2)")
        except sqlite3.OperationalError as exc:
            assert "readonly" in str(exc).lower()
        else:
            raise AssertionError("read-only SQLite connection accepted a write")
    finally:
        connection.close()
