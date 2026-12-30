using System;
using System.Collections.Generic;
using System.Text.RegularExpressions;

namespace GeminiAgentUia
{
    /// <summary>
    /// Centralized selector & copy table for Windows Gemini desktop app (Electron app-1.29.3).
    /// All string/class/ARIA checks match empirically captured UIA trees (strict C# 5.0 syntax).
    /// </summary>
    public static class GeminiUISelectors
    {
        public const string Version = "1.1.0";
        public const string TargetAppVersion = "1.29.3";
        public const string MainWindowClass = "Chrome_WidgetWin_1";
        public const string MainWindowTitle = "Gemini";
        public const string RootWebAreaId = "RootWebArea";
        public const string GeminiAppUrlPrefix = "https://gemini.google.com/app/";
        public const string GeminiBaseUrl = "https://gemini.google.com/";
        public const int MaxSlotTitleChars = 64;

        public static readonly string[] SidebarRegionNames = new string[] {
            "Side Navigation",
            "侧边导航栏",
            "侧边栏"
        };

        public static readonly string[] RecentChatsNavNames = new string[] {
            "Recent chats",
            "最近对话",
            "最近的对话",
            "对话"
        };

        public static readonly string[] CloseSidebarNames = new string[] {
            "Close sidebar",
            "收起侧边栏",
            "关闭侧边栏"
        };

        public static readonly string[] OpenSidebarNames = new string[] {
            "Open sidebar",
            "展开侧边栏",
            "打开侧边栏",
            "Main menu"
        };

        public static readonly string[] NewChatNames = new string[] {
            "New chat",
            "发起新对话",
            "新建对话"
        };

        public static readonly string[] SendButtonExactNames = new string[] {
            "Send message",
            "Send",
            "发送",
            "发送消息"
        };

        public static readonly string[] StopButtonExactNames = new string[] {
            "Stop response",
            "Stop generating",
            "Stop",
            "停止回答",
            "停止生成",
            "停止响应",
            "停止"
        };

        public static readonly string[] KnownEmptyComposerPlaceholders = new string[] {
            "Describe a task",
            "Ask a follow-up",
            "Ask Gemini",
            "Enter a prompt here",
            "描述任务",
            "描述一项任务",
            "继续追问",
            "提出追问",
            "问问 Gemini",
            "在此输入提示"
        };

        public static readonly string[] TaskModeButtonNames = new string[] {
            "Task",
            "任务"
        };

        public static readonly string[] UploadToolsNames = new string[] {
            "Upload & tools",
            "上传和工具",
            "上传与工具"
        };

        public static readonly string[] FolderMenuNames = new string[] {
            "Folder",
            "Folders",
            "Connected folders",
            "文件夹",
            "已连接的文件夹",
            "添加文件夹"
        };

        public static readonly string[] RemoveFolderNames = new string[] {
            "Remove attached folders",
            "移除已附加的文件夹",
            "移除此选择",
            "Remove this selection"
        };

        public static readonly string[] MoreOptionsPrefixes = new string[] {
            "More options for ",
            "更多选项："
        };

        public static readonly string[] RenameMenuNames = new string[] {
            "Rename",
            "重命名"
        };

        public static readonly string[] ModalCancelLabels = new string[] {
            "cancel",
            "close",
            "dismiss",
            "取消",
            "关闭"
        };

        public static readonly string[] ModalConfirmLabels = new string[] {
            "confirm",
            "rename",
            "ok",
            "save",
            "确认",
            "确定",
            "重命名",
            "保存"
        };

        public static readonly string[] ModalConfirmForbiddenSubstrings = new string[] {
            "delete",
            "remove",
            "删除",
            "移除"
        };

        public static readonly string[] RenameModalSubstrings = new string[] {
            "rename this chat",
            "rename chat",
            "rename conversation",
            "rename",
            "重命名此对话",
            "重命名对话",
            "重命名"
        };

