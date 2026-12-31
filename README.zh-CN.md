# GeminiAgent

**[English](README.md) | [简体中文](README.zh-CN.md)**

将 **macOS** 原生 `/Applications/Gemini.app` 或 **Windows 11** 版 `Gemini.exe` 桌面客户端（任务模式）封装为 **严格零弹窗（`strict-background`）、独立本地守护进程托管、SQLite WAL 状态中枢、可选 Git Worktree 写隔离与异步并发 MCP Server** 的个人后台子代理引擎，可供 Antigravity、Claude Code、Codex、Cursor 等本机 AI 宿主直接调用。

> **平台支持**：**macOS**（`Gemini.app`，Swift Accessibility 助手）与 **Windows 11 24H2+**（`Gemini.exe`，原生 C# COM UI Automation 助手）。运行时自动识别系统平台；Windows 详情见第二节 2b。
>
> **定位声明**：本项目仅供个人在自有 macOS 或 Windows 设备上合规辅助开发使用；零第三方 Python 依赖（macOS 自带 Python 3.9+ 或 Windows Python 3.9+），**不抓包、不反代、不读取或修改 `Gemini.app` 认证凭据与加密消息正文、绝不写入 `Gemini.app` 私有数据库**。程序仅对 3 个本地 `Gemini.app` 元数据文件做**只读**查询（已授权文件夹书签、当前账号别名、以及建槽消歧时的会话创建时间，详见第五节第 4 条）。

---

## 一、核心特性

1. **严格零弹窗（`strict-background`）**
   - 常规派发路径严禁自动启动/激活/置顶 `Gemini.app`、严禁打开文件夹菜单或 `NSOpenPanel`、严禁自动展开被折叠的侧边栏、严禁后台强杀应用、严禁覆盖输入框已有草稿。
   - 项目专属槽位的首次创建仅通过显式维护命令 `prepare-pool` 执行。
2. **独立本地守护进程（Supervisor Daemon）+ 异步并发 MCP**
   - 通过私有状态目录内的 Unix Domain Socket（`daemon.sock`，权限 `0600`；Windows 为 `127.0.0.1` 回环端点 + Bearer Token）对外服务，单进程串行化 AX / UIA 原生操作，彻底规避多进程 `flock` 竞态与信号自锁。
   - 宿主（Antigravity / Claude Code / Codex / Cursor）断连、重启或 `--resume` 时，后台在途任务仍由守护进程托管收口；`setup-agent` 按宿主注入稳定 `GEMINI_AGENT_CALLER_ID`（如 `mcp_antigravity` / `mcp_claude`），跨宿主严格隔离且同宿主跨重启可读回历史快照。
   - MCP 提供 9 个工具：`submit`、`submit_followup`、`get_task`、`get_result`、`cancel`、`capabilities`，以及兼容同步接口 `dispatch`、`followup`、`status`。
3. **默认全人工确认 + 私有状态目录白名单**
   - 所有项目默认 `manual` 工具确认模式（写文件、执行命令等操作需用户在 `Gemini.app` 中手动确认）。
   - 仅当用户在私有状态目录（`0700` / `0600`）显式配置只读工具白名单且通过实时项目指纹核验时，才放行单次只读工具批准；严格拒绝任何“始终允许 / 允许整个会话”类按钮，且绝不信任仓库内策略文件。
4. **同项目槽位复用 + 可选 Git Worktree 写隔离 + 外置安全 IPC**
   - 槽位按 `(account_alias, conv_id)` 唯一绑定并维护单调递增 `lease_epoch` 租约代次；遇 `pendingSend`、`submission_unknown`、停止未确认或账号漂移时自动转入 `quarantined` 隔离态，杜绝盲目重发与串槽。
   - 交付文件通过 `<mount>/.gemini-agent-ipc/<task_id>/<attempt_id>/` 交换，全链路采用 `dirfd + O_NOFOLLOW + dev:ino` 校验，结果完成后冻结为 SHA-256 校验的不可变快照支持分页读取。
   - `--isolation worktree` 完整捕获修改、删除、未跟踪文件、二进制与 detached HEAD 新提交，导出可应用补丁并做完整性校验；任何异常优先保留工作树不删。
