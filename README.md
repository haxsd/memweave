# MemWeave · 织忆

> 让任务有连续性，让合作有积累。
>
> Local task continuity and reviewed project knowledge for MCP coding agents.
>
> 产品与设计导览：[docs/product-guide.html](docs/product-guide.html)

MemWeave 是已有编程 Agent 的本地连续工作层。它把任务目标、约束、失败尝试、验证结果和下一步从聊天上下文中独立出来，并把真正可复用的经验沉淀为有范围、有来源的长期知识。

- **受管客户端**：Codex / Cursor / Devin / Claude Code / Antigravity，以及任意支持 stdio MCP 的客户端通用接入。
- **核心接口**：17 个跨客户端统一的 MCP 工具，由自动化 Token 预算门禁守护。
- **存储与索引**：本机 Markdown 为权威存储，Python 标准库 `sqlite3` 的 WAL + FTS5 做派生索引，读路径免锁。
- **体量与许可**：仅 5 个运行依赖，无需模型 API Key，**MIT** 开源。

它不替代任何宿主 Agent，也不启动自己的模型。宿主负责理解、判断和写代码；MemWeave 通过一个常驻 MCP 提供可恢复的工作记忆。客户端只是适配层。

## 解决什么问题

- **长任务不跑偏**：恢复目标、验收、最新进展、已否定方案和唯一下一步，而不是重新读一遍聊天记录。
- **新会话接着做**：任务状态保存在本机 Markdown，不依赖某个聊天线程。
- **换客户端可接续**：同一项目文件夹由不同 Agent 打开时，复用同一项目、任务队列和知识。
- **完成后不重复踩坑**：知识写入默认是候选，不进入召回；审查通过或用户明确启用后才会进入后续检索与上下文。
- **闭环可观测**：`system_status.knowledge_loop` 暴露待审债务、孤立候选、来源风险与注入记录，并用白话标出「已注入，采用未观察」；`behavioral_reuse` 评估验证同类任务第二次出现时，旧经验是否真的改变了确定性决策，那不是线上采用率。
- **默认删除，不默认保留**：项目经验只收跨任务稳定、删掉会明显更容易重复犯错的规则；留下来的还必须重写成单一主题、可直接执行和检索的不变量。任务进度、版本快照、实现位置和一次性步骤都留在任务记录或代码文档里，一次审查不写任何经验是正常结果。
- **并行但不丢状态**：父任务下可以维护多个 WorkUnit，子代理共享父任务，各自更新独立记录。

## 安装：优先让 Agent 完成

MemWeave 推荐由已有 Agent 安装：Agent 可以先检查操作系统、Python、已安装的 MCP 客户端和现有配置，再选择对应路径，避免用户手工找配置文件。

> **注意**：本项目通过 GitHub Releases 与源码仓库分发，不发布到 PyPI。PyPI 上的 `memweave` 是另一个不相关的项目，不要执行 `pip install memweave`。

把仓库链接、目标项目绝对路径和正在使用的客户端交给 Agent，并让它从 [AGENT_INSTALL.md](AGENT_INSTALL.md) 开始。可以直接复制：

```text
请阅读 MemWeave 的 AGENT_INSTALL.md，先检查我的操作系统、Python 版本、已安装的 MCP 客户端和现有配置，列出安装计划；确认后再执行。不要覆盖我的自定义 MCP、Hook 或规则。完成后告诉我哪些已验证、哪些还需要我重载客户端。
```

Agent 会先做只读盘点，再运行 `scripts/bootstrap.py --dry-run`；只有确认计划后才写入配置。它负责验证 MCP 工具、Skill/Rule 和启动通道，而不是只把“配置已写入”当成安装完成。

手动步骤保留在本文的通用路径和 bootstrap 命令中，作为 Agent 不可用时的 fallback。

## 快速开始

要求 Python 3.12+。可以直接安装 GitHub Release 提供的 Wheel（无需克隆仓库），或用 pipx 从 GitHub 标签安装；开发版仍从完整源码执行下面的 bootstrap 命令。

```powershell
# 方式一：直接安装 GitHub Release 的 Wheel（无需克隆仓库）
pip install https://github.com/haxsd/memweave/releases/download/v0.4.0/memweave_mcp-0.4.0-py3-none-any.whl
memweave setup --client claude-code --root 'D:\my-project'
memweave check --client claude-code --root 'D:\my-project' --probe

# 方式二：用 pipx 从 GitHub 标签独立安装
pipx install git+https://github.com/haxsd/memweave.git@v0.4.0
```

`--client` 支持 `codex`、`cursor`、`devin`、`claude-code` 和 `antigravity`。受管安装会写入对应客户端的项目级配置与启动通道，并在 `check` 时报告还需要用户重载或手工确认的部分。Cursor 和 Codex 加 `--mcp-scope user` 可改为写入用户全局配置，一次生效于所有项目。

从源码安装（开发版或离线环境）：

```powershell
& '<Python 3.12+ 绝对路径>' scripts/bootstrap.py --client codex --root 'D:\my-project' --json
```

`scripts/bootstrap.py` 复用或创建仓库内 `.venv`，安装当前源码，执行 `setup` 和 `check --probe`；先加 `--dry-run --json` 可以只看计划。Devin 默认写项目级 `.devin/mcp_config.local.json`，不会默认改用户全局配置。

