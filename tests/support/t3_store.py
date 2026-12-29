"""A made-up T3 store in a scratch folder, for tests of commands that read who wrote a message. T3 has no command that makes one."""
from contextlib import closing, contextmanager
import json
import sqlite3


def make(home, rows, columns="message_id, thread_id, role, created_at, payload_json", table="orchestration_v2_projection_messages"):
    """`home`, whose store now holds the user turns `rows`: (thread, time, author, text). Pass it as the T3 home."""
    (home / "userdata").mkdir(parents=True)
    db = sqlite3.connect(home / "userdata" / "statev2.sqlite")
    db.execute(f"create table {table} ({columns})")
    for n, (thread, at, by, text) in enumerate(rows):
        if "payload_json" in columns:
            db.execute(f"insert into {table} values (?, ?, 'user', ?, ?)", (f"m{n}", thread, at, json.dumps({"createdBy": by, "text": text})))
        else:
            db.execute(f"insert into {table} values (?, ?, 'user', ?)", (f"m{n}", thread, at))
    db.commit()
    db.close()
    return home


def add(home, table, **row):
    """Adds one row to `table` of the made-up store in `home`; its columns are the row's keys. The first row makes the store and the table."""
    (home / "userdata").mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(home / "userdata" / "statev2.sqlite")
    db.execute(f"create table if not exists {table} ({', '.join(row)})")
    db.execute(f"insert into {table} ({', '.join(row)}) values ({', '.join('?' * len(row))})", tuple(row.values()))
    db.commit()
    db.close()


def message_run_index(home):
    with sqlite3.connect(home / "userdata" / "statev2.sqlite") as db:
        db.execute("CREATE INDEX orchestration_v2_projection_messages_run_idx ON orchestration_v2_projection_messages(run_id)")
    db.close()


def finish_workflow(home, run_id):
    """Finish one previously added run in the scratch store."""
    with sqlite3.connect(home / "userdata" / "statev2.sqlite") as db:
        changed = db.execute("UPDATE workflow_runs SET status='completed' WHERE run_id=?", (run_id,))
        if changed.rowcount != 1:
            raise ValueError("Expected one fixture workflow run")


def add_column(home, table, column, copy_from=None):
    """Add a column to a scratch table, optionally copying existing values."""
    with sqlite3.connect(home / "userdata" / "statev2.sqlite") as db:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
        if copy_from:
            db.execute(f"UPDATE {table} SET {column} = {copy_from}")


def update(home, table, key_col, key_val, **fields):
    """Update one row of a scratch table by key column."""
    sets = ", ".join(f"{col} = ?" for col in fields)
    with sqlite3.connect(home / "userdata" / "statev2.sqlite") as db:
        changed = db.execute(f"UPDATE {table} SET {sets} WHERE {key_col} = ?", (*fields.values(), key_val))
        if changed.rowcount != 1:
            raise ValueError(f"Expected one fixture row in {table}")


@contextmanager
def wal_writer(home, table, **row):
    """Hold an open WAL-mode writer connection with one uncheckpointed row committed in `table`."""
    (home / "userdata").mkdir(parents=True, exist_ok=True)
    writer = sqlite3.connect(home / "userdata" / "statev2.sqlite")
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(f"create table if not exists {table} ({', '.join(row)})")
        writer.execute(f"insert into {table} ({', '.join(row)}) values ({', '.join('?' * len(row))})", tuple(row.values()))
        writer.commit()
        yield writer
    finally:
        writer.close()


def repeat_run(home, run_id, copies):
    with closing(sqlite3.connect(home / "userdata" / "statev2.sqlite")) as db, db:
        db.executemany(
            "insert into orchestration_v2_projection_runs "
            "select ?, thread_id, provider_instance_id, requested_at, completed_at, status, payload_json "
            "from orchestration_v2_projection_runs where rowid = (select rowid from orchestration_v2_projection_runs where run_id = ? limit 1)",
            ((f"{run_id}-{i}", run_id) for i in range(copies)),
        )
