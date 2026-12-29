using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Threading;

namespace GeminiAgentUia
{
    public static class Program
    {
        private static string[] _args;
        private static Stopwatch _sw;

        [STAThread]
        public static int Main(string[] args)
        {
            Console.OutputEncoding = new UTF8Encoding(false);
            _args = args ?? new string[0];
            _sw = Stopwatch.StartNew();

            JSONResult res = Dispatch();
            if (!res.elapsed_ms.HasValue)
            {
                res.elapsed_ms = Math.Round(_sw.Elapsed.TotalMilliseconds, 1);
            }
            Console.WriteLine(res.ToJson());
            Console.Out.Flush();
            return res.code;
        }

        private static long GetGeminiLogSize()
        {
            try
            {
                string logPath = Path.Combine(AppPaths.LocalAppData(), "Google", "Gemini", "logs", "gemini.log");
                if (!File.Exists(logPath)) return 0;
                FileInfo fi = new FileInfo(logPath);
                return fi.Length;
            }
            catch
            {
                return 0;
            }
        }

        private static void CheckGeminiLogTurnLifecycle(long offsetBefore, out bool sawStart, out bool sawComplete)
        {
            sawStart = false;
            sawComplete = false;
            try
            {
                string logPath = Path.Combine(AppPaths.LocalAppData(), "Google", "Gemini", "logs", "gemini.log");
                if (!File.Exists(logPath)) return;
                using (FileStream fs = new FileStream(logPath, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
                {
                    long len = fs.Length;
                    long pos = (offsetBefore >= 0 && offsetBefore <= len) ? offsetBefore : 0;
                    if (len <= pos) return;
                    fs.Seek(pos, SeekOrigin.Begin);
                    int toRead = (int)Math.Min(len - pos, 256 * 1024);
                    byte[] buf = new byte[toRead];
                    int read = fs.Read(buf, 0, toRead);
                    if (read <= 0) return;
                    string chunk = Encoding.UTF8.GetString(buf, 0, read);
                    if (chunk.IndexOf("[turn_lifecycle]", StringComparison.OrdinalIgnoreCase) >= 0)
                    {
                        if (chunk.IndexOf("phase and clientTools: start", StringComparison.OrdinalIgnoreCase) >= 0)
                        {
                            sawStart = true;
                        }
                        if (chunk.IndexOf("phase and clientTools: complete", StringComparison.OrdinalIgnoreCase) >= 0)
                        {
                            sawComplete = true;
                        }
                    }
                }
            }
            catch { }
        }

        private static string ParseFlag(string flag)
        {
            for (int i = 1; i < _args.Length - 1; i++)
            {
                if (_args[i] == flag) return _args[i + 1];
            }
            return null;
        }

        private static List<string> ParseMultiFlags(string flag)
        {
            List<string> outList = new List<string>();
            for (int i = 1; i < _args.Length - 1; i++)
            {
                if (_args[i] == flag)
                {
                    outList.Add(_args[i + 1]);
                    i++;
                }
            }
            return outList;
        }

        private static bool HasFlag(string flag)
        {
            for (int i = 1; i < _args.Length; i++)
            {
                if (_args[i] == flag) return true;
            }
            return false;
        }

        private static string ParsePolicy()
        {
            string p = ParseFlag("--policy");
            if (p == RunPolicyNames.ExplicitSetup) return RunPolicyNames.ExplicitSetup;
            return RunPolicyNames.StrictBackground;
        }

        private static JSONResult ErrResult(HelperExitCode code, string error, string policy, string subState)
        {
            JSONResult r = new JSONResult();
            r.ok = false;
            r.code = (int)code;
            r.policy = policy;
            r.error = error;
            r.submission_state = subState;
            return r;
        }

        private static JSONResult RunSelfTest()
        {
            List<string> failures = new List<string>();

            // 1. Protobuf field 4 parser
            byte[] pbGood = new byte[] { 0x22, 0x05, (byte)'u', (byte)'s', (byte)'e', (byte)'r', (byte)'2' };
            if (AccountAndFolders.ParseActiveUserAliasFromAccountConfigData(pbGood) != "user2")
                failures.Add("protobuf_field4_parse");
            byte[] pbBad = new byte[] { 0x22, 0x05, 0xFF, 0xFF };
            if (AccountAndFolders.ParseActiveUserAliasFromAccountConfigData(pbBad) != null)
                failures.Add("protobuf_truncated_must_fail");

            // 2. Mount root validation & prefix matching
            if (AccountAndFolders.IsAllowedMountRoot("C:\\")) failures.Add("reject_drive_root_c");
            if (AccountAndFolders.IsAllowedMountRoot("D:\\")) failures.Add("reject_drive_root_d");
            if (AccountAndFolders.IsAllowedMountRoot("C:\\Users")) failures.Add("reject_users_root");
            if (!AccountAndFolders.IsPathUnder("D:\\projects\\proj\\sub", "D:\\projects\\proj"))
                failures.Add("path_under_accept");
            if (AccountAndFolders.IsPathUnder("D:\\projects\\proj2", "D:\\projects\\proj"))
                failures.Add("path_under_boundary_reject");

            // 3. connected_folders.json v2 parsing (resolved, single, multi-account ambiguous)
            string singleJson = "{\"version\":2,\"accounts\":{\"k1\":{\"userAlias\":\"user1\",\"mounted\":[\"D:\\\\projects\\\\Test\"],\"byChat\":{\"c_abc123\":[\"D:\\\\projects\\\\Test\"]}}}}";
            AccountFolderContext ctxSingle = AccountAndFolders.ParseConnectedFoldersJson(singleJson, "user1");
            if (ctxSingle.state != AccountStateNames.Resolved || ctxSingle.connectedFolders.Count != 1 || !ctxSingle.byChat.ContainsKey("c_abc123"))
                failures.Add("connected_folders_single_resolved");
            string multiJson = "{\"version\":2,\"accounts\":{\"k1\":{\"userAlias\":\"user1\",\"mounted\":[\"D:\\\\a\"]},\"k2\":{\"userAlias\":\"user2\",\"mounted\":[\"D:\\\\b\"]}}}";
            AccountFolderContext ctxMulti = AccountAndFolders.ParseConnectedFoldersJson(multiJson, null);
            if (ctxMulti.state != AccountStateNames.AmbiguousOrMissing)
                failures.Add("connected_folders_multi_must_refuse");

            // 4. Conversation ID normalization
            if (GeminiUISelectors.ExtractConversationIdFromUrl("https://gemini.google.com/app/0123456789abcdef") != "c_0123456789abcdef")
                failures.Add("extract_conv_id_url");
            if (GeminiUISelectors.ConversationHexSuffix("c_0123456789ABCDEF") != "0123456789abcdef")
                failures.Add("conv_hex_suffix");

            // 5. Badge exact matching
            if (GeminiUISelectors.ClassifySidebarBadge("Fix failed login") != BadgeNames.None)
                failures.Add("badge_title_fp");
            if (GeminiUISelectors.ClassifySidebarBadge("Task, Failed") != BadgeNames.Failed)
                failures.Add("badge_failed_en");
            if (GeminiUISelectors.ClassifySidebarBadge("测试会话，将在恢复联网后发送") != BadgeNames.PendingSend)
                failures.Add("badge_pending_zh");
            if (GeminiUISelectors.ClassifySidebarBadge("Failed, In progress") != BadgeNames.Unknown)
                failures.Add("badge_conflict_unknown");

            // 6. Strict Allow-Once card button selection
            string pe;
            if (PolicyAndConfirm.IsExplicitAllowOnceButton("", "Always Allow", "")) failures.Add("reject_always_en");
            if (PolicyAndConfirm.IsExplicitAllowOnceButton("", "始终允许", "")) failures.Add("reject_always_zh");
            if (!PolicyAndConfirm.IsExplicitAllowOnceButton("tab_stop_allow_once", "Allow once", "")) failures.Add("accept_allow_once_en");
            List<ButtonSpec> bareOnly = new List<ButtonSpec>() {
                new ButtonSpec("", "Allow", "", null),
                new ButtonSpec("", "Deny", "", null)
            };
            if (PolicyAndConfirm.PickAllowOnceButtonIndex(bareOnly, out pe) != -1)
                failures.Add("reject_bare_allow_without_perm_sibling");
            List<ButtonSpec> withPerm = new List<ButtonSpec>() {
                new ButtonSpec("", "Allow", "", null),
                new ButtonSpec("", "Always Allow", "", null),
                new ButtonSpec("", "Deny", "", null)
            };
            if (PolicyAndConfirm.PickAllowOnceButtonIndex(withPerm, out pe) != 0)
                failures.Add("accept_bare_allow_with_perm_sibling");
            List<ButtonSpec> negPerm = new List<ButtonSpec>() {
                new ButtonSpec("", "Allow", "", null),
                new ButtonSpec("", "Don't allow all", "", null)
            };
            if (PolicyAndConfirm.PickAllowOnceButtonIndex(negPerm, out pe) != -1)
                failures.Add("reject_negative_perm_sibling");

            // 7. Model picker label extraction
            if (GeminiUISelectors.ExtractModelNameFromPickerLabel("Open mode picker, currently Neon") != "Neon")
                failures.Add("model_picker_extract");

            JSONResult r = new JSONResult();
            r.ok = failures.Count == 0;
            r.code = r.ok ? 0 : 1;
            r.message = r.ok ? "all native self-tests passed" : ("self-tests failed: " + string.Join(",", failures.ToArray()));
            r.error = r.ok ? null : string.Join(",", failures.ToArray());
            return r;
        }

        private static JSONResult Dispatch()
        {
            if (_args.Length == 0)
            {
                return ErrResult(HelperExitCode.InvalidArgs, "Usage: gemini-agent-uia <self-test|check|resolve-mount|dismiss-modal|conv-status|send|stop|prepare-slot|rename-slot> [options]", null, null);
            }
            string cmd = _args[0];

            if (cmd == "self-test") return RunSelfTest();

            string policy = ParsePolicy();
            if (cmd != "prepare-slot" && cmd != "rename-slot" && policy == RunPolicyNames.ExplicitSetup)
            {
                return ErrResult(HelperExitCode.StrictBackgroundBlocked,
                    string.Format("Subcommand {0} does not allow explicit-setup policy.", cmd),
                    policy, cmd == "send" ? "pre_send_failed" : null);
            }
            if ((cmd == "prepare-slot" || cmd == "rename-slot") && policy != RunPolicyNames.ExplicitSetup)
            {
                return ErrResult(HelperExitCode.StrictBackgroundBlocked,
                    string.Format("{0} requires --policy explicit-setup.", cmd),
                    policy, null);
            }

            if (cmd == "resolve-mount")
            {
                string targetDir = ParseFlag("--dir");
                if (string.IsNullOrEmpty(targetDir))
                    return ErrResult(HelperExitCode.InvalidArgs, "resolve-mount requires --dir", policy, null);
                string absDir = AccountAndFolders.CanonicalPath(targetDir);
                AccountFolderContext acct = AccountAndFolders.ResolveAccountAndConnectedFolders();
                if (acct.state == AccountStateNames.AmbiguousOrMissing)
                {
                    JSONResult r = ErrResult(HelperExitCode.AccountAmbiguous, acct.error, policy, null);
                    r.account_state = acct.state;
                    r.active_user_alias = acct.alias;
                    r.connected_folders = new List<string>();
                    r.target_dir = absDir;
                    return r;
                }
                string best = AccountAndFolders.FindBestConnectedRoot(absDir, acct.connectedFolders);
                if (best != null)
                {
                    string mode = string.Equals(best, absDir, StringComparison.OrdinalIgnoreCase) ? "exact" : "parent";
                    JSONResult okR = new JSONResult();
                    okR.ok = true;
                    okR.code = 0;
                    okR.message = mode == "exact" ? "Target directory is directly authorized" : ("Matched authorized parent folder: " + best);
                    okR.account_state = acct.state;
                    okR.active_user_alias = acct.alias;
                    okR.connected_folders = acct.connectedFolders;
                    okR.folder_mode = mode;
                    okR.mount_dir = best;
                    okR.target_dir = absDir;
                    return okR;
                }
                JSONResult missR = ErrResult(HelperExitCode.UnmountedOrNoSlot,
                    string.Format("Target directory {0} is not authorized in Gemini for active account ({1}). Please connect this folder (or a parent folder) in Gemini Settings -> Tasks.", absDir, acct.alias ?? "unknown"),
                    policy, null);
                missR.account_state = acct.state;
                missR.active_user_alias = acct.alias;
                missR.connected_folders = acct.connectedFolders;
                missR.folder_mode = "unconnected";
                missR.mount_dir = "";
                missR.target_dir = absDir;
                return missR;
            }

            if (cmd == "check")
            {
                bool installed = File.Exists(AppPaths.DefaultGeminiLauncherExe());
                WindowLookupResult wlr = WindowAndSidebar.FindGeminiMainWindow();
                AccountFolderContext acct = AccountAndFolders.ResolveAccountAndConnectedFolders();
                bool trusted = true;
                bool? hasWindow = null;
                bool? hasSidebar = null;

                if (wlr.hwnd != IntPtr.Zero)
                {
                    hasWindow = true;
                    IUIAutomation uia = UiaCore.CreateAutomation();
                    bool uipiDenied;
                    IUIAutomationElement mainDoc = WindowAndSidebar.GetMainWebDocument(uia, wlr.hwnd, out uipiDenied);
                    if (uipiDenied)
                    {
                        trusted = false;
                    }
                    else if (mainDoc != null)
                    {
                        hasSidebar = WindowAndSidebar.IsSidebarVisible(uia.ControlViewWalker, mainDoc);
                    }
                    else
                    {
                        hasSidebar = false;
                    }
                }
                else if (wlr.running)
                {
                    hasWindow = false;
                    hasSidebar = false;
                }

                bool ok = trusted && installed && acct.state != AccountStateNames.AmbiguousOrMissing;
                JSONResult chk = new JSONResult();
                chk.ok = ok;
                chk.code = ok ? 0 : (!trusted ? (int)HelperExitCode.MissingAccessibility : (installed ? (int)HelperExitCode.AccountAmbiguous : (int)HelperExitCode.AppUnavailable));
                chk.message = ok ? "Windows UIA environment ready" : (wlr.error ?? acct.error ?? "Gemini.exe not ready");
                chk.error = ok ? null : (!trusted ? "Windows UIPI elevation mismatch accessing Gemini.exe via UIA." : (acct.error ?? (installed ? null : "Gemini.exe is not installed at %LOCALAPPDATA%\\Google\\Gemini\\Gemini.exe")));
                chk.trusted = trusted;
                chk.host_app = "Windows UIA";
                chk.gemini_installed = installed;
                chk.gemini_running = wlr.running;
                chk.main_window_available = hasWindow;
                chk.sidebar_visible = hasSidebar;
                chk.account_state = acct.state;
                chk.active_user_alias = acct.alias;
                chk.connected_folders = acct.connectedFolders;
                return chk;
            }

            if (cmd == "dismiss-modal")
            {
                WindowLookupResult wlr = WindowAndSidebar.FindGeminiMainWindow();
                if (wlr.hwnd == IntPtr.Zero) return ErrResult(HelperExitCode.AppUnavailable, wlr.error, policy, null);
                IUIAutomation uia = UiaCore.CreateAutomation();
                bool uipiDenied;
                IUIAutomationElement mainDoc = WindowAndSidebar.GetMainWebDocument(uia, wlr.hwnd, out uipiDenied);
                if (uipiDenied) return ErrResult(HelperExitCode.MissingAccessibility, "UIPI elevation mismatch accessing Gemini.exe.", policy, null);
                if (mainDoc == null) return ErrResult(HelperExitCode.AppUnavailable, "Main RootWebArea not available.", policy, null);
                ModalDismissResult mr = WindowAndSidebar.DismissModalDialogStrict(uia.ControlViewWalker, mainDoc);
                JSONResult dr = new JSONResult();
                dr.ok = !mr.hadModal || mr.dismissed;
                dr.code = dr.ok ? 0 : (int)HelperExitCode.SlotUnhealthy;
                dr.policy = policy;
                dr.message = mr.hadModal ? (mr.dismissed ? "modal_dismissed" : "modal_dismiss_failed") : "no_modal";
                dr.gemini_running = true;
                dr.main_window_available = true;
                dr.modal_dismissed = mr.hadModal ? (bool?)mr.dismissed : false;
                dr.modal_kind = mr.modalKind;
                dr.modal_diagnostic = mr.diagnostic;
                return dr;
            }

            if (cmd == "conv-status")
            {
                string convIdRaw = ParseFlag("--conv-id");
                if (string.IsNullOrEmpty(convIdRaw))
                    return ErrResult(HelperExitCode.InvalidArgs, "conv-status requires --conv-id", policy, null);
                string convId = GeminiUISelectors.NormalizeConversationId(convIdRaw);
                string expectedAccount = ParseFlag("--expected-account") ?? "";
                HashSet<string> allowTools = new HashSet<string>(ParseMultiFlags("--allow-tool"), StringComparer.Ordinal);
                string projectDir = ParseFlag("--project-dir") ?? "";
                string expectedDevIno = ParseFlag("--expected-dev-ino") ?? "";
                bool verifyIdle = HasFlag("--verify-idle");

                string verifiedAlias = null;
                if (!string.IsNullOrEmpty(expectedAccount))
                {
                    AccountFolderContext acctChk = AccountAndFolders.ResolveAccountAndConnectedFolders();
                    if (acctChk.state == AccountStateNames.AmbiguousOrMissing || !AccountAndFolders.MatchesExpectedAccount(expectedAccount, acctChk.alias))
                    {
                        JSONResult drift = ErrResult(HelperExitCode.AccountAmbiguous, "Active account mismatch or ambiguous.", policy, null);
                        drift.account_state = acctChk.state;
                        drift.active_user_alias = acctChk.alias;
                        drift.conv_id = convId;
                        drift.account_verified = false;
                        return drift;
                    }
                    verifiedAlias = acctChk.alias;
                }

                WindowLookupResult wlr = WindowAndSidebar.FindGeminiMainWindow();
                if (wlr.hwnd == IntPtr.Zero) return ErrResult(HelperExitCode.AppUnavailable, wlr.error, policy, null);
                IUIAutomation uia = UiaCore.CreateAutomation();
                bool uipiDenied;
                IUIAutomationElement mainDoc = WindowAndSidebar.GetMainWebDocument(uia, wlr.hwnd, out uipiDenied);
                if (uipiDenied) return ErrResult(HelperExitCode.MissingAccessibility, "UIPI elevation mismatch accessing Gemini.exe.", policy, null);
                if (mainDoc == null) return ErrResult(HelperExitCode.AppUnavailable, "Main RootWebArea not available.", policy, null);
                IUIAutomationTreeWalker walker = uia.ControlViewWalker;

                if (!WindowAndSidebar.IsSidebarVisible(walker, mainDoc))
                    return ErrResult(HelperExitCode.StrictBackgroundBlocked, "Sidebar is collapsed; please keep it expanded.", policy, null);

                SidebarConvItem item = WindowAndSidebar.FindSidebarConversationById(walker, mainDoc, convId);
                bool found = item != null;
                bool selected = found && WindowAndSidebar.IsConversationSelected(mainDoc, item, convId);
                if (found && verifyIdle && !selected)
                {
                    selected = WindowAndSidebar.SelectConversationStrict(walker, mainDoc, convId, item);
                    item = WindowAndSidebar.FindSidebarConversationById(walker, mainDoc, convId) ?? item;
                }

                bool? hasStop = null;
                string stopState = "unprobed";
                string waitingTool = null;
                string approvedTool = null;
                string confirmErr = null;
                if (selected)
                {
                    IUIAutomationElement stopBtn = WindowAndSidebar.FindStopButton(walker, mainDoc);
                    hasStop = (stopBtn != null);
                    stopState = hasStop.Value ? "present" : "absent";

                    ToolConfirmInspection insp = PolicyAndConfirm.InspectOrApproveToolConfirmation(
                        walker, mainDoc, allowTools, projectDir, expectedDevIno,
                        delegate() {
                            if (!string.IsNullOrEmpty(expectedAccount))
                            {
                                AccountFolderContext aNow = AccountAndFolders.ResolveAccountAndConnectedFolders();
                                if (aNow.state == AccountStateNames.AmbiguousOrMissing || !AccountAndFolders.MatchesExpectedAccount(expectedAccount, aNow.alias))
                                    return "Active account drifted before clicking Allow Once.";
                            }
                            if (!WindowAndSidebar.IsConversationSelected(mainDoc, item, convId))
                                return "Target conversation lost selection before clicking Allow Once.";
                            return null;
                        });
                    if (insp.accountDrift)
                        return ErrResult(HelperExitCode.AccountAmbiguous, insp.error, policy, null);
                    waitingTool = insp.detectedToolName;
                    approvedTool = insp.approvedToolName;
                    confirmErr = insp.error;
                }

                string badge = found ? item.badge : BadgeNames.Unknown;
                if (waitingTool != null && approvedTool == null) badge = BadgeNames.NeedsAttention;
                bool inProg = (hasStop == true) || (badge == BadgeNames.InProgress);

                JSONResult st = new JSONResult();
                st.ok = true;
                st.code = 0;
                st.policy = policy;
                st.message = "status_ok";
                st.error = confirmErr;
                st.gemini_running = true;
                st.conv_id = convId;
                st.conv_found = found;
                st.conv_selected = selected;
                st.badge = badge;
                st.in_progress = found && inProg;
                st.pending_send = found && badge == BadgeNames.PendingSend;
                st.needs_attention = found && waitingTool != null && approvedTool == null;
                st.failed_badge = found && badge == BadgeNames.Failed;
                st.has_stop_button = hasStop;
                st.stop_button_state = stopState;
                st.account_verified = !string.IsNullOrEmpty(expectedAccount) ? (bool?)true : null;
                if (!string.IsNullOrEmpty(verifiedAlias)) st.active_user_alias = verifiedAlias;
                st.sidebar_desc = found ? item.title : null;
                st.waiting_tool_name = waitingTool;
                st.tool_allowed = approvedTool;
                return st;
            }

            if (cmd == "send")
            {
                string convIdRaw = ParseFlag("--conv-id");
                string mountRaw = ParseFlag("--mount-dir");
                string prompt = ParseFlag("--prompt");
                if (string.IsNullOrEmpty(convIdRaw) || string.IsNullOrEmpty(mountRaw) || string.IsNullOrEmpty(prompt))
                    return ErrResult(HelperExitCode.InvalidArgs, "send requires --conv-id, --mount-dir, and --prompt", policy, "pre_send_failed");
                string convId = GeminiUISelectors.NormalizeConversationId(convIdRaw);
                string mountCanonical = AccountAndFolders.CanonicalPath(mountRaw);
                string expectedAccount = ParseFlag("--expected-account") ?? "";
                bool skipPostWait = HasFlag("--skip-post-wait");

                AccountFolderContext acct = AccountAndFolders.ResolveAccountAndConnectedFolders();
                if (acct.state == AccountStateNames.AmbiguousOrMissing)
                    return ErrResult(HelperExitCode.AccountAmbiguous, acct.error, policy, "pre_send_failed");
                if (!AccountAndFolders.MatchesExpectedAccount(expectedAccount, acct.alias))
                    return ErrResult(HelperExitCode.AccountAmbiguous, "Active account does not match lease account.", policy, "pre_send_failed");
                bool mountAuthorized = false;
                for (int i = 0; i < acct.connectedFolders.Count; i++)
                {
                    if (string.Equals(acct.connectedFolders[i], mountCanonical, StringComparison.OrdinalIgnoreCase))
                        mountAuthorized = true;
                }
                if (!mountAuthorized)
                    return ErrResult(HelperExitCode.UnmountedOrNoSlot, "Mount directory is not authorized in connected_folders.json.", policy, "pre_send_failed");

                WindowLookupResult wlr = WindowAndSidebar.FindGeminiMainWindow();
                if (wlr.hwnd == IntPtr.Zero) return ErrResult(HelperExitCode.AppUnavailable, wlr.error, policy, "pre_send_failed");
                IUIAutomation uia = UiaCore.CreateAutomation();
                bool uipiDenied;
                IUIAutomationElement mainDoc = WindowAndSidebar.GetMainWebDocument(uia, wlr.hwnd, out uipiDenied);
                if (uipiDenied) return ErrResult(HelperExitCode.MissingAccessibility, "UIPI elevation mismatch accessing Gemini.exe.", policy, "pre_send_failed");
                if (mainDoc == null) return ErrResult(HelperExitCode.AppUnavailable, "Main RootWebArea not available.", policy, "pre_send_failed");
                IUIAutomationTreeWalker walker = uia.ControlViewWalker;

                ModalDismissResult preModal = WindowAndSidebar.DismissModalDialogStrict(walker, mainDoc);
                if (preModal.hadModal && !preModal.dismissed)
                    return ErrResult(HelperExitCode.SlotUnhealthy, "Stale modal could not be dismissed before send.", policy, "pre_send_failed");
                if (!WindowAndSidebar.IsSidebarVisible(walker, mainDoc))
                    return ErrResult(HelperExitCode.StrictBackgroundBlocked, "Sidebar is collapsed; please keep it expanded.", policy, "pre_send_failed");

                SidebarConvItem item = WindowAndSidebar.FindSidebarConversationById(walker, mainDoc, convId);
                if (item == null)
                    return ErrResult(HelperExitCode.ConversationLost, "Conversation not found in sidebar: " + convId, policy, "pre_send_failed");

                if (!WindowAndSidebar.SelectConversationStrict(walker, mainDoc, convId, item))
                    return ErrResult(HelperExitCode.SendFailed, "Could not confirm active conversation URL for " + convId, policy, "pre_send_failed");

                if (WindowAndSidebar.FindStopButton(walker, mainDoc) != null)
                    return ErrResult(HelperExitCode.SlotUnhealthy, "Stop button is present; conversation is busy.", policy, "pre_send_failed");

                IUIAutomationElement taskBtn;
                bool taskToggleActive = WindowAndSidebar.IsTaskModeActive(walker, mainDoc, out taskBtn);
                // On Gemini.exe (app-1.29.3), once a Task conversation has started, the Chat|Task toggle is hidden
                // and only the attached folder-chip remains visible.
                List<string> chips = WindowAndSidebar.ReadAttachedFolderChipNames(walker, mainDoc);
                bool existingTaskConv = (taskBtn == null && !string.IsNullOrEmpty(WindowAndSidebar.ReadActiveConversationId(mainDoc)) && chips.Count > 0);
                if (!taskToggleActive && !existingTaskConv)
                    return ErrResult(HelperExitCode.SlotUnhealthy, "Conversation is not in Task mode (pressed=true).", policy, "pre_send_failed");

                // Verify attached folder chip matches mount basename (+ byChat full path check when duplicate basenames exist)
                string mountBase = Path.GetFileName(mountCanonical);
                bool chipMatch = false;
                for (int i = 0; i < chips.Count; i++)
                {
                    if (string.Equals(chips[i], mountBase, StringComparison.OrdinalIgnoreCase)) chipMatch = true;
                }
                bool dupBase = AccountAndFolders.HasDuplicateFolderBasename(mountCanonical, acct.connectedFolders);
                bool byChatMatch = false;
                List<string> chatPaths;
                if (acct.byChat.TryGetValue(convId, out chatPaths))
                {
                    for (int i = 0; i < chatPaths.Count; i++)
                    {
                        if (string.Equals(chatPaths[i], mountCanonical, StringComparison.OrdinalIgnoreCase)) byChatMatch = true;
                    }
                }
                if (!chipMatch || (dupBase && !byChatMatch))
                {
                    return ErrResult(HelperExitCode.UnmountedOrNoSlot,
                        dupBase ? "Duplicate folder basenames detected and byChat did not confirm exact mount path." : ("Expected folder chip '" + mountBase + "' not attached."),
                        policy, "pre_send_failed");
                }

                string modelName = WindowAndSidebar.DetectCurrentModelNameReadOnly(walker, mainDoc);
                SubmissionResult sub = Submission.SubmitPromptStrict(uia, wlr.hwnd, mainDoc, convId, prompt, skipPostWait, expectedAccount, mountCanonical);

                JSONResult sr = new JSONResult();
                sr.ok = sub.state == "confirmed";
                sr.code = (int)sub.code;
                sr.policy = policy;
                sr.message = sr.ok ? "sent_confirmed" : sub.state;
                sr.error = sub.error;
                sr.account_state = acct.state;
                sr.active_user_alias = acct.alias;
                sr.mount_dir = mountCanonical;
                sr.conv_id = convId;
                sr.conv_found = true;
                sr.submission_state = sub.state;
                sr.draft_protected = sub.draftProtected;
                if (sub.draftLen > 0) sr.draft_len = sub.draftLen;
                sr.ui_model_name = modelName;
                return sr;
            }

            if (cmd == "stop")
            {
                string convIdRaw = ParseFlag("--conv-id");
                if (string.IsNullOrEmpty(convIdRaw))
                    return ErrResult(HelperExitCode.InvalidArgs, "stop requires --conv-id", policy, null);
                string convId = GeminiUISelectors.NormalizeConversationId(convIdRaw);
                string expectedAccount = ParseFlag("--expected-account") ?? "";
                double waitSec = 15.0;
                double.TryParse(ParseFlag("--wait-sec"), out waitSec);
                if (waitSec < 1.0) waitSec = 15.0;

                if (!string.IsNullOrEmpty(expectedAccount))
                {
                    AccountFolderContext a0 = AccountAndFolders.ResolveAccountAndConnectedFolders();
                    if (a0.state == AccountStateNames.AmbiguousOrMissing || !AccountAndFolders.MatchesExpectedAccount(expectedAccount, a0.alias))
                        return ErrResult(HelperExitCode.AccountAmbiguous, "Account mismatch before stop.", policy, null);
                }

                WindowLookupResult wlr = WindowAndSidebar.FindGeminiMainWindow();
                if (wlr.hwnd == IntPtr.Zero) return ErrResult(HelperExitCode.AppUnavailable, wlr.error, policy, null);
                IUIAutomation uia = UiaCore.CreateAutomation();
                bool uipiDenied;
                IUIAutomationElement mainDoc = WindowAndSidebar.GetMainWebDocument(uia, wlr.hwnd, out uipiDenied);
                if (uipiDenied) return ErrResult(HelperExitCode.MissingAccessibility, "UIPI elevation mismatch accessing Gemini.exe.", policy, null);
                if (mainDoc == null) return ErrResult(HelperExitCode.AppUnavailable, "Main RootWebArea not available.", policy, null);
                IUIAutomationTreeWalker walker = uia.ControlViewWalker;

                SidebarConvItem item = WindowAndSidebar.FindSidebarConversationById(walker, mainDoc, convId);
                if (item == null) return ErrResult(HelperExitCode.ConversationLost, "Conversation not found in sidebar.", policy, null);
                if (!WindowAndSidebar.SelectConversationStrict(walker, mainDoc, convId, item))
                    return ErrResult(HelperExitCode.SendFailed, "Could not select target conversation to stop.", policy, null);

                IUIAutomationElement stopBtn = WindowAndSidebar.FindStopButton(walker, mainDoc);
                bool sawStopButton = (stopBtn != null);
                bool clicked = false;
                if (stopBtn != null)
                {
                    clicked = UiaCore.InvokeElement(stopBtn);
                }

                int streak = 0;
                bool stoppedOk = UiaCore.WaitUntil(waitSec, 250, delegate() {
                    IUIAutomationElement sb = WindowAndSidebar.FindStopButton(walker, mainDoc);
                    if (sb != null)
                    {
                        sawStopButton = true;
                        streak = 0;
                        if (!clicked) clicked = UiaCore.InvokeElement(sb);
                        return false;
                    }
                    streak++;
                    return streak >= 2;
                });

                SidebarConvItem itemAfter = WindowAndSidebar.FindSidebarConversationById(walker, mainDoc, convId);
                bool absentWhileInProgress = !sawStopButton && itemAfter != null && itemAfter.badge == BadgeNames.InProgress;
                if (absentWhileInProgress)
                {
                    stoppedOk = false;
                }

                JSONResult stopRes = new JSONResult();
                stopRes.ok = stoppedOk;
                stopRes.code = stoppedOk ? 0 : (int)HelperExitCode.SubmissionUnknown;
                stopRes.policy = policy;
                stopRes.message = absentWhileInProgress ? "stop_button_absent_while_in_progress" : (stoppedOk ? "stopped_confirmed" : "stop_timeout");
                stopRes.conv_id = convId;
                stopRes.conv_found = (itemAfter != null);
                if (itemAfter != null) stopRes.badge = itemAfter.badge;
                stopRes.has_stop_button = !absentWhileInProgress && !stoppedOk;
                stopRes.stop_button_state = (absentWhileInProgress || stoppedOk) ? "absent" : "present";
                stopRes.stopped = stoppedOk;
                return stopRes;
            }

            if (cmd == "rename-slot")
            {
                string convIdRaw = ParseFlag("--conv-id");
                string rawName = ParseFlag("--name");
                if (string.IsNullOrEmpty(convIdRaw) || string.IsNullOrEmpty(rawName))
                    return ErrResult(HelperExitCode.InvalidArgs, "rename-slot requires --conv-id and --name", policy, null);
                string convId = GeminiUISelectors.NormalizeConversationId(convIdRaw);
                string cleanName = WindowAndSidebar.SanitizeSlotTitle(rawName);
                WindowLookupResult wlr = WindowAndSidebar.FindGeminiMainWindow();
                if (wlr.hwnd == IntPtr.Zero) return ErrResult(HelperExitCode.AppUnavailable, wlr.error, policy, null);
                IUIAutomation uia = UiaCore.CreateAutomation();
                bool uipiDenied;
                IUIAutomationElement mainDoc = WindowAndSidebar.GetMainWebDocument(uia, wlr.hwnd, out uipiDenied);
                if (uipiDenied) return ErrResult(HelperExitCode.MissingAccessibility, "UIPI elevation mismatch accessing Gemini.exe.", policy, null);
                if (mainDoc == null) return ErrResult(HelperExitCode.AppUnavailable, "Main RootWebArea not available.", policy, null);
                string warn;
                bool renamed = WindowAndSidebar.RenameConversationExplicit(uia.ControlViewWalker, mainDoc, convId, cleanName, out warn);
                JSONResult rr = new JSONResult();
                rr.ok = renamed;
                rr.code = renamed ? 0 : (int)HelperExitCode.SlotUnhealthy;
                rr.policy = policy;
                rr.conv_id = convId;
                rr.display_name = cleanName;
                rr.renamed = renamed;
                rr.rename_warning = warn;
                rr.error = renamed ? null : warn;
                return rr;
            }

            if (cmd == "prepare-slot")
            {
                string mountRaw = ParseFlag("--mount-dir");
                string projRaw = ParseFlag("--project-dir");
                if (string.IsNullOrEmpty(mountRaw) || string.IsNullOrEmpty(projRaw))
                    return ErrResult(HelperExitCode.InvalidArgs, "prepare-slot requires --mount-dir and --project-dir", policy, null);
                string mountCanonical = AccountAndFolders.CanonicalPath(mountRaw);
                string projCanonical = AccountAndFolders.CanonicalPath(projRaw);
                string expectedAccount = ParseFlag("--expected-account") ?? "";
                AccountFolderContext acct = AccountAndFolders.ResolveAccountAndConnectedFolders();
                if (acct.state == AccountStateNames.AmbiguousOrMissing || !AccountAndFolders.MatchesExpectedAccount(expectedAccount, acct.alias))
                    return ErrResult(HelperExitCode.AccountAmbiguous, acct.error ?? "Account mismatch.", policy, null);

                WindowLookupResult wlr = WindowAndSidebar.FindGeminiMainWindow();
                if (wlr.hwnd == IntPtr.Zero) return ErrResult(HelperExitCode.AppUnavailable, wlr.error, policy, null);
                IUIAutomation uia = UiaCore.CreateAutomation();
                bool uipiDenied;
                IUIAutomationElement mainDoc = WindowAndSidebar.GetMainWebDocument(uia, wlr.hwnd, out uipiDenied);
                if (uipiDenied) return ErrResult(HelperExitCode.MissingAccessibility, "UIPI elevation mismatch accessing Gemini.exe.", policy, null);
                if (mainDoc == null) return ErrResult(HelperExitCode.AppUnavailable, "Main RootWebArea not available.", policy, null);
                IUIAutomationTreeWalker walker = uia.ControlViewWalker;

                if (!WindowAndSidebar.EnsureSidebarVisibleExplicit(walker, mainDoc))
                    return ErrResult(HelperExitCode.StrictBackgroundBlocked, "Could not expand sidebar.", policy, null);
                if (!WindowAndSidebar.StartNewTaskExplicit(walker, mainDoc))
                    return ErrResult(HelperExitCode.StrictBackgroundBlocked, "Could not start new Task mode conversation.", policy, null);

                // Check if folder chip is already attached or attach via folder-chip / Upload & tools menu
                string mountBase = Path.GetFileName(mountCanonical);
                bool retryRename = HasFlag("--retry-rename");
                if (!WindowAndSidebar.EnsureFolderAttachedExplicit(walker, mainDoc, mountBase, mountCanonical))
                {
                    return ErrResult(HelperExitCode.UnmountedOrNoSlot,
                        "Could not automatically attach folder '" + mountBase + "' to the new Task conversation. Please attach it manually in Gemini.",
                        policy, null);
                }

                string reqName = ParseFlag("--name") ?? ParseFlag("--slot-name") ?? "";
                string projName = Path.GetFileName(projCanonical);
                string targetSlotName = WindowAndSidebar.SanitizeSlotTitle(string.IsNullOrEmpty(reqName) ? ("[GA] " + (string.IsNullOrEmpty(projName) ? "project" : projName)) : reqName);
                string initPrompt = string.Format("{0} 专属后台任务槽位初始化（project={1}, mount={2}），请只回复 OK，不要修改任何文件。", targetSlotName, projCanonical, mountCanonical);

                long logOffsetBefore = GetGeminiLogSize();
                SubmissionResult sub = Submission.SubmitPromptStrict(uia, wlr.hwnd, mainDoc, "", initPrompt, false, expectedAccount, mountCanonical);
                if (sub.state != "confirmed")
                    return ErrResult(sub.code, sub.error ?? "Slot init prompt failed.", policy, sub.state);

                string newConvId = "";
                UiaCore.WaitUntil(12.0, 200, delegate() {
                    string cid = WindowAndSidebar.ReadActiveConversationId(mainDoc);
                    if (!string.IsNullOrEmpty(cid))
                    {
                        newConvId = cid;
                        return WindowAndSidebar.FindSidebarConversationById(walker, mainDoc, cid) != null;
                    }
                    return false;
                });
                if (string.IsNullOrEmpty(newConvId))
                    return ErrResult(HelperExitCode.SlotUnhealthy, "Slot init sent but new conversation URL ID was not detected.", policy, "submission_unknown");

                bool sawActive = false;
                bool sawLogComplete = false;
                int idleStreak = 0;
                Stopwatch waitTurnSw = Stopwatch.StartNew();
                UiaCore.WaitUntil(45.0, 300, delegate() {
                    bool logStart;
                    bool logComp;
                    CheckGeminiLogTurnLifecycle(logOffsetBefore, out logStart, out logComp);
                    if (logComp) sawLogComplete = true;

                    bool stopPresent = WindowAndSidebar.FindStopButton(walker, mainDoc) != null;
                    SidebarConvItem curItem = WindowAndSidebar.FindSidebarConversationById(walker, mainDoc, newConvId);
                    bool badgeActive = (curItem != null && curItem.badge == BadgeNames.InProgress);

                    if (stopPresent || badgeActive || logStart) sawActive = true;

                    if (waitTurnSw.Elapsed.TotalSeconds < 4.0 && !sawActive && !sawLogComplete)
                    {
                        idleStreak = 0;
                        return false;
                    }
                    if (stopPresent || badgeActive)
                    {
                        idleStreak = 0;
                        return false;
                    }
                    idleStreak++;
                    if (sawLogComplete && idleStreak >= 2) return true;
                    return idleStreak >= 5;
                });

                // Let Gemini's turn-1 auto-title push settle before renaming
                Thread.Sleep(1200);

                string renameWarn;
                bool renamed = WindowAndSidebar.RenameConversationExplicit(walker, mainDoc, newConvId, targetSlotName, out renameWarn);

                Thread.Sleep(1000);
                SidebarConvItem afterRen = WindowAndSidebar.FindSidebarConversationById(walker, mainDoc, newConvId);
                bool titleOverwritten = afterRen != null && !string.IsNullOrEmpty(afterRen.title) &&
                    !afterRen.title.Trim().StartsWith(targetSlotName, StringComparison.Ordinal);
                if ((!renamed && retryRename) || titleOverwritten)
                {
                    string warn2;
                    renamed = WindowAndSidebar.RenameConversationExplicit(walker, mainDoc, newConvId, targetSlotName, out warn2);
                    renameWarn = warn2;
                }

                SidebarConvItem finalItem = WindowAndSidebar.FindSidebarConversationById(walker, mainDoc, newConvId);
                JSONResult pr = new JSONResult();
                pr.ok = true;
                pr.code = 0;
                pr.policy = policy;
                pr.message = "slot_ready";
                pr.account_state = acct.state;
                pr.active_user_alias = acct.alias;
                pr.mount_dir = mountCanonical;
                pr.target_dir = projCanonical;
                pr.conv_id = newConvId;
                pr.conv_found = (finalItem != null);
                pr.sidebar_desc = finalItem != null ? finalItem.title : null;
                pr.display_name = renamed ? targetSlotName : "";
                pr.renamed = renamed;
                pr.rename_warning = renameWarn;
                return pr;
            }

            return ErrResult(HelperExitCode.InvalidArgs, "Unknown subcommand: " + cmd, policy, null);
        }
    }
}
