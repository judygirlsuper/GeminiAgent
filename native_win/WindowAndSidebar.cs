using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Threading;

namespace GeminiAgentUia
{
    public sealed class SidebarConvItem
    {
        public string id;
        public string title;
        public string url;
        public string badge;
        public bool isActive;
        public IUIAutomationElement element;
    }

    public sealed class WindowLookupResult
    {
        public IntPtr hwnd;
        public bool running;
        public bool uipiDenied;
        public bool ambiguous;
        public string error;
    }

    public sealed class ModalDismissResult
    {
        public bool hadModal;
        public bool dismissed;
        public string modalKind;
        public string diagnostic;
    }

    public static class WindowAndSidebar
    {
        public static Process GetGeminiMainProcess()
        {
            Process[] procs = Process.GetProcessesByName("Gemini");
            for (int i = 0; i < procs.Length; i++)
            {
                try
                {
                    if (procs[i].MainWindowHandle != IntPtr.Zero)
                    {
                        return procs[i];
                    }
                }
                catch { }
            }
            return procs.Length > 0 ? procs[0] : null;
        }

        public static WindowLookupResult FindGeminiMainWindow()
        {
            WindowLookupResult res = new WindowLookupResult();
            HashSet<uint> pids = new HashSet<uint>();
            Process[] procs = Process.GetProcessesByName("Gemini");
            for (int i = 0; i < procs.Length; i++)
            {
                try { pids.Add((uint)procs[i].Id); } catch { }
            }
            if (pids.Count == 0)
            {
                res.running = false;
                res.error = "Gemini.exe is not running (strict-background mode never auto-launches apps).";
                return res;
            }
            res.running = true;

            List<IntPtr> candidates = new List<IntPtr>();
            NativeWin32.EnumWindows(delegate(IntPtr hWnd, IntPtr lp) {
                uint pid;
                NativeWin32.GetWindowThreadProcessId(hWnd, out pid);
                if (!pids.Contains(pid)) return true;

                StringBuilder cls = new StringBuilder(128);
                NativeWin32.GetClassName(hWnd, cls, cls.Capacity);
                StringBuilder title = new StringBuilder(128);
                NativeWin32.GetWindowText(hWnd, title, title.Capacity);

                if (cls.ToString() == GeminiUISelectors.MainWindowClass &&
                    title.ToString() == GeminiUISelectors.MainWindowTitle &&
                    NativeWin32.IsWindowVisible(hWnd))
                {
                    candidates.Add(hWnd);
                }
                return true;
            }, IntPtr.Zero);

            if (candidates.Count == 0)
            {
                res.error = "Gemini main window is unavailable or hidden to tray. Please restore the Gemini window.";
                return res;
            }
            if (candidates.Count > 1)
            {
                res.ambiguous = true;
                res.error = string.Format("Found {0} ambiguous Gemini main windows; refusing to guess.", candidates.Count);
                return res;
            }

            IntPtr hwnd = candidates[0];
            if (NativeWin32.IsIconic(hwnd))
            {
                res.error = "Gemini main window is minimized. Electron does not expose the web UIA tree while minimized; please keep it restored behind other windows.";
                return res;
            }
            NativeWin32.RECT r;
            if (NativeWin32.GetWindowRect(hwnd, out r))
            {
                if ((r.Bottom - r.Top) < 200 || (r.Right - r.Left) < 200)
                {
                    res.error = "Gemini main window is too small or collapsed.";
                    return res;
                }
            }
            res.hwnd = hwnd;
            return res;
        }

        public static IUIAutomationElement GetMainWebDocument(IUIAutomation uia, IntPtr hwnd, out bool uipiDenied)
        {
            uipiDenied = false;
            if (uia == null || hwnd == IntPtr.Zero) return null;
            UiaCore.WakeChromiumUia(hwnd);
            IUIAutomationElement root = null;
            try
            {
                root = uia.ElementFromHandle(hwnd);
            }
            catch (System.Runtime.InteropServices.COMException cex)
            {
                if (cex.ErrorCode == UiaCore.E_ACCESSDENIED) uipiDenied = true;
                return null;
            }
            catch (UnauthorizedAccessException)
            {
                uipiDenied = true;
                return null;
            }
            catch
            {
                return null;
            }
            if (root == null) return null;

            IUIAutomationTreeWalker walker = uia.ControlViewWalker;
            for (int attempt = 0; attempt < 4; attempt++)
            {
                List<IUIAutomationElement> docs = new List<IUIAutomationElement>();
                UiaCore.FindAll(walker, root, 16, delegate(IUIAutomationElement el) {
                    return UiaCore.SafeControlType(el) == UiaCore.CT_Document;
                }, docs, 24);

                List<IUIAutomationElement> geminiDocs = new List<IUIAutomationElement>();
                for (int i = 0; i < docs.Count; i++)
                {
                    tagRECT rc = UiaCore.SafeRect(docs[i]);
                    int h = rc.bottom - rc.top;
                    int w = rc.right - rc.left;
                    if (h <= 100 || w <= 100) continue;
                    string docUrl = ReadDocumentUrl(docs[i]);
                    if (!GeminiUISelectors.IsGeminiWebOriginUrl(docUrl)) continue;

                    bool dup = false;
                    for (int j = 0; j < geminiDocs.Count; j++)
                    {
                        if (UiaCore.SameElement(uia, geminiDocs[j], docs[i]))
                        {
                            dup = true;
                            break;
                        }
                    }
                    if (!dup) geminiDocs.Add(docs[i]);
                }

                if (geminiDocs.Count == 1)
                {
                    return geminiDocs[0];
                }
                if (geminiDocs.Count > 1)
                {
                    // Multiple distinct https://gemini.google.com web documents >100px: fail closed
                    return null;
                }
                Thread.Sleep(400);
            }
            return null;
        }

        public static string ReadDocumentUrl(IUIAutomationElement mainDoc)
        {
            if (mainDoc == null) return "";
            string v = UiaCore.SafeValue(mainDoc);
            if (!string.IsNullOrEmpty(v)) return v.Trim();
            return UiaCore.SafeLegacyValue(mainDoc).Trim();
        }

        public static string ReadActiveConversationId(IUIAutomationElement mainDoc)
        {
            string url = ReadDocumentUrl(mainDoc);
            return GeminiUISelectors.ExtractConversationIdFromUrl(url);
        }

        public static IUIAutomationElement FindSidebarContainer(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            return UiaCore.FindFirst(walker, mainDoc, 10, delegate(IUIAutomationElement el) {
                string nm = UiaCore.SafeName(el);
                string role = UiaCore.SafeAriaRole(el);
                return (role == "region" || role == "navigation") && NameInList(nm, GeminiUISelectors.SidebarRegionNames);
            });
        }

        public static IUIAutomationElement FindRecentChatsNav(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            IUIAutomationElement scope = FindSidebarContainer(walker, mainDoc) ?? mainDoc;
            return UiaCore.FindFirst(walker, scope, 12, delegate(IUIAutomationElement el) {
                string nm = UiaCore.SafeName(el);
                string role = UiaCore.SafeAriaRole(el);
                return role == "navigation" && NameInList(nm, GeminiUISelectors.RecentChatsNavNames);
            });
        }

        public static bool IsSidebarVisible(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            if (FindRecentChatsNav(walker, mainDoc) != null) return true;
            IUIAutomationElement closeBtn = UiaCore.FindFirst(walker, mainDoc, 10, delegate(IUIAutomationElement el) {
                return UiaCore.SafeControlType(el) == UiaCore.CT_Button &&
                       NameInList(UiaCore.SafeName(el), GeminiUISelectors.CloseSidebarNames);
            });
            return closeBtn != null;
        }

        public static bool EnsureSidebarVisibleExplicit(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            if (IsSidebarVisible(walker, mainDoc)) return true;
            IUIAutomationElement openBtn = UiaCore.FindFirst(walker, mainDoc, 10, delegate(IUIAutomationElement el) {
                return UiaCore.SafeControlType(el) == UiaCore.CT_Button &&
                       NameInList(UiaCore.SafeName(el), GeminiUISelectors.OpenSidebarNames);
            });
            if (openBtn == null) return false;
            if (!UiaCore.InvokeElement(openBtn)) return false;
            return UiaCore.WaitUntil(2.0, 100, delegate() {
                return IsSidebarVisible(walker, mainDoc);
            });
        }

