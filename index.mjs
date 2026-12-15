// GeminiAgent tools plugin for Magpie: strict-background, zero-popup macOS Gemini.app
// Task Mode subagent tools exposed to every Magpie-connected agent via /mcp/magpie/tools.
import { invokeBridge } from "./magpie_plugin/bridge.mjs"

const defineTool = (pluginCtx, name, description, args) => ({
  description,
  args,
  async execute(input, execCtx) {
    return await invokeBridge(name, input, execCtx, pluginCtx)
  },
})

export const GeminiAgentTools = async (ctx = {}) => ({
  tool: {
    submit: defineTool(
      ctx,
      "submit",
      "Asynchronously submit a new Task Mode job to macOS Gemini.app (strict-background, zero-popup) managed by the local supervisor daemon; returns task_id immediately.",
      {
        type: "object",
        properties: {
          dir: { type: "string", description: "Absolute path to the target project directory." },
          brief_text: { type: "string", description: "Full task brief written to the out-of-band IPC file." },
          timeout_minutes: { type: "number", description: "Total timeout in minutes (0.1..60, default 15)." },
          isolation: {
            type: "string",
            enum: ["none", "worktree"],
            description: "Use 'none' for read-only analysis or 'worktree' for isolated Git edits.",
          },
          allow_dirty_base: { type: "boolean", description: "Allow creating a worktree from HEAD when the main repo is dirty (default false)." },
          reserve_minutes: { type: "number", description: "Minutes to reserve the slot for follow-ups after completion (0..60, default 0)." },
          quality_gate: { type: "boolean", description: "Require the five-section quality check headings in result.md (default false)." },
        },
        required: ["dir", "brief_text"],
      },
    ),
    submit_followup: defineTool(
      ctx,
      "submit_followup",
      "Asynchronously submit a follow-up prompt into an existing project conversation (conv_id) and return task_id immediately.",
      {
        type: "object",
        properties: {
          conv_id: { type: "string", description: "Existing conversation ID returned by an earlier task." },
          dir: { type: "string", description: "Absolute path to the target project directory." },
          text: { type: "string", description: "Follow-up task instructions." },
          timeout_minutes: { type: "number", description: "Total timeout in minutes (0.1..60, default 15)." },
          reserve_minutes: { type: "number", description: "Minutes to reserve the slot after completion (0..60, default 0)." },
        },
        required: ["conv_id", "dir", "text"],
      },
    ),
    get_task: defineTool(
      ctx,
      "get_task",
      "Inspect a task's current state, leased conv_id, waiting_tool_name (when manual approval is needed), and audit events.",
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
      "Read paginated immutable snapshot output (result.md) and optional Git worktree patch preview for a finished task.",
      {
        type: "object",
        properties: {
          task_id: { type: "string", description: "Task identifier." },
          offset_chars: { type: "integer", description: "Starting character offset (default 0)." },
          max_chars: { type: "integer", description: "Maximum characters per page (1..262144, default 32768)." },
          include_patch: { type: "boolean", description: "Include exported worktree patch preview when available (default false)." },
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
      "Return environment readiness, strict-background zero-popup policy, anti-abuse guardrails, and read-only observer health.",
      {
        type: "object",
        properties: {},
      },
    ),
    prepare_pool: defineTool(
      ctx,
      "prepare_pool",
      "Initialize background conversation slot(s) for an already-authorized folder in Gemini.app. Call ONLY after submit fails with slot_status='no_slots'.",
      {
        type: "object",
        properties: {
          dir: { type: "string", description: "Absolute path to the already-authorized project directory." },
          count: { type: "integer", description: "Number of background slots to initialize (1..4, default 1)." },
        },
        required: ["dir"],
      },
    ),
    dispatch: defineTool(
      ctx,
      "dispatch",
      "Synchronous wrapper: submit a new task and wait until terminal state to return its full snapshot and patch summary.",
      {
        type: "object",
        properties: {
          dir: { type: "string", description: "Absolute path to the target project directory." },
          brief_text: { type: "string", description: "Full task brief." },
          timeout: { type: "number", description: "Timeout in minutes (0.1..60, default 15)." },
          isolation: {
            type: "string",
            enum: ["none", "worktree"],
            description: "Use 'none' for read-only analysis or 'worktree' for isolated edits (default 'none').",
          },
        },
        required: ["dir", "brief_text"],
      },
    ),
    followup: defineTool(
      ctx,
      "followup",
      "Synchronous wrapper: send a follow-up in an existing conversation (conv_id) and wait until terminal state.",
      {
        type: "object",
        properties: {
          conv_id: { type: "string", description: "Existing conversation ID." },
          dir: { type: "string", description: "Absolute path to the target project directory." },
          text: { type: "string", description: "Follow-up prompt text." },
          timeout: { type: "number", description: "Timeout in minutes (0.1..60, default 15)." },
        },
        required: ["conv_id", "dir", "text"],
      },
    ),
    status: defineTool(
      ctx,
      "status",
      "List active (and optionally terminal) GeminiAgent tasks owned by the current calling agent.",
      {
        type: "object",
        properties: {
          all: { type: "boolean", description: "Include completed/failed historical tasks (default false)." },
        },
      },
    ),
  },
})
