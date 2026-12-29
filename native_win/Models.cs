using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text;

namespace GeminiAgentUia
{
    public enum HelperExitCode
    {
        Ok = 0,
        InternalError = 1,
        InvalidArgs = 2,
        MissingAccessibility = 10,
        AppUnavailable = 11,
        StrictBackgroundBlocked = 12,
        UnmountedOrNoSlot = 13,
        SendFailed = 14,
        SubmissionUnknown = 16,
        WaitingApproval = 17,
        SlotUnhealthy = 18,
        ConversationLost = 19,
        AccountAmbiguous = 20
    }

    public static class RunPolicyNames
    {
        public const string StrictBackground = "strict-background";
        public const string ExplicitSetup = "explicit-setup";
    }

    public static class AccountStateNames
    {
        public const string Resolved = "resolved";
        public const string SingleAccountVerified = "single_account_verified";
        public const string AmbiguousOrMissing = "ambiguous_or_missing";
    }

    public static class BadgeNames
    {
        public const string Unread = "unread";
        public const string InProgress = "inProgress";
        public const string PendingSend = "pendingSend";
        public const string NeedsAttention = "needsAttention";
        public const string Failed = "failed";
        public const string None = "none";
        public const string Unknown = "unknown";
    }

    public sealed class JSONResult
    {
        public bool ok;
        public int code;
        public string policy;
        public string message;
        public string error;
        public int? ax_error_code;

        public bool? trusted;
        public string host_app;
        public bool? gemini_installed;
        public bool? gemini_running;
        public bool? main_window_available;
        public bool? sidebar_visible;

        public string account_state;
        public string active_user_alias;
        public List<string> connected_folders;
        public string folder_mode;
        public string mount_dir;
        public string target_dir;

        public string conv_id;
        public List<string> candidate_conv_ids;
        public bool? conv_found;
        public bool? conv_selected;
        public string badge;
        public bool? in_progress;
        public bool? pending_send;
        public bool? needs_attention;
        public bool? failed_badge;
        public bool? has_stop_button;
        public string stop_button_state;
        public bool? account_verified;
        public string sidebar_desc;
        public string display_name;
        public bool? renamed;
        public string rename_warning;
        public bool? modal_dismissed;
        public string modal_kind;
        public string modal_diagnostic;

        public string submission_state;
        public bool? draft_protected;
        public int? draft_len;
        public bool? stopped;

        public string waiting_tool_name;
        public string tool_allowed;
        public bool? backup_skipped;
        public string ui_model_name;

        public bool? desktop_restored;
        public List<string> restore_steps;
        public double? elapsed_ms;

        public string ToJson()
        {
            StringBuilder sb = new StringBuilder();
            sb.Append('{');
            bool first = true;
            WriteBool(sb, ref first, "ok", ok);
            WriteInt(sb, ref first, "code", code);
            WriteOptStr(sb, ref first, "policy", policy);
            WriteOptStr(sb, ref first, "message", message);
            WriteOptStr(sb, ref first, "error", error);
            if (ax_error_code.HasValue) WriteInt(sb, ref first, "ax_error_code", ax_error_code.Value);

            if (trusted.HasValue) WriteBool(sb, ref first, "trusted", trusted.Value);
            WriteOptStr(sb, ref first, "host_app", host_app);
            if (gemini_installed.HasValue) WriteBool(sb, ref first, "gemini_installed", gemini_installed.Value);
            if (gemini_running.HasValue) WriteBool(sb, ref first, "gemini_running", gemini_running.Value);
            if (main_window_available.HasValue) WriteBool(sb, ref first, "main_window_available", main_window_available.Value);
            if (sidebar_visible.HasValue) WriteBool(sb, ref first, "sidebar_visible", sidebar_visible.Value);

            WriteOptStr(sb, ref first, "account_state", account_state);
            WriteOptStr(sb, ref first, "active_user_alias", active_user_alias);
            if (connected_folders != null) WriteStrList(sb, ref first, "connected_folders", connected_folders);
            WriteOptStr(sb, ref first, "folder_mode", folder_mode);
            WriteOptStr(sb, ref first, "mount_dir", mount_dir);
            WriteOptStr(sb, ref first, "target_dir", target_dir);

            WriteOptStr(sb, ref first, "conv_id", conv_id);
            if (candidate_conv_ids != null) WriteStrList(sb, ref first, "candidate_conv_ids", candidate_conv_ids);
            if (conv_found.HasValue) WriteBool(sb, ref first, "conv_found", conv_found.Value);
            if (conv_selected.HasValue) WriteBool(sb, ref first, "conv_selected", conv_selected.Value);
            WriteOptStr(sb, ref first, "badge", badge);
            if (in_progress.HasValue) WriteBool(sb, ref first, "in_progress", in_progress.Value);
            if (pending_send.HasValue) WriteBool(sb, ref first, "pending_send", pending_send.Value);
            if (needs_attention.HasValue) WriteBool(sb, ref first, "needs_attention", needs_attention.Value);
            if (failed_badge.HasValue) WriteBool(sb, ref first, "failed_badge", failed_badge.Value);
            if (has_stop_button.HasValue) WriteBool(sb, ref first, "has_stop_button", has_stop_button.Value);
            WriteOptStr(sb, ref first, "stop_button_state", stop_button_state);
            if (account_verified.HasValue) WriteBool(sb, ref first, "account_verified", account_verified.Value);
            WriteOptStr(sb, ref first, "sidebar_desc", sidebar_desc);
            WriteOptStr(sb, ref first, "display_name", display_name);
            if (renamed.HasValue) WriteBool(sb, ref first, "renamed", renamed.Value);
            WriteOptStr(sb, ref first, "rename_warning", rename_warning);
            if (modal_dismissed.HasValue) WriteBool(sb, ref first, "modal_dismissed", modal_dismissed.Value);
            WriteOptStr(sb, ref first, "modal_kind", modal_kind);
            WriteOptStr(sb, ref first, "modal_diagnostic", modal_diagnostic);

            WriteOptStr(sb, ref first, "submission_state", submission_state);
            if (draft_protected.HasValue) WriteBool(sb, ref first, "draft_protected", draft_protected.Value);
            if (draft_len.HasValue) WriteInt(sb, ref first, "draft_len", draft_len.Value);
            if (stopped.HasValue) WriteBool(sb, ref first, "stopped", stopped.Value);

            WriteOptStr(sb, ref first, "waiting_tool_name", waiting_tool_name);
            WriteOptStr(sb, ref first, "tool_allowed", tool_allowed);
            if (backup_skipped.HasValue) WriteBool(sb, ref first, "backup_skipped", backup_skipped.Value);
            WriteOptStr(sb, ref first, "ui_model_name", ui_model_name);

            if (desktop_restored.HasValue) WriteBool(sb, ref first, "desktop_restored", desktop_restored.Value);
            if (restore_steps != null) WriteStrList(sb, ref first, "restore_steps", restore_steps);
            if (elapsed_ms.HasValue) WriteDouble(sb, ref first, "elapsed_ms", elapsed_ms.Value);

            sb.Append('}');
            return sb.ToString();
        }

