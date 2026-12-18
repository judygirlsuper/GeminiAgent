import Foundation

/// 带版本号的 Gemini.app macOS 界面控件标识与中英文案集中常量表。
/// 仅收拢控件标识与文案，不改变任何既有判定语义。
enum GeminiUISelectors {
    static let version = "1.0.0"
    static let targetAppVersion = "1.153"

    // MARK: - Sidebar Status Badge (WindowAndSidebar.classifySidebarBadge)
    static let badgeSeparators = "，,·|\n；;"
    static let badgePendingExact: Set<String> = [
        "将在恢复联网后发送",
        "等待发送",
        "待发送",
        "will send when back online",
        "pending send",
        "queued to send",
    ]
    static let badgeFailedExact: Set<String> = [
        "发送失败",
        "任务失败",
        "失败",
        "failed",
        "failed to send",
        "task failed",
        "could not complete",
    ]
    static let badgeAttentionExact: Set<String> = [
        "需要注意",
        "需要确认",
        "needs attention",
        "requires attention",
    ]
    static let badgeInProgressExact: Set<String> = [
        "进行中",
        "正在生成",
        "正在运行",
        "in progress",
        "running",
        "working",
        "generating",
    ]
    static let badgeUnreadExact: Set<String> = [
        "未读",
        "有新消息",
        "unread",
    ]

    // MARK: - Composer & Toolbar Controls (WindowAndSidebar)
    static let composerDescSubstrings = [
        "分配任务",
        "接下来做什么",
        "问问",
        "Assign",
        "Ask",
    ]
    static let composerDescLowerSubstrings = [
        "what's next",
    ]
    static let composerHelpSubstrings = [
        "Gemini",
    ]

    static let stopButtonId = "stop_button"
    static let stopButtonExactLabels: Set<String> = [
        "stop generating",
        "stop response",
        "停止生成",
        "停止回答",
        "停止响应",
    ]

    static let folderButtonDescriptions: Set<String> = [
        "文件夹",
        "Folders",
        "Folder",
    ]

    static let removeFolderHelpExact: Set<String> = [
        "移除此选择",
        "Remove this selection",
    ]
    static let removeFolderDescExact = "移除"
    static let removeFolderHelpFallbackSubstring = "选择"

    // MARK: - Modal Dialogs (WindowAndSidebar)
    static let modalCancelExactIds: Set<String> = [
        "tab_stop_Cancel",
        "tab_stop_取消",
    ]
    static let modalCancelLowerIds: Set<String> = [
        "tab_stop_cancel",
    ]
    static let modalCancelLabels: Set<String> = [
        "cancel",
        "close",
        "dismiss",
        "取消",
        "关闭",
    ]

    static let modalConfirmExactIds: Set<String> = [
        "tab_stop_Confirm",
        "tab_stop_确认",
    ]
    static let modalConfirmLowerIds: Set<String> = [
        "tab_stop_confirm",
    ]
    static let modalConfirmForbiddenSubstrings = [
        "delete",
        "remove",
        "删除",
        "移除",
    ]
    static let modalConfirmAllowedLabels: Set<String> = [
        "confirm",
        "rename",
        "ok",
        "save",
        "确认",
        "确定",
        "重命名",
        "保存",
    ]

    static let renameModalLowerSubstrings = [
        "rename this chat",
        "rename chat",
        "rename conversation",
        "rename",
        "重命名此对话",
        "重命名对话",
        "重命名",
    ]

    // MARK: - Tool Confirmation Card & New Task Controls (PolicyAndConfirm)
    static let toolConfirmTitlePatterns = [
        #"^要运行\s*[“「『"]([^”」』"\r\n]+)[”」』"]\s*吗\s*[?？]$"#,
        #"^(?:Do you want to run|Run)\s+[“"]([^”"\r\n]+)[”"]\s*[?？]$"#,
    ]

    static let technicalButtonIdPrefix = "tab_stop_"

    static let forbiddenAllowScopeWords: Set<String> = [
        "always",
        "session",
        "remember",
        "forever",
        "all",
    ]
    static let forbiddenAllowScopeSubstrings = [
        "始终",
        "总是",
        "永久",
        "整个会话",
        "本会话",
        "记住",
        "不再询问",
        "全部",
        "所有",
    ]

