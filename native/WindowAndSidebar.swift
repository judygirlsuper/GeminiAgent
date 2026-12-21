import Cocoa
import ApplicationServices
import Foundation

let kMainWindowMinHeight: CGFloat = 200
let kSidebarScrollStep: Double = 0.08
let kSidebarMaxScrollSteps = 25
let kSidebarScrollSettleUs: UInt32 = 150_000
let kSidebarScrollRestoreUs: UInt32 = 100_000
let kConvSwitchTimeoutSec: Double = 2.0

struct SidebarConvItem {
    var id: String
    var desc: String
    var badge: ConversationBadge
    var element: AXUIElement
}

func getGeminiApp() -> NSRunningApplication? {
    return NSRunningApplication.runningApplications(withBundleIdentifier: kGeminiBundleID).first
}

/// 仅在 explicit-setup 策略下允许冷启动 Gemini.app；strict-background 严格拒绝自动启动。
func resolveGeminiApp(policy: RunPolicy) -> (app: NSRunningApplication?, error: String?, code: HelperExitCode) {
    if let running = getGeminiApp() {
        return (running, nil, .ok)
    }
    guard FileManager.default.fileExists(atPath: kGeminiAppPath) else {
        return (nil, "未安装 /Applications/Gemini.app", .appUnavailable)
    }
    if policy == .strictBackground {
        return (nil, "strict-background 策略禁止自动启动未运行的 Gemini.app，请先手动打开 Gemini.app 后重试", .strictBackgroundBlocked)
    }
    _ = runProcessSilent("/usr/bin/open", ["-g", "-j", "-a", kGeminiAppPath])
    _ = waitUntil(timeoutSec: 15.0, intervalMs: 250) { getGeminiApp() != nil }
    usleep(800_000)
    if let app = getGeminiApp() {
        return (app, nil, .ok)
    }
    return (nil, "启动 /Applications/Gemini.app 超时", .appUnavailable)
}

/// 严格定位唯一 Gemini 主窗口：若存在多个同名主窗口（或多个无名标准窗口歧义），保守返回 nil 绝不盲选首个候选！
func getMainWindow(_ axApp: AXUIElement) -> AXUIElement? {
    let windows = axAttr(axApp, kAXWindowsAttribute) as? [AXUIElement] ?? []
    let candidates = windows.filter { w in
        let sub = axString(w, kAXSubroleAttribute)
        let id = axString(w, "AXIdentifier")
        if sub != "AXStandardWindow" || id == "open-panel" { return false }
        if let f = axFrame(w), f.height < kMainWindowMinHeight { return false }
        return true
    }
    let named = candidates.filter {
        let t = axString($0, kAXTitleAttribute)
        return t == "Gemini" || t.hasPrefix("Gemini -") || t.hasPrefix("Gemini –") || t.hasPrefix("Gemini —")
    }
    if named.count == 1 {
        return named[0]
    }
    if named.count > 1 {
        return nil
    }
    return candidates.count == 1 ? candidates[0] : nil
}

/// 仅在 explicit-setup 下允许无主窗口时建窗；strict-background 严格禁止打开窗口或发 newchat。
func resolveMainWindow(_ axApp: AXUIElement, app: NSRunningApplication, policy: RunPolicy) -> (window: AXUIElement?, error: String?, code: HelperExitCode) {
    if let mw = getMainWindow(axApp) {
        return (mw, nil, .ok)
    }
    if policy == .strictBackground {
        return (nil, "strict-background 策略禁止在无主窗口时自动建窗或调用 newchat，请先保留 Gemini 主窗口（可隐藏或最小化）", .strictBackgroundBlocked)
    }
    let wasHidden = app.isHidden
    var created = false
    if let mb = axElementAttr(axApp, kAXMenuBarAttribute) {
        let openTitles = Set(["打开应用", "Open App", "Open Gemini"])
        if let openItem = axFind(mb, maxDepth: 4, pred: { openTitles.contains(axString($0, kAXTitleAttribute)) }) {
            axPress(openItem)
            created = waitUntil(timeoutSec: 5.0, intervalMs: 120) { getMainWindow(axApp) != nil }
        }
    }
    if !created {
        _ = runProcessSilent("/usr/bin/open", ["-g", "googlegemini://newchat"])
        created = waitUntil(timeoutSec: 8.0, intervalMs: 150) { getMainWindow(axApp) != nil }
    }
    guard let mw = getMainWindow(axApp) else {
        return (nil, "未能打开 Gemini 主窗口", .appUnavailable)
    }
    if wasHidden {
        _ = AXUIElementSetAttributeValue(axApp, kAXHiddenAttribute as CFString, kCFBooleanTrue)
    } else {
        _ = AXUIElementSetAttributeValue(mw, kAXMinimizedAttribute as CFString, kCFBooleanTrue)
    }
    return (getMainWindow(axApp) ?? mw, nil, .ok)
}

func findSplitGroupChildren(_ mw: AXUIElement) -> [AXUIElement] {
    guard let split = axFind(mw, maxDepth: 4, pred: { axString($0, kAXRoleAttribute) == "AXSplitGroup" }) else {
        return []
    }
    return axChildren(split)
}

func findSidebarContainer(_ mw: AXUIElement) -> AXUIElement? {
    let panes = findSplitGroupChildren(mw).filter { axString($0, kAXRoleAttribute) != "AXSplitter" }
    return panes.first
}

func findContentContainer(_ mw: AXUIElement) -> AXUIElement? {
    let panes = findSplitGroupChildren(mw).filter { axString($0, kAXRoleAttribute) != "AXSplitter" }
    return panes.count >= 2 ? panes[1] : nil
}

/// 严格三态定位会话正文内容容器（跳过 macOS AXSplitGroup 中的 AXSplitter 分隔条）：
/// 定位 AXSplitGroup 或读取其子节点/角色遇 AXError/畸形数组时返回 .uncertain，绝不静默折叠！
func findContentContainerStrict(_ mw: AXUIElement) -> AXStrictSearchResult {
    let splitRes = axFindStrictChecked(mw, maxDepth: 4, pred: { el in
        switch axReadString(el, kAXRoleAttribute) {
        case .value(let role):
            return .matched(role == "AXSplitGroup")
        case .missing:
            return .matched(false)
        case .failure(let err):
            return err == .attributeUnsupported ? .matched(false) : .uncertain(err)
        }
    })
    switch splitRes {
    case .notFound:
        return .notFound
    case .uncertain(let err):
        return .uncertain(err)
    case .found(let split):
        var raw: AnyObject?
        let err = AXUIElementCopyAttributeValue(split, kAXChildrenAttribute as CFString, &raw)
        if err != .success {
            if err == .noValue || err == .attributeUnsupported {
                return .notFound
            }
            return .uncertain(err)
        }
        guard let rawVal = raw else { return .notFound }
        guard let arr = rawVal as? [AnyObject] else { return .uncertain(.illegalArgument) }
        let children = arr.compactMap { axAsElement($0) }
        if children.count != arr.count {
            return .uncertain(.illegalArgument)
        }
        var panes: [AXUIElement] = []
        for child in children {
            switch axReadString(child, kAXRoleAttribute) {
            case .value(let role):
                if role != "AXSplitter" {
                    panes.append(child)
                }
            case .missing:
                panes.append(child)
            case .failure(let rErr):
                if rErr == .attributeUnsupported {
                    panes.append(child)
                } else {
                    return .uncertain(rErr)
                }
            }
        }
        return panes.count >= 2 ? .found(panes[1]) : .notFound
    }
}

/// 严格验证 node 的祖先链严格归属于 ancestor 内部（遇到属性读失败保守返回 false）。
func isDescendantStrict(_ node: AXUIElement, of ancestor: AXUIElement, maxHops: Int = 20) -> Bool {
    if CFEqual(node, ancestor) { return true }
    var cur = node
    for _ in 0..<maxHops {
        switch axReadAttr(cur, kAXParentAttribute) {
        case .value(let obj):
            guard let parent = axAsElement(obj) else { return false }
            if CFEqual(parent, ancestor) { return true }
            cur = parent
        case .missing, .failure(_):
            return false
        }
    }
    return false
}

