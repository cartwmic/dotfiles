# plane-order: the priority in Plane orders the agent jobs

The priority field in Plane is the only order. Urgent goes first, then High, Medium, Low, and jobs without a priority last. `lead-next` starts new jobs in this order. `pace-check` uses it to decide which chats wait when a plan is over its pace.

`plane-order run` starts every minute (`plane-order.timer`). It asks Plane when anything changed last. Only after a change, and at least every ten minutes, it reads the whole board and writes `~/.local/state/pace-check/ranks.json`, the file `pace-check` reads. Nobody writes ranks by hand: the next run would replace them.

- A chat with several jobs takes the highest priority among them. When one of its jobs moves, it gets one message with the new order.
- An open lead without a job goes last.
- The label `May pass the pace` marks a job the owner let past the pace. It counts until the job is done. `lead-next --start ... --top` does the same for the first minute of a new job.
- Priority changes the order only. A running turn is never cut off.
- When Plane cannot be read, the last order stays in force. The Coordinator is told once after 30 minutes. The 30 minutes cost nothing in between, because the order holds.

Commands: `plane-order show` prints the order and when Plane was last read.

Undo: `plane-order off`. The last order stays in force and `pace-check mark` gives ranks by hand again. `plane-order on` goes back.

Log: one JSON line per run in `~/.local/state/plane-order/log.jsonl`, with the jobs that moved and why a run failed.