        private static void WriteSep(StringBuilder sb, ref bool first, string key)
        {
            if (!first) sb.Append(',');
            first = false;
            AppendJsonString(sb, key);
            sb.Append(':');
        }

        private static void WriteBool(StringBuilder sb, ref bool first, string key, bool val)
        {
            WriteSep(sb, ref first, key);
            sb.Append(val ? "true" : "false");
        }

        private static void WriteInt(StringBuilder sb, ref bool first, string key, int val)
        {
            WriteSep(sb, ref first, key);
            sb.Append(val.ToString(CultureInfo.InvariantCulture));
        }

        private static void WriteDouble(StringBuilder sb, ref bool first, string key, double val)
        {
            if (double.IsNaN(val) || double.IsInfinity(val)) return;
            WriteSep(sb, ref first, key);
            sb.Append(val.ToString("0.#", CultureInfo.InvariantCulture));
        }

        private static void WriteOptStr(StringBuilder sb, ref bool first, string key, string val)
        {
            if (val == null) return;
            WriteSep(sb, ref first, key);
            AppendJsonString(sb, val);
        }

        private static void WriteStrList(StringBuilder sb, ref bool first, string key, List<string> items)
        {
            WriteSep(sb, ref first, key);
            sb.Append('[');
            for (int i = 0; i < items.Count; i++)
            {
                if (i > 0) sb.Append(',');
                AppendJsonString(sb, items[i] ?? "");
            }
            sb.Append(']');
        }

        public static void AppendJsonString(StringBuilder sb, string s)
        {
            sb.Append('"');
            if (s != null)
            {
                for (int i = 0; i < s.Length; i++)
                {
                    char c = s[i];
                    switch (c)
                    {
                        case '"': sb.Append("\\\""); break;
                        case '\\': sb.Append("\\\\"); break;
                        case '\b': sb.Append("\\b"); break;
                        case '\f': sb.Append("\\f"); break;
                        case '\n': sb.Append("\\n"); break;
                        case '\r': sb.Append("\\r"); break;
                        case '\t': sb.Append("\\t"); break;
                        default:
                            if (c < 0x20)
                            {
                                sb.AppendFormat(CultureInfo.InvariantCulture, "\\u{0:x4}", (int)c);
                            }
                            else
                            {
                                sb.Append(c);
                            }
                            break;
                    }
                }
            }
            sb.Append('"');
        }
    }

    public static class AppPaths
    {
        public static string LocalAppData()
        {
            string v = Environment.GetEnvironmentVariable("LOCALAPPDATA");
            if (!string.IsNullOrEmpty(v)) return v;
            return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), "AppData", "Local");
        }

        public static string DefaultGeminiLauncherExe()
        {
            return Path.Combine(LocalAppData(), "Google", "Gemini", "Gemini.exe");
        }

        public static string DefaultAccountConfigPath()
        {
            return Path.Combine(LocalAppData(), "Google", "Gemini", "Config", "account_config");
        }

        public static string DefaultConnectedFoldersJsonPath()
        {
            return Path.Combine(LocalAppData(), "Gemini", "connected_folders.json");
        }
    }
}