/// 对齐 Gemini.app v1.153 Mach-O `ConversationStatusBadge` 五种徽标态的严格解析：
/// - 彻底移除任何 `hasPrefix` 模糊匹配；
/// - 仅按标准分隔符拆段后精确匹配尾段（或单段整串）的完整徽标词；
/// - 若非尾段与其他段出现相互冲突的状态词，保守返回 `.unknown`，杜绝普通会话标题误分类！
func classifySidebarBadge(_ desc: String) -> ConversationBadge {
    let trimmed = desc.trimmingCharacters(in: .whitespacesAndNewlines)
    if trimmed.isEmpty { return .none }

    let seps = CharacterSet(charactersIn: GeminiUISelectors.badgeSeparators)
    let segments = trimmed
        .components(separatedBy: seps)
        .map { $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() }
        .filter { !$0.isEmpty }
    guard let lastSeg = segments.last else { return .none }

    func exactBadge(for seg: String) -> ConversationBadge? {
        if GeminiUISelectors.badgePendingExact.contains(seg) { return .pendingSend }
        if GeminiUISelectors.badgeFailedExact.contains(seg) { return .failed }
        if GeminiUISelectors.badgeAttentionExact.contains(seg) { return .needsAttention }
        if GeminiUISelectors.badgeInProgressExact.contains(seg) { return .inProgress }
        if GeminiUISelectors.badgeUnreadExact.contains(seg) { return .unread }
        return nil
    }

    // 收集所有恰好等于完整状态词的语义段：若存在两个及以上相互冲突的状态段，保守返回 .unknown
    let matchedBadges = segments.compactMap { exactBadge(for: $0) }
    let uniqueMatched = Set(matchedBadges)
    if uniqueMatched.count > 1 {
        return .unknown
    }
    // 仅接受单段精确匹配或尾段精确匹配（避免把前段标题当作状态徽标）
    if let tailBadge = exactBadge(for: lastSeg) {
        return tailBadge
    }
    return .none
}

/// 严格从侧边栏会话按钮读取 AXDescription 与徽标：AX 属性读取失败必须返回 .unknown，绝不静默当成 .none！
func readSidebarItemDescriptionAndBadge(_ btn: AXUIElement) -> (desc: String, badge: ConversationBadge) {
    switch axReadString(btn, kAXDescriptionAttribute) {
    case .value(let raw):
        return (raw, classifySidebarBadge(raw))
    case .missing:
        // 若 description 缺失，再验证该元素至少能读出 AXIdentifier（否则视作 AX 失效返回 .unknown）
        if case .value(_) = axReadString(btn, "AXIdentifier") {
            return ("", .none)
        }
        return ("", .unknown)
    case .failure(_):
        return ("", .unknown)
    }
}

/// 纯函数：判断给定徽标态是否可作为「确认已停止」的稳定非活跃态（明确排斥 pendingSend / unknown / inProgress / needsAttention）。
func isStableStoppedBadge(_ badge: ConversationBadge) -> Bool {
    return badge == .none || badge == .unread || badge == .failed
}

/// 纯函数：检查当前账号已授权目录列表中是否存在与目标目录同 basename 的歧义路径。
func hasDuplicateFolderBasename(targetCanonical: String, connectedFolders: [String]) -> Bool {
    let base = URL(fileURLWithPath: targetCanonical).lastPathComponent
    guard !base.isEmpty else { return false }
    let matches = Set(connectedFolders.map { canonicalPath($0) }).filter {
        URL(fileURLWithPath: $0).lastPathComponent == base
    }
    return matches.count > 1
}

func hasAnySidebarConversation(_ mw: AXUIElement) -> Bool {
    let root = findSidebarContainer(mw) ?? mw
    let depthLimit = (root === mw) ? 16 : 12
    return axFind(root, maxDepth: depthLimit, pred: { el in
        axString(el, kAXRoleAttribute) == "AXButton" &&
        axString(el, "AXIdentifier").hasPrefix("sidebar.conversation.")
    }) != nil
}

/// strict-background 严禁主动展开被用户折叠的侧栏；仅 explicit-setup 允许按 sidebar_toggle。
func checkOrEnsureSidebarVisible(_ axApp: AXUIElement, policy: RunPolicy) -> (ok: Bool, error: String?, code: HelperExitCode) {
    guard let mw = getMainWindow(axApp) else {
        return (false, "主窗口不可用", .appUnavailable)
    }
    if hasAnySidebarConversation(mw) {
        return (true, nil, .ok)
    }
    if policy == .strictBackground {
        return (false, "strict-background 策略禁止自动展开已折叠的侧边栏，请在 Gemini.app 中保持侧边栏可见", .strictBackgroundBlocked)
    }
    if let toggle = axFind(mw, maxDepth: 10, pred: { axString($0, "AXIdentifier") == "sidebar_toggle" }) {
        axPress(toggle)
        let ok = waitUntil(timeoutSec: 1.5, intervalMs: 80) {
            guard let w = getMainWindow(axApp) else { return false }
            return hasAnySidebarConversation(w)
        }
        if ok { return (true, nil, .ok) }
    }
    return (false, "未能展开或读取 Gemini 侧边栏会话列表", .appUnavailable)
}

func listSidebarConversations(_ mw: AXUIElement) -> [SidebarConvItem] {
    let root = findSidebarContainer(mw) ?? mw
    let depthLimit = (root === mw) ? 16 : 12
    var buttons: [AXUIElement] = []
    axFindAll(root, maxDepth: depthLimit, pred: { el in
        axString(el, kAXRoleAttribute) == "AXButton" &&
        axString(el, "AXIdentifier").hasPrefix("sidebar.conversation.")
    }, out: &buttons)
    return buttons.map { btn in
        let parsed = readSidebarItemDescriptionAndBadge(btn)
        return SidebarConvItem(
            id: axString(btn, "AXIdentifier"),
            desc: parsed.desc,
            badge: parsed.badge,
            element: btn
        )
    }
}

func findSidebarConversationById(_ mw: AXUIElement, convId: String) -> SidebarConvItem? {
    let root = findSidebarContainer(mw) ?? mw
    let depthLimit = (root === mw) ? 16 : 12
    guard let btn = axFind(root, maxDepth: depthLimit, pred: { el in
        axString(el, kAXRoleAttribute) == "AXButton" &&
        axString(el, "AXIdentifier") == convId
    }) else {
        return nil
    }
    let parsed = readSidebarItemDescriptionAndBadge(btn)
    return SidebarConvItem(id: convId, desc: parsed.desc, badge: parsed.badge, element: btn)
}

func isElementOrRowSelected(_ btn: AXUIElement) -> Bool {
    if axBool(btn, kAXSelectedAttribute) == true { return true }
    if axBool(btn, kAXValueAttribute) == true || axString(btn, kAXValueAttribute) == "1" { return true }
    var cur: AXUIElement? = btn
    for _ in 0..<3 {
        guard let parent = cur.flatMap({ axParent($0) }) else { break }
        let role = axString(parent, kAXRoleAttribute)
        if role == "AXRow" || role == "AXCell" || role == "AXGroup" {
            if axBool(parent, kAXSelectedAttribute) == true { return true }
        }
        if role == "AXOutline" || role == "AXScrollArea" { break }
        cur = parent
    }
    return false
}

func findSidebarScrollArea(_ mw: AXUIElement) -> AXUIElement? {
    if let sidebar = findSidebarContainer(mw),
       let area = axFind(sidebar, maxDepth: 6, pred: { axString($0, kAXRoleAttribute) == "AXScrollArea" }) {
        return area
    }
    return axFind(mw, maxDepth: 14, pred: { el in
        guard axString(el, kAXRoleAttribute) == "AXScrollArea" else { return false }
        return axFind(el, maxDepth: 4, pred: { axString($0, kAXRoleAttribute) == "AXOutline" }) != nil
    })
}

func findSidebarVerticalScrollBar(_ mw: AXUIElement) -> AXUIElement? {
    guard let area = findSidebarScrollArea(mw) else { return nil }
    if let bar = axElementAttr(area, kAXVerticalScrollBarAttribute) {
        return bar
    }
    return axFind(area, maxDepth: 3, pred: { el in
        axString(el, kAXRoleAttribute) == "AXScrollBar" &&
        axString(el, kAXOrientationAttribute) == "AXVerticalOrientation"
    })
}

func readSidebarScrollPos(_ mw: AXUIElement) -> Double? {
    guard let sb = findSidebarVerticalScrollBar(mw) else { return nil }
    return axDouble(sb, kAXValueAttribute)
}

@discardableResult
func setSidebarScrollPos(_ mw: AXUIElement, value: Double) -> Bool {
    guard let sb = findSidebarVerticalScrollBar(mw) else { return false }
    let clamped = min(1.0, max(0.0, value))
    return AXUIElementSetAttributeValue(sb, kAXValueAttribute as CFString, NSNumber(value: clamped) as CFTypeRef) == .success
}

struct SidebarScrollSearch {
    var item: SidebarConvItem?
    var scrolled: Bool
    var scrollBefore: Double?
}

