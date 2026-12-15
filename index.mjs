// GeminiAgent tools plugin for Magpie: strict-background, zero-popup macOS Gemini.app
// Task Mode subagent tools exposed to every Magpie-connected agent via /mcp/magpie/tools.
// All exposed tools follow an async task_id contract designed to finish well within
// Magpie's 55s ToolTimeout without leaving orphaned background tasks.
import {
  GeminiAgentToolError,
  PREPARE_POOL_DISABLED_RESULT,
  invokeBridge,
} from "./magpie_plugin/bridge.mjs"

const defineTool = (pluginCtx, name, description, args) => ({
  description,
  args,
  async execute(input, execCtx) {
    return await invokeBridge(name, input, execCtx, pluginCtx)
  },
})

export const GeminiAgentTools = async (ctx = {}, options = {}) => {
  const allowPreparePool = () =>
    options?.allowPreparePool === true || process.env.GEMINI_AGENT_ALLOW_PREPARE_POOL === "1"

  return {
    tool: {
      submit: defineTool(
        ctx,
        "submit",
        "Async dispatch: submit a new Task Mode job to macOS Gemini.app (strict-background, zero-popup) managed by the local supervisor daemon and return task_id immediately. Report task_id, conv_id, and isolation to the user right away; respect anti-abuse rate limits (no rapid-fire bursts). Use isolation='none' for read-only analysis (instruct no file edits) and isolation='worktree' for isolated Git edits (confirm with the user before setting allow_dirty_base=true on a dirty repo). Set reserve_minutes=10..15 only when multi-turn follow-ups are expected (0 otherwise). Never place API keys, passwords, private keys, or secrets in brief_text. Error handling: code=10 means ask the user to grant macOS Accessibility permission to the host_app reported in the error (e.g. Magpie.app) in System Settings -> Privacy & Security -> Accessibility; code=13 with slot_status='no_slots' means the folder is authorized and needs 1 initial slot (call prepare_pool once if enabled, else tell the user); code=13 without slot_status or code=20 means ask the user to authorize the folder in Gemini.app (never automate macOS permission dialogs); slot_status='all_busy' or code=18 means busy/quarantined—report and stop without force-retrying.",
        {
          type: "object",
          properties: {
            dir: { type: "string", description: "Absolute path to the target project directory." },
            brief_text: { type: "string", description: "Full task brief written to the out-of-band IPC file (never include credentials or secrets)." },
            timeout_minutes: { type: "number", description: "Total background task timeout in minutes (0.1..60, default 15)." },
            isolation: {
              type: "string",
              enum: ["none", "worktree"],
              description: "Use 'none' for read-only analysis or 'worktree' for isolated Git edits.",
            },
            allow_dirty_base: { type: "boolean", description: "Allow creating a worktree from HEAD when the main repo is dirty (default false; confirm with user first)." },
            reserve_minutes: { type: "number", description: "Minutes to reserve the slot for follow-ups after completion (0..60, default 0; use 10..15 for expected follow-ups)." },
            quality_gate: { type: "boolean", description: "Require the five-section quality check headings in result.md (default false; enable for formal reports/audits)." },
          },
          required: ["dir", "brief_text"],
        },
      ),
      submit_followup: defineTool(
        ctx,
        "submit_followup",
        "Async follow-up: prefer reusing an existing project conversation (conv_id) instead of cold-starting a new slot via submit; returns task_id immediately. Report task_id/conv_id to the user, avoid rapid-fire bursts, and never include API keys, passwords, private keys, or secrets in text.",
        {
          type: "object",
          properties: {
            conv_id: { type: "string", description: "Existing conversation ID returned by an earlier task." },
            dir: { type: "string", description: "Absolute path to the target project directory." },
            text: { type: "string", description: "Follow-up task instructions (never include secrets)." },
            timeout_minutes: { type: "number", description: "Total background task timeout in minutes (0.1..60, default 15)." },
            reserve_minutes: { type: "number", description: "Minutes to reserve the slot after completion (0..60, default 0)." },
          },
          required: ["conv_id", "dir", "text"],
        },
      ),
      get_task: defineTool(
        ctx,
        "get_task",
        "Inspect a task's live state, leased conv_id, slot_name, waiting_tool_name, and audit events. Do not tight-loop poll: space polls at low frequency (e.g., 15-30s) or yield to the user until they ask, then call get_result once terminal. If state='waiting_approval', stop and ask the user to approve or reject waiting_tool_name in Gemini.app (never retry, weaken manual approval, or auto-whitelist write/exec tools).",
        {
          type: "object",
          properties: {
            task_id: { type: "string", description: "Task identifier returned by submit or submit_followup." },
          },
          required: ["task_id"],
        },
      ),
      get_result: defineTool(
        ctx,
        "get_result",
        "Read paginated immutable snapshot output (result.md) and optional Git worktree patch preview for a finished task. If truncated=true, continue reading with next_offset_chars. For isolation='worktree' tasks, pass include_patch=true and review the patch before merging into the main repo.",
        {
          type: "object",
          properties: {
            task_id: { type: "string", description: "Task identifier." },
            offset_chars: { type: "integer", description: "Starting character offset (default 0)." },
            max_chars: { type: "integer", description: "Maximum characters per page (1..262144, default 32768)." },
            include_patch: { type: "boolean", description: "Include exported worktree patch preview when available (default false; set true for worktree tasks to review before applying)." },
          },
          required: ["task_id"],
        },
      ),
      cancel: defineTool(
        ctx,
        "cancel",
        "Cancel a running task and attempt an orderly stop of its Gemini.app conversation; quarantines the slot if stop cannot be verified.",
        {
          type: "object",
          properties: {
            task_id: { type: "string", description: "Task identifier." },
          },
          required: ["task_id"],
        },
      ),
      capabilities: defineTool(
        ctx,
        "capabilities",
        "Read-only environment diagnostics (runs in-process without spawning a persistent daemon when idle): call this first on setup or runtime errors to check strict-background zero-popup policy, Accessibility permission, Gemini.app window/sidebar state, Xcode CLT swiftc, anti-abuse guardrails, slot pool summary (slots_summary), and observer health before advising minimal fixes.",
        {
          type: "object",
          properties: {},
        },
      ),
      prepare_pool: {
        description:
          "[Disabled by default; requires plugin option allowPreparePool=true] Explicitly initialize 1 background conversation slot for an already-authorized folder in Gemini.app by briefly opening its folder menu (bounded within Magpie's 55s tool timeout). Call ONLY after submit returns code=13 with slot_status='no_slots', briefly warn the user about the momentary menu flash, then retry submit once on success; if it fails, report the error and stop without looping.",
        args: {
          type: "object",
          properties: {
            dir: { type: "string", description: "Absolute path to the already-authorized project directory." },
            count: { type: "integer", description: "Number of background slots to initialize in one call (1, default 1)." },
            name: { type: "string", description: "Optional custom sidebar display name (defaults to '[GA] <project>')." },
          },
          required: ["dir"],
        },
        async execute(input, execCtx) {
          if (!allowPreparePool()) {
            throw new GeminiAgentToolError(PREPARE_POOL_DISABLED_RESULT)
          }
          return await invokeBridge("prepare_pool", input, execCtx, ctx, { allowPreparePool: true })
        },
      },
      status: defineTool(
        ctx,
        "status",
        "List active (and optionally terminal) GeminiAgent tasks owned by the current calling agent. When all=false and no active tasks exist, also returns recent_terminal_tasks so fast failures/completions remain visible; pass all=true or call get_task(task_id) for full history.",
        {
          type: "object",
          properties: {
            all: { type: "boolean", description: "Include completed/failed historical tasks (default false)." },
          },
        },
      ),
    },
  }
}
