## Memory: `hindsight` MCP server

You have a long-term memory shared by every agent harness the user runs (Claude Code, Codex, Pi, Gemini, Cursor). The `hindsight` MCP server holds it. The bank follows the chezmoi profile, so the tools take no `bank_id`. Only Pi recalls and retains for you: if you see a `<hindsight_memories>` block, use it and do not recall the same ground again. Everywhere else you call the tools yourself.

- `recall` searches stored memories. `reflect` synthesizes one answer over many of them ("what did we decide about X", design trade-offs). `retain` stores a fact; it is written asynchronously, so the fact is not searchable at once. `sync_retain` blocks; use it only to read a fact back in the same turn.

**When to recall:** when the request leans on something an earlier session may have settled: a decision, a convention, a preference, "continue with X", "like we did for Y". Why: so you do not reopen what the user already decided. Skip it for a self-contained task, and when a `<hindsight_memories>` block already covers the ground.

**When to retain:** when the user makes a decision, you find the cause of a defect, you learn something non-obvious, or the user writes `#remember`. Why: nothing else carries it to the next session. `#skip` anywhere in a message means retain nothing from that turn, and it beats `#remember`.

**Tags:** every `retain` carries `project:<name>` when the work belongs to a repo or project, so a later recall can scope to it. Keep tags short and lowercase. Add no `memory_type:` or `harness:` tag. Keep commit SHAs, versions, paths and hostnames exactly as written, and say when a fact replaces an older one.

**Never store secrets:** no passwords, tokens, keys or credentials. If one matters, record that it exists and where it lives, never its value.

Fuller notes (trigger phrases, what not to retain, style) are in the `hindsight-memory` skill, which carries this text plus those notes. If you cannot load skills, the rules above are enough.