func findSidebarConversationWithScroll(_ axApp: AXUIElement, convId: String) -> SidebarScrollSearch {
    guard let mw = getMainWindow(axApp) else {
        return SidebarScrollSearch(item: nil, scrolled: false, scrollBefore: nil)
    }
    let scrollBefore = readSidebarScrollPos(mw)
    if let direct = findSidebarConversationById(mw, convId: convId) {
        return SidebarScrollSearch(item: direct, scrolled: false, scrollBefore: scrollBefore)
    }
    guard let origPos = scrollBefore else {
        return SidebarScrollSearch(item: nil, scrolled: false, scrollBefore: nil)
    }

    var targets: [Double] = []
    var pos = origPos + kSidebarScrollStep
    while pos < 1.0 && targets.count < kSidebarMaxScrollSteps {
        targets.append(pos)
        pos += kSidebarScrollStep
    }
    if origPos < 1.0 && targets.count < kSidebarMaxScrollSteps {
        targets.append(1.0)
    }
    if origPos > 0.0 && targets.count < kSidebarMaxScrollSteps {
        var topPos = 0.0
        while topPos < origPos && targets.count < kSidebarMaxScrollSteps {
            targets.append(topPos)
            topPos += kSidebarScrollStep
        }
    }

    var didScroll = false
    for target in targets {
        guard let wNow = getMainWindow(axApp) else { break }
        if !setSidebarScrollPos(wNow, value: target) { break }
        didScroll = true
        usleep(kSidebarScrollSettleUs)
        guard let wAfter = getMainWindow(axApp) else { break }
        if let found = findSidebarConversationById(wAfter, convId: convId) {
            _ = AXUIElementPerformAction(found.element, "AXScrollToVisible" as CFString)
            return SidebarScrollSearch(item: found, scrolled: didScroll, scrollBefore: scrollBefore)
        }
    }
    return SidebarScrollSearch(item: nil, scrolled: didScroll, scrollBefore: scrollBefore)
}

func restoreSidebarScroll(_ axApp: AXUIElement, search: SidebarScrollSearch) {
    guard search.scrolled, let orig = search.scrollBefore, let mw = getMainWindow(axApp) else { return }
    _ = setSidebarScrollPos(mw, value: orig)
    usleep(kSidebarScrollRestoreUs)
}

func selectConversationStrict(_ axApp: AXUIElement, convId: String, item: SidebarConvItem) -> (ok: Bool, axErr: AXError?) {
    if isElementOrRowSelected(item.element) {
        return (true, nil)
    }
    let err = axPress(item.element)
    let confirmed = waitUntil(timeoutSec: kConvSwitchTimeoutSec, intervalMs: 60) {
        guard let w = getMainWindow(axApp),
              let cur = findSidebarConversationById(w, convId: convId) else { return false }
        return isElementOrRowSelected(cur.element)
    }
    if confirmed {
        usleep(120_000)
        return (true, nil)
    }
    return (false, err == .success ? nil : err)
}

// MARK: - Composer & Folder Chip Locators

func isComposerTextAreaMatch(description: String, help: String) -> Bool {
    let lowDesc = description.lowercased()
    return GeminiUISelectors.composerDescSubstrings.contains(where: { description.contains($0) }) ||
           GeminiUISelectors.composerDescLowerSubstrings.contains(where: { lowDesc.contains($0) }) ||
           GeminiUISelectors.composerHelpSubstrings.contains(where: { help.contains($0) })
}

func findComposerTextArea(_ mw: AXUIElement) -> AXUIElement? {
    let root = findContentContainer(mw) ?? mw
    let depth = (root === mw) ? 20 : 16
    return axFind(root, maxDepth: depth, pred: { el in
        guard axString(el, kAXRoleAttribute) == "AXTextArea" else { return false }
        return isComposerTextAreaMatch(
            description: axString(el, kAXDescriptionAttribute),
            help: axString(el, kAXHelpAttribute)
        )
    })
}

func findSendButton(in container: AXUIElement, maxDepth: Int = 16) -> AXUIElement? {
    return axFind(container, maxDepth: maxDepth, pred: { axString($0, "AXIdentifier") == "send_button" })
}

/// 纯函数：判断给定 AXButton 属性是否匹配“停止生成”按钮（优先 AXIdentifier == "stop_button"，无标识符时仅匹配明确的停止生成文案，避免误点无关按钮）。
func isStopButtonMatch(identifier: String, description: String = "", title: String = "") -> Bool {
    let ident = identifier.trimmingCharacters(in: .whitespacesAndNewlines)
    if ident == GeminiUISelectors.stopButtonId {
        return true
    }
    if !ident.isEmpty {
        return false
    }
    let d = description.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if !d.isEmpty && GeminiUISelectors.stopButtonExactLabels.contains(d) {
        return true
    }
    let t = title.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if !t.isEmpty && GeminiUISelectors.stopButtonExactLabels.contains(t) {
        return true
    }
    return false
}

func hasStopButton(_ mw: AXUIElement) -> Bool {
    let root = findContentContainer(mw) ?? mw
    let depth = (root === mw) ? 18 : 18
    return axFind(root, maxDepth: depth, pred: { el in
        guard axString(el, kAXRoleAttribute) == "AXButton" else { return false }
        return isStopButtonMatch(
            identifier: axString(el, "AXIdentifier"),
            description: axString(el, kAXDescriptionAttribute),
            title: axString(el, kAXTitleAttribute)
        )
    }) != nil
}

func isFolderButtonDescription(_ desc: String) -> Bool {
    return GeminiUISelectors.folderButtonDescriptions.contains(desc)
}

func findFolderButton(_ mw: AXUIElement) -> AXUIElement? {
    let root = findContentContainer(mw) ?? mw
    let depth = (root === mw) ? 16 : 14
    return axFind(root, maxDepth: depth, pred: { el in
        guard axString(el, kAXRoleAttribute) == "AXButton" else { return false }
        return isFolderButtonDescription(axString(el, kAXDescriptionAttribute))
    })
}

func isRemoveFolderButtonMatch(description: String, help: String) -> Bool {
    return GeminiUISelectors.removeFolderHelpExact.contains(help) ||
           (description == GeminiUISelectors.removeFolderDescExact && help.contains(GeminiUISelectors.removeFolderHelpFallbackSubstring))
}

func isRemoveFolderButton(_ el: AXUIElement) -> Bool {
    guard axString(el, kAXRoleAttribute) == "AXButton" else { return false }
    return isRemoveFolderButtonMatch(
        description: axString(el, kAXDescriptionAttribute),
        help: axString(el, kAXHelpAttribute)
    )
}

// MARK: - Optional Read-Only UI Model Name Extraction

func sanitizeModelName(_ raw: String) -> String? {
    let scalars = raw.unicodeScalars.map { CharacterSet.controlCharacters.contains($0) ? " " : String($0) }.joined()
    let collapsed = scalars
        .components(separatedBy: .whitespacesAndNewlines)
        .filter { !$0.isEmpty }
        .joined(separator: " ")
    guard !collapsed.isEmpty else { return nil }
    let trimmed = collapsed.count <= 64 ? collapsed : String(collapsed.prefix(64)).trimmingCharacters(in: .whitespacesAndNewlines)
    return trimmed.isEmpty ? nil : trimmed
}

private func stripModelLabelPrefix(_ raw: String) -> String {
    var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    for prefix in ["Model:", "Model：", "模型:", "模型："] {
        if s.lowercased().hasPrefix(prefix.lowercased()) {
            s = String(s.dropFirst(prefix.count)).trimmingCharacters(in: .whitespacesAndNewlines)
        }
    }
    return s
}

/// 纯函数：从单个只读控件属性中提取当前界面模型名（返回优先级 1~3 与规范化模型名；无法识别时返回 nil）。
func extractModelNameFromControl(
    role: String,
    identifier: String,
    title: String,
    desc: String,
    value: String,
    help: String
) -> (priority: Int, name: String)? {
    guard GeminiUISelectors.modelControlRoles.contains(role) else { return nil }
    let idTrim = identifier.trimmingCharacters(in: .whitespacesAndNewlines)
    let idLow = idTrim.lowercased()
    if idTrim == "send_button" || idTrim == GeminiUISelectors.stopButtonId ||
       idTrim == "sidebar_toggle" || idTrim == GeminiUISelectors.taskModeAssignButtonId ||
       idTrim.hasPrefix("sidebar.conversation.") {
        return nil
    }
    if isFolderButtonDescription(desc) || isRemoveFolderButtonMatch(description: desc, help: help) ||
       isModalCancelButton(id: idTrim, title: title, desc: desc) ||
       isModalConfirmButton(id: idTrim, title: title, desc: desc) {
        return nil
    }

    let combinedLow = "\(idTrim) \(title) \(desc) \(value) \(help)".lowercased()
    if GeminiUISelectors.modelControlExcludedSubstrings.contains(where: { combinedLow.contains($0) }) {
        return nil
    }

    func firstCleanCandidate() -> String? {
        for raw in [title, value, desc] {
            guard let cleaned = sanitizeModelName(stripModelLabelPrefix(raw)) else { continue }
            if GeminiUISelectors.modelControlGenericLabels.contains(cleaned.lowercased()) { continue }
            return cleaned
        }
        return nil
    }

    if !idLow.isEmpty && GeminiUISelectors.modelControlIdSubstrings.contains(where: { idLow.contains($0) }) {
        if let name = firstCleanCandidate() {
            return (1, name)
        }
    }

    let hintLow = "\(desc) \(help)".lowercased()
    if GeminiUISelectors.modelControlHintSubstrings.contains(where: { hintLow.contains($0) }) {
        if let name = firstCleanCandidate() {
            return (2, name)
        }
    }

    for raw in [title, value, desc] {
        guard let cleaned = sanitizeModelName(stripModelLabelPrefix(raw)) else { continue }
        if GeminiUISelectors.modelControlGenericLabels.contains(cleaned.lowercased()) { continue }
        for pat in GeminiUISelectors.modelLabelPatterns {
            if let rx = try? NSRegularExpression(pattern: pat, options: [.caseInsensitive]),
               rx.firstMatch(in: cleaned, range: NSRange(cleaned.startIndex..., in: cleaned)) != nil {
                return (3, cleaned)
            }
        }
    }
    return nil
}