5. **内置反刷量安全护栏**
   - 默认参数：全局最大并发 `2`、最小派发间隔 `8s`、每小时软上限 `20` 次、每日软上限 `80` 次、连续同类失败 `3` 次自动熔断、单槽位最多复用 `25` 轮。

---

## 二、环境要求与配置步骤

### 1. 前置要求
- **macOS**：已安装 Xcode Command Line Tools（具备 `swiftc` 与 `python3` ≥ 3.9），并已安装登录 `/Applications/Gemini.app`（支持任务模式与本地文件夹关联）
- **Windows 11（24H2+）**：Python ≥ 3.9 与系统自带 `.NET Framework 4.8` `csc.exe`（无需额外安装），并已安装登录官方 Gemini 桌面端 `%LOCALAPPDATA%\Google\Gemini\Gemini.exe`（支持任务模式与本地文件夹关联），详见 2b 小节

### 2. 编译原生 Swift AX 助手并自检
```bash
git clone https://github.com/judygirlsuper/GeminiAgent.git
cd GeminiAgent

# 编译原生 AX 助手到 bin/gemini-agent-ax 并运行纯内存自检（不触碰 Gemini.app UI）
bash scripts/build_native.sh
./bin/gemini-agent-ax self-test
```

### 2b. Windows 11（24H2+）支持
Windows 版基于官方 `%LOCALAPPDATA%\Google\Gemini\Gemini.exe`（Electron + `GeminiConnector.exe`），采用系统自带 `.NET Framework 4.8` `csc.exe` 编译的零依赖原生 COM UIA 助手（`native_win/*.cs` → `gemini-agent-uia.exe`），**不碰系统剪贴板、不发全局 `SendInput` 按键、不启用 CDP、不修改 `app.asar`**：
- **状态与 IPC 安全**：`%LOCALAPPDATA%\gemini-agent\state` 使用当前用户独占 NTFS Protected DACL；守护进程采用 `127.0.0.1` 随机端口 + 256-bit Bearer Token 鉴权与 `LockFileEx` 单实例锁；外置 IPC 与 Worktree 通过 Win32 句柄钉住与 Reparse Point 校验同时拦截符号链接与 NTFS Junction。
- **只读本地元数据**：`%LOCALAPPDATA%\Gemini\connected_folders.json`（挂载目录与 `byChat` 消歧）、`%LOCALAPPDATA%\Google\Gemini\Config\account_config`（protobuf field 4 活跃账号别名）、`%LOCALAPPDATA%\Google\Gemini\logs\gemini.log`（`[turn_lifecycle]` 回合完成唤醒信号）。
- **并发与窗口约束**：Windows 默认 `max_concurrent_tasks = 1`（基于 `RootWebArea` URL 锁定当前活跃会话，避免单窗口频繁切会话抖动）。使用时保持 Gemini 主窗口未最小化、未隐藏到托盘（可被其他窗口挡在后台）且左侧栏展开。
- **Job Object 托管环境提示**：stdio MCP 宿主在会话期内常驻，会自动保持子守护进程存活；若在每次命令退出即清理子进程的 CI/Agent 终端（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）中单次调用 CLI，`gemini-agent run ...` 仍通过本地守护进程提交托管，但会在任务结束前保持当前 CLI 进程（及所属 Job）存活以完成同步等待（注意：若中途中断或被宿主提前终止，所属 Job 内的子守护进程也会随之结束，下次启动时将自动隔离中断槽位）。若需跨多次独立命令异步执行 `submit` / `status` / `result`，请先在脱离单次命令 Job 的持久会话/服务中运行 `gemini-agent daemon run`。

```powershell
# 编译并自检 Windows 原生 UIA 助手
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build_native.ps1

# 只读体检与 MCP 接入预览（需 64 位 Python 3.9+）
python -m gemini_agent.cli doctor --json
python -m gemini_agent.cli setup-agent --agent antigravity --dry-run --json
```

### 3. 配置 macOS 辅助功能权限与目录授权（仅 macOS；Windows 无需额外授权，只需保持 `Gemini.exe` 与宿主同一权限级别运行，并在 Gemini 设置 → 任务中关联项目文件夹）
1. **在 `Gemini.app` 中授权工作目录**：
   - 打开 `Gemini.app`，将你的项目根目录（推荐授权公共工作父目录如 `~/Projects`，后续子项目可免重复授权）加入已关联文件夹列表；
   - 保持 `Gemini.app` 主窗口处于后台打开且侧边栏可见。