    static let negativeAllowEnSubstrings = [
        "don't",
        "do not",
        "dont",
        "won't",
        "cannot",
        "can't",
    ]
    static let negativeAllowEnWords: Set<String> = [
        "not",
        "never",
        "deny",
        "decline",
        "reject",
        "cancel",
        "block",
        "disable",
        "refuse",
        "forbid",
        "no",
    ]
    static let negativeAllowZhSubstrings = [
        "不",
        "否",
        "拒绝",
        "取消",
        "禁止",
        "阻止",
        "勿",
        "别",
    ]

    static let explicitAllowOnceExactIds: Set<String> = [
        "tab_stop_允许一次",
    ]
    static let explicitAllowOnceLowerIds: Set<String> = [
        "tab_stop_allow_once",
    ]
    static let explicitAllowOnceExactLabels: Set<String> = [
        "允许一次",
        "仅允许一次",
    ]
    static let explicitAllowOnceLowerLabels: Set<String> = [
        "allow once",
    ]

    static let bareAllowExactIds: Set<String> = [
        "tab_stop_允许",
    ]
    static let bareAllowLowerIds: Set<String> = [
        "tab_stop_allow",
    ]
    static let bareAllowExactLabels: Set<String> = [
        "允许",
    ]
    static let bareAllowLowerLabels: Set<String> = [
        "allow",
    ]

    static let permanentAllowExactIds: Set<String> = [
        "tab_stop_始终允许",
        "tab_stop_允许整个会话",
        "tab_stop_本会话始终允许",
        "tab_stop_always_allow",
        "tab_stop_allow_always",
        "tab_stop_allow_session",
        "tab_stop_allow_for_session",
        "tab_stop_allow_all",
    ]
    static let permanentAllowEnPatterns = [
        #"^always\s+allow(?:\s+[a-z0-9 _-]{1,32})?$"#,
        #"^allow\s+(?:always|all|for\s+(?:this\s+)?session|in\s+(?:this\s+)?session)(?:\s+[a-z0-9 _-]{1,32})?$"#,
    ]
    static let permanentAllowZhPatterns = [
        #"^(?:始终|总是|永久)允许.{0,16}$"#,
        #"^(?:本会话|整个会话|本次会话|当前会话)(?:内|中)?(?:始终|全部)?允许.{0,12}$"#,
        #"^允许(?:整个会话|本会话|本次会话|全部|所有).{0,12}$"#,
    ]

    static let taskModeAssignButtonId = "chat-input-mode-assign"
    static let newChatMenuTitles: Set<String> = [
        "发起新对话",
        "New Chat",
        "New chat",
    ]
    static let newChatButtonDescriptions: Set<String> = [
        "发起新对话",
        "New chat",
        "New Chat",
    ]

    // MARK: - Optional Read-Only UI Model Name Detection
    static let modelControlRoles: Set<String> = [
        "AXButton",
        "AXPopUpButton",
        "AXMenuButton",
    ]
    static let modelControlIdSubstrings = [
        "model_picker",
        "model_selector",
        "model-picker",
        "model-selector",
        "model_switcher",
        "model-switcher",
        "chat-input-model",
        "selected_model",
    ]
    static let modelControlHintSubstrings = [
        "model",
        "模型",
    ]
    static let modelControlGenericLabels: Set<String> = [
        "model",
        "select model",
        "choose model",
        "switch model",
        "change model",
        "模型",
        "选择模型",
        "切换模型",
    ]
    static let modelControlExcludedSubstrings = [
        "upgrade",
        "subscribe",
        "升级",
        "订阅",
    ]
    static let modelLabelPatterns = [
        #"^(?:Gemini\s+)?\d+(?:\.\d+)?\s+(?:Pro|Flash|Ultra|Nano|Thinking)(?:\s+(?:Preview|Experimental|Thinking|Lite|Exp))?$"#,
        #"^(?:Fast|Thinking|Pro|Flash|快速|思考|思考型)$"#,
    ]
}