/// 只读探测当前界面展示的模型名；绝不点击、绝不失败，读不到返回 nil。
func detectCurrentModelNameReadOnly(_ mw: AXUIElement) -> String? {
    let root = findContentContainer(mw) ?? mw
    let depth = (root === mw) ? 18 : 16
    var controls: [AXUIElement] = []
    axFindAll(root, maxDepth: depth, pred: { el in
        GeminiUISelectors.modelControlRoles.contains(axString(el, kAXRoleAttribute))
    }, out: &controls)

    var best: (priority: Int, name: String)? = nil
    for el in controls {
        let hit = extractModelNameFromControl(
            role: axString(el, kAXRoleAttribute),
            identifier: axString(el, "AXIdentifier"),
            title: axString(el, kAXTitleAttribute),
            desc: axString(el, kAXDescriptionAttribute),
            value: axString(el, kAXValueAttribute),
            help: axString(el, kAXHelpAttribute)
        )
        if let h = hit {
            if best == nil || h.priority < best!.priority {
                best = h
                if h.priority == 1 { break }
            }
        }
    }
    return best?.name
}

func hasRemoveFolderButton(_ mw: AXUIElement) -> Bool {
    let root = findContentContainer(mw) ?? mw
    let depth = (root === mw) ? 16 : 14
    return axFind(root, maxDepth: depth, pred: { isRemoveFolderButton($0) }) != nil
}

let kStopButtonTailMessageRows = 2

enum StopButtonTreeSearchResult<Node> {
    case found(Node)
    case notFound
    case uncertain(AXError)
}

enum StopButtonChildrenReadResult<Node> {
    case children([Node])
    case uncertain(AXError)
}

/// 纯函数：判断给定 AXError 是否属于聊天消息行内虚拟化/懒加载子树常见的瞬态读错误（-25200 failure / -25202 invalidUIElement）。
/// 注意：全局性或通信类错误（如 cannotComplete / apiDisabled / illegalArgument）必须保持 false，绝不静默吞错！
func isTransientMessageRowAXError(_ err: AXError) -> Bool {
    return err == .failure || err == .invalidUIElement
}

/// 纯函数：从消息列表容器的 AXRow 列表中仅保留末尾最新若干行，跳过历史旧消息行。
func selectMessageRowsToProbe<T>(_ rows: [T], tailCount: Int = kStopButtonTailMessageRows) -> [T] {
    guard tailCount > 0, !rows.isEmpty else { return [] }
    if rows.count <= tailCount { return rows }
    return Array(rows.suffix(tailCount))
}

/// 通用三态 stop_button 树探测算法（同时供生产 AXUIElement 与 self-test 纯树模型调用）：
/// 1. 非消息行区域（composer / 底部输入与控制栏 / 主内容框架）：保持 100% 严格 fail-closed，任一节点或属性遇 AXError 均返回 .uncertain；
/// 2. 遇到包含 AXRow 的消息列表容器时：优先严格扫描全部非 AXRow 子节点；仅在未命中且非消息区无错时，截取最后 tailMessageRows 个 AXRow 做补充探测；
/// 3. 在 AXRow 内部子树探测时：命中 stop_button 立即返回 .found；遇 -25200/-25202（历史卡片/表格滚动区虚拟化瞬态错）安全降级跳过，其余 AXError 仍严格上报 .uncertain。
func probeStopButtonInTree<Node>(
    _ root: Node,
    maxDepth: Int = 18,
    tailMessageRows: Int = kStopButtonTailMessageRows,
    readRole: (Node) -> AXReadResult<String>,
    matchButton: (Node, Bool) -> AXStrictMatch,
    readChildren: (Node) -> StopButtonChildrenReadResult<Node>
) -> StopButtonTreeSearchResult<Node> {
    func walk(_ node: Node, depth: Int, inMessageRow: Bool, knownRole: String? = nil) -> StopButtonTreeSearchResult<Node> {
        let role: String?
        if let kr = knownRole {
            role = kr
        } else {
            switch readRole(node) {
            case .value(let r):
                role = r
            case .missing:
                role = nil
            case .failure(let err):
                if err == .attributeUnsupported {
                    role = nil
                } else if inMessageRow && isTransientMessageRowAXError(err) {
                    return .notFound
                } else {
                    return .uncertain(err)
                }
            }
        }

        if role == "AXButton" {
            switch matchButton(node, inMessageRow) {
            case .matched(true):
                return .found(node)
            case .matched(false):
                break
            case .uncertain(let err):
                if inMessageRow && isTransientMessageRowAXError(err) {
                    return .notFound
                }
                return .uncertain(err)
            }
        }

        if depth >= maxDepth {
            return .notFound
        }

        let children: [Node]
        switch readChildren(node) {
        case .children(let list):
            children = list
        case .uncertain(let err):
            if inMessageRow && isTransientMessageRowAXError(err) {
                return .notFound
            }
            return .uncertain(err)
        }
        if children.isEmpty {
            return .notFound
        }

        if inMessageRow {
            var sawUncertain: AXError? = nil
            for child in children {
                switch walk(child, depth: depth + 1, inMessageRow: true) {
                case .found(let hit):
                    return .found(hit)
                case .notFound:
                    break
                case .uncertain(let err):
                    if sawUncertain == nil { sawUncertain = err }
                }
            }
            if let err = sawUncertain {
                return .uncertain(err)
            }
            return .notFound
        }

        var nonRowChildren: [(node: Node, role: String?)] = []
        var rowChildren: [Node] = []
        var fatalRoleErr: AXError? = nil
        var deferredTransientRoleErr: AXError? = nil

        for child in children {
            switch readRole(child) {
            case .value(let r):
                if r == "AXRow" {
                    rowChildren.append(child)
                } else {
                    nonRowChildren.append((child, r))
                }
            case .missing:
                nonRowChildren.append((child, nil))
            case .failure(let err):
                if err == .attributeUnsupported {
                    nonRowChildren.append((child, nil))
                } else if isTransientMessageRowAXError(err) {
                    if deferredTransientRoleErr == nil { deferredTransientRoleErr = err }
                } else {
                    if fatalRoleErr == nil { fatalRoleErr = err }
                }
            }
        }

        var sawPrimaryUncertain: AXError? = fatalRoleErr
        if rowChildren.isEmpty, sawPrimaryUncertain == nil, let transientErr = deferredTransientRoleErr {
            sawPrimaryUncertain = transientErr
        }

        for entry in nonRowChildren {
            switch walk(entry.node, depth: depth + 1, inMessageRow: false, knownRole: entry.role) {
            case .found(let hit):
                return .found(hit)
            case .notFound:
                break
            case .uncertain(let err):
                if sawPrimaryUncertain == nil { sawPrimaryUncertain = err }
            }
        }

        if let err = sawPrimaryUncertain {
            return .uncertain(err)
        }

        if !rowChildren.isEmpty {
            let tailRows = selectMessageRowsToProbe(rowChildren, tailCount: tailMessageRows)
            var sawTailUncertain: AXError? = nil
            for row in tailRows {
                switch walk(row, depth: depth + 1, inMessageRow: true, knownRole: "AXRow") {
                case .found(let hit):
                    return .found(hit)
                case .notFound:
                    break
                case .uncertain(let err):
                    if sawTailUncertain == nil { sawTailUncertain = err }
                }
            }
            if let err = sawTailUncertain {
                return .uncertain(err)
            }
        }

        return .notFound
    }

    return walk(root, depth: 0, inMessageRow: false)
}

