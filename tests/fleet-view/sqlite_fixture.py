"""SQLite projections shared by the fleet and digest journeys."""
import functools
import json
import sqlite3


def make_db(path):
    """A new database for one test, copied from the prepared empty one."""
    con = sqlite3.connect(str(path))
    _empty_db().backup(con)
    return con


@functools.cache
def _empty_db():
    """Recorded-shape read-only views over one fixture table, built once in memory."""
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE fixture_rows (kind TEXT, data TEXT);
        CREATE VIEW projection_projects AS
            SELECT data->>'$.project_id' project_id,
                   data->>'$.workspace_root' workspace_root,
                   data->>'$.title' title,
                   data->>'$.deleted_at' deleted_at
            FROM fixture_rows WHERE kind = 'project';
        CREATE VIEW orchestration_v2_projection_threads AS
            SELECT data->>'$.thread_id' thread_id,
                   data->>'$.project_id' project_id,
                   data->>'$.title' title,
                   data->>'$.provider_instance_id' provider_instance_id,
                   data->>'$.created_at' created_at,
                   data->>'$.updated_at' updated_at,
                   data->>'$.archived_at' archived_at,
                   data->>'$.deleted_at' deleted_at,
                   data->>'$.payload_json' payload_json
            FROM fixture_rows WHERE kind = 'thread';
        CREATE VIEW orchestration_v2_projection_runs AS
            SELECT data->>'$.run_id' run_id,
                   data->>'$.thread_id' thread_id,
                   data->>'$.requested_at' requested_at,
                   data->>'$.payload_json' payload_json,
                   CAST(data->>'$.ordinal' AS INTEGER) ordinal,
                   data->>'$.status' status
            FROM fixture_rows WHERE kind = 'run';
        CREATE VIEW orchestration_v2_projection_turn_items AS
            SELECT data->>'$.thread_id' thread_id, data->>'$.run_id' run_id, data->>'$.type' type,
                   data->>'$.status' status, data->>'$.payload_json' payload_json
            FROM fixture_rows WHERE kind = 'turn_item';
        CREATE VIEW orchestration_v2_projection_subagents AS
            SELECT data->>'$.thread_id' thread_id, data->>'$.child_thread_id' child_thread_id, data->>'$.origin' origin,
                   data->>'$.status' status, data->>'$.updated_at' updated_at, data->>'$.payload_json' payload_json
            FROM fixture_rows WHERE kind = 'helper';
        CREATE VIEW orchestration_v2_projection_messages AS
            SELECT data->>'$.message_id' message_id,
                   data->>'$.thread_id' thread_id,
                   data->>'$.run_id' run_id,
                   data->>'$.role' role,
                   data->>'$.created_at' created_at,
                   data->>'$.payload_json' payload_json
            FROM fixture_rows WHERE kind = 'message';
        CREATE VIEW orchestration_v2_projection_provider_threads AS
            SELECT data->>'$.provider_thread_id' provider_thread_id,
                   data->>'$.thread_id' thread_id,
                   data->>'$.driver' driver,
                   data->>'$.provider_instance_id' provider_instance_id,
                   data->>'$.updated_at' updated_at,
                   data->>'$.payload_json' payload_json
            FROM fixture_rows WHERE kind = 'provider_thread';
        CREATE VIEW workflow_steps AS
            SELECT data->>'$.run_id' run_id, data->>'$.kind' kind, data->>'$.name' name,
                   data->>'$.status' status, data->>'$.detail' detail,
                   data->>'$.thread_id' thread_id, data->>'$.started_at' started_at,
                   data->>'$.ended_at' ended_at
            FROM fixture_rows WHERE kind = 'workflow_step';
        CREATE VIEW workflow_runs AS
            SELECT data->>'$.run_id' run_id,
                   data->>'$.workflow' workflow,
                   data->>'$.title' title,
                   data->>'$.status' status,
                   data->>'$.detail' detail,
                   data->>'$.input_json' input_json,
                   data->>'$.result_json' result_json,
                   data->>'$.started_at' started_at,
                   data->>'$.ended_at' ended_at
            FROM fixture_rows WHERE kind = 'workflow_run';
        CREATE VIEW workflow_waits AS
            SELECT data->>'$.run_id' run_id,
                   data->>'$.name' name,
                   data->>'$.workflow' workflow,
                   data->>'$.request_json' request_json,
                   data->>'$.opened_at' opened_at,
                   data->>'$.signalled_at' signalled_at
            FROM fixture_rows WHERE kind = 'workflow_wait';
    """)
    for proj in (
        {"project_id": "p-hq", "workspace_root": "/home/u/.local/share/coordinator-workspace", "title": "personal hq", "deleted_at": None},
        {"project_id": "p-dot", "workspace_root": "/home/u/.local/share/chezmoi", "title": "chezmoi", "deleted_at": None},
    ):
        con.execute("INSERT INTO fixture_rows VALUES ('project', ?)", (json.dumps(proj),))
    con.commit()
    return con


def add_thread(con, tid, project_id, title, prov, updated_at, *, created_by="agent", parent=None, settled_at=None, prs=(), msg=None, run_status="completed",
               created_at=None, role="assistant", **payload_fields):
    payload = {
        "createdBy": created_by,
        "lineage": {"parentThreadId": parent, "relationshipToParent": "subagent" if parent else None, "rootThreadId": parent or tid},
        "settledAt": settled_at,
        "pullRequests": list(prs),
        **payload_fields,
    }
    con.execute(
        "INSERT INTO fixture_rows VALUES ('thread', ?)",
        (json.dumps({
            "thread_id": tid, "project_id": project_id, "title": title, "provider_instance_id": prov,
            "created_at": created_at or updated_at, "updated_at": updated_at, "archived_at": None, "deleted_at": None,
            "payload_json": json.dumps(payload),
        }),),
    )
    con.execute(
        "INSERT INTO fixture_rows VALUES ('run', ?)",
        (json.dumps({"run_id": "run-" + tid, "thread_id": tid, "ordinal": 1, "requested_at": created_at or updated_at, "status": run_status}),),
    )
    if msg is not None:
        con.execute(
            "INSERT INTO fixture_rows VALUES ('message', ?)",
            (json.dumps({"message_id": "msg-" + tid, "thread_id": tid, "run_id": "run-" + tid, "role": role, "created_at": updated_at, "payload_json": json.dumps({"text": msg, "runId": "run-" + tid})}),),
        )


def add_message(con, tid, message_id, role, created_at, text, created_by="agent", **metadata):
    con.execute("INSERT INTO fixture_rows VALUES ('message', ?)", (json.dumps({
        "message_id": message_id, "thread_id": tid, "role": role, "created_at": created_at,
        "payload_json": json.dumps({"text": text, "createdBy": created_by, **metadata}),
    }),))


def add_provider_thread(con, tid, native_id, driver="codex", instance_id="codex", updated_at="1", status="idle"):
    ref = {"driver": driver, "nativeId": native_id, "strength": "strong"} if native_id is not None else None
    payload = {"driver": driver, "providerInstanceId": instance_id, "appThreadId": tid, "status": status, "nativeThreadRef": ref}
    key = "provider-thread:" + (native_id or tid)
    con.execute("DELETE FROM fixture_rows WHERE kind = 'provider_thread' AND data->>'$.provider_thread_id' = ?", (key,))
    con.execute("INSERT INTO fixture_rows VALUES ('provider_thread', ?)", (json.dumps({
        "provider_thread_id": key, "thread_id": tid, "driver": driver,
        "provider_instance_id": instance_id, "updated_at": updated_at, "payload_json": json.dumps(payload),
    }),))


def set_payload(con, tid, raw):
    """Replace a thread's stored payload with exactly this text, such as one that does not decode."""
    con.execute("UPDATE fixture_rows SET data = json_set(data, '$.payload_json', ?) WHERE kind = 'thread' AND data->>'$.thread_id' = ?", (raw, tid))


def pr_obj(repo, number, state="open", url=None):
    return {
        "host": "github.com",
        "repository": repo,
        "number": number,
        "url": url or f"https://github.com/{repo}/pull/{number}",
        "snapshot": {"state": state, "title": f"PR {number}"},
    }


def add_workflow(con, rid, workflow, title, status, started_at, *, detail=None, asked=None, result=None, ended_at=None):
    con.execute("INSERT INTO fixture_rows VALUES ('workflow_run', ?)", (json.dumps({
        "run_id": rid, "workflow": workflow, "title": title, "status": status,
        "detail": detail, "input_json": json.dumps(asked or {}), "result_json": json.dumps(result) if result is not None else None,
        "started_at": started_at, "ended_at": ended_at,
    }),))


def add_wait(con, runId, name, askedAt, request):
    con.execute("INSERT INTO fixture_rows VALUES ('workflow_wait', ?)", (json.dumps({
        "run_id": runId, "name": name, "workflow": request.get("kind", "change"),
        "request_json": json.dumps(request), "opened_at": askedAt, "signalled_at": None,
    }),))