        public static bool TryListSidebarConversationsStrict(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement mainDoc,
            out List<SidebarConvItem> items)
        {
            items = new List<SidebarConvItem>();
            IUIAutomationElement nav = FindRecentChatsNav(walker, mainDoc);
            if (nav == null) return false;

            List<IUIAutomationElement> links = new List<IUIAutomationElement>();
            bool scanOk = UiaCore.FindAllChecked(walker, nav, 20, delegate(IUIAutomationElement el) {
                int ct;
                if (!UiaCore.TryControlType(el, out ct)) return null;
                return ct == UiaCore.CT_Hyperlink;
            }, links, 250, 400);

            for (int i = 0; i < links.Count; i++)
            {
                IUIAutomationElement lk = links[i];
                string url;
                if (!UiaCore.TryLegacyValue(lk, out url))
                {
                    scanOk = false;
                    continue;
                }
                string cid = GeminiUISelectors.ExtractConversationIdFromUrl(url);
                if (string.IsNullOrEmpty(cid)) continue;

                string title;
                string cls;
                string aria;
                bool okTitle = UiaCore.TryName(lk, out title);
                bool okCls = UiaCore.TryClassName(lk, out cls);
                bool okAria = UiaCore.TryAriaProperties(lk, out aria);
                if (!okTitle || !okCls || !okAria)
                {
                    scanOk = false;
                }

                bool active = okCls && okAria &&
                              (cls.IndexOf("is-active", StringComparison.OrdinalIgnoreCase) >= 0 ||
                               cls.IndexOf("mdc-list-item--activated", StringComparison.OrdinalIgnoreCase) >= 0 ||
                               aria.IndexOf("current=page", StringComparison.OrdinalIgnoreCase) >= 0);

                SidebarConvItem item = new SidebarConvItem();
                item.id = cid;
                item.title = okTitle ? title : "";
                item.url = url;
                item.badge = okTitle ? GeminiUISelectors.ClassifySidebarBadge(title) : BadgeNames.Unknown;
                item.isActive = active;
                item.element = lk;
                items.Add(item);
            }
            return scanOk;
        }

        public static List<SidebarConvItem> ListSidebarConversations(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            List<SidebarConvItem> items;
            TryListSidebarConversationsStrict(walker, mainDoc, out items);
            return items;
        }

        public static SidebarConvItem FindSidebarConversationById(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc, string convId)
        {
            string normTarget = GeminiUISelectors.NormalizeConversationId(convId);
            if (string.IsNullOrEmpty(normTarget)) return null;
            List<SidebarConvItem> items = ListSidebarConversations(walker, mainDoc);
            for (int i = 0; i < items.Count; i++)
            {
                if (string.Equals(items[i].id, normTarget, StringComparison.OrdinalIgnoreCase))
                {
                    return items[i];
                }
            }
            return null;
        }

        /// <summary>
        /// Strict URL-grounded selection check: NEVER allows a cached/stale sidebar item.isActive boolean
        /// to override a missing, non-Gemini, or conflicting document URL.
        /// </summary>
        public static bool IsConversationSelected(IUIAutomationElement mainDoc, SidebarConvItem item, string targetConvId)
        {
            if (mainDoc == null || item == null) return false;
            string normTarget = GeminiUISelectors.NormalizeConversationId(targetConvId);
            if (string.IsNullOrEmpty(normTarget)) return false;
            string docUrl = ReadDocumentUrl(mainDoc);
            if (!GeminiUISelectors.IsGeminiWebOriginUrl(docUrl)) return false;
            string urlConvId = GeminiUISelectors.ExtractConversationIdFromUrl(docUrl);
            if (string.IsNullOrEmpty(urlConvId)) return false;
            return string.Equals(urlConvId, normTarget, StringComparison.OrdinalIgnoreCase);
        }

        /// <summary>
        /// Re-fetches the live Gemini window, main web document, full sidebar list, and URL immediately before
        /// any side-effecting action; fails closed if another sidebar item claims active state or URL disagrees.
        /// </summary>
        public static bool RefreshAndVerifyTargetConversationLive(
            IUIAutomation uia,
            IntPtr expectedHwnd,
            string targetConvId,
            out IUIAutomationElement liveMainDoc,
            out SidebarConvItem liveItem,
            out string err)
        {
            liveMainDoc = null;
            liveItem = null;
            err = null;
            string normTarget = GeminiUISelectors.NormalizeConversationId(targetConvId);
            if (string.IsNullOrEmpty(normTarget))
            {
                err = "Invalid target conversation ID.";
                return false;
            }
            WindowLookupResult wlr = FindGeminiMainWindow();
            if (wlr.hwnd == IntPtr.Zero || (expectedHwnd != IntPtr.Zero && wlr.hwnd != expectedHwnd))
            {
                err = wlr.error ?? "Gemini main window handle changed or became unavailable.";
                return false;
            }
            bool uipiDenied;
            liveMainDoc = GetMainWebDocument(uia, wlr.hwnd, out uipiDenied);
            if (uipiDenied || liveMainDoc == null)
            {
                err = uipiDenied ? "UIPI elevation mismatch accessing Gemini.exe." : "Main Gemini web document unavailable.";
                return false;
            }
            List<SidebarConvItem> allItems;
            bool scanOk = TryListSidebarConversationsStrict(uia.ControlViewWalker, liveMainDoc, out allItems);
            for (int i = 0; i < allItems.Count; i++)
            {
                if (string.Equals(allItems[i].id, normTarget, StringComparison.OrdinalIgnoreCase))
                {
                    liveItem = allItems[i];
                }
                else if (allItems[i].isActive)
                {
                    err = string.Format("Sidebar active marker conflicts with target conversation ({0} is active).", allItems[i].id);
                    return false;
                }
            }
            if (!scanOk)
            {
                err = "Sidebar UIA scan incomplete during live conversation verification.";
                return false;
            }
            if (liveItem == null)
            {
                err = "Target conversation missing from sidebar: " + normTarget;
                return false;
            }
            if (!IsConversationSelected(liveMainDoc, liveItem, normTarget))
            {
                err = string.Format("Active document URL ({0}) does not match target conversation ({1}).", ReadDocumentUrl(liveMainDoc), normTarget);
                return false;
            }
            return true;
        }

        public static bool SelectConversationStrict(
            IUIAutomation uia,
            IntPtr expectedHwnd,
            IUIAutomationTreeWalker walker,
            IUIAutomationElement mainDoc,
            string convId,
            SidebarConvItem item)
        {
            IUIAutomationElement dummyDoc;
            SidebarConvItem dummyItem;
            string dummyErr;
            if (RefreshAndVerifyTargetConversationLive(uia, expectedHwnd, convId, out dummyDoc, out dummyItem, out dummyErr))
            {
                return true;
            }
            if (item == null || item.element == null) return false;
            if (!UiaCore.InvokeElement(item.element)) return false;
            return UiaCore.WaitUntil(4.5, 120, delegate() {
                IUIAutomationElement liveDoc;
                SidebarConvItem liveIt;
                string liveErr;
                return RefreshAndVerifyTargetConversationLive(uia, expectedHwnd, convId, out liveDoc, out liveIt, out liveErr);
            });
        }

        public static bool IsComposerAccessoryButtonAttributes(string className, string ariaProps)
        {
            string cls = (className ?? "").ToLowerInvariant();
            string aria = (ariaProps ?? "").ToLowerInvariant();
            if (cls.Contains("folder-chip") ||
                cls.Contains("clear-folder-button") ||
                cls.Contains("upload-card") ||
                cls.Contains("input-area-switch") ||
                cls.Contains("mode-picker") ||
                cls.Contains("model-picker") ||
                cls.Contains("share-screen") ||
                cls.Contains("mic-button") ||
                cls.Contains("speech") ||
                cls.Contains("gem-segmented-button") ||
                cls.Contains("new-chat") ||
                cls.Contains("mdc-list-item"))
            {
                return true;
            }
            if (aria.Contains("haspopup=menu") ||
                aria.Contains("haspopup=listbox") ||
                aria.Contains("haspopup=dialog") ||
                aria.Contains("haspopup=true") ||
                aria.Contains("pressed=true") ||
                aria.Contains("pressed=false"))
            {
                return true;
            }
            return false;
        }

        public static IUIAutomationElement FindComposerContainer(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            if (mainDoc == null) return null;
            return UiaCore.FindFirst(walker, mainDoc, 16, delegate(IUIAutomationElement el) {
                string cls = UiaCore.SafeClassName(el);
                return cls.IndexOf("text-input-field", StringComparison.OrdinalIgnoreCase) >= 0 &&
                       cls.IndexOf("text-input-field_", StringComparison.OrdinalIgnoreCase) < 0 &&
                       cls.IndexOf("text-input-field-", StringComparison.OrdinalIgnoreCase) < 0;
            });
        }