2. **授予 macOS 辅助功能（Accessibility）权限**：
   - 打开 `系统设置 → 隐私与安全性 → 辅助功能`，开启运行 `gemini-agent` 的终端/宿主应用（如 Terminal / iTerm / Antigravity / Claude Code）。
   - **排障提示**：若宿主由脚本或 `node` 启动器拉起，macOS TCC 可能校验其责任父进程（例如对应版本的 `node` 可执行文件），需一并开启后再运行体检验证。
3. **运行纯只读体检**：
   ```bash
   python3 -m gemini_agent.cli doctor --json
   ```
   确认返回 `"ok": true`、`"trusted": true`、`"gemini_running": true`、`"sidebar_visible": true`、`"account_state": "resolved"`。

### 4. 一键接入本机 AI 宿主 MCP
`setup-agent` 采用原子写入与自动 `.bak` 备份，且拒绝覆盖损坏的配置文件：

```bash
# 先预览变更（不写磁盘）
python3 -m gemini_agent.cli setup-agent --agent antigravity --dry-run --json

# 按需接入单个或多个宿主（可选值：antigravity / claude / codex / cursor / grok / all）
python3 -m gemini_agent.cli setup-agent --agent antigravity --json
python3 -m gemini_agent.cli setup-agent --agent claude --json

# 如需卸载回滚
python3 -m gemini_agent.cli setup-agent --agent claude --uninstall --json
```

写入后会为各宿主自动注入独立且稳定的 `GEMINI_AGENT_CALLER_ID`（如 `mcp_antigravity`、`mcp_claude`）。配置完成后，在对应宿主中重载 MCP 服务器（或重启会话）即可生效。

### 4b. 作为 Magpie 插件安装（支持 Tools 市场 / Library 双通道）
`GeminiAgent` 已同时适配 **Magpie `tools` 插件规范**（`package.json` + `index.mjs`，零第三方 JS 依赖）与 **标准 Claude / Magpie Library 插件规范**（`.claude-plugin/plugin.json` + `.mcp.json` + `skills/` + `agents/`）：

```bash
# 方式 A：作为 Magpie Tools 插件安装（通过 /mcp/magpie/tools 提供工具）
# 也可直接在 Magpie 桌面端进入 Plugins → Discover → Unofficial, on GitHub 搜索 GeminiAgent 一键安装
magpie plugin add github:judygirlsuper/GeminiAgent

# 接入 Claude Code（一次性将 Magpie 工具端点加入用户级 HTTP MCP）：
claude mcp add -s user --transport http magpie-tools http://127.0.0.1:3425/mcp/magpie/tools

# 推荐开启按需建槽（allowPreparePool）或新项目首单自动建槽（autoPrepareSlot）：
magpie plugin options gemini-app-subagent '{"allowPreparePool": true, "autoPrepareSlot": true}'

# 方式 B：导入到 Magpie Library（完整保留 stdio MCP + 编排 Skill + gemini-worker 子代理）
magpie library plugin import judygirlsuper/GeminiAgent
# 或先只导入库、再按项目目录按需开启：
magpie library plugin import judygirlsuper/GeminiAgent agents=none
magpie library project plugin on . gemini-agent
```

