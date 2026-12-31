"""The rows that tell the watchdog about a Google chat T3's record does not name. The pace check's test compares what it writes with them; the watchdog's test sends them on."""
_ROW = {"workflow": "caller-limits", "action": "read-t3-record", "outcome": "record-read-failed"}
UNKNOWN = {**_ROW, "detail": "T3's record does not name a Google chat", "stopped": False, "conversation": "nobody"}
STOPPED = {**_ROW, "detail": "T3's record does not name a Google chat while Google is stopped", "stopped": True, "conversation": "nobody"}