        public static IUIAutomationElement FindComposerEditor(IUIAutomationTreeWalker walker, IUIAutomationElement scope)
        {
            if (scope == null) return null;
            IUIAutomationElement container = FindComposerContainer(walker, scope) ?? scope;
            return UiaCore.FindFirst(walker, container, 14, delegate(IUIAutomationElement el) {
                return UiaCore.SafeControlType(el) == UiaCore.CT_Edit &&
                       UiaCore.SafeClassName(el).IndexOf("ql-editor", StringComparison.OrdinalIgnoreCase) >= 0;
            });
        }

        public static IUIAutomationElement FindSendButton(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            IUIAutomationElement container = FindComposerContainer(walker, mainDoc);
            if (container == null) return null;
            return UiaCore.FindFirst(walker, container, 14, delegate(IUIAutomationElement el) {
                if (UiaCore.SafeControlType(el) != UiaCore.CT_Button) return false;
                string cls = UiaCore.SafeClassName(el);
                string aria = UiaCore.SafeAriaProperties(el);
                if (IsComposerAccessoryButtonAttributes(cls, aria)) return false;
                return NameInList(UiaCore.SafeName(el), GeminiUISelectors.SendButtonExactNames);
            });
        }

        /// <summary>
        /// Tri-state checked Stop button probe:
        /// - Scoped strictly inside the composer container (if composer or ql-editor is missing/unreadable -> Uncertain);
        /// - Excludes folder chips (e.g. a folder named "Stop Watch"), menu popups, and toggle controls;
        /// - Never swallows COMException or traversal truncation as Absent.
        /// </summary>
        public static UiaProbeState ProbeStopButtonStrict(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement mainDoc,
            out IUIAutomationElement stopBtn)
        {
            stopBtn = null;
            if (walker == null || mainDoc == null) return UiaProbeState.Uncertain;
            IUIAutomationElement container = FindComposerContainer(walker, mainDoc);
            if (container == null) return UiaProbeState.Uncertain;

            bool sawEditor = false;
            List<IUIAutomationElement> matches = new List<IUIAutomationElement>();
            bool scanOk = UiaCore.FindAllChecked(walker, container, 24, delegate(IUIAutomationElement el) {
                int ct;
                string nm;
                string cls;
                string aria;
                if (!UiaCore.TryControlType(el, out ct)) return null;
                if (!UiaCore.TryClassName(el, out cls)) return null;
                if (ct == UiaCore.CT_Edit && cls.IndexOf("ql-editor", StringComparison.OrdinalIgnoreCase) >= 0)
                {
                    sawEditor = true;
                    return false;
                }
                if (ct != UiaCore.CT_Button) return false;
                if (!UiaCore.TryName(el, out nm)) return null;
                if (!UiaCore.TryAriaProperties(el, out aria)) return null;
                if (IsComposerAccessoryButtonAttributes(cls, aria)) return false;
                if (NameInList(nm.Trim(), GeminiUISelectors.StopButtonExactNames)) return true;
                if (cls.IndexOf("stop-icon", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    cls.IndexOf("stop-button", StringComparison.OrdinalIgnoreCase) >= 0)
                {
                    return true;
                }
                return false;
            }, matches, 8, 400);

            if (matches.Count > 0)
            {
                stopBtn = matches[0];
                return UiaProbeState.Present;
            }
            if (!scanOk || !sawEditor)
            {
                return UiaProbeState.Uncertain;
            }
            return UiaProbeState.Absent;
        }

        public static bool IsTaskModeActive(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc, out IUIAutomationElement taskBtn)
        {
            taskBtn = UiaCore.FindFirst(walker, mainDoc, 16, delegate(IUIAutomationElement el) {
                if (UiaCore.SafeControlType(el) != UiaCore.CT_Button) return false;
                return NameInList(UiaCore.SafeName(el), GeminiUISelectors.TaskModeButtonNames);
            });
            if (taskBtn == null) return false;
            string aria = UiaCore.SafeAriaProperties(taskBtn);
            return aria.IndexOf("pressed=true", StringComparison.OrdinalIgnoreCase) >= 0;
        }

        /// <summary>
        /// Strict tri-state folder chip reader: returns false if composer/editor is missing, traversal is truncated/fails,
        /// or any matched folder chip has an unreadable or empty name (never conflates read failure with 0 chips).
        /// </summary>
        public static bool TryReadAttachedFolderChipNamesStrict(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement mainDoc,
            out List<string> names)
        {
            names = new List<string>();
            if (walker == null || mainDoc == null) return false;
            IUIAutomationElement container = FindComposerContainer(walker, mainDoc);
            if (container == null) return false;
            if (FindComposerEditor(walker, container) == null) return false;

            List<IUIAutomationElement> chips = new List<IUIAutomationElement>();
            bool scanOk = UiaCore.FindAllChecked(walker, container, 20, delegate(IUIAutomationElement el) {
                int ct;
                if (!UiaCore.TryControlType(el, out ct)) return null;
                if (ct != UiaCore.CT_Button) return false;
                string cls;
                if (!UiaCore.TryClassName(el, out cls)) return null;
                return cls.IndexOf("folder-chip", StringComparison.OrdinalIgnoreCase) >= 0 &&
                       cls.IndexOf("has-selection", StringComparison.OrdinalIgnoreCase) >= 0;
            }, chips, 16, 300);
            if (!scanOk) return false;

            for (int i = 0; i < chips.Count; i++)
            {
                string nm;
                if (!UiaCore.TryName(chips[i], out nm)) return false;
                nm = nm.Trim();
                if (string.IsNullOrEmpty(nm)) return false;
                names.Add(nm);
            }
            return true;
        }

        public static List<string> ReadAttachedFolderChipNames(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            List<string> names;
            if (!TryReadAttachedFolderChipNamesStrict(walker, mainDoc, out names))
            {
                return new List<string>();
            }
            return names;
        }

        public static string DetectCurrentModelNameReadOnly(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            IUIAutomationElement container = FindComposerContainer(walker, mainDoc) ?? mainDoc;
            IUIAutomationElement picker = UiaCore.FindFirst(walker, container, 12, delegate(IUIAutomationElement el) {
                if (UiaCore.SafeControlType(el) != UiaCore.CT_Button) return false;
                string nm = UiaCore.SafeName(el);
                return nm.IndexOf("mode picker", StringComparison.OrdinalIgnoreCase) >= 0 ||
                       nm.IndexOf("模型", StringComparison.OrdinalIgnoreCase) >= 0;
            });
            if (picker == null) return null;
            return GeminiUISelectors.ExtractModelNameFromPickerLabel(UiaCore.SafeName(picker));
        }

        private static bool ContainsConversationBodyTextRec(
            IUIAutomation uia,
            IUIAutomationTreeWalker walker,
            IUIAutomationElement el,
            int depth,
            int maxDepth,
            IUIAutomationElement composerScope,
            IUIAutomationElement sidebarScope,
            string needle)
        {
            if (el == null || depth > maxDepth) return false;
            if (composerScope != null && UiaCore.SameElement(uia, el, composerScope)) return false;
            if (sidebarScope != null && UiaCore.SameElement(uia, el, sidebarScope)) return false;
            string cls = UiaCore.SafeClassName(el);
            if (cls.IndexOf("ql-editor", StringComparison.OrdinalIgnoreCase) >= 0) return false;

            string nm = UiaCore.SafeName(el);
            if (!string.IsNullOrEmpty(nm) && nm.IndexOf(needle, StringComparison.Ordinal) >= 0) return true;
            string val = UiaCore.SafeValue(el);
            if (!string.IsNullOrEmpty(val) && val.IndexOf(needle, StringComparison.Ordinal) >= 0) return true;

            IUIAutomationElement child = null;
            try { child = walker.GetFirstChildElement(el); } catch { child = null; }
            int guard = 0;
            while (child != null && guard < 400)
            {
                guard++;
                if (ContainsConversationBodyTextRec(uia, walker, child, depth + 1, maxDepth, composerScope, sidebarScope, needle))
                {
                    return true;
                }
                try { child = walker.GetNextSiblingElement(child); } catch { child = null; }
            }
            return false;
        }

        /// <summary>
        /// Checks whether the rendered conversation body (strictly excluding sidebar navigation and composer editor)
        /// contains the exact initialization token submitted by prepare-slot.
        /// </summary>
        public static bool MainDocumentContainsText(
            IUIAutomation uia,
            IUIAutomationTreeWalker walker,
            IUIAutomationElement mainDoc,
            string needle)
        {
            if (uia == null || walker == null || mainDoc == null || string.IsNullOrEmpty(needle)) return false;
            IUIAutomationElement composerScope = FindComposerContainer(walker, mainDoc);
            IUIAutomationElement sidebarScope = FindSidebarContainer(walker, mainDoc) ?? FindRecentChatsNav(walker, mainDoc);
            return ContainsConversationBodyTextRec(uia, walker, mainDoc, 0, 22, composerScope, sidebarScope, needle);
        }

        public static bool TryFindDialogsStrict(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement mainDoc,
            out List<IUIAutomationElement> dialogs)
        {
            dialogs = new List<IUIAutomationElement>();
            if (walker == null || mainDoc == null) return false;
            return UiaCore.FindAllChecked(walker, mainDoc, 34, delegate(IUIAutomationElement el) {
                string role;
                if (!UiaCore.TryAriaRole(el, out role)) return null;
                return role == "dialog" || role == "alertdialog";
            }, dialogs, 8, 600);
        }

        public static bool TryDialogContainsToolConfirmation(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement dialog,
            out bool hasToolConfirm)
        {
            hasToolConfirm = false;
            if (walker == null || dialog == null) return false;
            List<IUIAutomationElement> hits = new List<IUIAutomationElement>();
            bool scanOk = UiaCore.FindAllChecked(walker, dialog, 24, delegate(IUIAutomationElement el) {
                string nm;
                if (!UiaCore.TryName(el, out nm)) return null;
                return GeminiUISelectors.ExtractToolConfirmationName(nm) != null;
            }, hits, 4, 300);
            if (!scanOk) return false;
            hasToolConfirm = hits.Count > 0;
            return true;
        }

        public static bool DialogContainsToolConfirmation(IUIAutomationTreeWalker walker, IUIAutomationElement dialog)
        {
            bool hasConfirm;
            if (!TryDialogContainsToolConfirmation(walker, dialog, out hasConfirm)) return true; // Fail closed
            return hasConfirm;
        }

        public static bool IsVerifiedRenameDialog(IUIAutomationTreeWalker walker, IUIAutomationElement dialog)
        {
            if (dialog == null) return false;
            bool hasConfirm;
            if (!TryDialogContainsToolConfirmation(walker, dialog, out hasConfirm) || hasConfirm) return false;

            string rootName;
            if (!UiaCore.TryName(dialog, out rootName)) return false;
            if (GeminiUISelectors.IsRenameModalText(rootName)) return true;

            List<IUIAutomationElement> headings = new List<IUIAutomationElement>();
            bool scanOk = UiaCore.FindAllChecked(walker, dialog, 18, delegate(IUIAutomationElement el) {
                int ct;
                if (!UiaCore.TryControlType(el, out ct)) return null;
                if (ct != UiaCore.CT_Text && ct != UiaCore.CT_Group) return false;
                string nm;
                if (!UiaCore.TryName(el, out nm)) return null;
                return GeminiUISelectors.IsRenameModalText(nm);
            }, headings, 4, 200);
            return scanOk && headings.Count > 0;
        }

        public static ModalDismissResult DismissModalDialogStrict(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            ModalDismissResult res = new ModalDismissResult();
            List<IUIAutomationElement> dialogs;
            if (!TryFindDialogsStrict(walker, mainDoc, out dialogs))
            {
                res.hadModal = true;
                res.modalKind = "scan_uncertain";
                res.dismissed = false;
                res.diagnostic = "dialog_scan_incomplete";
                return res;
            }
            if (dialogs.Count == 0) return res;
            if (dialogs.Count > 1)
            {
                res.hadModal = true;
                res.modalKind = "multiple_modals";
                res.dismissed = false;
                res.diagnostic = "refusing_to_dismiss_multiple_modals";
                return res;
            }

            IUIAutomationElement dialog = dialogs[0];
            bool hasToolConfirm;
            if (!TryDialogContainsToolConfirmation(walker, dialog, out hasToolConfirm))
            {
                res.hadModal = true;
                res.modalKind = "unreadable_modal";
                res.dismissed = false;
                res.diagnostic = "dialog_confirmation_scan_incomplete";
                return res;
            }
            // Never touch tool confirmation dialogs
            if (hasToolConfirm)
            {
                return res;
            }

            res.hadModal = true;
            if (!IsVerifiedRenameDialog(walker, dialog))
            {
                res.modalKind = "unknown_modal";
                res.dismissed = false;
                res.diagnostic = "refusing_to_dismiss_unrecognized_modal";
                return res;
            }

            res.modalKind = "rename_chat";
            IUIAutomationElement cancelBtn = UiaCore.FindFirst(walker, dialog, 14, delegate(IUIAutomationElement el) {
                if (UiaCore.SafeControlType(el) != UiaCore.CT_Button) return false;
                string nm = UiaCore.SafeName(el).Trim().ToLowerInvariant();
                for (int i = 0; i < GeminiUISelectors.ModalCancelLabels.Length; i++)
                {
                    if (nm == GeminiUISelectors.ModalCancelLabels[i]) return true;
                }
                return false;
            });
            if (cancelBtn != null && UiaCore.InvokeElement(cancelBtn))
            {
                bool closed = UiaCore.WaitUntil(2.0, 100, delegate() {
                    List<IUIAutomationElement> after;
                    return TryFindDialogsStrict(walker, mainDoc, out after) && after.Count == 0;
                });
                res.dismissed = closed;
                res.diagnostic = closed ? "clicked_cancel" : "cancel_did_not_close_dialog";
                return res;
            }
            res.dismissed = false;
            res.diagnostic = "no_safe_cancel_button_found";
            return res;
        }

        private static int CountUnicodeCodePoints(string s)
        {
            if (string.IsNullOrEmpty(s)) return 0;
            int count = 0;
            for (int i = 0; i < s.Length; i++)
            {
                if (char.IsHighSurrogate(s[i]) && i + 1 < s.Length && char.IsLowSurrogate(s[i + 1]))
                {
                    i++;
                }
                count++;
            }
            return count;
        }

        private static string TakeUnicodeCodePoints(string s, int maxPoints)
        {
            if (string.IsNullOrEmpty(s) || maxPoints <= 0) return "";
            StringBuilder sb = new StringBuilder();
            int count = 0;
            for (int i = 0; i < s.Length && count < maxPoints; i++)
            {
                char c = s[i];
                if (char.IsHighSurrogate(c) && i + 1 < s.Length && char.IsLowSurrogate(s[i + 1]))
                {
                    sb.Append(c);
                    sb.Append(s[i + 1]);
                    i++;
                }
                else
                {
                    sb.Append(c);
                }
                count++;
            }
            return sb.ToString();
        }

        public static string SanitizeSlotTitle(string raw)
        {
            if (string.IsNullOrEmpty(raw)) return "";
            StringBuilder sb = new StringBuilder();
            bool prevSpace = false;
            for (int i = 0; i < raw.Length; i++)
            {
                char c = raw[i];
                if (char.IsHighSurrogate(c))
                {
                    if (i + 1 < raw.Length && char.IsLowSurrogate(raw[i + 1]))
                    {
                        sb.Append(c);
                        sb.Append(raw[i + 1]);
                        i++;
                        prevSpace = false;
                    }
                    continue;
                }
                if (char.IsLowSurrogate(c)) continue;

                if (char.IsWhiteSpace(c) || c == '\r' || c == '\n' || c == '\t')
                {
                    if (!prevSpace && sb.Length > 0)
                    {
                        sb.Append(' ');
                        prevSpace = true;
                    }
                }
                else if (c >= 0x20)
                {
                    sb.Append(c);
                    prevSpace = false;
                }
            }
            string s = sb.ToString().Trim();
            if (CountUnicodeCodePoints(s) <= GeminiUISelectors.MaxSlotTitleChars)
            {
                return s;
            }
            System.Text.RegularExpressions.Match suffixMatch = System.Text.RegularExpressions.Regex.Match(s, @"(\s+#\d+)$");
            if (suffixMatch.Success)
            {
                string suffix = suffixMatch.Groups[1].Value;
                int suffixPts = CountUnicodeCodePoints(suffix);
                if (suffixPts < GeminiUISelectors.MaxSlotTitleChars && suffixPts < 16)
                {
                    string prefix = s.Substring(0, s.Length - suffix.Length).TrimEnd();
                    string keptPrefix = TakeUnicodeCodePoints(prefix, GeminiUISelectors.MaxSlotTitleChars - suffixPts).TrimEnd();
                    return (keptPrefix + suffix).Trim();
                }
            }
            return TakeUnicodeCodePoints(s, GeminiUISelectors.MaxSlotTitleChars).Trim();
        }

        public static bool NameInList(string candidate, string[] list)
        {
            if (string.IsNullOrEmpty(candidate)) return false;
            string t = candidate.Trim();
            for (int i = 0; i < list.Length; i++)
            {
                if (string.Equals(t, list[i], StringComparison.OrdinalIgnoreCase)) return true;
            }
            return false;
        }

        public static bool StartNewTaskExplicit(
            IUIAutomation uia,
            IntPtr expectedHwnd,
            IUIAutomationTreeWalker walker,
            IUIAutomationElement mainDoc,
            out IUIAutomationElement liveNewDoc)
        {
            liveNewDoc = null;
            IUIAutomationElement newChat = UiaCore.FindFirst(walker, mainDoc, 12, delegate(IUIAutomationElement el) {
                int ct = UiaCore.SafeControlType(el);
                if (ct != UiaCore.CT_Hyperlink && ct != UiaCore.CT_Button) return false;
                return NameInList(UiaCore.SafeName(el), GeminiUISelectors.NewChatNames);
            });
            if (newChat == null) return false;
            if (!UiaCore.InvokeElement(newChat)) return false;
            Thread.Sleep(400);

            // Must verify the live re-fetched document navigated back to an explicit allowlisted new-chat URL
            IUIAutomationElement verifiedDoc = null;
            bool onNewChatUrl = UiaCore.WaitUntil(4.5, 150, delegate() {
                bool uipi;
                IUIAutomationElement curDoc = GetMainWebDocument(uia, expectedHwnd, out uipi);
                if (uipi || curDoc == null) return false;
                string url = ReadDocumentUrl(curDoc);
                if (GeminiUISelectors.IsGeminiNewChatWebUrl(url) && FindComposerEditor(walker, curDoc) != null)
                {
                    verifiedDoc = curDoc;
                    return true;
                }
                return false;
            });
            if (!onNewChatUrl || verifiedDoc == null) return false;

            IUIAutomationElement taskBtn;
            if (!IsTaskModeActive(walker, verifiedDoc, out taskBtn))
            {
                if (taskBtn == null || !UiaCore.InvokeElement(taskBtn)) return false;
                bool ok = UiaCore.WaitUntil(2.5, 100, delegate() {
                    bool uipi2;
                    IUIAutomationElement curDoc2 = GetMainWebDocument(uia, expectedHwnd, out uipi2);
                    if (uipi2 || curDoc2 == null) return false;
                    if (!GeminiUISelectors.IsGeminiNewChatWebUrl(ReadDocumentUrl(curDoc2))) return false;
                    IUIAutomationElement tb2;
                    if (IsTaskModeActive(walker, curDoc2, out tb2))
                    {
                        verifiedDoc = curDoc2;
                        return true;
                    }
                    return false;
                });
                if (!ok) return false;
            }
            if (!GeminiUISelectors.IsGeminiNewChatWebUrl(ReadDocumentUrl(verifiedDoc))) return false;
            liveNewDoc = verifiedDoc;
            return true;
        }

        private static bool ListContainsFolder(List<string> chips, string mountBase)
        {
            for (int i = 0; i < chips.Count; i++)
            {
                if (string.Equals(chips[i], mountBase, StringComparison.OrdinalIgnoreCase)) return true;
            }
            return false;
        }

        public static bool ContainsExactCanonicalPath(string text, string canonicalPath)
        {
            if (string.IsNullOrEmpty(text) || string.IsNullOrEmpty(canonicalPath)) return false;
            string canon = AccountAndFolders.CanonicalPath(canonicalPath);
            if (string.IsNullOrEmpty(canon)) return false;
            string normText = text.Replace('/', '\\');

            int searchFrom = 0;
            while (searchFrom <= normText.Length - canon.Length)
            {
                int idx = normText.IndexOf(canon, searchFrom, StringComparison.OrdinalIgnoreCase);
                if (idx < 0) return false;
                bool leftOk = (idx == 0) ||
                              char.IsWhiteSpace(normText[idx - 1]) ||
                              normText[idx - 1] == '(' ||
                              normText[idx - 1] == '[';
                int end = idx + canon.Length;
                if (end < normText.Length && normText[end] == '\\')
                {
                    end++;
                }
                bool rightOk = (end == normText.Length) ||
                               normText[end] == '\r' ||
                               normText[end] == '\n' ||
                               normText[end] == ')' ||
                               normText[end] == ']';
                if (leftOk && rightOk) return true;
                searchFrom = idx + 1;
            }
            return false;
        }

        public static bool FolderMenuItemTextMatches(
            string rawItemName,
            string mountBase,
            string mountCanonical,
            bool hasDuplicateBasename)
        {
            if (string.IsNullOrEmpty(rawItemName) || string.IsNullOrEmpty(mountBase)) return false;
            string nm = rawItemName.Trim();
            if (nm.Length == 0) return false;

            string canon = AccountAndFolders.CanonicalPath(mountCanonical);
            bool itemContainsPath = nm.IndexOf(":\\", StringComparison.Ordinal) >= 0 ||
                                    nm.IndexOf(":/", StringComparison.Ordinal) >= 0 ||
                                    nm.IndexOf("\\\\", StringComparison.Ordinal) >= 0;
            if (itemContainsPath)
            {
                return !string.IsNullOrEmpty(canon) && ContainsExactCanonicalPath(nm, canon);
            }

            // Basename-only menu item: strictly forbidden when duplicate basenames exist among connected folders
            if (hasDuplicateBasename)
            {
                return false;
            }
            return string.Equals(nm, mountBase, StringComparison.OrdinalIgnoreCase);
        }

        private static bool? TryFolderMenuItemMatchesStrict(
            IUIAutomationElement el,
            string mountBase,
            string mountCanonical,
            bool hasDuplicateBasename)
        {
            int ct;
            if (!UiaCore.TryControlType(el, out ct)) return null;
            if (ct != UiaCore.CT_MenuItem && ct != UiaCore.CT_Button && ct != UiaCore.CT_ListItem) return false;
            string cls;
            if (!UiaCore.TryClassName(el, out cls)) return null;
            if ((cls ?? "").IndexOf("folder-chip", StringComparison.OrdinalIgnoreCase) >= 0) return false;
            string nm;
            if (!UiaCore.TryName(el, out nm)) return null;
            return FolderMenuItemTextMatches(nm, mountBase, mountCanonical, hasDuplicateBasename);
        }

        private static bool ClearAttachedFoldersExplicit(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc, double maxWaitSec)
        {
            if (maxWaitSec <= 0.05) return false;
            IUIAutomationElement composer = FindComposerContainer(walker, mainDoc);
            if (composer == null) return false;
            IUIAutomationElement clearBtn = UiaCore.FindFirst(walker, composer, 12, delegate(IUIAutomationElement el) {
                if (UiaCore.SafeControlType(el) != UiaCore.CT_Button) return false;
                return UiaCore.SafeClassName(el).IndexOf("clear-folder-button", StringComparison.OrdinalIgnoreCase) >= 0 ||
                       NameInList(UiaCore.SafeName(el), GeminiUISelectors.RemoveFolderNames);
            });
            if (clearBtn == null || !UiaCore.InvokeElement(clearBtn)) return false;
            return UiaCore.WaitUntil(Math.Min(2.0, maxWaitSec), 100, delegate() {
                List<string> curChips;
                return TryReadAttachedFolderChipNamesStrict(walker, mainDoc, out curChips) && curChips.Count == 0;
            });
        }

        public static bool EnsureFolderAttachedExplicit(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement mainDoc,
            string mountBase,
            string mountCanonical,
            bool hasDuplicateBasename)
        {
            return EnsureFolderAttachedExplicit(walker, mainDoc, mountBase, mountCanonical, hasDuplicateBasename, 15.0);
        }

        public static bool EnsureFolderAttachedExplicit(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement mainDoc,
            string mountBase,
            string mountCanonical,
            bool hasDuplicateBasename,
            double maxBudgetSec)
        {
            if (string.IsNullOrEmpty(mountBase) || maxBudgetSec <= 0.1) return false;
            Stopwatch attachSw = Stopwatch.StartNew();
            Func<double, double> remAttach = delegate(double cap) {
                return Math.Max(0.0, Math.Min(cap, maxBudgetSec - attachSw.Elapsed.TotalSeconds));
            };

            List<string> chips;
            if (!TryReadAttachedFolderChipNamesStrict(walker, mainDoc, out chips))
            {
                return false;
            }
            bool hasTarget = ListContainsFolder(chips, mountBase);

            // Only accept a pre-attached basename chip when NO duplicate basenames exist among connected folders
            if (!hasDuplicateBasename && hasTarget && chips.Count == 1)
            {
                return true;
            }

            // When duplicate basenames exist or unwanted folders are attached, clear ambiguous chips first
            // and require verified transition to 0 attached chips before selecting the exact target folder.
            if (chips.Count > 0 && (hasDuplicateBasename || !hasTarget || chips.Count > 1))
            {
                if (!ClearAttachedFoldersExplicit(walker, mainDoc, remAttach(2.0)))
                {
                    return false;
                }
                if (!TryReadAttachedFolderChipNamesStrict(walker, mainDoc, out chips) || chips.Count != 0)
                {
                    return false;
                }
            }
            if (remAttach(1.0) <= 0.1) return false;

            IUIAutomationElement composer = FindComposerContainer(walker, mainDoc);
            if (composer == null) return false;

            // Try composer's folder-chip button first (shows "Search folders" listbox with exact paths)
            IUIAutomationElement folderChipBtn = UiaCore.FindFirst(walker, composer, 12, delegate(IUIAutomationElement el) {
                return UiaCore.SafeControlType(el) == UiaCore.CT_Button &&
                       UiaCore.SafeClassName(el).IndexOf("folder-chip", StringComparison.OrdinalIgnoreCase) >= 0;
            });
            if (folderChipBtn != null && UiaCore.InvokeElement(folderChipBtn))
            {
                List<IUIAutomationElement> matchedItems = new List<IUIAutomationElement>();
                bool chipMenuScanOk = false;
                UiaCore.WaitUntil(remAttach(2.5), 120, delegate() {
                    matchedItems.Clear();
                    chipMenuScanOk = UiaCore.FindAllChecked(walker, mainDoc, 34, delegate(IUIAutomationElement el) {
                        return TryFolderMenuItemMatchesStrict(el, mountBase, mountCanonical, hasDuplicateBasename);
                    }, matchedItems, 8, 600);
                    return chipMenuScanOk && matchedItems.Count > 0;
                });
                if (!chipMenuScanOk || matchedItems.Count > 1)
                {
                    return false;
                }
                if (matchedItems.Count == 1)
                {
                    if (!UiaCore.InvokeElement(matchedItems[0]))
                    {
                        return false;
                    }
                    bool attached = UiaCore.WaitUntil(remAttach(2.0), 120, delegate() {
                        List<string> nowChips;
                        return TryReadAttachedFolderChipNamesStrict(walker, mainDoc, out nowChips) &&
                               nowChips.Count == 1 && ListContainsFolder(nowChips, mountBase);
                    });
                    if (attached) return true;
                }
            }

            // Ensure strictly confirmed 0 chips before trying Upload & tools fallback so a stale/wrong chip cannot pass
            List<string> preFbChips;
            if (!TryReadAttachedFolderChipNamesStrict(walker, mainDoc, out preFbChips))
            {
                return false;
            }
            if (preFbChips.Count != 0)
            {
                if (!ClearAttachedFoldersExplicit(walker, mainDoc, remAttach(2.0)) ||
                    !TryReadAttachedFolderChipNamesStrict(walker, mainDoc, out preFbChips) ||
                    preFbChips.Count != 0)
                {
                    return false;
                }
            }
            if (remAttach(1.5) <= 0.2) return false;

            // Fallback: Upload & tools -> optional Folder submenu -> unique exact mountCanonical item
            composer = FindComposerContainer(walker, mainDoc);
            if (composer == null) return false;
            IUIAutomationElement uploadBtn = UiaCore.FindFirst(walker, composer, 12, delegate(IUIAutomationElement el) {
                return UiaCore.SafeControlType(el) == UiaCore.CT_Button &&
                       NameInList(UiaCore.SafeName(el), GeminiUISelectors.UploadToolsNames);
            });
            if (uploadBtn != null && UiaCore.InvokeElement(uploadBtn))
            {
                int sleep1 = (int)Math.Min(400.0, Math.Max(0.0, remAttach(0.4) * 1000.0));
                if (sleep1 > 0) Thread.Sleep(sleep1);
                IUIAutomationElement folderMenu = UiaCore.FindFirst(walker, mainDoc, 20, delegate(IUIAutomationElement el) {
                    int ct = UiaCore.SafeControlType(el);
                    if (ct != UiaCore.CT_MenuItem && ct != UiaCore.CT_Button) return false;
                    return NameInList(UiaCore.SafeName(el), GeminiUISelectors.FolderMenuNames);
                });
                if (folderMenu != null)
                {
                    if (!UiaCore.InvokeElement(folderMenu))
                    {
                        return false;
                    }
                    int sleep2 = (int)Math.Min(350.0, Math.Max(0.0, remAttach(0.35) * 1000.0));
                    if (sleep2 > 0) Thread.Sleep(sleep2);
                }
                List<IUIAutomationElement> matchedFallback = new List<IUIAutomationElement>();
                bool fbMenuScanOk = false;
                UiaCore.WaitUntil(remAttach(2.0), 120, delegate() {
                    matchedFallback.Clear();
                    fbMenuScanOk = UiaCore.FindAllChecked(walker, mainDoc, 34, delegate(IUIAutomationElement el) {
                        return TryFolderMenuItemMatchesStrict(el, mountBase, mountCanonical, hasDuplicateBasename);
                    }, matchedFallback, 8, 600);
                    return fbMenuScanOk && matchedFallback.Count > 0;
                });
                if (fbMenuScanOk && matchedFallback.Count == 1)
                {
                    if (!UiaCore.InvokeElement(matchedFallback[0]))
                    {
                        return false;
                    }
                    bool attached = UiaCore.WaitUntil(remAttach(2.0), 120, delegate() {
                        List<string> nowChips;
                        return TryReadAttachedFolderChipNamesStrict(walker, mainDoc, out nowChips) &&
                               nowChips.Count == 1 && ListContainsFolder(nowChips, mountBase);
                    });
                    if (attached) return true;
                }
            }

            return false;
        }

        public static bool VerifyConversationMountStrict(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement mainDoc,
            string convId,
            string mountCanonical,
            AccountFolderContext acct,
            bool allowPreChatNewTask,
            out string err)
        {
            err = null;
            if (acct == null || acct.state == AccountStateNames.AmbiguousOrMissing)
            {
                err = "Active account context is ambiguous while verifying folder mount.";
                return false;
            }
            string canonMount = AccountAndFolders.CanonicalPath(mountCanonical);
            bool mountAuthorized = false;
            for (int i = 0; i < acct.connectedFolders.Count; i++)
            {
                if (string.Equals(AccountAndFolders.CanonicalPath(acct.connectedFolders[i]), canonMount, StringComparison.OrdinalIgnoreCase))
                {
                    mountAuthorized = true;
                    break;
                }
            }
            if (!mountAuthorized)
            {
                err = "Mount directory is not authorized in connected_folders.json: " + canonMount;
                return false;
            }

            string mountBase = Path.GetFileName(canonMount);
            List<string> chips;
            if (!TryReadAttachedFolderChipNamesStrict(walker, mainDoc, out chips))
            {
                err = "Attached folder chips could not be read reliably via UIA.";
                return false;
            }
            if (chips.Count != 1 || !ListContainsFolder(chips, mountBase))
            {
                err = chips.Count == 0
                    ? ("Expected folder chip '" + mountBase + "' is not attached.")
                    : string.Format("Unexpected attached folder chips ({0}); expected solely '{1}'.", string.Join(", ", chips.ToArray()), mountBase);
                return false;
            }

            bool dupBase = AccountAndFolders.HasDuplicateFolderBasename(canonMount, acct.connectedFolders);
            string normConv = GeminiUISelectors.NormalizeConversationId(convId);
            if (!string.IsNullOrEmpty(normConv))
            {
                List<string> chatPaths;
                if (acct.byChat.TryGetValue(normConv, out chatPaths) && chatPaths != null && chatPaths.Count > 0)
                {
                    bool exactFound = false;
                    for (int i = 0; i < chatPaths.Count; i++)
                    {
                        string cp = AccountAndFolders.CanonicalPath(chatPaths[i]);
                        if (string.Equals(cp, canonMount, StringComparison.OrdinalIgnoreCase))
                        {
                            exactFound = true;
                        }
                        else if (string.Equals(Path.GetFileName(cp), mountBase, StringComparison.OrdinalIgnoreCase))
                        {
                            err = string.Format("Conversation {0} is bound to conflicting duplicate-basename folder '{1}' instead of '{2}'.", normConv, cp, canonMount);
                            return false;
                        }
                    }
                    if (!exactFound)
                    {
                        err = string.Format("Conversation {0} byChat paths do not include '{1}'.", normConv, canonMount);
                        return false;
                    }
                }
                else if (dupBase)
                {
                    err = "Duplicate folder basenames detected and byChat does not confirm exact mount path for " + normConv + ".";
                    return false;
                }
            }
            else if (!allowPreChatNewTask && dupBase)
            {
                err = "Cannot verify duplicate-basename folder mount without conversation ID.";
                return false;
            }

            return true;
        }

        public static bool MoreOptionsButtonMatchesRow(string buttonName, string rowTitle)
        {
            if (string.IsNullOrEmpty(buttonName)) return false;
            string btn = buttonName.Trim();
            string matchedPrefix = null;
            for (int i = 0; i < GeminiUISelectors.MoreOptionsPrefixes.Length; i++)
            {
                if (btn.StartsWith(GeminiUISelectors.MoreOptionsPrefixes[i], StringComparison.OrdinalIgnoreCase))
                {
                    matchedPrefix = GeminiUISelectors.MoreOptionsPrefixes[i];
                    break;
                }
            }
            if (matchedPrefix == null) return false;

            string suffix = btn.Substring(matchedPrefix.Length).Trim();
            if (suffix.Length == 0) return true;
            string rawRow = (rowTitle ?? "").Trim();
            if (rawRow.Length == 0) return false;
            string strippedRow = GeminiUISelectors.StripSidebarBadgeSuffix(rawRow);
            string strippedSuffix = GeminiUISelectors.StripSidebarBadgeSuffix(suffix);
            return string.Equals(suffix, rawRow, StringComparison.Ordinal) ||
                   string.Equals(suffix, strippedRow, StringComparison.Ordinal) ||
                   string.Equals(strippedSuffix, strippedRow, StringComparison.Ordinal);
        }

        private static IUIAutomationElement FindExclusiveConversationRowContainer(
            IUIAutomationTreeWalker walker,
            SidebarConvItem item)
        {
            if (item == null || item.element == null) return null;
            IUIAutomationElement cur = item.element;
            for (int up = 0; up < 2; up++)
            {
                IUIAutomationElement parent = null;
                try { parent = walker.GetParentElement(cur); } catch { parent = null; }
                if (parent == null) return null;

                List<IUIAutomationElement> links = new List<IUIAutomationElement>();
                bool scanOk = UiaCore.FindAllChecked(walker, parent, 14, delegate(IUIAutomationElement el) {
                    int ct;
                    if (!UiaCore.TryControlType(el, out ct)) return null;
                    if (ct != UiaCore.CT_Hyperlink) return false;
                    string url;
                    if (!UiaCore.TryLegacyValue(el, out url)) return null;
                    return !string.IsNullOrEmpty(GeminiUISelectors.ExtractConversationIdFromUrl(url));
                }, links, 4, 100);
                if (!scanOk) return null;
                if (links.Count > 1)
                {
                    // Reached the multi-row list container: refuse to search further up!
                    return null;
                }
                if (links.Count == 1)
                {
                    string onlyCid = GeminiUISelectors.ExtractConversationIdFromUrl(UiaCore.SafeLegacyValue(links[0]));
                    if (!string.Equals(onlyCid, item.id, StringComparison.OrdinalIgnoreCase))
                    {
                        return null;
                    }
                    IUIAutomationElement btn = UiaCore.FindFirst(walker, parent, 4, delegate(IUIAutomationElement el) {
                        return UiaCore.SafeControlType(el) == UiaCore.CT_Button &&
                               MoreOptionsButtonMatchesRow(UiaCore.SafeName(el), item.title);
                    });
                    if (btn != null) return parent;
                }
                cur = parent;
            }
            return null;
        }

        public static bool RenamePrefillMatchesOriginalTitle(string prefillRaw, string origRawTitle)
        {
            string origTrim = (origRawTitle ?? "").Trim();
            string origStripped = GeminiUISelectors.StripSidebarBadgeSuffix(origTrim).Trim();
            string prefill = (prefillRaw ?? "").Trim();
            if (origStripped.Length == 0)
            {
                return prefill.Length == 0;
            }
            if (prefill.Length == 0) return false;
            string prefillStripped = GeminiUISelectors.StripSidebarBadgeSuffix(prefill).Trim();
            return string.Equals(prefill, origStripped, StringComparison.Ordinal) ||
                   string.Equals(prefill, origTrim, StringComparison.Ordinal) ||
                   string.Equals(prefillStripped, origStripped, StringComparison.Ordinal);
        }

        private static bool VerifyRenameAccountLive(string expectedAccount, out string warning)
        {
            warning = null;
            if (string.IsNullOrEmpty(expectedAccount)) return true;
            AccountFolderContext acctNow = AccountAndFolders.ResolveAccountAndConnectedFolders();
            if (acctNow.state == AccountStateNames.AmbiguousOrMissing ||
                !AccountAndFolders.MatchesExpectedAccount(expectedAccount, acctNow.alias))
            {
                warning = "account_drifted_during_rename";
                return false;
            }
            return true;
        }

        public static bool RenameConversationExplicit(
            IUIAutomation uia,
            IUIAutomationTreeWalker walker,
            IUIAutomationElement mainDoc,
            string convId,
            string newTitle,
            string expectedAccount,
            out string warning)
        {
            return RenameConversationExplicit(uia, walker, mainDoc, convId, newTitle, expectedAccount, 25.0, out warning);
        }

        public static bool RenameConversationExplicit(
            IUIAutomation uia,
            IUIAutomationTreeWalker walker,
            IUIAutomationElement mainDoc,
            string convId,
            string newTitle,
            string expectedAccount,
            double maxBudgetSec,
            out string warning)
        {
            warning = null;
            if (string.IsNullOrEmpty(newTitle))
            {
                warning = "empty_target_title";
                return false;
            }
            if (maxBudgetSec <= 0.1)
            {
                warning = "rename_budget_exhausted";
                return false;
            }
            Stopwatch renSw = Stopwatch.StartNew();
            Func<double, double> remRen = delegate(double cap) {
                return Math.Max(0.0, Math.Min(cap, maxBudgetSec - renSw.Elapsed.TotalSeconds));
            };

            if (!VerifyRenameAccountLive(expectedAccount, out warning))
            {
                return false;
            }

            // Refuse to start rename if another modal dialog is already open or dialog scan is uncertain
            List<IUIAutomationElement> preDialogs;
            if (!TryFindDialogsStrict(walker, mainDoc, out preDialogs))
            {
                warning = "pre_rename_dialog_scan_incomplete";
                return false;
            }
            if (preDialogs.Count > 0)
            {
                ModalDismissResult preDismiss = DismissModalDialogStrict(walker, mainDoc);
                if (preDismiss.hadModal && !preDismiss.dismissed)
                {
                    warning = "pre_existing_modal_open";
                    return false;
                }
                List<IUIAutomationElement> afterPreDismiss;
                if (!TryFindDialogsStrict(walker, mainDoc, out afterPreDismiss) || afterPreDismiss.Count > 0)
                {
                    warning = "pre_existing_modal_open";
                    return false;
                }
            }

            // Refuse to start rename if a stale Rename context menu is already open anywhere in mainDoc
            List<IUIAutomationElement> preMenus = new List<IUIAutomationElement>();
            bool preMenuScanOk = UiaCore.FindAllChecked(walker, mainDoc, 34, delegate(IUIAutomationElement el) {
                int ct;
                if (!UiaCore.TryControlType(el, out ct)) return null;
                if (ct != UiaCore.CT_MenuItem && ct != UiaCore.CT_Button) return false;
                string nm;
                if (!UiaCore.TryName(el, out nm)) return null;
                return NameInList(nm, GeminiUISelectors.RenameMenuNames);
            }, preMenus, 4, 600);
            if (!preMenuScanOk)
            {
                warning = "pre_rename_menu_scan_incomplete";
                return false;
            }
            if (preMenus.Count > 0)
            {
                warning = "pre_existing_rename_menu_open";
                return false;
            }

            SidebarConvItem item = FindSidebarConversationById(walker, mainDoc, convId);
            if (item == null)
            {
                warning = "conversation_not_found_in_sidebar";
                return false;
            }
            string origRawTitle = (item.title ?? "").Trim();

            // Strictly scope "More options" search to this conversation's exclusive row container (NEVER mainDoc!)
            IUIAutomationElement rowScope = FindExclusiveConversationRowContainer(walker, item);
            if (rowScope == null)
            {
                warning = "conversation_row_container_not_isolated";
                return false;
            }

            IUIAutomationElement moreBtn = UiaCore.FindFirst(walker, rowScope, 4, delegate(IUIAutomationElement el) {
                if (UiaCore.SafeControlType(el) != UiaCore.CT_Button) return false;
                return MoreOptionsButtonMatchesRow(UiaCore.SafeName(el), origRawTitle);
            });
            if (remRen(1.0) <= 0.1)
            {
                warning = "rename_budget_exhausted";
                return false;
            }
            if (moreBtn == null || !UiaCore.InvokeElement(moreBtn))
            {
                warning = "more_options_button_not_found";
                return false;
            }

            List<IUIAutomationElement> renameItems = new List<IUIAutomationElement>();
            bool renameMenuScanOk = false;
            UiaCore.WaitUntil(remRen(2.5), 120, delegate() {
                renameItems.Clear();
                renameMenuScanOk = UiaCore.FindAllChecked(walker, mainDoc, 34, delegate(IUIAutomationElement el) {
                    int ct;
                    if (!UiaCore.TryControlType(el, out ct)) return null;
                    if (ct != UiaCore.CT_MenuItem && ct != UiaCore.CT_Button) return false;
                    string nm;
                    if (!UiaCore.TryName(el, out nm)) return null;
                    return NameInList(nm, GeminiUISelectors.RenameMenuNames);
                }, renameItems, 4, 600);
                return !renameMenuScanOk || renameItems.Count > 0;
            });
            if (!renameMenuScanOk || renameItems.Count != 1)
            {
                warning = !renameMenuScanOk
                    ? "rename_menu_scan_incomplete"
                    : (renameItems.Count == 0 ? "rename_menu_item_not_found" : "ambiguous_multiple_rename_menus");
                return false;
            }
            if (!VerifyRenameAccountLive(expectedAccount, out warning))
            {
                return false;
            }
            List<IUIAutomationElement> midDialogs;
            if (!TryFindDialogsStrict(walker, mainDoc, out midDialogs) || midDialogs.Count > 0)
            {
                warning = "unexpected_dialog_before_rename_click";
                return false;
            }
            if (remRen(1.0) <= 0.1)
            {
                warning = "rename_budget_exhausted";
                return false;
            }
            if (!UiaCore.InvokeElement(renameItems[0]))
            {
                warning = "rename_menu_item_invoke_failed";
                return false;
            }

            List<IUIAutomationElement> dialogs = new List<IUIAutomationElement>();
            bool dialogScanOk = false;
            UiaCore.WaitUntil(remRen(3.0), 120, delegate() {
                dialogScanOk = TryFindDialogsStrict(walker, mainDoc, out dialogs);
                return !dialogScanOk || dialogs.Count > 0;
            });
            if (!dialogScanOk || dialogs.Count != 1)
            {
                warning = !dialogScanOk
                    ? "rename_dialog_scan_incomplete"
                    : (dialogs.Count == 0 ? "rename_dialog_did_not_open" : "ambiguous_multiple_dialogs");
                return false;
            }
            IUIAutomationElement dialog = dialogs[0];
            if (!IsVerifiedRenameDialog(walker, dialog))
            {
                warning = "opened_dialog_is_not_rename_modal";
                return false;
            }

            List<IUIAutomationElement> edits = new List<IUIAutomationElement>();
            bool editScanOk = false;
            UiaCore.WaitUntil(remRen(2.5), 120, delegate() {
                edits.Clear();
                editScanOk = UiaCore.FindAllChecked(walker, dialog, 18, delegate(IUIAutomationElement el) {
                    int ct;
                    if (!UiaCore.TryControlType(el, out ct)) return null;
                    return ct == UiaCore.CT_Edit;
                }, edits, 4, 200);
                return !editScanOk || edits.Count > 0;
            });
            if (!editScanOk || edits.Count != 1)
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = !editScanOk
                    ? "rename_input_scan_incomplete"
                    : (edits.Count == 0 ? "rename_input_not_found" : "rename_dialog_multiple_inputs_ambiguous");
                return false;
            }

            // Prove the opened Rename dialog belongs to THIS conversation by checking its pre-populated title
            string prefillVal = "";
            UiaCore.WaitUntil(remRen(0.5), 80, delegate() {
                prefillVal = UiaCore.SafeValue(edits[0]);
                if (string.IsNullOrEmpty(prefillVal))
                {
                    prefillVal = UiaCore.SafeLegacyValue(edits[0]);
                }
                return RenamePrefillMatchesOriginalTitle(prefillVal, origRawTitle);
            });
            if (!RenamePrefillMatchesOriginalTitle(prefillVal, origRawTitle))
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_dialog_prefill_title_mismatch";
                return false;
            }

