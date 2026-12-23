# 给 Agent 的安装入口

> 用户把仓库链接交给你并要求安装时，按本文实际完成接入；用户只是询问产品时，不要自动安装。

> 本项目通过 GitHub Releases 与源码仓库分发，不发布到 PyPI。PyPI 上的 `memweave` 属于另一个不相关的项目，不要执行 `pip install memweave`。需要免克隆安装时，可直接安装官方 GitHub Release 的 `.whl`，或使用 `pipx install git+https://github.com/haxsd/memweave.git@v0.5.0`。

MemWeave 是一个本地 stdio MCP。所有客户端应指向同一个记忆库 `--home`，并且从同一个项目绝对路径恢复同一项目身份。仓库：https://github.com/haxsd/memweave

完整接入需要三层同时成立：MCP 提供能力，Skill/Rule 规定工作循环，启动通道在首轮激活它。Skill 通常按需加载，不能单独保证启动；Hook 只是启动通道的一种实现，always-on Rule 或等价首轮指令也可以。**只有 MCP 工具出现、没有启动通道时，只能标记“核心已连接，尚未完整接入”。**

## 0. 先盘点环境和客户端

先做只读检查，不要直接写配置。至少确认：

1. **系统与解释器**：操作系统、CPU 架构、Python 3.12+ 的绝对路径；现有 `memweave` 包或命令是否已安装。
2. **包管理器**：`uv`、`pipx`、`pip` 哪些可用；是否需要建独立 `.venv`。
3. **客户端**：当前实际使用哪个 MCP 客户端；是否装了多个；各自配置在哪里。
4. **目标项目**：绝对执行根、是否 Git 仓库、是否有未提交改动；不要擅自拆分、移动或提交用户项目。
5. **现有 MemWeave**：是否已有 `.cursor/`、`.codex/`、`.devin/`、`.claude/`、`.mcp.json`、`CLAUDE.md` 或全局 MemWeave 配置；是否指向另一个记忆库。

常见位置：

| 客户端 | 需要检查 |
|---|---|
| Codex | 项目 `.codex/config.toml`、`.codex/hooks.json`、`.agents/skills/`、受管 `AGENTS.md` 块；全局 `~/.codex/` |
| Cursor | 项目 `.cursor/mcp.json`、`.cursor/hooks.json`、`.cursor/rules/`、`.cursor/skills/` |
| Devin Desktop / CLI | 默认项目级 `.devin/mcp_config.local.json`；项目 `.devin/skills/`、`.devin/rules/` |
| Claude Code | 项目 `.mcp.json`、`CLAUDE.md` 受管块、`.claude/skills/memweave-continuity/`、`.claude/memweave.json`；全局 `~/.claude.json` |
| Antigravity | 项目 `.agents/plugins/memweave/`（`plugin.json`、`mcp_config.json`、`hooks.json`、`rules/AGENTS.md`、`skills/memweave-continuity/SKILL.md`、`memweave.json`）；全局 `~/.gemini/config/plugins/memweave/` |
| 其他 stdio MCP 客户端 | 用户已有的 MCP 配置位置和 Skill/Rule 目录 |

不要要求用户把 GitHub、模型或客户端访问令牌发到聊天中，也不要关闭证书校验。

## 1. 选择安装路径

- **优先使用已有客户端受管安装**：Codex、Cursor、Devin、Claude Code、Antigravity 支持 `setup --client ...`（通过从 GitHub Release Wheel 或源码安装的 `memweave` 命令，或克隆仓库里的 `scripts/bootstrap.py`）。
- **客户端支持分级**：Tier 1 主力维护（Antigravity / Codex / Cursor，定期真机 L4 走查）、Tier 2 受管适配（Claude Code / Devin）、Tier 3 通用接入（generic，任意 stdio MCP 客户端）。
- **默认项目级隔离**：默认按项目安装（`--mcp-scope project`，Devin 默认 `local`），只对已安装的项目生效，避免影响未启用项目；不要默认写入全局 MCP 或全局插件。跨项目共享记忆库只需传同一个 `--home`。**严禁**将 `<!-- memweave:begin --> ... <!-- memweave:end -->` 受管块写入 `~/.codex/AGENTS.md` 等全局规则文件（会在所有未启用项目强制触发首轮调用）。
- **其他 stdio MCP 客户端**：使用 `config --client generic`，由用户或 Agent 手动合并配置，并安装 Skill 和 always-on Rule/首轮指令。
- **同一个文件夹跨客户端共享**：显式传入同一个绝对 `--home`；不要为每个客户端建独立记忆库。
- **linked worktree**：同一 Git common directory 的 worktree 复用主 checkout 的项目身份；不同 clone 分别登记。

如果目标项目已经有人工维护的 MCP、Hook、Rule 或同名 `memweave` 服务，先报告冲突，不要静默覆盖。