Antigravity 接入的是一个原生插件目录：默认按项目隔离安装到 `.agents/plugins/memweave/`（`plugin.json`、`mcp_config.json`、`hooks.json`、`rules/AGENTS.md`、`skills/memweave-continuity/SKILL.md`），只对已接入的项目生效并与其他项目隔离。仅在希望所有工作区共用全局插件时才显式传 `--mcp-scope user`（会安装到 `~/.gemini/config/plugins/memweave/`，把全局 MCP、Hook 与 always-on 规则应用到所有工作区；未注册项目调用 `workspace_prepare` 时会收到 `registration_required` 并静默跳过）。同理，Codex/Cursor 共享全局 MCP 时应把 `AGENTS.md`/Rule 启动块留在项目级，严禁写入全局 `~/.codex/AGENTS.md` 等全局规则文件：

```powershell
memweave setup --client antigravity --root 'D:\my-project'
memweave check --client antigravity --root 'D:\my-project' --probe
```

其他支持 stdio MCP 的客户端使用通用配置：

```powershell
& '<MemWeave 克隆>\.venv\Scripts\python.exe' -m memweave init --home "$HOME\.memweave"
& '<MemWeave 克隆>\.venv\Scripts\python.exe' -m memweave config --client generic --home "$HOME\.memweave"
```

把输出中的 `mcpServers.memweave` 合入客户端配置，并把 [接续 Skill](src/memweave/skills/memweave-continuity/SKILL.md) 复制到客户端支持的技能目录。还必须安装一条 always-on Rule、受管 `AGENTS.md`/`CLAUDE.md` 块或等价首轮指令，要求首个项目动作调用 `workspace_prepare`；只连接 MCP 不算完整接入。Codex 与 Claude Code 由 `setup --client codex|claude-code` 自动维护受管块。

## 导出与迁移

权威记录都在记忆库的 Markdown 里。需要离线备份或换机时，使用内置导出：

```powershell
& '<MemWeave 克隆>\.venv\Scripts\python.exe' -m memweave export --home "$HOME\.memweave" --output "$HOME\memweave-export.zip"
```

ZIP 只包含规范 Markdown 与 `manifest.json`（记录路径、ID、类型、SHA256），不包含派生 SQLite 索引、锁、日志或备份目录。默认拒绝覆盖已有文件，确认后加 `--force`。

换机或恢复时用配对的导入命令。它先校验清单、每条记录的 SHA256 和记录自身身份，全部通过才写盘：

```powershell
# 先看计划，不创建、不加锁、不写任何文件
& '<MemWeave 克隆>\.venv\Scripts\python.exe' -m memweave import --home "$HOME\.memweave" --input "$HOME\memweave-export.zip" --dry-run

# 确认后导入；目标已有不同内容时默认整体失败，不做部分写入
& '<MemWeave 克隆>\.venv\Scripts\python.exe' -m memweave import --home "$HOME\.memweave" --input "$HOME\memweave-export.zip"
```

`--strategy` 决定同路径已有不同内容时的行为：`fail`（默认，一条都不写）、`skip`（保留本地记录）或 `overwrite`（用备份替换）。内容完全相同的记录计为 `unchanged`，重复导入是幂等的；导入成功后自动重建派生搜索索引，`--no-rebuild` 可跳过。

## 它如何工作

MemWeave 只有两层产品语义：任务工作记忆（目标、验收、检查点、失败、验证、下一步和并行 WorkUnit），以及长期知识（按项目或用户明确偏好划分范围，带来源、状态和修订历史）。默认上下文中会注入 active 项目经验、用户偏好和有界知识索引；候选与退役知识不进入默认召回。数据以本机 Markdown 为权威记录，默认保存在 `~/.memweave`（Windows 为 `%USERPROFILE%\.memweave`），不需要额外的模型 API Key。只连接 MCP 不等于完整可用。

文件夹身份、worktree、三层接入契约、会话工作循环和架构边界，见 [产品与设计导览](docs/product-guide.html)。

## 项目状态

`0.4.0` 已在 [GitHub Releases](https://github.com/haxsd/memweave/releases) 发布，支持直接安装 Release Wheel 或从本仓库源码接入。本版本的核心变化：

- 用原生 `sqlite3` WAL + FTS5 替换 6.4 万行 vendored 依赖，运行依赖从 19 个缩减至 5 个。
- `Vault` 读路径免锁化并加入 Windows 并发读写重试；单文件服务层拆分为无环多模块。
- 默认 MCP 工具面精简至 17 个，并新增 Token 预算回归门禁。
- 新增 Claude Code 受管接入与 `memweave export/import` 规范备份恢复闭环。
- CI 在每次 push 和 pull request 上运行 Linux 与 Windows 双平台 ruff 静态检查及完整 unittest。

## 文档

- [Agent 安装入口](AGENT_INSTALL.md)：把仓库交给已有 Agent 完成环境检查与接入。
- [产品与设计导览](docs/product-guide.html)：单文件静态页，按 8 个章节讲产品逻辑、任务/知识模型和客户端运行方式。

## 许可证与来源

MemWeave 以 MIT 许可证开源。检索索引完全使用 Python 标准库 `sqlite3` 的 WAL 与 FTS5 能力实现，不包含此前 vendored 的 Basic Memory 源码；planning-with-files 仍为行为与 Skill 级改编。固定上游提交、修改范围和许可证见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