/// 严格三态定位 stop_button：
/// - 对非消息行区域（底部 composer 及主内容框架）保持严格 fail-closed，任一节点或属性遇 AXError 均返回 .uncertain；
/// - 对聊天消息列表容器跳过历史旧 AXRow，仅补充探测末尾最新若干行，并容忍消息行内部虚拟化子树常见瞬态错（-25200/-25202），防止长会话误报 uncertain 拒发。
func findStopButtonStrict(_ mw: AXUIElement, maxDepth: Int = 18) -> AXStrictSearchResult {
    let content: AXUIElement
    switch findContentContainerStrict(mw) {
    case .found(let c):
        content = c
    case .notFound:
        return .uncertain(.failure)
    case .uncertain(let err):
        return .uncertain(err)
    }

    let res = probeStopButtonInTree(
        content,
        maxDepth: maxDepth,
        tailMessageRows: kStopButtonTailMessageRows,
        readRole: { el in
            axReadString(el, kAXRoleAttribute)
        },
        matchButton: { el, inMessageRow in
            // 仅对 AXButton 读取 AXIdentifier：macOS AppKit/SwiftUI 中 AXTextArea/AXGroup 对 AXIdentifier 常返回 kAXErrorFailure(-25200)
            let identVal: String
            switch axReadString(el, "AXIdentifier") {
            case .value(let ident):
                identVal = ident
                if isStopButtonMatch(identifier: identVal) {
                    return .matched(true)
                }
                if !identVal.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    return .matched(false)
                }
            case .missing:
                identVal = ""
            case .failure(let err):
                if err == .attributeUnsupported {
                    identVal = ""
                } else if inMessageRow && isTransientMessageRowAXError(err) {
                    return .matched(false)
                } else {
                    return .uncertain(err)
                }
            }
            // 无 AXIdentifier 时才检查明确的停止生成描述/标题（对不支持该属性的按钮安全忽略）
            let descVal: String
            switch axReadString(el, kAXDescriptionAttribute) {
            case .value(let d):
                descVal = d
            case .missing, .failure(.attributeUnsupported):
                descVal = ""
            case .failure(let err):
                if inMessageRow && isTransientMessageRowAXError(err) {
                    return .matched(false)
                }
                return .uncertain(err)
            }
            let titleVal: String
            switch axReadString(el, kAXTitleAttribute) {
            case .value(let t):
                titleVal = t
            case .missing, .failure(.attributeUnsupported):
                titleVal = ""
            case .failure(let err):
                if inMessageRow && isTransientMessageRowAXError(err) {
                    return .matched(false)
                }
                return .uncertain(err)
            }
            return .matched(isStopButtonMatch(identifier: identVal, description: descVal, title: titleVal))
        },
        readChildren: { el in
            var raw: AnyObject?
            let err = AXUIElementCopyAttributeValue(el, kAXChildrenAttribute as CFString, &raw)
            if err != .success {
                if err == .noValue || err == .attributeUnsupported {
                    return .children([])
                }
                return .uncertain(err)
            }
            guard let rawVal = raw else {
                return .children([])
            }
            guard let arr = rawVal as? [AnyObject] else {
                return .uncertain(.illegalArgument)
            }
            let children = arr.compactMap { axAsElement($0) }
            if children.count != arr.count {
                return .uncertain(.illegalArgument)
            }
            return .children(children)
        }
    )

    switch res {
    case .found(let el):
        return .found(el)
    case .notFound:
        return .notFound
    case .uncertain(let err):
        return .uncertain(err)
    }
}

/// 严格三态探测 stop_button：任一层内容容器或深层子节点/属性读取遇 AXError 均返回 nil（不确定），绝不误判“无停止按钮”！
func hasStopButtonStrict(_ mw: AXUIElement) -> Bool? {
    switch findStopButtonStrict(mw, maxDepth: 18) {
    case .found(_):
        return true
    case .notFound:
        return false
    case .uncertain(_):
        return nil
    }
}

/// 纯函数校验账号契约：当上层传入 expectedAccount 时，当前识别账号必须完全一致，绝不跨账号操作！
func matchesExpectedAccount(_ expectedAccount: String, actualAccount: String?) -> Bool {
    let exp = expectedAccount.trimmingCharacters(in: .whitespacesAndNewlines)
    if exp.isEmpty { return true }
    guard let act = actualAccount?.trimmingCharacters(in: .whitespacesAndNewlines), !act.isEmpty else {
        return false
    }
    return exp == act
}

/// 严格校验目标目录挂载标签：
/// 1. 仅允许在 chip 的直接父容器（1 层）内同时绑定唯一该 chip 与其“移除此选择”按钮，绝不借用上层共享祖先的按钮；
/// 2. 若调用方传入 expectedCanonicalPath（同名 basename 歧义场景），必须在同一直接容器内发现精确相等（==）的完整规范路径！
func hasExactFolderChip(_ mw: AXUIElement, expectedName: String, expectedCanonicalPath: String? = nil) -> Bool {
    let content = findContentContainer(mw) ?? mw
    let depth = (content === mw) ? 16 : 14
    var chips: [AXUIElement] = []
    axFindAll(content, maxDepth: depth, pred: { el in
        guard axString(el, kAXRoleAttribute) == "AXButton" else { return false }
        let d = axString(el, kAXDescriptionAttribute)
        let h = axString(el, kAXHelpAttribute)
        return d == expectedName && h == expectedName
    }, out: &chips)

    for chip in chips {
        guard let directParent = axParent(chip), !CFEqual(directParent, mw) else { continue }
        // 真实 SwiftUI 将工具栏按钮与快捷建议卡片拍平在同级 AXScrollArea 内：
        // 要求直接父容器内仅有唯一 1 个“移除此选择”按钮，且该按钮与目标目录 chip 严格紧邻（索引差 == 1），防止串配其他标签或建议卡片！
        let siblings = axChildren(directParent)
        let removeIndices = siblings.enumerated().compactMap { isRemoveFolderButton($0.element) ? $0.offset : nil }
        guard removeIndices.count == 1, let remIdx = removeIndices.first else { continue }
        guard let chipIdx = siblings.firstIndex(where: { CFEqual($0, chip) }),
              abs(chipIdx - remIdx) == 1 else { continue }

        if let expPath = expectedCanonicalPath, !expPath.isEmpty {
            let expCanon = canonicalPath(expPath)
            // 仅接受直接容器内节点属性与目标完整规范路径精确相等（==），严禁松散 contains！
            let exactPathMatch = siblings.contains { node in
                [kAXHelpAttribute, kAXDescriptionAttribute, kAXValueAttribute, kAXTitleAttribute].contains { attr in
                    let raw = axString(node, attr).trimmingCharacters(in: .whitespacesAndNewlines)
                    return !raw.isEmpty && (raw == expCanon || canonicalPath(raw) == expCanon)
                }
            }
            if exactPathMatch { return true }
        } else {
            return true
        }
    }
    return false
}

func isInTaskMode(_ mw: AXUIElement) -> Bool {
    if findFolderButton(mw) != nil { return true }
    if hasRemoveFolderButton(mw) { return true }
    if let ta = findComposerTextArea(mw) {
        let d = axString(ta, kAXDescriptionAttribute)
        if d.contains("分配任务") || d.lowercased().contains("assign") || d.lowercased().contains("task") {
            return true
        }
    }
    return false
}

/// 清洗并规范化侧边栏会话显示名（去换行/控制字符、压缩空白、限长 64 字符）。
func sanitizeSlotTitle(_ raw: String) -> String {
    let scalars = raw.unicodeScalars.map { CharacterSet.controlCharacters.contains($0) ? " " : String($0) }.joined()
    let collapsed = scalars
        .components(separatedBy: .whitespacesAndNewlines)
        .filter { !$0.isEmpty }
        .joined(separator: " ")
    if collapsed.count <= 64 {
        return collapsed
    }
    return String(collapsed.prefix(64)).trimmingCharacters(in: .whitespacesAndNewlines)
}

/// 判断侧边栏 AXDescription 是否已更新为目标标题（兼容尾部状态徽标分隔符，严禁把空格当作分隔符以免误把 `[GA] app #2` 判成 `[GA] app`）。
func sidebarDescMatchesTitle(_ desc: String, expectedTitle: String) -> Bool {
    let d = desc.trimmingCharacters(in: .whitespacesAndNewlines)
    let t = expectedTitle.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !d.isEmpty, !t.isEmpty else { return false }
    if d == t { return true }
    if d.hasPrefix(t) {
        let rest = d.dropFirst(t.count).trimmingCharacters(in: .whitespaces)
        if let first = rest.first, ",，·|\n；;".contains(first) {
            return true
        }
    }
    return false
}

// MARK: - Modal Dialog Detection, Safe Dismissal & Robust Explicit Rename

/// 纯函数：判断按钮是否为模态弹窗的取消/关闭按钮（仅执行安全非破坏性退出）。
func isModalCancelButton(id: String, title: String, desc: String) -> Bool {
    let cleanId = id.trimmingCharacters(in: .whitespacesAndNewlines)
    if GeminiUISelectors.modalCancelExactIds.contains(cleanId) ||
       GeminiUISelectors.modalCancelLowerIds.contains(cleanId.lowercased()) {
        return true
    }
    let t = title.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let d = desc.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    return GeminiUISelectors.modalCancelLabels.contains(t) || GeminiUISelectors.modalCancelLabels.contains(d)
}