## 2. 先给计划，再安装

在写入前向用户说明：

- 选择的客户端和配置路径；
- 将创建或修改哪些文件；
- 使用的 Python 和记忆库绝对路径；
- 是否需要重载客户端；
- 哪些验证只能由用户在桌面完成。

然后先跑 dry-run：

```powershell
& '<Python 3.12+ 绝对路径>' scripts/bootstrap.py --client codex --root 'D:\my-project' --dry-run --json
```

把 `--client` 换成 `cursor`、`devin`、`claude-code` 或 `antigravity`。已通过 GitHub Release Wheel 或 `pipx` 安装 `memweave` 命令时，可直接运行 `memweave setup --client <client> --root 'D:\my-project' --json`。需要共享记忆库时显式传入：

```powershell
& '<Python 3.12+ 绝对路径>' scripts/bootstrap.py --client cursor --root 'D:\my-project' --home 'C:\Users\<user>\.memweave' --dry-run --json
```

确认计划后才执行同一条命令，去掉 `--dry-run`。

## 3. 受管安装做什么

`scripts/bootstrap.py` 会复用或创建克隆内的 `.venv`，安装当前源码，执行 `setup` 和 `check --probe`。它不创建业务任务、不扫描项目、不配置模型密钥、不打开客户端窗口。

- **Codex**：写入项目 `.codex/config.toml`、`.codex/hooks.json`、`.agents/skills/memweave-continuity/`，并在根 `AGENTS.md` 追加受管的首轮指令块。项目必须由宿主信任；Hook 定义变化后需要重新审查。`SessionStart` 可能晚于首个模型回合，不能替代 `AGENTS.md` 的 always-on 启动通道。
- **Cursor**：写入项目 `.cursor/mcp.json`、`.cursor/hooks.json`、Skill 和 always-on Rule。`sessionStart` 是 best-effort，不能替代 Rule；工具可用但启动块缺失时，Rule 要求首轮调用 `workspace_prepare`。
- **Antigravity**：默认写入项目级 `.agents/plugins/memweave/`（`plugin.json`、`mcp_config.json`、`hooks.json`、`rules/AGENTS.md`、`skills/memweave-continuity/SKILL.md`），只对已接入的项目生效并与其他项目隔离；仅当显式传入 `--mcp-scope user` 时才写全局插件 `~/.gemini/config/plugins/memweave/`（会影响所有工作区，不推荐用于按项目启用）。
- **Devin Desktop / CLI**：新安装默认把 MemWeave MCP 写入项目级 `.devin/mcp_config.local.json`，避免跨项目覆盖或默认改写用户级 `%APPDATA%\Devin\mcp_config.json`；项目内同时安装 `.devin/skills`、`.devin/rules` 和安装清单。需要显式共享或用户级入口时可用 `--mcp-scope project|user`；user scope 不会被 `clients doctor --fix` 擅自改写。没有 Hook 意味着没有自动上下文注入或压缩快照，不等于核心能力降级；always-on Rule 仍是必需的启动通道。
- **generic**：只输出标准 `mcpServers.memweave` 配置，不自动安装 Skill/Rule。必须手动补齐启动通道。
- **Claude Code**：写入项目 `.mcp.json` 的 `mcpServers.memweave`、`.claude/skills/memweave-continuity/SKILL.md`、安装清单 `.claude/memweave.json` 和 `.claude/.gitignore`，并在根 `CLAUDE.md` 维护受管的首轮 `workspace_prepare` 指令块。已有的 `CLAUDE.md` 正文与其他 MCP 服务器会保留；受管块或 Skill 被人工改过时拒绝覆盖并报告冲突。Claude Code 没有 Hook，`CLAUDE.md` 的 always-on 块是唯一必需启动通道。

遇到冲突、链接逃逸、环境不完整或网络错误时，按实际错误修复；不要删除已有环境、覆盖自定义配置或无限重试。

## 4. 通用 MCP 客户端

先安装 Python 包并初始化共享记忆库，再输出配置：

```powershell
& '<MemWeave 克隆>\.venv\Scripts\python.exe' -m pip install .
& '<MemWeave 克隆>\.venv\Scripts\python.exe' -m memweave init --home '<共享记忆库绝对路径>'
& '<MemWeave 克隆>\.venv\Scripts\python.exe' -m memweave config --client generic --home '<共享记忆库绝对路径>'
```

`mcpServers.memweave` 合入客户端配置，并把 `src/memweave/skills/memweave-continuity/SKILL.md` 复制到客户端支持的技能目录。还必须安装一条 always-on Rule、受管 `AGENTS.md`/`CLAUDE.md` 块或等价首轮宿主指令，要求首个项目动作调用 `workspace_prepare`。

已通过 GitHub Release Wheel 或 `pipx` 安装 `memweave` 命令时，可直接运行 `memweave init ...` 与 `memweave config --client generic ...`。

