"""Hourly chat turns and estimated Claude cost from the local session records."""
import json
import re
from collections import defaultdict
from pathlib import Path


def rates(usage):
    return (5 * usage['input_tokens'] + .5 * usage.get('cache_read_input_tokens', 0)
            + 10 * usage.get('cache_creation_input_tokens', 0) + 25 * usage['output_tokens']) / 1e6


def usage(db, target, start, end):
    turns = defaultdict(set)
    costs = defaultdict(float)
    sessions = defaultdict(set)
    for at, run, session in db.execute("""
        SELECT r.requested_at,m.run_id,json_extract(p.payload_json,'$.nativeThreadRef.nativeId')
        FROM orchestration_v2_projection_messages m
        JOIN orchestration_v2_projection_runs r ON r.run_id=m.run_id
        LEFT JOIN orchestration_v2_projection_provider_threads p ON p.provider_thread_id=r.provider_thread_id
        WHERE m.thread_id=? AND m.role='user' AND m.created_at>=? AND m.created_at<?""", (target, start, end)):
        if not start <= at < end:
            continue
        hour = at[:13]
        turns[hour].add(run)
        sessions[session].add(hour)
    missing = set()
    seen = set()
    for session, hours in sessions.items():
        files = list((Path.home()/'.claude/projects').glob('*/'+session+'.jsonl')) if re.fullmatch('[a-f0-9-]+', session or '') else []
        if len(files) != 1:
            missing.update(hours)
            continue
        with files[0].open() as stream:
            for line in stream:
                if '"assistant"' not in line or '"usage"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                at = row.get('timestamp','')
                if row.get('type') != 'assistant' or not start <= at < end or row.get('isSidechain'):
                    continue
                message = row['message']
                if not message.get('usage') or message['id'] in seen:
                    continue
                seen.add(message['id'])
                costs[at[:13]] += rates(message['usage'])
    for hour in sorted(turns.keys() | costs.keys()):
        cost = None if hour in missing or hour not in costs else round(costs[hour], 4)
        yield dict(hour=hour, turns=len(turns[hour]), estimated_usd=cost)