> **方式 A 与方式 B 核心区别（Claude Code 用户必看）**：
> - **方式 A（`tools` 插件）**：精简轻量，暴露 9 个适配 55s 超时的工具（`submit` / `submit_followup` / `get_task` 均支持 `wait_seconds` 0..30s 短等待直返结果与优雅降级异步；`manage_pool` 支持零终端查看槽位、解除隔离与重置熔断器），**不含** `gemini-app-subagent` Skill 与 `gemini-worker` 子代理，且**绝不会调用** `gemini_agent/setup_agent.py`（该脚本仅限手动命令行 `setup-agent` 使用）；同时需在「系统设置 -> 隐私与安全性 -> 辅助功能」中为 **`Magpie.app`** 勾选辅助功能权限。
> - **30 秒首次验证三步法（方式 A）**：① 调用 `capabilities`，按 `next_steps` 为 `Magpie.app` 开启辅助功能权限并保持 `Gemini.app` 左侧边栏展开；② 在 `Gemini.app` 中关联一次工作区父目录（如 `~/Projects`）；③ 让 AI 调用 `submit(..., wait_seconds=25)` 跑一次只读验证。
> - **方式 B（Library 插件）**：完整包含 stdio MCP + Skill + `gemini-worker`（含同步 `dispatch` / `followup`），日常生产力最全。其 `.mcp.json` 使用跨平台 `node scripts/mcp_entry.mjs` 启动器（需 Node.js 18+，零 npm 依赖；同时保留 `scripts/mcp_entry.cmd` 与 `scripts/mcp_entry.sh` 供原生 `cmd.exe` / POSIX / Git Bash / WSL 使用，CLI `setup-agent` 则直接注册 Python，不依赖 Node.js）。

在 Magpie 桌面端界面中，方式 A 可直接从 **Plugins › Discover › Unofficial, on GitHub** 搜索 `GeminiAgent` 安装；方式 B 可进入 **Library › Claude plugins** 粘贴 `judygirlsuper/GeminiAgent` 一键安装并拉取更新。

> **防冲突提示**：如果此前已经用 `setup-agent` 给宿主写入过手动配置，改由 Magpie 统一管理前建议先执行 `setup-agent --agent <宿主> --uninstall` 清理旧配置。

### 5. 为项目预建后台专属槽位（每个项目首次执行一次）
```bash
# 默认按宿主来源自动命名侧边栏会话：[GA-CC]（Claude Code）、[GA-AGY]（Antigravity）、[GA-CX]（Codex）、[GA-GB]（Grok Build），未知宿主兜底 [GA] <项目名>（同前缀多槽自动追加 #2、#3）
python3 -m gemini_agent.cli prepare-pool --project ~/Projects/my-app --count 1 --json

# 也可通过 --host（cc/agy/cx/gb）或 --name 显式指定前缀/自定义名称
python3 -m gemini_agent.cli prepare-pool --project ~/Projects/my-app --count 1 --host cc --json
python3 -m gemini_agent.cli prepare-pool --project ~/Projects/my-app --count 1 --name "[GA-CC] MyApp Audit" --json
```
> 正常后台派发（`strict-background`）绝不会弹出 `Gemini.app` 菜单；因此必须先对目标项目执行一次 `prepare-pool` 建立专属槽位。建槽完成后会在同一次显式维护窗口中精确重命名侧边栏会话（若未来 `Gemini.app` UI 改版导致重命名失败会自动降级，不阻断建槽）。

---

## 三、使用方法

### 1. CLI 常用命令速查
```bash
# 异步提交只读分析任务（立即返回 task_id）
python3 -m gemini_agent.cli submit --dir ~/Projects/my-app \
  --brief-text "仅只读梳理鉴权链路，严禁修改任何文件。" --json

# 同步运行并开启 Git Worktree 写隔离（不改动主仓工作区）
python3 -m gemini_agent.cli run --dir ~/Projects/my-app \
  --brief-text "给 parser 模块补充边界单元测试。" \
  --isolation worktree --timeout 15 --json

# 查看任务进度 / 分页读取冻结快照（含可选 worktree 补丁）
python3 -m gemini_agent.cli status --task-id <task_id> --json
python3 -m gemini_agent.cli result --task-id <task_id> --include-patch --json

# 取消在途任务
python3 -m gemini_agent.cli cancel --task-id <task_id> --json

# 查看槽位池状态 / 重命名已有空闲槽位 / 人工核实空闲后解除异常隔离
python3 -m gemini_agent.cli pool-status --json
python3 -m gemini_agent.cli rename-slot --conv-id <conv_id> --name "[GA] my-app" --json
python3 -m gemini_agent.cli pool-reset-quarantine --account <alias> --conv-id <conv_id> --json

# 查看或重置反刷量护栏与熔断器
python3 -m gemini_agent.cli guardrails status --json
python3 -m gemini_agent.cli guardrails reset --json

# 独立守护进程管理（按需自动拉起，无活跃任务闲置 15 分钟自动优雅退出）
python3 -m gemini_agent.cli daemon status --json
python3 -m gemini_agent.cli daemon stop --json
```

