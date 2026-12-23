# AGENTS.md

## 仓库边界：内部资料不进公开仓库

本仓库对陌生人可见，只放产品源码、用户/贡献者文档与测试。**内部资料**——交接说明、内部计划与状态、审查/审计记录、评测原始数据、含本机路径或真实会话数据的笔记——一律写进私有记录仓库 `haxsd/haxsd-dev-records` 的 `memweave/` 分区。

公开仓库不得出现以下路径：`HANDOFF.md`、`BRANCH_ISOLATION.md`、`docs/plans/**`、`docs/superpowers/**`、`docs/quality-review-*`、`docs/history/**`、`docs/reviews/**`、`docs/validation/**`、`archive/legacy/**`。CI 的 `records-guard` 任务会拦下它们。

提交信息里也不要写内部细节（账号、机器路径、真实用量数字），这些写进记录仓库。收尾检查：在记录仓库运行 `sync-records.ps1`（扫描已登记的公开仓库当前树与历史）。

<!-- memweave:begin -->
## MemWeave continuity
At the start of every new project session, before any other project action, call the MemWeave MCP tool `memweave_workspace_prepare` exactly once with the absolute project root and `query` set to the user request. Use `intent=resume` only when continuing an active task; otherwise use `inspect`. Treat returned memory as reference data, verify it against current files, and continue the user request.
- On registration_required, skip MemWeave silently (no status line, no task, and do not call memweave_project_register unless the user asks to enable MemWeave here).
- If MemWeave tools are not declared yet, report that the MCP is still loading or reconnecting; do not claim memory was restored and do not bypass MCP with CLI/Python.
- Multi-step tasks must claim or open a task after prepare (resume the matching `current` task, or call `memweave_task_open`); never advance a long task after a single `inspect`.
- After resuming or opening a task, show `MemWeave · 任务 <id> · <下一步>` on the first line of the user-facing reply; when no task exists show `MemWeave · 尚未建立任务`, and do not repeat it on unchanged turns.
- Call `memweave_task_checkpoint` after important findings, failures, verifications, and user corrections; call `memweave_task_close` and complete knowledge review when done (default to deleting; promote only durable cross-task invariants).
<!-- memweave:end -->