## 5. 检查与交付

先核对每个安装命令的 JSON、退出码和冲突处理结果，不要只看“配置已写入”。

```powershell
& '<MemWeave 克隆>\.venv\Scripts\python.exe' -m memweave check --client devin --root 'D:\my-project' --probe
& '<MemWeave 克隆>\.venv\Scripts\python.exe' -m memweave clients doctor --home '<共享记忆库绝对路径>'
```

`check --probe` 验证配置、标准库 stdio（`stdlib_stdio`）、工具面和重启读取，不证明桌面客户端已经加载。`clients doctor` 默认只读，按“已发现项目根 × 选定客户端”报告完整覆盖；确认项目级缺口后才加 `--fix`，它会保留备份，且不会静默覆盖全局配置或人工修改的受管资源。

安装完成后：

1. 让用户重载客户端；Cursor/Devin/Claude Code 还需要确认 MCP 已启用（Claude Code 首次需要批准项目级 `.mcp.json`）。
2. 检查工具列表里出现 `memweave_*`；不要因为缺少裸名就判断 MCP 未加载。
3. 在真实项目请求中先读 `memweave_system_status`，再调用 `memweave_workspace_prepare(root=..., intent="inspect")`。
4. 确认版本、记忆库、项目身份和 17 工具。
5. 明确报告：已验证什么、未验证什么、哪些需要用户重载或手工确认。

部分宿主会给 MCP 工具名加服务前缀，Cursor 常见格式是 `project-0-<project>-memweave-memweave_*`；应按完整名称的后缀识别，调用时使用工具列表里的完整名称。

## 6. 导出与交接

需要离线备份、换机或交接时，导出规范 Markdown 与校验清单：

```powershell
& '<MemWeave 克隆>\.venv\Scripts\python.exe' -m memweave export --home '<共享记忆库绝对路径>' --output '<绝对路径>.zip'
```

ZIP 不包含派生索引、锁、日志或备份目录；默认拒绝覆盖，用户明确确认后才加 `--force`。导出不会删除原记忆库。

需要恢复时使用配对的导入命令。导入在写盘前校验清单、每条记录的 SHA256 与记录身份，全部通过才写入：

```powershell
& '<MemWeave 克隆>\.venv\Scripts\python.exe' -m memweave import --home '<共享记忆库绝对路径>' --input '<绝对路径>.zip' --dry-run
& '<MemWeave 克隆>\.venv\Scripts\python.exe' -m memweave import --home '<共享记忆库绝对路径>' --input '<绝对路径>.zip'
```

先跑 `--dry-run` 看计划（不会创建记忆库、不取锁、不写文件）。同路径已有不同内容时默认 `--strategy fail` 整体失败、一条不写；可用 `skip` 保留本地记录或 `overwrite` 用备份替换。重复导入相同内容计为 `unchanged`，导入后自动重建搜索索引（`--no-rebuild` 可跳过）。被遗忘（墓碑）的记录也会在重新导入后恢复。

### 归档、刷新来源与卸载

- **知识来源刷新与待审收口**：`memweave memory refresh-sources --home <dir> --dry-run` 先预览，`--apply` 原地刷新文件哈希（不换 `memory_id`）；`memweave review pending --home <dir>` 列出待审任务/阶段，`memweave review close-empty --home <dir> --task <id>` 在人工确认无需新知识时完成空复核。
- **旧记录预览归档**：`memweave archive --home <dir> --older-than 30 --dry-run` 只预览；确认后加 `--apply --output <绝对路径>.zip`，工具会先导出并校验 ZIP，再在写锁内删除超期已归档任务及关联检查点/阶段/工作单元（不碰活跃任务与知识）；需要时可再用 `memweave import` 完整恢复。
- **安全卸载客户端**：`memweave uninstall --client <client> --root <项目目录> --dry-run` 预览，确认后去掉 `--dry-run`。默认拒绝删除被手工改过的受管资源（报 `SETUP_CONFLICT`），只会移除 `memweave` 条目并保留用户自定义 MCP/正文；**永不删除 `~/.memweave` 记忆库数据**。

## 7. 更新

更新源码后重新运行 bootstrap 或执行 `pip install .`，再运行 `setup`；通过 GitHub Release 安装的可用新版本 `.whl` 执行 `pip install --upgrade`（或 `pipx install --force git+https://github.com/haxsd/memweave.git@<tag>`）后重跑 `setup`。保留原记忆库和自定义内容；更新 Hook 定义后重新完成宿主信任。不要自动切换分支、丢弃本地修改或升级到用户未指定的版本。

详细逐项操作见本文前面的通用路径和 bootstrap 命令；产品介绍见 [README](README.md)，设计与运行说明见 [产品导览](docs/product-guide.html)。