### 2. MCP 工具速查（供 AI 宿主直接调用）

| MCP 工具 | 用途 | 关键参数 |
|---|---|---|
| `submit` | **推荐**异步提交后台任务；可选 `wait_seconds`（0..30s）实现短任务一步直返结果、长任务无缝降级 `task_id` | `dir`, `brief_text`, `wait_seconds`, `isolation` (`none`/`worktree`), `timeout_minutes`, `reserve_minutes`, `allow_dirty_base`, `quality_gate` |
| `submit_followup` | 异步在同项目已有会话（`conv_id`）中继续追问（同样支持 `wait_seconds` 0..30s） | `conv_id`, `dir`, `text`, `wait_seconds`, `timeout_minutes`, `reserve_minutes` |
| `get_task` | 查询指定 `task_id` 的实时状态、等待审批工具名与审计事件（支持 `wait_seconds` 0..30s 长轮询） | `task_id`, `wait_seconds` |
| `get_result` | 分页读取终态不可变快照（可选附带 `worktree` 补丁） | `task_id`, `offset_chars`, `max_chars`, `include_patch` |
| `cancel` | 取消任务并尝试有序停止对应 `Gemini.app` 会话 | `task_id` |
| `capabilities` | 纯只读环境体检卡（含 `ready` / `checks` / `next_steps`）、策略状态、槽位概要与护栏配额 | 无 |
| `prepare_pool` | *(Magpie `tools` 插件，需 `allowPreparePool: true`)* 为已授权目录初始化 1 个后台槽位（默认命名 `[GA] <项目名>`） | `dir`, `count` (`1`), `name` |
| `manage_pool` | *(Magpie `tools` 插件)* 零终端槽位列表、解除隔离、重置熔断器与可选槽位重命名（重命名需 `allowPreparePool: true`） | `action` (`list`/`unquarantine`/`reset_circuit`/`rename_slot`), `dir`, `conv_id`, `name` |
| `dispatch` | 同步派发并等待终态返回结果（仅独立 stdio MCP 提供；Magpie `tools` 因 55s 超时限制仅暴露异步契约） | `dir`, `brief_text`, `timeout`, `isolation` |
| `followup` | 同步在已有会话追问并等待终态返回（仅独立 stdio MCP 提供） | `conv_id`, `dir`, `text`, `timeout` |
| `status` | 查看当前调用者的在跑或历史任务列表 | `all` |

独立 stdio MCP 的 `submit` 和 `dispatch` 会按调用宿主选择槽位，如 Claude Code 使用 `[GA-CC]`。传入 `slot_prefix` 可以覆盖默认值，例如 `CX` 或 `[GA-CX]`。目录已经授权且缺少对应槽位时，同一次调用会建好并命名，Gemini.app 的菜单可能短暂出现。仅有忙碌或隔离槽位时，工具会返回该前缀的状态。

### 3. 在 Antigravity / Claude Code 中用自然语言调用
重载 MCP 后，直接用自然语言即可驱动，例如：
- **异步后台调研**：“用 `gemini-agent` 后台让本机 Gemini App 只读分析 `~/Projects/my-app` 的数据库查询瓶颈，先提交别等，你继续帮我改前端。”
- **读取结果**：“查一下刚才那个 Gemini 后台任务跑完没，把结果总结给我。”
- **隔离试写**：“用 `gemini-agent` 开 `worktree` 隔离，让本机 Gemini App 给 `src/auth/` 补单测，跑完导出补丁给我审查。”
- **同会话追问**：“接着刚才那个 `conv_id` 追问它：如果改成异步队列，改动范围有多大？”

