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
            if (hwnd == IntPtr.Zero) return null;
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
                }, docs, 16);

                for (int i = 0; i < docs.Count; i++)
                {
                    tagRECT rc = UiaCore.SafeRect(docs[i]);
                    int h = rc.bottom - rc.top;
                    if (h > 100)
                    {
                        return docs[i];
                    }
                }
                Thread.Sleep(500);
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

        public static List<SidebarConvItem> ListSidebarConversations(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            List<SidebarConvItem> items = new List<SidebarConvItem>();
            IUIAutomationElement nav = FindRecentChatsNav(walker, mainDoc);
            if (nav == null) return items;

            List<IUIAutomationElement> links = new List<IUIAutomationElement>();
            UiaCore.FindAll(walker, nav, 8, delegate(IUIAutomationElement el) {
                return UiaCore.SafeControlType(el) == UiaCore.CT_Hyperlink;
            }, links, 200);

            for (int i = 0; i < links.Count; i++)
            {
                IUIAutomationElement lk = links[i];
                string url = UiaCore.SafeLegacyValue(lk);
                string cid = GeminiUISelectors.ExtractConversationIdFromUrl(url);
                if (string.IsNullOrEmpty(cid)) continue;
                string title = UiaCore.SafeName(lk);
                string cls = UiaCore.SafeClassName(lk);
                string aria = UiaCore.SafeAriaProperties(lk);
                bool active = cls.IndexOf("is-active", StringComparison.OrdinalIgnoreCase) >= 0 ||
                              cls.IndexOf("mdc-list-item--activated", StringComparison.OrdinalIgnoreCase) >= 0 ||
                              aria.IndexOf("current=page", StringComparison.OrdinalIgnoreCase) >= 0;

                SidebarConvItem item = new SidebarConvItem();
                item.id = cid;
                item.title = title;
                item.url = url;
                item.badge = GeminiUISelectors.ClassifySidebarBadge(title);
                item.isActive = active;
                item.element = lk;
                items.Add(item);
            }
            return items;
        }

        public static SidebarConvItem FindSidebarConversationById(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc, string convId)
        {
            string normTarget = GeminiUISelectors.NormalizeConversationId(convId);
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

        public static bool IsConversationSelected(IUIAutomationElement mainDoc, SidebarConvItem item, string targetConvId)
        {
            string normTarget = GeminiUISelectors.NormalizeConversationId(targetConvId);
            string urlConvId = ReadActiveConversationId(mainDoc);
            if (!string.IsNullOrEmpty(urlConvId) && string.Equals(urlConvId, normTarget, StringComparison.OrdinalIgnoreCase))
            {
                return true;
            }
            if (item != null && item.isActive)
            {
                return true;
            }
            return false;
        }

        public static bool SelectConversationStrict(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc, string convId, SidebarConvItem item)
        {
            if (IsConversationSelected(mainDoc, item, convId)) return true;
            if (item == null || item.element == null) return false;
            if (!UiaCore.InvokeElement(item.element)) return false;
            return UiaCore.WaitUntil(4.0, 120, delegate() {
                string urlCid = ReadActiveConversationId(mainDoc);
                if (string.Equals(urlCid, GeminiUISelectors.NormalizeConversationId(convId), StringComparison.OrdinalIgnoreCase))
                {
                    return true;
                }
                SidebarConvItem refreshed = FindSidebarConversationById(walker, mainDoc, convId);
                return refreshed != null && refreshed.isActive;
            });
        }

        public static IUIAutomationElement FindComposerContainer(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            return UiaCore.FindFirst(walker, mainDoc, 16, delegate(IUIAutomationElement el) {
                string cls = UiaCore.SafeClassName(el);
                return cls.IndexOf("text-input-field", StringComparison.OrdinalIgnoreCase) >= 0 &&
                       cls.IndexOf("text-input-field_", StringComparison.OrdinalIgnoreCase) < 0 &&
                       cls.IndexOf("text-input-field-", StringComparison.OrdinalIgnoreCase) < 0;
            });
        }

        public static IUIAutomationElement FindComposerEditor(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            IUIAutomationElement container = FindComposerContainer(walker, mainDoc) ?? mainDoc;
            return UiaCore.FindFirst(walker, container, 14, delegate(IUIAutomationElement el) {
                return UiaCore.SafeControlType(el) == UiaCore.CT_Edit &&
                       UiaCore.SafeClassName(el).IndexOf("ql-editor", StringComparison.OrdinalIgnoreCase) >= 0;
            });
        }

        public static IUIAutomationElement FindSendButton(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            IUIAutomationElement container = FindComposerContainer(walker, mainDoc) ?? mainDoc;
            return UiaCore.FindFirst(walker, container, 14, delegate(IUIAutomationElement el) {
                if (UiaCore.SafeControlType(el) != UiaCore.CT_Button) return false;
                return NameInList(UiaCore.SafeName(el), GeminiUISelectors.SendButtonExactNames);
            });
        }

        public static IUIAutomationElement FindStopButton(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            IUIAutomationElement container = FindComposerContainer(walker, mainDoc) ?? mainDoc;
            return UiaCore.FindFirst(walker, container, 14, delegate(IUIAutomationElement el) {
                if (UiaCore.SafeControlType(el) != UiaCore.CT_Button) return false;
                string nm = UiaCore.SafeName(el).Trim();
                string cls = UiaCore.SafeClassName(el);
                if (NameInList(nm, GeminiUISelectors.StopButtonExactNames)) return true;
                if (nm.StartsWith("Stop ", StringComparison.OrdinalIgnoreCase) ||
                    nm.StartsWith("停止", StringComparison.OrdinalIgnoreCase))
                {
                    return true;
                }
                if (cls.IndexOf("stop-icon", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    cls.IndexOf("stop-button", StringComparison.OrdinalIgnoreCase) >= 0)
                {
                    return true;
                }
                return false;
            });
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

        public static List<string> ReadAttachedFolderChipNames(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            List<string> names = new List<string>();
            IUIAutomationElement container = FindComposerContainer(walker, mainDoc) ?? mainDoc;
            List<IUIAutomationElement> chips = new List<IUIAutomationElement>();
            UiaCore.FindAll(walker, container, 12, delegate(IUIAutomationElement el) {
                if (UiaCore.SafeControlType(el) != UiaCore.CT_Button) return false;
                string cls = UiaCore.SafeClassName(el);
                return cls.IndexOf("folder-chip", StringComparison.OrdinalIgnoreCase) >= 0 &&
                       cls.IndexOf("has-selection", StringComparison.OrdinalIgnoreCase) >= 0;
            }, chips, 16);
            for (int i = 0; i < chips.Count; i++)
            {
                string nm = UiaCore.SafeName(chips[i]).Trim();
                if (!string.IsNullOrEmpty(nm)) names.Add(nm);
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

        public static ModalDismissResult DismissModalDialogStrict(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            ModalDismissResult res = new ModalDismissResult();
            IUIAutomationElement dialog = UiaCore.FindFirst(walker, mainDoc, 20, delegate(IUIAutomationElement el) {
                string role = UiaCore.SafeAriaRole(el);
                return role == "dialog" || role == "alertdialog";
            });
            if (dialog == null) return res;

            string title = UiaCore.SafeName(dialog).ToLowerInvariant();
            string diagKind = "modal_dialog";
            for (int i = 0; i < GeminiUISelectors.RenameModalSubstrings.Length; i++)
            {
                if (title.Contains(GeminiUISelectors.RenameModalSubstrings[i]))
                {
                    diagKind = "rename_chat";
                    break;
                }
            }
            // Do NOT dismiss unrelated tool confirmation dialogs automatically
            if (GeminiUISelectors.ExtractToolConfirmationName(UiaCore.SafeName(dialog)) != null)
            {
                return res;
            }

            res.hadModal = true;
            res.modalKind = diagKind;
            IUIAutomationElement cancelBtn = UiaCore.FindFirst(walker, dialog, 10, delegate(IUIAutomationElement el) {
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
                    return UiaCore.FindFirst(walker, mainDoc, 20, delegate(IUIAutomationElement el) {
                        string r = UiaCore.SafeAriaRole(el);
                        return r == "dialog" || r == "alertdialog";
                    }) == null;
                });
                res.dismissed = closed;
                res.diagnostic = closed ? "clicked_cancel" : "cancel_did_not_close_dialog";
                return res;
            }
            res.dismissed = false;
            res.diagnostic = "no_safe_cancel_button_found";
            return res;
        }

        public static string SanitizeSlotTitle(string raw)
        {
            if (string.IsNullOrEmpty(raw)) return "";
            StringBuilder sb = new StringBuilder();
            for (int i = 0; i < raw.Length; i++)
            {
                char c = raw[i];
                if (c >= 0x20 && c != '\r' && c != '\n' && c != '\t')
                {
                    sb.Append(c);
                }
            }
            string s = sb.ToString().Trim();
            if (s.Length > 60) s = s.Substring(0, 60).Trim();
            return s;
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

        public static bool StartNewTaskExplicit(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            IUIAutomationElement newChat = UiaCore.FindFirst(walker, mainDoc, 12, delegate(IUIAutomationElement el) {
                int ct = UiaCore.SafeControlType(el);
                if (ct != UiaCore.CT_Hyperlink && ct != UiaCore.CT_Button) return false;
                return NameInList(UiaCore.SafeName(el), GeminiUISelectors.NewChatNames);
            });
            if (newChat == null) return false;
            if (!UiaCore.InvokeElement(newChat)) return false;
            Thread.Sleep(500);
            UiaCore.WaitUntil(4.0, 150, delegate() {
                return FindComposerEditor(walker, mainDoc) != null;
            });

            IUIAutomationElement taskBtn;
            if (!IsTaskModeActive(walker, mainDoc, out taskBtn))
            {
                if (taskBtn == null || !UiaCore.InvokeElement(taskBtn)) return false;
                bool ok = UiaCore.WaitUntil(2.5, 100, delegate() {
                    IUIAutomationElement tb2;
                    return IsTaskModeActive(walker, mainDoc, out tb2);
                });
                if (!ok) return false;
            }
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

        private static bool FolderMenuItemMatches(IUIAutomationElement el, string mountBase, string mountCanonical)
        {
            int ct = UiaCore.SafeControlType(el);
            if (ct != UiaCore.CT_MenuItem && ct != UiaCore.CT_Button && ct != UiaCore.CT_ListItem) return false;
            string cls = UiaCore.SafeClassName(el);
            if (cls.IndexOf("folder-chip", StringComparison.OrdinalIgnoreCase) >= 0) return false;
            string nm = UiaCore.SafeName(el).Trim();
            // Gemini.exe folder-menu-item names include full path: "MyProject D:\projects\MyProject"
            if (!string.IsNullOrEmpty(mountCanonical) &&
                nm.IndexOf(mountCanonical, StringComparison.OrdinalIgnoreCase) >= 0)
            {
                return true;
            }
            if (string.Equals(nm, mountBase, StringComparison.OrdinalIgnoreCase)) return true;
            if (nm.StartsWith(mountBase + "\n", StringComparison.OrdinalIgnoreCase) ||
                nm.StartsWith(mountBase + "\r", StringComparison.OrdinalIgnoreCase) ||
                nm.StartsWith(mountBase + " ", StringComparison.OrdinalIgnoreCase))
            {
                // Avoid accidental basename collision if item contains another drive path
                if (!string.IsNullOrEmpty(mountCanonical) &&
                    nm.IndexOf(":\\", StringComparison.Ordinal) >= 0 &&
                    nm.IndexOf(mountCanonical, StringComparison.OrdinalIgnoreCase) < 0)
                {
                    return false;
                }
                return true;
            }
            return false;
        }

        public static bool EnsureFolderAttachedExplicit(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc, string mountBase, string mountCanonical)
        {
            if (string.IsNullOrEmpty(mountBase)) return false;
            List<string> chips = ReadAttachedFolderChipNames(walker, mainDoc);
            bool hasTarget = ListContainsFolder(chips, mountBase);
            if (hasTarget && chips.Count == 1) return true;

            IUIAutomationElement composer = FindComposerContainer(walker, mainDoc) ?? mainDoc;
            // Try composer's folder-chip button first (shows "Search folders" listbox with exact paths)
            IUIAutomationElement folderChipBtn = UiaCore.FindFirst(walker, composer, 12, delegate(IUIAutomationElement el) {
                return UiaCore.SafeControlType(el) == UiaCore.CT_Button &&
                       UiaCore.SafeClassName(el).IndexOf("folder-chip", StringComparison.OrdinalIgnoreCase) >= 0;
            });
            if (folderChipBtn != null)
            {
                UiaCore.InvokeElement(folderChipBtn);
                IUIAutomationElement chipMenuItem = null;
                UiaCore.WaitUntil(2.5, 120, delegate() {
                    chipMenuItem = UiaCore.FindFirst(walker, mainDoc, 20, delegate(IUIAutomationElement el) {
                        return FolderMenuItemMatches(el, mountBase, mountCanonical);
                    });
                    return chipMenuItem != null;
                });
                if (chipMenuItem != null)
                {
                    UiaCore.InvokeElement(chipMenuItem);
                    UiaCore.WaitUntil(2.0, 120, delegate() {
                        return ListContainsFolder(ReadAttachedFolderChipNames(walker, mainDoc), mountBase);
                    });
                }
                chips = ReadAttachedFolderChipNames(walker, mainDoc);
                if (ListContainsFolder(chips, mountBase)) return true;
            }

            // If another folder chip is attached without mountBase, clear it first
            if (!hasTarget && chips.Count > 0)
            {
                composer = FindComposerContainer(walker, mainDoc) ?? mainDoc;
                IUIAutomationElement clearBtn = UiaCore.FindFirst(walker, composer, 12, delegate(IUIAutomationElement el) {
                    if (UiaCore.SafeControlType(el) != UiaCore.CT_Button) return false;
                    return UiaCore.SafeClassName(el).IndexOf("clear-folder-button", StringComparison.OrdinalIgnoreCase) >= 0 ||
                           NameInList(UiaCore.SafeName(el), GeminiUISelectors.RemoveFolderNames);
                });
                if (clearBtn != null)
                {
                    UiaCore.InvokeElement(clearBtn);
                    Thread.Sleep(300);
                }
            }

            // Fallback: Upload & tools -> optional Folder submenu -> mountBase item
            composer = FindComposerContainer(walker, mainDoc) ?? mainDoc;
            IUIAutomationElement uploadBtn = UiaCore.FindFirst(walker, composer, 12, delegate(IUIAutomationElement el) {
                return UiaCore.SafeControlType(el) == UiaCore.CT_Button &&
                       NameInList(UiaCore.SafeName(el), GeminiUISelectors.UploadToolsNames);
            });
            if (uploadBtn != null)
            {
                UiaCore.InvokeElement(uploadBtn);
                Thread.Sleep(400);
                IUIAutomationElement folderMenu = UiaCore.FindFirst(walker, mainDoc, 20, delegate(IUIAutomationElement el) {
                    int ct = UiaCore.SafeControlType(el);
                    if (ct != UiaCore.CT_MenuItem && ct != UiaCore.CT_Button) return false;
                    return NameInList(UiaCore.SafeName(el), GeminiUISelectors.FolderMenuNames);
                });
                if (folderMenu != null)
                {
                    UiaCore.InvokeElement(folderMenu);
                    Thread.Sleep(350);
                }
                IUIAutomationElement folderItem = null;
                UiaCore.WaitUntil(2.0, 120, delegate() {
                    folderItem = UiaCore.FindFirst(walker, mainDoc, 20, delegate(IUIAutomationElement el) {
                        return FolderMenuItemMatches(el, mountBase, mountCanonical);
                    });
                    return folderItem != null;
                });
                if (folderItem != null)
                {
                    UiaCore.InvokeElement(folderItem);
                    UiaCore.WaitUntil(2.0, 120, delegate() {
                        return ListContainsFolder(ReadAttachedFolderChipNames(walker, mainDoc), mountBase);
                    });
                }
            }

            chips = ReadAttachedFolderChipNames(walker, mainDoc);
            return ListContainsFolder(chips, mountBase);
        }

        public static bool RenameConversationExplicit(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc, string convId, string newTitle, out string warning)
        {
            warning = null;
            SidebarConvItem item = FindSidebarConversationById(walker, mainDoc, convId);
            if (item == null)
            {
                warning = "conversation_not_found_in_sidebar";
                return false;
            }
            // Locate trailing "More options for <title>" button inside sibling group
            IUIAutomationElement parent = null;
            try { parent = walker.GetParentElement(item.element); } catch { }
            IUIAutomationElement searchScope = parent ?? mainDoc;
            IUIAutomationElement moreBtn = UiaCore.FindFirst(walker, searchScope, 4, delegate(IUIAutomationElement el) {
                if (UiaCore.SafeControlType(el) != UiaCore.CT_Button) return false;
                string nm = UiaCore.SafeName(el);
                for (int i = 0; i < GeminiUISelectors.MoreOptionsPrefixes.Length; i++)
                {
                    if (nm.StartsWith(GeminiUISelectors.MoreOptionsPrefixes[i], StringComparison.OrdinalIgnoreCase))
                        return true;
                }
                return false;
            });
            if (moreBtn == null || !UiaCore.InvokeElement(moreBtn))
            {
                warning = "more_options_button_not_found";
                return false;
            }
            IUIAutomationElement renameItem = null;
            UiaCore.WaitUntil(2.5, 120, delegate() {
                renameItem = UiaCore.FindFirst(walker, mainDoc, 20, delegate(IUIAutomationElement el) {
                    int ct = UiaCore.SafeControlType(el);
                    if (ct != UiaCore.CT_MenuItem && ct != UiaCore.CT_Button) return false;
                    return NameInList(UiaCore.SafeName(el), GeminiUISelectors.RenameMenuNames);
                });
                return renameItem != null;
            });
            if (renameItem == null || !UiaCore.InvokeElement(renameItem))
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_menu_item_not_found";
                return false;
            }
            IUIAutomationElement dialog = null;
            UiaCore.WaitUntil(3.0, 120, delegate() {
                dialog = UiaCore.FindFirst(walker, mainDoc, 20, delegate(IUIAutomationElement el) {
                    string r = UiaCore.SafeAriaRole(el);
                    return r == "dialog" || r == "alertdialog";
                });
                return dialog != null;
            });
            if (dialog == null)
            {
                warning = "rename_dialog_did_not_open";
                return false;
            }
            IUIAutomationElement edit = null;
            UiaCore.WaitUntil(2.5, 120, delegate() {
                edit = UiaCore.FindFirst(walker, dialog, 10, delegate(IUIAutomationElement el) {
                    return UiaCore.SafeControlType(el) == UiaCore.CT_Edit;
                });
                return edit != null;
            });
            if (edit == null)
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_input_not_found";
                return false;
            }
            string writeErr;
            if (!Submission.WriteEditorExact(edit, newTitle, out writeErr))
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_write_failed: " + writeErr;
                return false;
            }
            IUIAutomationElement confirmBtn = null;
            UiaCore.WaitUntil(2.0, 100, delegate() {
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
            if (confirmBtn == null || !UiaCore.InvokeElement(confirmBtn))
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_confirm_button_not_found";
                return false;
            }
            bool closed = UiaCore.WaitUntil(3.0, 100, delegate() {
                return UiaCore.FindFirst(walker, mainDoc, 20, delegate(IUIAutomationElement el) {
                    string r = UiaCore.SafeAriaRole(el);
                    return r == "dialog" || r == "alertdialog";
                }) == null;
            });
            if (!closed)
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_dialog_stuck_open";
                return false;
            }
            bool reflected = UiaCore.WaitUntil(2.5, 150, delegate() {
                SidebarConvItem check = FindSidebarConversationById(walker, mainDoc, convId);
                if (check == null || string.IsNullOrEmpty(check.title)) return false;
                string trimmed = check.title.Trim();
                return string.Equals(trimmed, newTitle, StringComparison.Ordinal) ||
                       trimmed.StartsWith(newTitle, StringComparison.Ordinal);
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