        // Tool Confirmation patterns & strict allow-once guardrails (1:1 port of PolicyAndConfirm.swift)
        public static readonly string[] ToolConfirmTitlePatterns = new string[] {
            @"^要运行\s*[“「『""]([^”」』""\r\n]+)[”」』""]\s*吗\s*[?？]$",
            @"^(?:Do you want to run|Run)\s+[“""]([^”""\r\n]+)[”""]\s*[?？]$",
            @"^Allow Gemini to run\s+[“""]([^”""\r\n]+)[”""]\s*[?？]$",
            @"^允许 Gemini 运行\s*[“「『""]([^”」』""\r\n]+)[”」』""]\s*吗\s*[?？]$"
        };

        public const string TechnicalButtonIdPrefix = "tab_stop_";

        public static readonly HashSet<string> ForbiddenAllowScopeWords = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
            "always", "session", "remember", "forever", "all", "permanent", "workspace"
        };

        public static readonly string[] ForbiddenAllowScopeSubstrings = new string[] {
            "始终", "总是", "永久", "会话", "整个会话", "本会话", "本次会话", "当前会话", "此会话", "该会话", "当次会话", "全会话",
            "会话内", "会话期间", "记住", "不再询问", "全部", "所有"
        };

        public static readonly string[] NegativeAllowEnSubstrings = new string[] {
            "don't", "do not", "dont", "won't", "cannot", "can't"
        };