> **进阶提效（可选）**：
> - 将仓库内的 `skills/ga` 软链接到各宿主全局 Skills 目录（如 `~/.gemini/config/skills/ga`、`~/.claude/skills/ga`、`~/.grok/skills/ga`、`~/.agents/skills/ga`、`~/.codex/skills/ga`、`~/.kimi-code/skills/ga`），即可在对话框或 CLI 直接输入 `/ga <任务>`（Codex 下用 `$ga <任务>`）一键委派给 `gemini-agent`。
> - 可在宿主的全局 Skills 目录编写轻量引导规范（例如统一约束“默认异步 `submit`、只读 `isolation: none`、改代码 `isolation: worktree`”），Antigravity 与 Claude Code 可通过目录软链接共享同一份 `SKILL.md`。
> - 在 Claude Code 中也可在 `~/.claude/agents/gemini-worker.md` 定义一个轻量模型子代理（仅白名单开放 9 个 `mcp__gemini-agent__*` 工具，托管等待走 `dispatch`/`followup`），用于在独立子上下文内消化长报告与大补丁。

### 4. 按项目配置只读工具白名单（可选）
默认所有项目均为 `manual`（全人工确认）。如确需对某个只读项目开启指定只读工具自动批准：
```bash
# 设置只读白名单（内置拦截 delete/rm/write/edit/shell/exec 等危险模式）
python3 -m gemini_agent.cli policy set --project ~/Projects/my-app \
  --mode allowlist --allow-tool read_file --allow-tool list_dir --json

# 查看当前策略
python3 -m gemini_agent.cli policy get --project ~/Projects/my-app --json
```

### 5. 常用环境变量（按需覆盖默认值）
| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `GEMINI_AGENT_STATE_DIR` | `~/Library/Application Support/gemini-agent/state` | 私有状态目录（DB、Socket、快照、策略） |
| `GEMINI_AGENT_CALLER_ID` | CLI 默认 `cli` / MCP 由 `setup-agent` 注入 | 调用者隔离身份（严禁设为 `*`） |
| `GEMINI_AGENT_MAX_CONCURRENT` | `2` | 全局最大并发任务数 |
| `GEMINI_AGENT_MIN_DISPATCH_INTERVAL_SEC` | `8.0` | 两次派发的最小冷却间隔（秒） |
| `GEMINI_AGENT_MAX_PER_HOUR` | `20` | 每小时任务软上限 |
| `GEMINI_AGENT_MAX_PER_DAY` | `80` | 每日任务软上限 |
| `GEMINI_AGENT_SLOT_MAX_TURNS` | `25` | 单槽位最大复用轮次（满后退役） |
| `GEMINI_AGENT_POST_DELIVERY_IDLE_WAIT_SEC` | `60.0` | 收到 `DONE` 后等待客户端自然结束收尾输出的宽限期（秒） |

---

## 四、推荐的使用场景（与不适用边界）

### 推荐场景
1. **双线并行打工**：主对话专注手头开发，把耗时 3～15 分钟的代码梳理、日志排查或性能分析异步丢给本机 `Gemini.app` 纯后台跑，零弹窗不抢焦点。
2. **大仓库只读摸底（保护主上下文）**：让 `Gemini.app` 在独立上下文里通读成百上千个源码文件，仅将精炼报告通过 `result.md` 不可变快照回传主对话。
3. **独立第二意见 / 交叉代码审计**：主 AI 完成复杂重构或安全敏感改动后，用独立视角做只读 Code Review，避免同上下文自审盲区。
4. **Git Worktree 隔离试写与方案赛马**：在不污染当前主仓工作区的前提下，让后台子代理实现备选方案或补齐单元测试，审查导出补丁后再决定是否合入。
5. **复杂问题同会话多轮追问**：首轮 `submit` 设置 `reserve_minutes`（如 10～15 分钟），结合 `submit_followup` 沿同一对话记忆持续深挖，无需重复喂背景。
6. **高字数文档与测试用例生成**：利用本机客户端订阅额度后台生成接口文档、CHANGELOG 或边界用例。

### 不适用场景
- **几秒钟即可完成的微任务**：启动与协议交接约有数十秒固定开销，简单问答或单行修改直接由主 AI 完成更快。
- **高频批量并发压测 / 商业化批量调度**：违背个人合规定位且会被内置护栏限流。
- **需要自动化切换模型或切换账号的流水线**：见下方风险与边界说明。

---

## 五、重要风险与安全提示

请在使用前充分了解以下风险与系统边界：

