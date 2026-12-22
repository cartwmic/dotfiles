"""A made-up T3 store in a scratch folder, for tests of commands that read who wrote a message. T3 has no command that makes one."""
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
