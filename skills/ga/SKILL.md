---
name: ga
description: >-
  快捷委派命令（/ga、$ga、/prompts:ga、/skill:ga）：将用户输入紧跟的任务直接委派给本机 macOS Gemini.app 后台子代理（gemini-agent MCP）执行。仅在用户显式输入 `/ga`、`$ga`、`/prompts:ga` 或 `/skill:ga` 时激活；普通对话时不激活。
argument-hint: "[可选槽位前缀如 [GA-CX]] <要委派给 Gemini Agent 执行的任务>"
---

# `/ga` — 一键委派本机 Gemini Agent（`gemini-agent` MCP）

用户通过快捷命令触发了本技能，任务内容如下：

$ARGUMENTS

> 注：若宿主未展开 `$ARGUMENTS`，请直接取用户消息中 `/ga`（或 `$ga` / `/prompts:ga` / `/skill:ga`）之后的全部文本作为委派任务内容。

## 强制执行规则

1. **绝不越俎代庖，直接委派 `gemini-agent`**
   - 只要用户输入 `/ga <任务>`，**不要由当前主 Agent 自己执行该主体任务**；立即将其整理为清晰、自包含的 `brief_text`，通过已注册的 `gemini-agent` MCP 工具（或宿主已配置的 `gemini-worker` 子代理）派发给本机 `Gemini.app`。
   - **空参数防呆**：若 `/ga` 后没有任何任务描述（为空或仅空白），**不要提交空任务**；简短回复用法示例并询问要委派什么（例如：`/ga 只读审查当前仓库的并发逻辑`、`/ga 开 worktree 修复登录超时问题`、`/ga [GA-CX] 帮我写单测`）。

2. **自动解析参数与默认策略**
   - **目标目录（`dir`）**：默认取当前工作区/项目根目录的绝对路径；若用户在任务中明确指定了其他本地目录，则使用该目录的绝对路径。
   - **槽位前缀（`slot_prefix`）**：
     - 若任务开头显式带有标准前缀（如 `[GA-AGY]`、`[GA-CC]`、`[GA-CX]`、`[GA-GB]`、`[GA-KM]`、`[GA-KW]` 或 `AGY`/`CC`/`CX`/`GB`/`KM`/`KW`），剥离前缀并作为 `slot_prefix` 传入；
     - 否则不传 `slot_prefix`，让 `gemini-agent` 自动按当前发起宿主匹配对应前缀槽位（若已授权目录缺少该前缀槽位，stdio MCP 会自动建槽并命名）。
   - **隔离模式（`isolation`）**：
     - **只读分析 / 代码审计 / 调研 / 排障 / 问答 / 出方案**：设 `isolation: "none"`，并在 `brief_text` 开头明确要求“仅只读分析，严禁修改或创建任何项目文件”。
     - **写代码 / 修 Bug / 补测试 / 重构 / 改文档**：设 `isolation: "worktree"`。若因主仓有未提交改动被拒绝，暂停并告知用户，经用户确认后再决定是否传 `allow_dirty_base: true`。
   - **默认异步，按需同步**：
     - 默认调用异步 `submit`（若用户明确指定了 `conv_id` 或要求在上下文刚派发的 Gemini 会话上继续追问，则调用 `submit_followup`），提交成功后立即向用户回报 `task_id`、`conv_id`、`slot_name` 与隔离模式，并交还控制权，**不要在主会话循环轮询**。
     - 仅当用户在指令中明确要求“等结果 / 同步跑完 / 跑完直接汇报”时，才使用 `dispatch`（或 `followup`）同步等待，或委托 `gemini-worker` 子代理同步回收并提炼结论。

3. **异常与安全边界**
   - 若返回 `code: 13`（未授权目录或无槽位）：先如实提示用户；若已授权仅缺槽位且工具集支持 `prepare_pool` 则自动建槽后重试一次；若目录未授权，提示用户在 `Gemini.app` 中手动授权该目录后再试，绝不尝试操作 macOS 系统弹窗。
   - 若任务进入 `waiting_approval`：明确回报 `waiting_tool_name`，请用户前往 `Gemini.app` 确认或拒绝，绝不擅自放宽默认 `manual` 审批策略。
   - 若工具调用异常或环境不可用：先调用 `capabilities()` 获取只读诊断信息并简明汇报排障建议。
   - **隐私红线**：严禁在 `brief_text` 中写入 API Key、密码、私钥、Token 等敏感凭证。