1. **账号风控与服务条款风险**
   - 本项目通过 macOS Accessibility API（Windows 为 UI Automation）驱动本机官方 `Gemini.app` / `Gemini.exe` 客户端。请仅用于**个人低频、合规的日常开发辅助**，严禁调高并发或关闭限流去进行高频刷量、自动化轮询多账号或商业转售，否则可能触发平台限流或账号风控。
   - **不支持通过 MCP 自动切换账号**：系统刻意只做只读账号识别与漂移拦截（`code: 20`）；如需换号，请在无在途任务时手动在 `Gemini.app` 中切号，并为新账号执行一次 `prepare-pool`。
   - **默认沿用客户端当前选中模型**：当前未开放 MCP `model` 参数切换，如需更改模型请在 `Gemini.app` 界面手动选择。
2. **`Gemini.app` 客户端升级导致 UI 失效风险**
   - 本项目依赖 macOS `Gemini.app` 的 SwiftUI Accessibility 树结构（已在 `Gemini.app` v1.153 实机验证），以及 Windows `Gemini.exe` 的 Electron UIA 树（`native_win/`）。客户端发生大版本界面改版时，控件定位可能失效并触发 fail-closed 保护性报错，届时需同步更新 `native/` 或 `native_win/` 下的定位逻辑。
   - Windows 版较新，目前通过离线自检与独立代码审查验证，真实界面表现取决于所装 `Gemini.exe` 版本，欢迎反馈问题。
3. **Git Worktree 不是安全沙箱**
   - `--isolation worktree` 仅用于隔离**并发文件写冲突**，方便导出干净补丁和随时丢弃；由于 `Gemini.app` 对整个已授权父目录拥有访问权限，Worktree **不能**替代操作系统级文件隔离。
   - 切勿在默认配置下放行写/执行类工具的自动确认；执行写任务或不可信仓库审计时，务必保持默认 `manual` 人工确认模式。
4. **隐私、本地只读数据披露与凭据安全边界**
   - **对 `Gemini.app` 本地文件的只读访问**：为校验已授权文件夹、防止多账号串号以及建槽时区分新旧会话，原生助手仅**只读**访问以下 3 个本地文件（绝不写入修改，绝不读取认证凭据或加密消息正文）：
     - `~/Library/Preferences/com.google.GeminiMacOS.plist`（只读解析已授权文件夹书签）
     - `~/Library/Application Support/com.google.GeminiMacOS/account_config`（只读解析当前激活账号别名）
     - `~/Library/Caches/com.google.GeminiMacOS/Gemini/<account>/ChatInfo2.store`（仅在 `prepare-pool` 建槽出现多个候选会话时，先复制到 `0700` 临时私密目录再只读查询会话创建时间，用于排除历史会话干扰）
   - 所有实际派发的任务都会在 `Gemini.app` 对应的专属槽位会话中留下短指针指令、工具调用卡片和模型回复记录。
   - **严禁**在 `brief_text`、任务书或提示词中包含 API Key、密码、私钥、Token 或机密业务凭据。
   - Windows 上的只读文件见 2b 小节（`connected_folders.json`、`account_config`、`gemini.log`），绝不读取认证、keystore 与 Cookies 文件。
   - 私有状态目录（macOS：`~/Library/Application Support/gemini-agent/state`，权限 `0700`/`0600`；Windows：`%LOCALAPPDATA%\gemini-agent\state`，仅当前用户可访问的 NTFS Protected DACL）会持久化任务元数据、编译后的原生助手、模块缓存与不可变结果快照，请妥善保护本机磁盘与用户账户安全。
5. **异常隔离态（`quarantined`）处置原则**
   - 当任务出现 `submission_unknown`、`pendingSend` 或取消后无法确认停止时，系统会自动隔离对应槽位以防重复执行或覆盖上下文。
   - 请先打开 `Gemini.app` 肉眼确认该会话确实已经完全停止且无异常草稿，再执行 `pool-reset-quarantine` 手动解除隔离。

---

## 六、开发与回归测试

```bash
# 重新编译原生 Swift 助手并运行自检
bash scripts/build_native.sh
./bin/gemini-agent-ax self-test

# 静态语法与空白检查
python3 -m compileall -q gemini_agent tests
git diff --check

# 运行全套单元测试与回归测试
python3 -m unittest discover -s tests -v
```