/// 纯函数：判断按钮是否为重命名模态弹窗的确认提交按钮（严格排斥删除/取消按钮）。
func isModalConfirmButton(id: String, title: String, desc: String) -> Bool {
    if isModalCancelButton(id: id, title: title, desc: desc) {
        return false
    }
    let cleanId = id.trimmingCharacters(in: .whitespacesAndNewlines)
    if GeminiUISelectors.modalConfirmExactIds.contains(cleanId) ||
       GeminiUISelectors.modalConfirmLowerIds.contains(cleanId.lowercased()) {
        return true
    }
    let t = title.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let d = desc.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if GeminiUISelectors.modalConfirmForbiddenSubstrings.contains(where: { t.contains($0) || d.contains($0) }) {
        return false
    }
    return GeminiUISelectors.modalConfirmAllowedLabels.contains(t) || GeminiUISelectors.modalConfirmAllowedLabels.contains(d)
}

/// 纯函数：判断文本是否属于 Gemini.app 的 “Rename this chat / 重命名对话” 弹窗。
func isRenameModalText(_ text: String) -> Bool {
    let low = text.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if low.isEmpty { return false }
    return GeminiUISelectors.renameModalLowerSubstrings.contains(where: { low.contains($0) })
}

private func isCancelButtonElement(_ el: AXUIElement) -> Bool {
    guard axString(el, kAXRoleAttribute) == "AXButton" else { return false }
    return isModalCancelButton(
        id: axString(el, "AXIdentifier"),
        title: axString(el, kAXTitleAttribute),
        desc: axString(el, kAXDescriptionAttribute)
    )
}

private func isConfirmButtonElement(_ el: AXUIElement) -> Bool {
    guard axString(el, kAXRoleAttribute) == "AXButton" else { return false }
    return isModalConfirmButton(
        id: axString(el, "AXIdentifier"),
        title: axString(el, kAXTitleAttribute),
        desc: axString(el, kAXDescriptionAttribute)
    )
}

struct DetectedModalDialog {
    var container: AXUIElement
    var kind: String // "rename_chat" | "modal_sheet"
    var title: String
    var textField: AXUIElement?
    var confirmBtn: AXUIElement?
    var cancelBtn: AXUIElement?

    var snapshot: RenameModalSnapshot {
        RenameModalSnapshot(
            kind: kind,
            hasTextField: textField != nil,
            hasConfirmBtn: confirmBtn != nil,
            hasCancelBtn: cancelBtn != nil
        )
    }
}

struct RenameModalSnapshot: Equatable {
    var kind: String
    var hasTextField: Bool
    var hasConfirmBtn: Bool
    var hasCancelBtn: Bool
}

enum RenameModalWaitOutcome: String, Equatable {
    case complete
    case openingRename
    case absent
}

/// 纯函数：严格判定重命名弹窗当前状态（绝不放宽“必须同时具备 textField 与 confirmBtn”的保护）。
func classifyRenameModalSnapshots(_ dialogs: [RenameModalSnapshot]) -> RenameModalWaitOutcome {
    if dialogs.contains(where: { $0.kind == "rename_chat" && $0.hasTextField && $0.hasConfirmBtn }) {
        return .complete
    }
    if dialogs.contains(where: { $0.kind == "rename_chat" }) {
        return .openingRename
    }
    return .absent
}

/// 纯函数：在重命名弹窗等待失败时，仅选中已确认的残留 `rename_chat` 弹窗执行清理；
/// 若弹窗已完整则绝不清理（应直接使用），且绝不误关非 `rename_chat` 的其它窗口。
func selectRenameModalCleanupIndex(_ dialogs: [RenameModalSnapshot]) -> Int? {
    if classifyRenameModalSnapshots(dialogs) == .complete {
        return nil
    }
    return dialogs.firstIndex(where: { $0.kind == "rename_chat" })
}

/// 纯函数：判断点击重命名菜单后未见任何 `rename_chat` 弹窗时，是否应刷新侧边栏引用并重试打开菜单。
func shouldRetryRenameMenuOpen(attempt: Int, maxAttempts: Int, outcome: RenameModalWaitOutcome) -> Bool {
    return outcome == .absent && attempt + 1 < maxAttempts
}

private func isCompleteRenameModal(_ dlg: DetectedModalDialog) -> Bool {
    return dlg.kind == "rename_chat" && dlg.textField != nil && dlg.confirmBtn != nil
}

struct ModalDismissResult {
    var hadModal: Bool
    var dismissed: Bool
    var modalKind: String?
    var method: String? // "cancel_button" | "ax_cancel" | "escape_key" | "already_gone"
    var diagnostic: String?
}

private func parseModalDialogContainer(_ container: AXUIElement) -> DetectedModalDialog? {
    let tf = axFind(container, maxDepth: 12, pred: { axString($0, kAXRoleAttribute) == "AXTextField" })
    let confirmBtn = axFind(container, maxDepth: 12, pred: { isConfirmButtonElement($0) })
    let cancelBtn = axFind(container, maxDepth: 12, pred: { isCancelButtonElement($0) })

    var headingTexts: [String] = []
    var textNodes: [AXUIElement] = []
    axFindAll(container, maxDepth: 12, pred: { el in
        let r = axString(el, kAXRoleAttribute)
        return r == "AXHeading" || r == "AXStaticText"
    }, out: &textNodes)
    for node in textNodes {
        let txt = [axString(node, kAXTitleAttribute), axString(node, kAXValueAttribute), axString(node, kAXDescriptionAttribute)]
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
            .joined(separator: " ")
        if !txt.isEmpty {
            headingTexts.append(txt)
        }
    }
    let tfDesc = tf.map { axString($0, kAXDescriptionAttribute) } ?? ""
    let containerTitle = axString(container, kAXTitleAttribute)
    let joined = ([containerTitle, tfDesc] + headingTexts).joined(separator: " ")
    let isRename = isRenameModalText(joined)
    let titleSummary = headingTexts.first ?? (containerTitle.isEmpty ? (isRename ? "Rename this chat" : "modal_sheet") : containerTitle)

    // 仅纳入真正带有交互按钮或重命名语义的模态容器，避免误判无按钮装饰层
    if isRename || cancelBtn != nil || confirmBtn != nil {
        return DetectedModalDialog(
            container: container,
            kind: isRename ? "rename_chat" : "modal_sheet",
            title: titleSummary,
            textField: tf,
            confirmBtn: confirmBtn,
            cancelBtn: cancelBtn
        )
    }
    return nil
}

/// 扫描 Gemini.app 主窗口（AXSheet / AXDialog / AXSheets 属性）及子模态窗口中残留的弹窗（如 Rename this chat）。
/// 优先走 O(1) 的 AXSheets 与次级 AXWindows 快路径，命中完整 Rename 弹窗时直接返回，避免每轮轮询都深扫整棵主窗口 AX 树拖慢时序。
func findModalDialogs(_ axApp: AXUIElement) -> [DetectedModalDialog] {
    var rawContainers: [AXUIElement] = []
    var results: [DetectedModalDialog] = []

    func appendAndParseIfUnique(_ el: AXUIElement) {
        if rawContainers.contains(where: { CFEqual($0, el) }) {
            return
        }
        rawContainers.append(el)
        if let parsed = parseModalDialogContainer(el) {
            results.append(parsed)
        }
    }

    let mw = getMainWindow(axApp)
    if let mwNow = mw {
        if let sheets = axAttr(mwNow, "AXSheets") as? [AnyObject] {
            for sObj in sheets {
                if let sEl = axAsElement(sObj) {
                    appendAndParseIfUnique(sEl)
                }
            }
        }
    }

    // 兼容 SwiftUI .sheet/.alert 以独立模态窗口挂在 axApp.AXWindows 下的形态
    let wins = axAttr(axApp, kAXWindowsAttribute) as? [AXUIElement] ?? []
    for w in wins {
        if let mwNow = mw, CFEqual(w, mwNow) { continue }
        let ident = axString(w, "AXIdentifier")
        if ident == "open-panel" { continue }
        let r = axString(w, kAXRoleAttribute)
        let sub = axString(w, kAXSubroleAttribute)
        let isDialogWin = (r == "AXSheet" || r == "AXDialog" || sub == "AXDialog" || sub == "AXSheet" || sub == "AXSystemDialog")
        if isDialogWin {
            appendAndParseIfUnique(w)
        } else if axFind(w, maxDepth: 8, pred: { isCancelButtonElement($0) }) != nil &&
                  axFind(w, maxDepth: 8, pred: { el in
                      let role = axString(el, kAXRoleAttribute)
                      guard role == "AXHeading" || role == "AXStaticText" else { return false }
                      let txt = axString(el, kAXDescriptionAttribute) + " " + axString(el, kAXValueAttribute) + " " + axString(el, kAXTitleAttribute)
                      return isRenameModalText(txt)
                  }) != nil {
            appendAndParseIfUnique(w)
        }
    }

    // 快路径已命中完整 Rename 弹窗时直接返回，避免无谓深扫主窗口全部侧边栏与正文节点
    if results.contains(where: { isCompleteRenameModal($0) }) {
        return results
    }

    if let mwNow = mw {
        var foundInMain: [AXUIElement] = []
        axFindAll(mwNow, maxDepth: 10, pred: { el in
            let r = axString(el, kAXRoleAttribute)
            let sub = axString(el, kAXSubroleAttribute)
            return r == "AXSheet" || r == "AXDialog" || sub == "AXDialog" || sub == "AXSheet" || sub == "AXSystemDialog"
        }, out: &foundInMain)
        for el in foundInMain {
            appendAndParseIfUnique(el)
        }
    }
    return results
}