            if (!VerifyRenameAccountLive(expectedAccount, out warning))
            {
                DismissModalDialogStrict(walker, mainDoc);
                return false;
            }
            if (remRen(1.0) <= 0.1)
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_budget_exhausted";
                return false;
            }

            string writeErr;
            if (!Submission.WriteModalInputExact(edits[0], newTitle, out writeErr))
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_write_failed: " + writeErr;
                return false;
            }

            IUIAutomationElement confirmBtn = null;
            UiaCore.WaitUntil(remRen(2.0), 100, delegate() {
                if (!IsVerifiedRenameDialog(walker, dialog)) return false;
                confirmBtn = UiaCore.FindFirst(walker, dialog, 10, delegate(IUIAutomationElement el) {
                    if (UiaCore.SafeControlType(el) != UiaCore.CT_Button || !UiaCore.SafeIsEnabled(el)) return false;
                    string nm = UiaCore.SafeName(el).Trim().ToLowerInvariant();
                    for (int i = 0; i < GeminiUISelectors.ModalConfirmForbiddenSubstrings.Length; i++)
                    {
                        if (nm.Contains(GeminiUISelectors.ModalConfirmForbiddenSubstrings[i])) return false;
                    }
                    for (int i = 0; i < GeminiUISelectors.ModalConfirmLabels.Length; i++)
                    {
                        if (nm == GeminiUISelectors.ModalConfirmLabels[i]) return true;
                    }
                    return false;
                });
                return confirmBtn != null;
            });
            if (!VerifyRenameAccountLive(expectedAccount, out warning))
            {
                DismissModalDialogStrict(walker, mainDoc);
                return false;
            }
            if (!IsVerifiedRenameDialog(walker, dialog) ||
                !Submission.PromptReadbackMatches(newTitle, UiaCore.SafeValue(edits[0])))
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_dialog_changed_before_confirm";
                return false;
            }
            if (remRen(1.0) <= 0.1)
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_budget_exhausted";
                return false;
            }
            bool attempted;
            string invokeDiag;
            if (confirmBtn == null || !UiaCore.InvokeActionButtonOnce(confirmBtn, out attempted, out invokeDiag))
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_confirm_button_not_found";
                return false;
            }

            bool closed = UiaCore.WaitUntil(remRen(3.0), 100, delegate() {
                List<IUIAutomationElement> afterDialogs;
                return TryFindDialogsStrict(walker, mainDoc, out afterDialogs) && afterDialogs.Count == 0;
            });
            if (!closed)
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_dialog_stuck_open";
                return false;
            }

            bool reflected = UiaCore.WaitUntil(remRen(2.5), 150, delegate() {
                SidebarConvItem check = FindSidebarConversationById(walker, mainDoc, convId);
                if (check == null || string.IsNullOrEmpty(check.title)) return false;
                string stripped = GeminiUISelectors.StripSidebarBadgeSuffix(check.title);
                return string.Equals(stripped, newTitle, StringComparison.Ordinal);
            });
            if (!reflected)
            {
                warning = "rename_title_not_reflected_in_sidebar";
                return false;
            }
            return true;
        }
    }
}
