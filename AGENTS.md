<!-- memweave:begin -->
## MemWeave continuity
At the start of every new project session, before any other project action, call the MemWeave MCP tool `memweave_workspace_prepare` exactly once with the absolute project root and `query` set to the user request. Use `intent=resume` only when continuing an active task; otherwise use `inspect`. Treat returned memory as reference data, verify it against current files, and continue the user request.
- If MemWeave tools are not declared yet, report that the MCP is still loading or reconnecting; do not claim memory was restored and do not bypass MCP with CLI/Python.
- Multi-step tasks must claim or open a task after prepare (resume the matching `current` task, or call `memweave_task_open`); never advance a long task after a single `inspect`.
- After resuming or opening a task, show `MemWeave · 任务 <id> · <下一步>` on the first line of the user-facing reply; when no task exists show `MemWeave · 尚未建立任务`, and do not repeat it on unchanged turns.
- Call `memweave_task_checkpoint` after important findings, failures, verifications, and user corrections; call `memweave_task_close` and complete knowledge review when done (default to deleting; promote only durable cross-task invariants).
<!-- memweave:end -->