        public static readonly HashSet<string> NegativeAllowEnWords = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
            "not", "never", "deny", "decline", "reject", "cancel", "block", "disable", "refuse", "forbid", "no"
        };

        public static readonly string[] NegativeAllowZhSubstrings = new string[] {
            "不", "否", "拒绝", "取消", "禁止", "阻止", "勿", "别"
        };

        public static readonly HashSet<string> ExplicitAllowOnceExactIds = new HashSet<string>(StringComparer.Ordinal) {
            "tab_stop_允许一次", "tab_stop_仅允许一次"
        };

        public static readonly HashSet<string> ExplicitAllowOnceLowerIds = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
            "tab_stop_allow_once"
        };

        public static readonly HashSet<string> ExplicitAllowOnceExactLabels = new HashSet<string>(StringComparer.Ordinal) {
            "允许一次", "仅允许一次"
        };

        public static readonly HashSet<string> ExplicitAllowOnceLowerLabels = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
            "allow once"
        };

        public static readonly HashSet<string> BareAllowExactIds = new HashSet<string>(StringComparer.Ordinal) {
            "tab_stop_允许"
        };

        public static readonly HashSet<string> BareAllowLowerIds = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
            "tab_stop_allow"
        };

        public static readonly HashSet<string> BareAllowExactLabels = new HashSet<string>(StringComparer.Ordinal) {
            "允许"
        };

        public static readonly HashSet<string> BareAllowLowerLabels = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
            "allow"
        };

        public static readonly HashSet<string> PermanentAllowExactIds = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
            "tab_stop_始终允许", "tab_stop_允许整个会话", "tab_stop_本会话始终允许", "tab_stop_允许本次会话",
            "tab_stop_always_allow", "tab_stop_allow_always", "tab_stop_allow_session",
            "tab_stop_allow_for_session", "tab_stop_allow_this_session", "tab_stop_allow_all"
        };

        public static readonly string[] PermanentAllowEnPatterns = new string[] {
            @"^always\s+allow(?:\s+[a-z0-9 _-]{1,32})?$",
            @"^allow\s+(?:always|all|for\s+(?:this\s+|current\s+)?session|in\s+(?:this\s+|current\s+)?session|this\s+session)(?:\s+[a-z0-9 _-]{1,32})?$"
        };

        public static readonly string[] PermanentAllowZhPatterns = new string[] {
            @"^(?:始终|总是|永久)允许.{0,16}$",
            @"^(?:本会话|整个会话|本次会话|当前会话|此会话|该会话|当次会话|会话)(?:内|中|期间)?(?:始终|全部)?允许.{0,12}$",
            @"^允许(?:整个会话|本会话|本次会话|当前会话|此会话|该会话|当次会话|会话|全部|所有).{0,12}$"
        };

        // Sidebar Badge exact segment matching (ported from UISelectors.swift)
        public static readonly char[] BadgeSeparators = new char[] { '，', ',', '·', '|', '\n', '；', ';' };

        public static readonly HashSet<string> BadgePendingExact = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
            "将在恢复联网后发送", "等待发送", "待发送", "will send when back online", "pending send", "queued to send"
        };

        public static readonly HashSet<string> BadgeFailedExact = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
            "发送失败", "任务失败", "失败", "failed", "failed to send", "task failed", "could not complete"
        };

        public static readonly HashSet<string> BadgeAttentionExact = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
            "需要注意", "需要确认", "needs attention", "requires attention"
        };

        public static readonly HashSet<string> BadgeInProgressExact = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
            "进行中", "正在生成", "正在运行", "in progress", "running", "working", "generating"
        };

        public static readonly HashSet<string> BadgeUnreadExact = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
            "未读", "有新消息", "unread"
        };

        public static bool IsGeminiWebOriginUrl(string url)
        {
            if (string.IsNullOrEmpty(url)) return false;
            return Regex.IsMatch(url.Trim(), @"^https://gemini\.google\.com(?:/|[?#]|$)", RegexOptions.IgnoreCase);
        }

        public static bool IsGeminiNewChatWebUrl(string url)
        {
            if (string.IsNullOrEmpty(url)) return false;
            if (!string.IsNullOrEmpty(ExtractConversationIdFromUrl(url))) return false;
            return Regex.IsMatch(url.Trim(), @"^https://gemini\.google\.com(?:(?:/|/app/?)|/u/\d+/app/?)?(?:[?#].*)?$", RegexOptions.IgnoreCase);
        }

        public static string ExtractConversationIdFromUrl(string url)
        {
            if (string.IsNullOrEmpty(url)) return "";
            Match m = Regex.Match(url.Trim(), @"^https://gemini\.google\.com(?:/u/\d+)?/app/(?:c_)?([0-9a-fA-F]{1,32})(?:[/?#]|$)", RegexOptions.IgnoreCase);
            if (!m.Success) return "";
            return "c_" + m.Groups[1].Value.ToLowerInvariant();
        }

        public static string NormalizeConversationId(string convId)
        {
            if (string.IsNullOrEmpty(convId)) return "";
            string s = convId.Trim();
            if (s.StartsWith("https://", StringComparison.OrdinalIgnoreCase) ||
                s.StartsWith("http://", StringComparison.OrdinalIgnoreCase) ||
                s.IndexOf("://", StringComparison.Ordinal) >= 0)
            {
                return ExtractConversationIdFromUrl(s);
            }
            if (s.StartsWith("sidebar.conversation.", StringComparison.OrdinalIgnoreCase))
            {
                s = s.Substring("sidebar.conversation.".Length);
            }
            if (s.StartsWith("c_", StringComparison.OrdinalIgnoreCase))
            {
                string hexPart = s.Substring(2);
                if (Regex.IsMatch(hexPart, @"^[0-9a-fA-F]{1,32}$"))
                {
                    return "c_" + hexPart.ToLowerInvariant();
                }
                return "";
            }
            if (Regex.IsMatch(s, @"^[0-9a-fA-F]{1,32}$"))
            {
                return "c_" + s.ToLowerInvariant();
            }
            return s;
        }

        public static string ConversationHexSuffix(string convId)
        {
            string norm = NormalizeConversationId(convId);
            if (norm.StartsWith("c_", StringComparison.OrdinalIgnoreCase))
            {
                return norm.Substring(2).ToLowerInvariant();
            }
            return norm.ToLowerInvariant();
        }

        public static string ExtractModelNameFromPickerLabel(string name)
        {
            if (string.IsNullOrEmpty(name)) return null;
            Match m = Regex.Match(name, @"(?:currently|当前为|当前[：:])\s*(.+)$", RegexOptions.IgnoreCase);
            if (m.Success)
            {
                string picked = m.Groups[1].Value.Trim();
                if (!string.IsNullOrEmpty(picked)) return picked;
            }
            return null;
        }

        public static string ExtractToolConfirmationName(string text)
        {
            if (string.IsNullOrEmpty(text)) return null;
            string title = text.Trim();
            for (int i = 0; i < ToolConfirmTitlePatterns.Length; i++)
            {
                Match m = Regex.Match(title, ToolConfirmTitlePatterns[i], RegexOptions.IgnoreCase);
                if (m.Success && m.Groups.Count > 1)
                {
                    return m.Groups[1].Value;
                }
            }
            return null;
        }

        public static bool IsRenameModalText(string text)
        {
            if (string.IsNullOrEmpty(text)) return false;
            string trimmed = text.Trim();
            if (trimmed.Length == 0) return false;
            if (ExtractToolConfirmationName(trimmed) != null) return false;
            string low = trimmed.ToLowerInvariant();
            for (int i = 0; i < ModalConfirmForbiddenSubstrings.Length; i++)
            {
                if (low.Contains(ModalConfirmForbiddenSubstrings[i])) return false;
            }
            for (int i = 0; i < RenameModalSubstrings.Length; i++)
            {
                if (low.Contains(RenameModalSubstrings[i])) return true;
            }
            return false;
        }

        public static string ClassifySidebarBadge(string desc)
        {
            if (string.IsNullOrEmpty(desc)) return BadgeNames.Unknown;
            string trimmed = desc.Trim();
            if (trimmed.Length == 0) return BadgeNames.Unknown;

            string[] parts = trimmed.Split(BadgeSeparators, StringSplitOptions.RemoveEmptyEntries);
            List<string> segs = new List<string>();
            for (int i = 0; i < parts.Length; i++)
            {
                string s = parts[i].Trim().ToLowerInvariant();
                if (s.Length > 0) segs.Add(s);
            }
            if (segs.Count == 0) return BadgeNames.Unknown;

            HashSet<string> matched = new HashSet<string>(StringComparer.Ordinal);
            for (int i = 0; i < segs.Count; i++)
            {
                string b = ExactBadgeForSegment(segs[i]);
                if (b != null) matched.Add(b);
            }
            if (matched.Count > 1) return BadgeNames.Unknown;
            string tail = ExactBadgeForSegment(segs[segs.Count - 1]);
            return tail != null ? tail : BadgeNames.None;
        }

        public static string StripSidebarBadgeSuffix(string desc)
        {
            if (string.IsNullOrEmpty(desc)) return "";
            string cur = desc.Trim();
            while (cur.Length > 0)
            {
                int lastSep = cur.LastIndexOfAny(BadgeSeparators);
                if (lastSep <= 0) break;
                string tail = cur.Substring(lastSep + 1).Trim();
                if (tail.Length == 0)
                {
                    cur = cur.Substring(0, lastSep).Trim();
                    continue;
                }
                if (ExactBadgeForSegment(tail.ToLowerInvariant()) != null)
                {
                    cur = cur.Substring(0, lastSep).Trim();
                    continue;
                }
                break;
            }
            return cur;
        }

        private static string ExactBadgeForSegment(string seg)
        {
            if (BadgePendingExact.Contains(seg)) return BadgeNames.PendingSend;
            if (BadgeFailedExact.Contains(seg)) return BadgeNames.Failed;
            if (BadgeAttentionExact.Contains(seg)) return BadgeNames.NeedsAttention;
            if (BadgeInProgressExact.Contains(seg)) return BadgeNames.InProgress;
            if (BadgeUnreadExact.Contains(seg)) return BadgeNames.Unread;
            return null;
        }

        public static bool IsStableStoppedBadge(string badge)
        {
            return badge == BadgeNames.None || badge == BadgeNames.Unread || badge == BadgeNames.Failed;
        }

        public static bool IsPreSendIdleBadge(string badge)
        {
            return badge == BadgeNames.None || badge == BadgeNames.Unread;
        }

        public static string ClassifyStopFailureMessage(
            bool convFound,
            bool convSelected,
            bool sawUncertain,
            bool sawStopButton,
            string lastBadge)
        {
            if (!convFound) return "conversation_lost_during_stop";
            if (!convSelected) return "conversation_deselected_during_stop";
            if (sawUncertain) return "stop_verification_uncertain";
            if (!sawStopButton && lastBadge == BadgeNames.InProgress) return "stop_button_absent_while_in_progress";
            if (lastBadge == BadgeNames.NeedsAttention) return "stop_blocked_by_pending_approval";
            if (lastBadge == BadgeNames.PendingSend) return "stop_blocked_by_pending_send";
            if (lastBadge == BadgeNames.Unknown) return "stop_badge_unknown";
            return "stop_timeout";
        }
    }
}