func findRenameModal(_ axApp: AXUIElement) -> DetectedModalDialog? {
    return findModalDialogs(axApp).first(where: { isCompleteRenameModal($0) })
}

/// 通过 CGEvent.postToPid 向目标进程定向发送单次键盘事件（不激活窗口、不抢前台焦点）。
private func postKeyToPid(_ pid: pid_t, keyCode: CGKeyCode) -> Bool {
    guard pid > 1,
          let down = CGEvent(keyboardEventSource: nil, virtualKey: keyCode, keyDown: true),
          let up = CGEvent(keyboardEventSource: nil, virtualKey: keyCode, keyDown: false) else {
        return false
    }
    down.postToPid(pid)
    usleep(40_000)
    up.postToPid(pid)
    return true
}

/// 安全关闭残留模态弹窗（仅触发 Cancel / AXCancel / Escape，绝不点击 Confirm/Delete）。
func dismissModalDialogStrict(
    _ axApp: AXUIElement,
    target: DetectedModalDialog? = nil,
    app: NSRunningApplication? = nil,
    allowEscapeKey: Bool = true
) -> ModalDismissResult {
    let initial = target ?? findModalDialogs(axApp).first
    guard let dlg = initial else {
        return ModalDismissResult(hadModal: false, dismissed: true, modalKind: nil, method: nil, diagnostic: nil)
    }

    func modalsCleared() -> Bool {
        return findModalDialogs(axApp).isEmpty
    }

    // 1. 优先点击 Cancel 按钮（最多尝试 2 次，每次重新查找按钮引用防 SwiftUI 视图重建失效）
    for _ in 0..<2 {
        let curCancel = findModalDialogs(axApp).first?.cancelBtn ?? dlg.cancelBtn
        if let cbtn = curCancel {
            _ = axPress(cbtn)
            if waitUntil(timeoutSec: 1.0, intervalMs: 60, modalsCleared) {
                return ModalDismissResult(
                    hadModal: true,
                    dismissed: true,
                    modalKind: dlg.kind,
                    method: "cancel_button",
                    diagnostic: "dismissed_\(dlg.kind)_via_cancel_button"
                )
            }
        }
        usleep(80_000)
    }

    // 2. 回退调用 AXCancel（先容器，再文本框）
    let curContainer = findModalDialogs(axApp).first?.container ?? dlg.container
    _ = axCancel(curContainer)
    if let tf = findModalDialogs(axApp).first?.textField ?? dlg.textField {
        _ = axCancel(tf)
    }
    if waitUntil(timeoutSec: 0.9, intervalMs: 60, modalsCleared) {
        return ModalDismissResult(
            hadModal: true,
            dismissed: true,
            modalKind: dlg.kind,
            method: "ax_cancel",
            diagnostic: "dismissed_\(dlg.kind)_via_ax_cancel"
        )
    }

    // 3. 最后兜底：向 Gemini.app 进程定向投递 Escape（virtualKey=53），不抢前台焦点
    if allowEscapeKey, let pid = (app ?? getGeminiApp())?.processIdentifier {
        for _ in 0..<2 {
            _ = postKeyToPid(pid, keyCode: 53)
            if waitUntil(timeoutSec: 0.9, intervalMs: 60, modalsCleared) {
                return ModalDismissResult(
                    hadModal: true,
                    dismissed: true,
                    modalKind: dlg.kind,
                    method: "escape_key",
                    diagnostic: "dismissed_\(dlg.kind)_via_escape_key"
                )
            }
        }
    }

    return ModalDismissResult(
        hadModal: true,
        dismissed: false,
        modalKind: dlg.kind,
        method: nil,
        diagnostic: "failed_to_dismiss_\(dlg.kind)_title=\(dlg.title)"
    )
}

