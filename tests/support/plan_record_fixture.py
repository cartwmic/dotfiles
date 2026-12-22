"""A made-up T3 store, plan page and plan record, for the tests of plan-record and decision-open. All text and ids are made up."""
import json
import sqlite3

WINDOW = {"since": "2030-01-01T09:00:00Z", "until": "2030-01-02T11:00:00Z"}
TURNS = (   # (thread, time, author, text)
    ("thread-1", "2030-01-01T08:59:59.000Z", "user", "Before the window"),
    ("thread-1", "2030-01-01T10:00:00.000Z", "user", "Please move the export first"),
    ("thread-1", "2030-01-01T10:01:00.000Z", "agent", "Builder report: the export moved"),
    ("thread-1", "2030-01-01T10:02:00.500Z", "user", "Also colour the dashboard"),
    ("thread-2", "2030-01-02T10:00:00.000Z", "user", "thanks"),
)
MOVE, COLOUR, THANKS = "thread-1@2030-01-01T10:00:00.000Z", "thread-1@2030-01-01T10:02:00.500Z", "thread-2@2030-01-02T10:00:00.000Z"
SUMMARY = ("Plan record: 3 owner messages from 2 threads, 2030-01-01 09:00 to 2030-01-02 11:00 UTC: 1 in the plan, 1 left out, 1 with no ask. "
           "Deletes 1, leaves out 1.")
PAGE = """<html><head><title>only in the title</title><style>.only-in-the-style {}</style></head><body><!-- only in a comment -->
<h1>Plan</h1><p title="only in an attribute > here">Move the export.</p><ul><li>The old <code>export</code>
 job &amp; its timer</li><li>Colours on the dashboard</li></ul><script>only in the script</script></body></html>"""


def store(home, turns=TURNS):
    """A T3 home whose store holds the turns. Pass it as T3CODE_HOME."""
    (home / "userdata").mkdir(parents=True)
    db = sqlite3.connect(home / "userdata" / "statev2.sqlite")
    db.execute("create table orchestration_v2_projection_messages (message_id, thread_id, role, created_at, payload_json)")
    db.executemany("insert into orchestration_v2_projection_messages values (?, ?, 'user', ?, ?)",
                   [(f"m{n}", thread, at, json.dumps({"createdBy": by, "text": text})) for n, (thread, at, by, text) in enumerate(turns)])
    db.commit()
    db.close()
    return home


def record(folder, page=PAGE, name="plan.html", **changes):
    """The path of a complete record next to its plan page. A change replaces a key; a change to None removes it."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(page, encoding="utf-8")
    whole = {"plan": name, "threads": ["thread-1", "thread-2"], **WINDOW, "deletes": ["The old export job & its timer"], "leaves_out": ["Colours on the dashboard"],
             "messages": {MOVE: "in: the first line", COLOUR: "out: Colours on the dashboard", THANKS: "no ask: a thank you"}, **changes}
    path = folder / "record.json"
    path.write_text(json.dumps({k: v for k, v in whole.items() if v is not None}), encoding="utf-8")
    return path