/// 仅在 explicit-setup 维护策略下调用：通过侧边栏右键上下文菜单 + Rename 模态弹窗精确重命名指定会话。
/// 包含：前置残留弹窗清理、未打开菜单重试、正在打开的重命名弹窗宽限等待、文本聚焦写回校验、Confirm 重试与弹窗消失校验，以及仅针对已确认残留 Rename 弹窗的安全清理。
func renameConversationExplicit(
    _ axApp: AXUIElement,
    app: NSRunningApplication? = nil,
    convId: String,
    title: String,
    retryAfterUnconfirmedTitle: Bool = false
) -> (ok: Bool, appliedTitle: String?, sidebarDesc: String?, warning: String?, modalDismissed: Bool?, modalDiagnostic: String?) {
    let cleanTitle = sanitizeSlotTitle(title)
    guard !cleanTitle.isEmpty else {
        return (false, nil, nil, "重命名标题不能为空", nil, nil)
    }

    // 前置清理：若之前残留了 Rename this chat 或其它模态弹窗，先安全关闭
    let preModal = dismissModalDialogStrict(axApp, app: app, allowEscapeKey: true)
    if preModal.hadModal && !preModal.dismissed {
        return (
            false,
            nil,
            nil,
            "重命名前检测到残留模态弹窗且自动关闭失败（\(preModal.diagnostic ?? "unknown")）",
            false,
            preModal.diagnostic
        )
    }

    let search = findSidebarConversationWithScroll(axApp, convId: convId)
    var modalMayBeOpen = false
    var renameSucceeded = false
    defer {
        if modalMayBeOpen && !renameSucceeded {
            if let staleRename = findModalDialogs(axApp).first(where: { $0.kind == "rename_chat" }) {
                _ = dismissModalDialogStrict(axApp, target: staleRename, app: app, allowEscapeKey: true)
            }
        }
        if search.scrolled, let origPos = search.scrollBefore, let wEnd = getMainWindow(axApp) {
            setSidebarScrollPos(wEnd, value: origPos)
            usleep(kSidebarScrollRestoreUs)
        }
    }
    guard var item = search.item else {
        return (false, nil, nil, "未在侧边栏找到会话：\(convId)", preModal.hadModal ? true : nil, preModal.diagnostic)
    }
    if sidebarDescMatchesTitle(item.desc, expectedTitle: cleanTitle) {
        renameSucceeded = true
        return (true, cleanTitle, item.desc, nil, preModal.hadModal ? true : nil, preModal.diagnostic)
    }

    func findRenameMenuItem(preferring targetElement: AXUIElement) -> (menu: AXUIElement, item: AXUIElement)? {
        var roots: [AXUIElement] = [targetElement]
        if let mwNow = getMainWindow(axApp) {
            roots.append(mwNow)
        }
        let wins = axAttr(axApp, kAXWindowsAttribute) as? [AXUIElement] ?? []
        for w in wins {
            if !roots.contains(where: { CFEqual($0, w) }) {
                roots.append(w)
            }
        }
        roots.append(axApp)
        for root in roots {
            let depthLimit = CFEqual(root, targetElement) ? 4 : 10
            if let menu = axFind(root, maxDepth: depthLimit, pred: { el in
                guard axString(el, kAXRoleAttribute) == "AXMenu" else { return false }
                let id = axString(el, "AXIdentifier")
                return id == convId || axFind(el, maxDepth: 3, pred: {
                    let t = axString($0, kAXTitleAttribute)
                    return axString($0, kAXRoleAttribute) == "AXMenuItem" && (t == "Rename" || t == "重命名")
                }) != nil
            }) {
                if let mi = axFind(menu, maxDepth: 3, pred: { el in
                    guard axString(el, kAXRoleAttribute) == "AXMenuItem" else { return false }
                    let t = axString(el, kAXTitleAttribute).trimmingCharacters(in: .whitespacesAndNewlines)
                    let low = t.lowercased()
                    if low.contains("delete") || t.contains("删除") { return false }
                    return low == "rename" || t == "重命名" || low.contains("rename") || t.contains("重命名")
                }) {
                    return (menu, mi)
                }
            }
        }
        return nil
    }

    let maxMenuAttempts = 2
    var dialog: DetectedModalDialog? = nil
    var openedMenuOnce = false

    for menuAttempt in 0..<maxMenuAttempts {
        if menuAttempt > 0 {
            // 新建会话首轮结束后侧边栏行可能因标题/状态更新重建，重试前刷新元素引用
            usleep(250_000)
            if let mwNow = getMainWindow(axApp),
               let refreshed = findSidebarConversationById(mwNow, convId: convId) {
                item = refreshed
            }
            if sidebarDescMatchesTitle(item.desc, expectedTitle: cleanTitle) {
                renameSucceeded = true
                return (true, cleanTitle, item.desc, nil, preModal.hadModal ? true : nil, preModal.diagnostic)
            }
        }

        // SwiftUI 上下文菜单追踪循环常令 AXShowMenu 阻塞，先设置短超时防止长时间卡顿
        AXUIElementSetMessagingTimeout(item.element, 0.5)
        _ = AXUIElementPerformAction(item.element, "AXShowMenu" as CFString)

        var foundMenu: (menu: AXUIElement, item: AXUIElement)? = nil
        _ = waitUntil(timeoutSec: 1.5, intervalMs: 60) {
            foundMenu = findRenameMenuItem(preferring: item.element)
            return foundMenu != nil
        }
        guard let renameEntry = foundMenu else {
            if menuAttempt + 1 < maxMenuAttempts {
                continue
            }
            if !openedMenuOnce {
                return (false, nil, item.desc, "未能打开侧边栏会话上下文菜单或未找到重命名菜单项", preModal.hadModal ? true : nil, preModal.diagnostic)
            }
            break
        }

        openedMenuOnce = true
        modalMayBeOpen = true
        _ = axPress(renameEntry.item)

        var lastOutcome: RenameModalWaitOutcome = .absent
        _ = waitUntil(timeoutSec: 2.5, intervalMs: 80) {
            let dialogs = findModalDialogs(axApp)
            let outcome = classifyRenameModalSnapshots(dialogs.map { $0.snapshot })
            lastOutcome = outcome
            if outcome == .complete {
                dialog = dialogs.first(where: { isCompleteRenameModal($0) })
                return dialog != nil
            }
            return false
        }

        // 若首轮 2.5s 内尚未拿到完整弹窗，先复查当前状态：
        // 1) 若此时已完整则直接使用（绝不误按 Cancel）；
        // 2) 若已出现正在打开/水合中的 rename_chat 弹窗，给予额外宽限等待直至 textField + confirmBtn 齐备；
        // 3) 若完全未出现任何 rename_chat 弹窗（菜单点击被侧边栏刷新吞掉），取消残留菜单并重试一轮。
        if dialog == nil {
            let probeDialogs = findModalDialogs(axApp)
            lastOutcome = classifyRenameModalSnapshots(probeDialogs.map { $0.snapshot })
            if lastOutcome == .complete {
                dialog = probeDialogs.first(where: { isCompleteRenameModal($0) })
            } else if lastOutcome == .openingRename {
                _ = waitUntil(timeoutSec: 2.0, intervalMs: 80) {
                    let dialogsNow = findModalDialogs(axApp)
                    let curOutcome = classifyRenameModalSnapshots(dialogsNow.map { $0.snapshot })
                    lastOutcome = curOutcome
                    if curOutcome == .complete {
                        dialog = dialogsNow.first(where: { isCompleteRenameModal($0) })
                        return dialog != nil
                    }
                    return false
                }
            }
        }

        if dialog != nil {
            break
        }
        if shouldRetryRenameMenuOpen(attempt: menuAttempt, maxAttempts: maxMenuAttempts, outcome: lastOutcome) {
            _ = axCancel(renameEntry.menu)
            continue
        }
        break
    }

    // 最终清理前再做一次完整复查，防止刚打开完成的 Rename 弹窗被误判成残留弹窗并点击 Cancel
    if dialog == nil {
        let finalDialogs = findModalDialogs(axApp)
        if classifyRenameModalSnapshots(finalDialogs.map { $0.snapshot }) == .complete {
            dialog = finalDialogs.first(where: { isCompleteRenameModal($0) })
        }
    }

    guard let dlg = dialog, let textField = dlg.textField, dlg.confirmBtn != nil else {
        let finalDialogs = findModalDialogs(axApp)
        var cleanup = ModalDismissResult(hadModal: false, dismissed: true, modalKind: nil, method: nil, diagnostic: nil)
        if let cleanupIdx = selectRenameModalCleanupIndex(finalDialogs.map { $0.snapshot }) {
            cleanup = dismissModalDialogStrict(axApp, target: finalDialogs[cleanupIdx], app: app, allowEscapeKey: true)
        }
        modalMayBeOpen = false
        return (
            false,
            nil,
            item.desc,
            "点击重命名菜单后未检测到完整的 Rename 输入弹窗（cleanup=\(cleanup.diagnostic ?? "none")）",
            cleanup.hadModal ? cleanup.dismissed : nil,
            cleanup.diagnostic
        )
    }

    // 1. 聚焦输入框并写入目标标题（写后回读校验，首轮未生效重试一次）
    var writeOk = false
    var lastSetErr: AXError = .failure
    var lastReadBack = ""
    for _ in 0..<2 {
        let curTf = findRenameModal(axApp)?.textField ?? textField
        _ = AXUIElementSetAttributeValue(curTf, kAXFocusedAttribute as CFString, kCFBooleanTrue)
        usleep(60_000)
        lastSetErr = AXUIElementSetAttributeValue(curTf, kAXValueAttribute as CFString, cleanTitle as CFTypeRef)
        usleep(140_000)
        lastReadBack = axString(curTf, kAXValueAttribute)
        if lastSetErr == .success && lastReadBack == cleanTitle {
            writeOk = true
            break
        }
    }
    guard writeOk else {
        let cleanup = dismissModalDialogStrict(axApp, target: dlg, app: app, allowEscapeKey: true)
        return (
            false,
            nil,
            item.desc,
            "写入重命名文本框失败（err=\(lastSetErr.rawValue), readBack=\(lastReadBack), cleanup=\(cleanup.diagnostic ?? "none")）",
            cleanup.hadModal ? cleanup.dismissed : nil,
            cleanup.diagnostic
        )
    }

    // 2. 等待 Confirm 按钮启用
    _ = waitUntil(timeoutSec: 1.0, intervalMs: 60) {
        guard let curBtn = findRenameModal(axApp)?.confirmBtn else { return false }
        return axBool(curBtn, kAXEnabledAttribute) != false
    }

    // 3. 确认提交并校验弹窗消失（最多 3 轮：Confirm axPress -> AXConfirm + Confirm axPress -> Return 键兜底）
    var modalClosed = false
    for attempt in 0..<3 {
        if findRenameModal(axApp) == nil && findModalDialogs(axApp).isEmpty {
            modalClosed = true
            break
        }
        let curDlg = findRenameModal(axApp) ?? dlg
        if let curBtn = curDlg.confirmBtn {
            _ = axPress(curBtn)
        }
        if attempt >= 1, let curTf = curDlg.textField {
            _ = AXUIElementPerformAction(curTf, kAXConfirmAction as CFString)
        }
        if attempt >= 2, let pid = (app ?? getGeminiApp())?.processIdentifier {
            if let curTf = curDlg.textField {
                _ = AXUIElementSetAttributeValue(curTf, kAXFocusedAttribute as CFString, kCFBooleanTrue)
            }
            _ = postKeyToPid(pid, keyCode: 36) // Return
        }
        if waitUntil(timeoutSec: 1.4, intervalMs: 80, { findModalDialogs(axApp).isEmpty }) {
            modalClosed = true
            break
        }
    }

    if !modalClosed {
        let cleanup = dismissModalDialogStrict(axApp, app: app, allowEscapeKey: true)
        return (
            false,
            nil,
            item.desc,
            "点击 Confirm 后 Rename 弹窗未关闭，已执行兜底关闭（cleanup=\(cleanup.diagnostic ?? "none")）",
            cleanup.hadModal ? cleanup.dismissed : nil,
            cleanup.diagnostic
        )
    }

    // 4. 弹窗已关闭，等待侧边栏标题刷新
    var latestDesc: String? = nil
    let titleConfirmTimeout = retryAfterUnconfirmedTitle ? 4.0 : 3.0
    let updated = waitUntil(timeoutSec: titleConfirmTimeout, intervalMs: 100) {
        guard let mwNow = getMainWindow(axApp) else { return false }
        guard findModalDialogs(axApp).isEmpty else { return false }
        if let cur = findSidebarConversationById(mwNow, convId: convId) {
            latestDesc = cur.desc
            return sidebarDescMatchesTitle(cur.desc, expectedTitle: cleanTitle)
        }
        return false
    }
    if updated {
        renameSucceeded = true
        return (true, cleanTitle, latestDesc, nil, preModal.hadModal ? true : nil, preModal.diagnostic)
    }

    // Gemini can publish its generated title after the first Rename dialog closes.
    // Reopen only this conversation's editor and confirm its title again.
    if retryAfterUnconfirmedTitle && findModalDialogs(axApp).isEmpty {
        modalMayBeOpen = false
        return renameConversationExplicit(axApp, app: app, convId: convId, title: cleanTitle)
    }

    let cleanup = dismissModalDialogStrict(axApp, app: app, allowEscapeKey: true)
    return (
        false,
        nil,
        latestDesc ?? item.desc,
        "提交重命名后未在 \(titleConfirmTimeout)s 内确认侧边栏标题刷新",
        cleanup.hadModal ? cleanup.dismissed : (preModal.hadModal ? true : nil),
        cleanup.diagnostic ?? preModal.diagnostic
    )
}
