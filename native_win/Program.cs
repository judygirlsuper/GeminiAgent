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

        private static void WritePrepareProgressFile(string progressFile, string verifiedConvId, List<string> candidateIds)
        {
            if (string.IsNullOrEmpty(progressFile)) return;
            try
            {
                JSONResult prog = new JSONResult();
                if (!string.IsNullOrEmpty(verifiedConvId)) prog.conv_id = verifiedConvId;
                if (candidateIds != null && candidateIds.Count > 0)
                {
                    prog.candidate_conv_ids = new List<string>(candidateIds);
                }
                string tmp = progressFile + ".tmp";
                File.WriteAllText(tmp, prog.ToJson(), new UTF8Encoding(false));
                if (File.Exists(progressFile))
                {
                    File.Replace(tmp, progressFile, null, true);
                }
                else
                {
                    File.Move(tmp, progressFile);
                }
            }
            catch
            {
            }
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

            string tmpAcctDir = Path.Combine(Path.GetTempPath(), "ga_acct_selftest_" + Guid.NewGuid().ToString("N"));
            string prevEnvAcct = Environment.GetEnvironmentVariable("GEMINI_AGENT_ACCOUNT_CONFIG");
            string prevEnvJson = Environment.GetEnvironmentVariable("GEMINI_AGENT_CONNECTED_FOLDERS_JSON");
            string prevEnvAlias = Environment.GetEnvironmentVariable("GEMINI_AGENT_USER_ALIAS");
            try
            {
                Directory.CreateDirectory(tmpAcctDir);
                string tmpJsonPath = Path.Combine(tmpAcctDir, "connected_folders.json");
                string tmpCfgPath = Path.Combine(tmpAcctDir, "account_config");
                File.WriteAllText(tmpJsonPath, singleJson, new UTF8Encoding(false));
                Environment.SetEnvironmentVariable("GEMINI_AGENT_USER_ALIAS", "");
                Environment.SetEnvironmentVariable("GEMINI_AGENT_CONNECTED_FOLDERS_JSON", tmpJsonPath);

                // (a) Missing account_config + single-account JSON -> single_account_verified
                Environment.SetEnvironmentVariable("GEMINI_AGENT_ACCOUNT_CONFIG", tmpCfgPath);
                AccountFolderContext ctxMissingCfg = AccountAndFolders.ResolveAccountAndConnectedFolders();
                if (ctxMissingCfg.state != AccountStateNames.SingleAccountVerified || ctxMissingCfg.alias != "user1")
                    failures.Add("missing_account_config_single_account_verified");

                // (b) Malformed/empty account_config + single-account JSON -> ambiguous_or_missing (fail-closed)
                File.WriteAllBytes(tmpCfgPath, new byte[0]);
                AccountFolderContext ctxEmptyCfg = AccountAndFolders.ResolveAccountAndConnectedFolders();
                if (ctxEmptyCfg.state != AccountStateNames.AmbiguousOrMissing)
                    failures.Add("empty_account_config_must_fail_closed");
                File.WriteAllBytes(tmpCfgPath, new byte[] { 0xFF, 0xFF, 0xFF });
                AccountFolderContext ctxBadCfg = AccountAndFolders.ResolveAccountAndConnectedFolders();
                if (ctxBadCfg.state != AccountStateNames.AmbiguousOrMissing)
                    failures.Add("malformed_account_config_must_fail_closed");

                // (c) Valid protobuf field-4 account_config + single-account JSON -> resolved user1
                File.WriteAllBytes(tmpCfgPath, new byte[] { 0x22, 0x05, (byte)'u', (byte)'s', (byte)'e', (byte)'r', (byte)'1' });
                AccountFolderContext ctxGoodCfg = AccountAndFolders.ResolveAccountAndConnectedFolders();
                if (ctxGoodCfg.state != AccountStateNames.Resolved || ctxGoodCfg.alias != "user1")
                    failures.Add("valid_account_config_resolved");
            }
            catch
            {
                failures.Add("account_config_selftest_exception");
            }
            finally
            {
                Environment.SetEnvironmentVariable("GEMINI_AGENT_ACCOUNT_CONFIG", prevEnvAcct);
                Environment.SetEnvironmentVariable("GEMINI_AGENT_CONNECTED_FOLDERS_JSON", prevEnvJson);
                Environment.SetEnvironmentVariable("GEMINI_AGENT_USER_ALIAS", prevEnvAlias);
                try
                {
                    if (Directory.Exists(tmpAcctDir)) Directory.Delete(tmpAcctDir, true);
                }
                catch { }
            }

            // 4. Conversation ID & strict Gemini URL origin checks (H8)
            if (GeminiUISelectors.ExtractConversationIdFromUrl("https://gemini.google.com/app/0123456789abcdef") != "c_0123456789abcdef")
                failures.Add("extract_conv_id_url");
            if (GeminiUISelectors.ExtractConversationIdFromUrl("https://gemini.google.com/u/1/app/0123456789abcdef") != "c_0123456789abcdef")
                failures.Add("extract_conv_id_multi_account_url");
            if (GeminiUISelectors.ExtractConversationIdFromUrl("https://evil.example/app/0123456789abcdef") != "")
                failures.Add("reject_foreign_origin_url");
            if (GeminiUISelectors.ExtractConversationIdFromUrl("app://bundle/app/0123456789abcdef") != "")
                failures.Add("reject_electron_bundle_url");
            if (GeminiUISelectors.ExtractConversationIdFromUrl("/app/0123456789abcdef") != "")
                failures.Add("reject_relative_url_without_origin");
            if (!GeminiUISelectors.IsGeminiNewChatWebUrl("https://gemini.google.com/app") ||
                !GeminiUISelectors.IsGeminiNewChatWebUrl("https://gemini.google.com/app/") ||
                !GeminiUISelectors.IsGeminiNewChatWebUrl("https://gemini.google.com/") ||
                !GeminiUISelectors.IsGeminiNewChatWebUrl("https://gemini.google.com/u/0/app") ||
                !GeminiUISelectors.IsGeminiNewChatWebUrl("https://gemini.google.com/u/1/app/"))
                failures.Add("accept_new_chat_url");
            if (GeminiUISelectors.IsGeminiNewChatWebUrl("https://gemini.google.com/app/0123456789abcdef") ||
                GeminiUISelectors.IsGeminiNewChatWebUrl("https://gemini.google.com/u/1/app/0123456789abcdef") ||
                GeminiUISelectors.IsGeminiNewChatWebUrl("https://gemini.google.com/u/1") ||
                GeminiUISelectors.IsGeminiNewChatWebUrl("https://gemini.google.com/u/1/") ||
                GeminiUISelectors.IsGeminiNewChatWebUrl("https://gemini.google.com/settings"))
                failures.Add("reject_existing_or_unknown_route_as_new_chat_url");
            if (GeminiUISelectors.ConversationHexSuffix("c_0123456789ABCDEF") != "0123456789abcdef")
                failures.Add("conv_hex_suffix");

            // 5. Badge exact matching, empty-title uncertainty & stop failure classification (H11, H12)
            if (GeminiUISelectors.ClassifySidebarBadge("") != BadgeNames.Unknown)
                failures.Add("empty_badge_must_be_unknown");
            if (GeminiUISelectors.ClassifySidebarBadge("Fix failed login") != BadgeNames.None)
                failures.Add("badge_title_fp");
            if (GeminiUISelectors.ClassifySidebarBadge("Task, Failed") != BadgeNames.Failed)
                failures.Add("badge_failed_en");
            if (GeminiUISelectors.ClassifySidebarBadge("测试会话，将在恢复联网后发送") != BadgeNames.PendingSend)
                failures.Add("badge_pending_zh");
            if (GeminiUISelectors.ClassifySidebarBadge("Failed, In progress") != BadgeNames.Unknown)
                failures.Add("badge_conflict_unknown");
            if (GeminiUISelectors.IsPreSendIdleBadge(BadgeNames.PendingSend) || GeminiUISelectors.IsPreSendIdleBadge(BadgeNames.NeedsAttention))
                failures.Add("presend_badge_reject_non_idle");
            if (GeminiUISelectors.ClassifyStopFailureMessage(true, true, true, false, BadgeNames.None) != "stop_verification_uncertain")
                failures.Add("stop_msg_uncertain");
            if (GeminiUISelectors.ClassifyStopFailureMessage(true, true, false, false, BadgeNames.NeedsAttention) != "stop_blocked_by_pending_approval")
                failures.Add("stop_msg_pending_approval");

            // 6. Strict Allow-Once card button selection & session-scope rejection (H16)
            string pe;
            if (PolicyAndConfirm.IsExplicitAllowOnceButton("", "Always Allow", "")) failures.Add("reject_always_en");
            if (PolicyAndConfirm.IsExplicitAllowOnceButton("", "始终允许", "")) failures.Add("reject_always_zh");
            if (PolicyAndConfirm.IsExplicitAllowOnceButton("tab_stop_allow_once", "允许本次会话", ""))
                failures.Add("reject_conflicting_id_and_zh_session_label");
            if (PolicyAndConfirm.IsExplicitAllowOnceButton("tab_stop_allow_once", "Allow current session", ""))
                failures.Add("reject_conflicting_id_and_en_session_label");
            if (PolicyAndConfirm.IsExplicitAllowOnceButton("tab_stop_allow_once", "Allow workspace", ""))
                failures.Add("reject_conflicting_id_and_unknown_label");
            if (PolicyAndConfirm.IsExplicitAllowOnceButton("", "允许会话", "") ||
                PolicyAndConfirm.IsBareAllowCandidateButton("", "允许会话", "") ||
                PolicyAndConfirm.IsExplicitAllowOnceButton("tab_stop_allow_once", "", "允许会话"))
                failures.Add("reject_zh_allow_session_scope");
            if (!PolicyAndConfirm.IsPermanentOrSessionAllowButton("", "允许会话", ""))
                failures.Add("classify_zh_allow_session_as_permanent");
            if (PolicyAndConfirm.IsExplicitAllowOnceButton("tab_stop_allow_once", "", "") ||
                PolicyAndConfirm.IsBareAllowCandidateButton("tab_stop_allow_once", "", ""))
                failures.Add("reject_allow_once_id_with_empty_title_and_desc");
            if (PolicyAndConfirm.IsExplicitAllowOnceButton("tab_stop_allow_once", "允许", "") ||
                !PolicyAndConfirm.IsBareAllowCandidateButton("tab_stop_allow_once", "允许", ""))
                failures.Add("demote_allow_once_id_with_bare_title_to_bare_candidate");
            List<ButtonSpec> idOnceBareTitleNoSibling = new List<ButtonSpec>() {
                new ButtonSpec("tab_stop_allow_once", "允许", "", null),
                new ButtonSpec("", "拒绝", "", null)
            };
            if (PolicyAndConfirm.PickAllowOnceButtonIndex(idOnceBareTitleNoSibling, out pe) != -1)
                failures.Add("reject_allow_once_id_bare_title_without_perm_sibling");
            if (PolicyAndConfirm.IsExplicitAllowOnceButton("tab_stop_allow_once", "", "Allow once") ||
                PolicyAndConfirm.IsExplicitAllowOnceButton("", "", "允许一次"))
                failures.Add("reject_empty_title_allow_once_desc_as_explicit");
            List<ButtonSpec> emptyTitleOnceNoSibling = new List<ButtonSpec>() {
                new ButtonSpec("tab_stop_allow_once", "", "Allow once", null),
                new ButtonSpec("", "Deny", "", null)
            };
            if (PolicyAndConfirm.PickAllowOnceButtonIndex(emptyTitleOnceNoSibling, out pe) != -1)
                failures.Add("reject_empty_title_allow_once_desc_without_perm_sibling");
            List<ButtonSpec> emptyTitleOnceWithSibling = new List<ButtonSpec>() {
                new ButtonSpec("tab_stop_allow_once", "", "Allow once", null),
                new ButtonSpec("", "Always Allow", "", null)
            };
            if (PolicyAndConfirm.PickAllowOnceButtonIndex(emptyTitleOnceWithSibling, out pe) != 0)
                failures.Add("accept_empty_title_allow_once_desc_with_perm_sibling");
            if (!PolicyAndConfirm.IsPermanentOrSessionAllowButton("", "允许本次会话", ""))
                failures.Add("classify_zh_session_allow_as_permanent");
            if (!PolicyAndConfirm.IsExplicitAllowOnceButton("tab_stop_allow_once", "Allow once", ""))
                failures.Add("accept_allow_once_en");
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

            // 7. Duplicate-basename folder menu boundary matching (H10)
            if (WindowAndSidebar.FolderMenuItemTextMatches("research", "research", "D:\\A\\research", true))
                failures.Add("reject_basename_only_when_duplicate");
            if (WindowAndSidebar.FolderMenuItemTextMatches("research D:\\A\\research_extra", "research", "D:\\A\\research", true))
                failures.Add("reject_longer_folder_suffix");
            if (WindowAndSidebar.FolderMenuItemTextMatches("sub D:\\A\\research\\sub", "research", "D:\\A\\research", true))
                failures.Add("reject_child_subfolder_path");
            if (!WindowAndSidebar.FolderMenuItemTextMatches("research D:\\A\\research", "research", "D:\\A\\research", true))
                failures.Add("accept_exact_canonical_folder_menu_item");

            // 8. Composer draft protection & rollback identity checks (H13)
            int dLen;
            if (Submission.EvaluateEditorEmptyValue("ql-editor ql-blank", "User typed secret draft", "Describe a task", out dLen))
                failures.Add("ql_blank_must_not_hide_real_draft");
            if (!Submission.EvaluateEditorEmptyValue("ql-editor ql-blank", "Describe a task\n", "Describe a task", out dLen))
                failures.Add("ql_blank_with_placeholder_is_empty");
            if (Submission.CanRollbackDraftSnapshot("prompt edited by user", "prompt"))
                failures.Add("rollback_must_refuse_modified_draft");
            if (!Submission.CanRollbackDraftSnapshot("prompt", "prompt"))
                failures.Add("rollback_accept_exact_snapshot");

            // 9. Rename modal classifier, row scoping, 64-char #2 preservation & accessory button exclusion (H17, M2, L1)
            if (!GeminiUISelectors.IsRenameModalText("Rename this chat") ||
                GeminiUISelectors.IsRenameModalText("Delete this chat?") ||
                GeminiUISelectors.IsRenameModalText("Do you want to run \"read_file\"?"))
            {
                failures.Add("rename_modal_text_classifier");
            }
            if (WindowAndSidebar.MoreOptionsButtonMatchesRow("More options for [GA] Other", "[GA] Target") ||
                !WindowAndSidebar.MoreOptionsButtonMatchesRow("More options for [GA] Target", "[GA] Target, Unread"))
            {
                failures.Add("more_options_row_title_binding");
            }
            if (!WindowAndSidebar.IsComposerAccessoryButtonAttributes("folder-chip has-selection", "haspopup=menu") ||
                WindowAndSidebar.IsComposerAccessoryButtonAttributes("send-button", ""))
            {
                failures.Add("composer_accessory_button_exclusion");
            }
            string sixtyFourTitle = "[GA-CODEX] very_long_project_identifier_name_padding_12345678 #2";
            if (sixtyFourTitle.Length != 64 || WindowAndSidebar.SanitizeSlotTitle(sixtyFourTitle) != sixtyFourTitle)
                failures.Add("preserve_64_char_slot_batch_suffix");
            string emojiLongTitle = "[GA-CC] " + new string('\uD83D', 1) + new string('\uDE80', 1) + "_" + new string('a', 58) + " #2";
            string sanEmoji = WindowAndSidebar.SanitizeSlotTitle(emojiLongTitle);
            if (!sanEmoji.EndsWith(" #2", StringComparison.Ordinal) || sanEmoji.IndexOf("\uD83D\uDE80", StringComparison.Ordinal) < 0)
                failures.Add("preserve_emoji_surrogate_and_batch_suffix");
            if (GeminiUISelectors.StripSidebarBadgeSuffix("[GA] Demo #2，未读") != "[GA] Demo #2")
                failures.Add("strip_sidebar_badge_suffix");
            if (!WindowAndSidebar.RenamePrefillMatchesOriginalTitle("Init Title", "Init Title，未读") ||
                WindowAndSidebar.RenamePrefillMatchesOriginalTitle("Other Chat", "Init Title") ||
                WindowAndSidebar.RenamePrefillMatchesOriginalTitle("", "Init Title"))
            {
                failures.Add("rename_prefill_original_title_guard");
            }

            // 10. Model picker label extraction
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
                }
                else if (wlr.running)
                {
                    hasWindow = false;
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
                if (string.IsNullOrEmpty(convId))
                    return ErrResult(HelperExitCode.InvalidArgs, "Invalid --conv-id value.", policy, null);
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

                List<SidebarConvItem> allItems;
                bool sidebarScanOk = WindowAndSidebar.TryListSidebarConversationsStrict(walker, mainDoc, out allItems);
                SidebarConvItem item = null;
                bool conflictingActiveRow = false;
                for (int i = 0; i < allItems.Count; i++)
                {
                    if (string.Equals(allItems[i].id, convId, StringComparison.OrdinalIgnoreCase))
                    {
                        item = allItems[i];
                    }
                    else if (allItems[i].isActive)
                    {
                        conflictingActiveRow = true;
                    }
                }

                bool found = item != null;
                bool selected = found && !conflictingActiveRow && WindowAndSidebar.IsConversationSelected(mainDoc, item, convId);
                if (found && verifyIdle && !selected)
                {
                    selected = WindowAndSidebar.SelectConversationStrict(uia, wlr.hwnd, walker, mainDoc, convId, item);
                    IUIAutomationElement refreshedDoc;
                    SidebarConvItem refreshedItem;
                    string refreshErr;
                    if (WindowAndSidebar.RefreshAndVerifyTargetConversationLive(uia, wlr.hwnd, convId, out refreshedDoc, out refreshedItem, out refreshErr))
                    {
                        mainDoc = refreshedDoc;
                        item = refreshedItem;
                        sidebarScanOk = true;
                        selected = true;
                    }
                    else
                    {
                        selected = false;
                    }
                }

                bool? hasStop = null;
                string stopState = "unprobed";
                string waitingTool = null;
                string approvedTool = null;
                string confirmErr = null;
                if (selected)
                {
                    IUIAutomationElement stopBtn;
                    UiaProbeState stopProbe = WindowAndSidebar.ProbeStopButtonStrict(walker, mainDoc, out stopBtn);
                    if (stopProbe == UiaProbeState.Present)
                    {
                        hasStop = true;
                        stopState = "present";
                    }
                    else if (stopProbe == UiaProbeState.Absent)
                    {
                        hasStop = false;
                        stopState = "absent";
                    }
                    else
                    {
                        hasStop = null;
                        stopState = "uncertain";
                    }

                    ToolConfirmInspection insp = PolicyAndConfirm.InspectOrApproveToolConfirmation(
                        uia, walker, mainDoc, allowTools, projectDir, expectedDevIno,
                        delegate() {
                            PrePressGuardResult gr = new PrePressGuardResult();
                            if (!string.IsNullOrEmpty(expectedAccount))
                            {
                                AccountFolderContext aNow = AccountAndFolders.ResolveAccountAndConnectedFolders();
                                if (aNow.state == AccountStateNames.AmbiguousOrMissing || !AccountAndFolders.MatchesExpectedAccount(expectedAccount, aNow.alias))
                                {
                                    gr.accountDrift = true;
                                    gr.error = "Active account drifted before clicking Allow Once.";
                                    return gr;
                                }
                            }
                            IUIAutomationElement guardDoc;
                            SidebarConvItem guardItem;
                            string guardErr;
                            if (!WindowAndSidebar.RefreshAndVerifyTargetConversationLive(uia, wlr.hwnd, convId, out guardDoc, out guardItem, out guardErr))
                            {
                                gr.error = "Target conversation lost live selection before clicking Allow Once: " + (guardErr ?? "deselected");
                                return gr;
                            }
                            gr.liveDoc = guardDoc;
                            return gr;
                        });
                    if (insp.accountDrift)
                        return ErrResult(HelperExitCode.AccountAmbiguous, insp.error, policy, null);
                    waitingTool = insp.detectedToolName;
                    approvedTool = insp.approvedToolName;
                    confirmErr = insp.error;
                    if (insp.scanUncertain)
                    {
                        hasStop = null;
                        stopState = "uncertain";
                    }

                    // Re-verify live account and target conversation selection AFTER body probing (mirrors Main.swift:1181-1201)
                    if (!string.IsNullOrEmpty(expectedAccount))
                    {
                        AccountFolderContext acctAfterProbe = AccountAndFolders.ResolveAccountAndConnectedFolders();
                        if (acctAfterProbe.state == AccountStateNames.AmbiguousOrMissing ||
                            !AccountAndFolders.MatchesExpectedAccount(expectedAccount, acctAfterProbe.alias))
                        {
                            JSONResult postDrift = ErrResult(HelperExitCode.AccountAmbiguous, "Active account drifted during conv-status body probe.", policy, null);
                            postDrift.account_state = acctAfterProbe.state;
                            postDrift.active_user_alias = acctAfterProbe.alias;
                            postDrift.conv_id = convId;
                            postDrift.account_verified = false;
                            return postDrift;
                        }
                        verifiedAlias = acctAfterProbe.alias;
                    }

                    IUIAutomationElement postProbeDoc;
                    SidebarConvItem postProbeItem;
                    string postProbeErr;
                    if (WindowAndSidebar.RefreshAndVerifyTargetConversationLive(uia, wlr.hwnd, convId, out postProbeDoc, out postProbeItem, out postProbeErr))
                    {
                        mainDoc = postProbeDoc;
                        item = postProbeItem;
                        sidebarScanOk = true;
                    }
                    else
                    {
                        selected = false;
                        hasStop = null;
                        stopState = "uncertain";
                        if (postProbeItem != null)
                        {
                            item = postProbeItem;
                        }
                    }
                }

                string rawBadge = found ? (sidebarScanOk ? item.badge : BadgeNames.Unknown) : BadgeNames.Unknown;
                string badge = rawBadge;
                if (waitingTool != null && approvedTool == null &&
                    rawBadge != BadgeNames.PendingSend && rawBadge != BadgeNames.Failed)
                {
                    badge = BadgeNames.NeedsAttention;
                }

                // Preserve off-tab sidebar NeedsAttention badge even when conversation is not currently selected (M1)
                bool needsAttn = found && approvedTool == null &&
                                 (waitingTool != null || badge == BadgeNames.NeedsAttention);
                if (needsAttn && string.IsNullOrEmpty(waitingTool))
                {
                    waitingTool = "unknown";
                }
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
                st.needs_attention = needsAttn;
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
                if (string.IsNullOrEmpty(convId))
                    return ErrResult(HelperExitCode.InvalidArgs, "Invalid --conv-id value.", policy, "pre_send_failed");
                string mountCanonical = AccountAndFolders.CanonicalPath(mountRaw);
                string expectedAccount = ParseFlag("--expected-account") ?? "";
                bool skipPostWait = HasFlag("--skip-post-wait");

                AccountFolderContext acct = AccountAndFolders.ResolveAccountAndConnectedFolders();
                if (acct.state == AccountStateNames.AmbiguousOrMissing)
                    return ErrResult(HelperExitCode.AccountAmbiguous, acct.error, policy, "pre_send_failed");
                if (!AccountAndFolders.MatchesExpectedAccount(expectedAccount, acct.alias))
                    return ErrResult(HelperExitCode.AccountAmbiguous, "Active account does not match lease account.", policy, "pre_send_failed");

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
                    return ErrResult(HelperExitCode.SlotUnhealthy, "Stale modal could not be dismissed before send (" + (preModal.diagnostic ?? "modal") + ").", policy, "pre_send_failed");
                if (!WindowAndSidebar.IsSidebarVisible(walker, mainDoc))
                    return ErrResult(HelperExitCode.StrictBackgroundBlocked, "Sidebar is collapsed; please keep it expanded.", policy, "pre_send_failed");

                SidebarConvItem item = WindowAndSidebar.FindSidebarConversationById(walker, mainDoc, convId);
                if (item == null)
                    return ErrResult(HelperExitCode.ConversationLost, "Conversation not found in sidebar: " + convId, policy, "pre_send_failed");

                if (!WindowAndSidebar.SelectConversationStrict(uia, wlr.hwnd, walker, mainDoc, convId, item))
                    return ErrResult(HelperExitCode.SendFailed, "Could not confirm active conversation URL for " + convId, policy, "pre_send_failed");

                string liveErr;
                if (!WindowAndSidebar.RefreshAndVerifyTargetConversationLive(uia, wlr.hwnd, convId, out mainDoc, out item, out liveErr))
                    return ErrResult(HelperExitCode.SendFailed, liveErr ?? "Conversation lost live selection before send.", policy, "pre_send_failed");

                // Require idle sidebar badge before send (reject pendingSend, needsAttention, inProgress, failed, unknown) (H12)
                if (!GeminiUISelectors.IsPreSendIdleBadge(item.badge))
                {
                    HelperExitCode bCode = item.badge == BadgeNames.NeedsAttention ? HelperExitCode.WaitingApproval : HelperExitCode.SlotUnhealthy;
                    return ErrResult(bCode, "Conversation has non-idle sidebar badge before send: " + item.badge, policy, "pre_send_failed");
                }

                // Require confirmed Absent stop button (reject Present AND Uncertain) (H11, H12)
                IUIAutomationElement preStopBtn;
                UiaProbeState preStop = WindowAndSidebar.ProbeStopButtonStrict(walker, mainDoc, out preStopBtn);
                if (preStop != UiaProbeState.Absent)
                {
                    return ErrResult(HelperExitCode.SlotUnhealthy,
                        preStop == UiaProbeState.Present ? "Stop button is present; conversation is busy." : "Unable to confirm stop button absence (UIA uncertain) before send.",
                        policy, "pre_send_failed");
                }

                // Refuse send if a tool confirmation card is waiting in the conversation body
                ToolConfirmInspection preConfirm = PolicyAndConfirm.InspectOrApproveToolConfirmation(
                    uia, walker, mainDoc, null, "", "", null);
                if (!string.IsNullOrEmpty(preConfirm.detectedToolName) || !string.IsNullOrEmpty(preConfirm.error))
                {
                    return ErrResult(HelperExitCode.WaitingApproval,
                        "Conversation has a pending tool confirmation or incomplete confirmation scan before send.",
                        policy, "pre_send_failed");
                }

                IUIAutomationElement taskBtn;
                bool taskToggleActive = WindowAndSidebar.IsTaskModeActive(walker, mainDoc, out taskBtn);
                // On Gemini.exe (app-1.29.3), once a Task conversation has started, the Chat|Task toggle is hidden
                // and only the attached folder-chip remains visible.
                List<string> chips;
                if (!WindowAndSidebar.TryReadAttachedFolderChipNamesStrict(walker, mainDoc, out chips))
                    return ErrResult(HelperExitCode.SlotUnhealthy, "Unable to read attached folder chips reliably before send.", policy, "pre_send_failed");
                bool existingTaskConv = (taskBtn == null && !string.IsNullOrEmpty(WindowAndSidebar.ReadActiveConversationId(mainDoc)) && chips.Count > 0);
                if (!taskToggleActive && !existingTaskConv)
                    return ErrResult(HelperExitCode.SlotUnhealthy, "Conversation is not in Task mode (pressed=true).", policy, "pre_send_failed");

                string mountErr;
                if (!WindowAndSidebar.VerifyConversationMountStrict(walker, mainDoc, convId, mountCanonical, acct, false, out mountErr))
                {
                    return ErrResult(HelperExitCode.UnmountedOrNoSlot, mountErr ?? "Conversation mount verification failed.", policy, "pre_send_failed");
                }

                string modelName = WindowAndSidebar.DetectCurrentModelNameReadOnly(walker, mainDoc);
                SubmissionResult sub = Submission.SubmitPromptStrict(uia, wlr.hwnd, mainDoc, convId, prompt, skipPostWait, expectedAccount, mountCanonical, false, null);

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
                if (string.IsNullOrEmpty(convId))
                    return ErrResult(HelperExitCode.InvalidArgs, "Invalid --conv-id value.", policy, null);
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
                if (!WindowAndSidebar.SelectConversationStrict(uia, wlr.hwnd, walker, mainDoc, convId, item))
                    return ErrResult(HelperExitCode.SendFailed, "Could not select target conversation to stop.", policy, null);

                bool accountDrifted = false;
                bool sawStopButton = false;
                bool sawUncertain = false;
                bool lastUncertain = false;
                bool lastPresent = false;
                bool lastConvFound = true;
                bool lastConvSelected = true;
                string lastBadge = item.badge;
                bool clickAttempted = false;
                int streak = 0;

                bool stoppedOk = UiaCore.WaitUntil(waitSec, 250, delegate() {
                    if (!string.IsNullOrEmpty(expectedAccount))
                    {
                        AccountFolderContext aNow = AccountAndFolders.ResolveAccountAndConnectedFolders();
                        if (aNow.state == AccountStateNames.AmbiguousOrMissing || !AccountAndFolders.MatchesExpectedAccount(expectedAccount, aNow.alias))
                        {
                            accountDrifted = true;
                            return true; // Break out immediately on account drift
                        }
                    }

                    IUIAutomationElement liveDoc;
                    SidebarConvItem liveItem;
                    string liveErr;
                    if (!WindowAndSidebar.RefreshAndVerifyTargetConversationLive(uia, wlr.hwnd, convId, out liveDoc, out liveItem, out liveErr))
                    {
                        streak = 0;
                        lastConvFound = (liveItem != null);
                        lastConvSelected = false;
                        return false;
                    }

                    lastConvFound = true;
                    lastConvSelected = true;
                    lastBadge = liveItem.badge;

                    IUIAutomationElement sb;
                    UiaProbeState sp = WindowAndSidebar.ProbeStopButtonStrict(walker, liveDoc, out sb);
                    if (sp == UiaProbeState.Present)
                    {
                        sawStopButton = true;
                        lastPresent = true;
                        lastUncertain = false;
                        streak = 0;
                        if (!clickAttempted && sb != null)
                        {
                            string clickDiag;
                            UiaCore.InvokeActionButtonOnce(sb, out clickAttempted, out clickDiag);
                        }
                        return false;
                    }
                    if (sp == UiaProbeState.Uncertain)
                    {
                        sawUncertain = true;
                        lastUncertain = true;
                        lastPresent = false;
                        streak = 0;
                        return false;
                    }

                    lastPresent = false;
                    lastUncertain = false;
                    if (!GeminiUISelectors.IsStableStoppedBadge(liveItem.badge))
                    {
                        streak = 0;
                        return false;
                    }
                    // Also check conversation body for pending tool confirmation card / incomplete scan (Medium #8)
                    ToolConfirmInspection stopConfirm = PolicyAndConfirm.InspectOrApproveToolConfirmation(
                        uia, walker, liveDoc, null, "", "", null);
                    if (stopConfirm.scanUncertain)
                    {
                        sawUncertain = true;
                        lastUncertain = true;
                        streak = 0;
                        return false;
                    }
                    if (!string.IsNullOrEmpty(stopConfirm.detectedToolName))
                    {
                        lastBadge = BadgeNames.NeedsAttention;
                        streak = 0;
                        return false;
                    }
                    streak++;
                    return streak >= 2;
                });

                if (accountDrifted)
                {
                    return ErrResult(HelperExitCode.AccountAmbiguous, "Active account drifted during stop.", policy, null);
                }

                string failMsg = stoppedOk
                    ? "stopped_confirmed"
                    : GeminiUISelectors.ClassifyStopFailureMessage(lastConvFound, lastConvSelected, sawUncertain || lastUncertain, sawStopButton, lastBadge);

                JSONResult stopRes = new JSONResult();
                stopRes.ok = stoppedOk;
                stopRes.code = stoppedOk ? 0 : (int)HelperExitCode.SubmissionUnknown;
                stopRes.policy = policy;
                stopRes.message = failMsg;
                if (!stoppedOk) stopRes.error = "Stop not confirmed: " + failMsg;
                stopRes.conv_id = convId;
                stopRes.conv_found = lastConvFound;
                stopRes.conv_selected = lastConvSelected;
                stopRes.badge = lastBadge;
                stopRes.has_stop_button = lastUncertain ? (bool?)null : (bool?)lastPresent;
                stopRes.stop_button_state = lastUncertain ? "uncertain" : (lastPresent ? "present" : "absent");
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
                if (string.IsNullOrEmpty(convId))
                    return ErrResult(HelperExitCode.InvalidArgs, "Invalid --conv-id value.", policy, null);
                string expectedAccount = ParseFlag("--expected-account") ?? "";
                if (!string.IsNullOrEmpty(expectedAccount))
                {
                    AccountFolderContext acctRen = AccountAndFolders.ResolveAccountAndConnectedFolders();
                    if (acctRen.state == AccountStateNames.AmbiguousOrMissing ||
                        !AccountAndFolders.MatchesExpectedAccount(expectedAccount, acctRen.alias))
                    {
                        return ErrResult(HelperExitCode.AccountAmbiguous, "Active account mismatch before rename-slot.", policy, null);
                    }
                }
                string cleanName = WindowAndSidebar.SanitizeSlotTitle(rawName);
                WindowLookupResult wlr = WindowAndSidebar.FindGeminiMainWindow();
                if (wlr.hwnd == IntPtr.Zero) return ErrResult(HelperExitCode.AppUnavailable, wlr.error, policy, null);
                IUIAutomation uia = UiaCore.CreateAutomation();
                bool uipiDenied;
                IUIAutomationElement mainDoc = WindowAndSidebar.GetMainWebDocument(uia, wlr.hwnd, out uipiDenied);
                if (uipiDenied) return ErrResult(HelperExitCode.MissingAccessibility, "UIPI elevation mismatch accessing Gemini.exe.", policy, null);
                if (mainDoc == null) return ErrResult(HelperExitCode.AppUnavailable, "Main RootWebArea not available.", policy, null);
                string warn;
                bool renamed = WindowAndSidebar.RenameConversationExplicit(uia, uia.ControlViewWalker, mainDoc, convId, cleanName, expectedAccount, out warn);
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

                bool mountAuthorized = false;
                for (int i = 0; i < acct.connectedFolders.Count; i++)
                {
                    if (string.Equals(acct.connectedFolders[i], mountCanonical, StringComparison.OrdinalIgnoreCase))
                    {
                        mountAuthorized = true;
                        break;
                    }
                }
                if (!mountAuthorized)
                {
                    return ErrResult(HelperExitCode.UnmountedOrNoSlot, "Mount directory is not authorized in connected_folders.json.", policy, null);
                }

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

                // Snapshot all pre-existing conversation IDs BEFORE clicking New chat (H9)
                List<SidebarConvItem> beforeItems;
                if (!WindowAndSidebar.TryListSidebarConversationsStrict(walker, mainDoc, out beforeItems))
                    return ErrResult(HelperExitCode.SlotUnhealthy, "Could not reliably snapshot existing sidebar conversations before prepare-slot.", policy, null);
                HashSet<string> beforeIds = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                for (int i = 0; i < beforeItems.Count; i++)
                {
                    beforeIds.Add(beforeItems[i].id);
                }
                string preUrlCid = WindowAndSidebar.ReadActiveConversationId(mainDoc);
                if (!string.IsNullOrEmpty(preUrlCid)) beforeIds.Add(preUrlCid);

                bool retryRename = HasFlag("--retry-rename");
                Stopwatch prepSw = Stopwatch.StartNew();
                double totalBudgetSec = retryRename ? 82.0 : 64.0;
                Func<double, double> remPrep = delegate(double cap) {
                    return Math.Max(0.0, Math.Min(cap, totalBudgetSec - prepSw.Elapsed.TotalSeconds));
                };

                IUIAutomationElement newChatDoc;
                if (!WindowAndSidebar.StartNewTaskExplicit(uia, wlr.hwnd, walker, mainDoc, out newChatDoc) || newChatDoc == null)
                    return ErrResult(HelperExitCode.StrictBackgroundBlocked, "Could not start clean new Task mode conversation.", policy, null);
                mainDoc = newChatDoc;

                // Re-verify allowlisted new-chat URL immediately before attaching folder (High #4)
                if (!GeminiUISelectors.IsGeminiNewChatWebUrl(WindowAndSidebar.ReadDocumentUrl(mainDoc)))
                    return ErrResult(HelperExitCode.SlotUnhealthy, "Document URL is not a valid new-chat route before attaching folder.", policy, null);

                string mountBase = Path.GetFileName(mountCanonical);
                bool dupBase = AccountAndFolders.HasDuplicateFolderBasename(mountCanonical, acct.connectedFolders);
                if (!WindowAndSidebar.EnsureFolderAttachedExplicit(walker, mainDoc, mountBase, mountCanonical, dupBase, remPrep(15.0)))
                {
                    return ErrResult(HelperExitCode.UnmountedOrNoSlot,
                        dupBase
                            ? ("Duplicate folder basenames detected for '" + mountBase + "' and exact canonical path '" + mountCanonical + "' could not be uniquely attached.")
                            : ("Could not automatically attach folder '" + mountBase + "' to the new Task conversation. Please attach it manually in Gemini."),
                        policy, null);
                }
                if (remPrep(10.0) <= 0.5)
                {
                    return ErrResult(HelperExitCode.SlotUnhealthy, "Prepare-slot budget exhausted before submitting slot init prompt.", policy, "pre_send_failed");
                }

                string reqName = ParseFlag("--name") ?? ParseFlag("--slot-name") ?? "";
                string progressFile = ParseFlag("--progress-file") ?? "";
                string projName = Path.GetFileName(projCanonical);
                string targetSlotName = WindowAndSidebar.SanitizeSlotTitle(string.IsNullOrEmpty(reqName) ? ("[GA] " + (string.IsNullOrEmpty(projName) ? "project" : projName)) : reqName);
                string initToken = "GA_INIT_" + Guid.NewGuid().ToString("N").Substring(0, 12);
                string initPrompt = string.Format("{0} 专属后台任务槽位初始化 [{1}]（project={2}, mount={3}），请只回复 OK，不要修改任何文件。", targetSlotName, initToken, projCanonical, mountCanonical);

                long logOffsetBefore = GetGeminiLogSize();
                SubmissionResult sub = Submission.SubmitPromptStrict(uia, wlr.hwnd, mainDoc, "", initPrompt, false, expectedAccount, mountCanonical, true, beforeIds);
                if (sub.state != "confirmed")
                    return ErrResult(sub.code, sub.error ?? "Slot init prompt failed.", policy, sub.state);

                // Require a UNIQUELY newly created conversation ID (never a pre-existing historical ID!) that is selected,
                // visible in sidebar, AND renders our unique initToken in the conversation body (H9 / #4, #10).
                // Never record conv_id in progressFile until initToken is verified!
                string newConvId = "";
                List<string> candidateNewIds = new List<string>();
                string lastProgSignature = "";
                double newIdWaitSec = remPrep(12.0);
                bool gotUniqueNewId = UiaCore.WaitUntil(newIdWaitSec, 200, delegate() {
                    bool uipi;
                    IUIAutomationElement liveDoc = WindowAndSidebar.GetMainWebDocument(uia, wlr.hwnd, out uipi);
                    if (uipi || liveDoc == null) return false;

                    List<SidebarConvItem> curList;
                    if (!WindowAndSidebar.TryListSidebarConversationsStrict(walker, liveDoc, out curList)) return false;

                    HashSet<string> newSet = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    for (int i = 0; i < curList.Count; i++)
                    {
                        if (!beforeIds.Contains(curList[i].id))
                        {
                            newSet.Add(curList[i].id);
                        }
                    }
                    string urlCid = WindowAndSidebar.ReadActiveConversationId(liveDoc);
                    if (!string.IsNullOrEmpty(urlCid) && !beforeIds.Contains(urlCid))
                    {
                        newSet.Add(urlCid);
                    }
                    candidateNewIds = new List<string>(newSet);
                    candidateNewIds.Sort(StringComparer.OrdinalIgnoreCase);
                    string curSig = "|" + string.Join(",", candidateNewIds.ToArray());
                    if (curSig != lastProgSignature)
                    {
                        lastProgSignature = curSig;
                        WritePrepareProgressFile(progressFile, "", candidateNewIds);
                    }
                    if (candidateNewIds.Count != 1) return false;
                    if (string.IsNullOrEmpty(urlCid) || !string.Equals(urlCid, candidateNewIds[0], StringComparison.OrdinalIgnoreCase))
                        return false;

                    SidebarConvItem liveItem;
                    string liveErr;
                    if (!WindowAndSidebar.RefreshAndVerifyTargetConversationLive(uia, wlr.hwnd, urlCid, out mainDoc, out liveItem, out liveErr))
                        return false;

                    if (!WindowAndSidebar.MainDocumentContainsText(uia, walker, mainDoc, initToken))
                        return false;

                    newConvId = urlCid;
                    string verifiedSig = newConvId + "|" + newConvId;
                    if (verifiedSig != lastProgSignature)
                    {
                        lastProgSignature = verifiedSig;
                        WritePrepareProgressFile(progressFile, newConvId, new List<string>() { newConvId });
                    }
                    return true;
                });

                if (!gotUniqueNewId || string.IsNullOrEmpty(newConvId))
                {
                    WritePrepareProgressFile(progressFile, "", candidateNewIds);
                    JSONResult ambFail = ErrResult(
                        HelperExitCode.SlotUnhealthy,
                        candidateNewIds.Count > 1
                            ? string.Format("Multiple new conversation IDs ({0}) appeared during prepare-slot; refusing to guess.", candidateNewIds.Count)
                            : "Slot init sent but unique new conversation ID with matching init token was not confirmed in URL, sidebar, and body.",
                        policy,
                        "submission_unknown");
                    // Leave ambFail.conv_id empty when initToken was never verified (Medium #10)
                    if (candidateNewIds.Count > 0) ambFail.candidate_conv_ids = candidateNewIds;
                    return ambFail;
                }

                // Wait for Turn-1 initialization to reach a CONFIRMED idle state within remaining budget (Medium #8, #11).
                bool sawActive = false;
                bool sawLogComplete = false;
                bool accountDrifted = false;
                int idleStreak = 0;
                Stopwatch waitTurnSw = Stopwatch.StartNew();
                double idleWaitSec = remPrep(26.0);
                bool initIdleConfirmed = UiaCore.WaitUntil(idleWaitSec, 300, delegate() {
                    if (!string.IsNullOrEmpty(expectedAccount))
                    {
                        AccountFolderContext aNow = AccountAndFolders.ResolveAccountAndConnectedFolders();
                        if (aNow.state == AccountStateNames.AmbiguousOrMissing || !AccountAndFolders.MatchesExpectedAccount(expectedAccount, aNow.alias))
                        {
                            accountDrifted = true;
                            return true;
                        }
                    }

                    bool logStart;
                    bool logComp;
                    CheckGeminiLogTurnLifecycle(logOffsetBefore, out logStart, out logComp);
                    if (logComp) sawLogComplete = true;

                    IUIAutomationElement liveDoc;
                    SidebarConvItem curItem;
                    string liveErr;
                    if (!WindowAndSidebar.RefreshAndVerifyTargetConversationLive(uia, wlr.hwnd, newConvId, out liveDoc, out curItem, out liveErr))
                    {
                        idleStreak = 0;
                        return false;
                    }
                    mainDoc = liveDoc;

                    IUIAutomationElement dummyStop;
                    UiaProbeState stopProbe = WindowAndSidebar.ProbeStopButtonStrict(walker, liveDoc, out dummyStop);
                    bool badgeActive = curItem.badge == BadgeNames.InProgress;

                    if (stopProbe == UiaProbeState.Present || badgeActive || logStart)
                    {
                        sawActive = true;
                    }
                    if (waitTurnSw.Elapsed.TotalSeconds < 4.0 && !sawActive && !sawLogComplete)
                    {
                        idleStreak = 0;
                        return false;
                    }
                    if (stopProbe != UiaProbeState.Absent || !GeminiUISelectors.IsPreSendIdleBadge(curItem.badge))
                    {
                        idleStreak = 0;
                        return false;
                    }

                    // Ensure no pending tool confirmation card or incomplete scan in conversation body (Medium #8)
                    ToolConfirmInspection idleConfirm = PolicyAndConfirm.InspectOrApproveToolConfirmation(
                        uia, walker, liveDoc, null, "", "", null);
                    if (idleConfirm.scanUncertain || !string.IsNullOrEmpty(idleConfirm.detectedToolName) || !string.IsNullOrEmpty(idleConfirm.error))
                    {
                        idleStreak = 0;
                        return false;
                    }

                    idleStreak++;
                    if (sawLogComplete && idleStreak >= 2) return true;
                    return idleStreak >= 5;
                });

                if (accountDrifted || !initIdleConfirmed)
                {
                    JSONResult idleFail = ErrResult(
                        accountDrifted ? HelperExitCode.AccountAmbiguous : HelperExitCode.SlotUnhealthy,
                        accountDrifted
                            ? "Active account drifted during prepare-slot initialization; quarantining new slot."
                            : "New slot did not reach a confirmed idle state within bounded budget; quarantining new slot instead of marking available.",
                        policy,
                        "submission_unknown");
                    idleFail.conv_id = newConvId;
                    idleFail.candidate_conv_ids = new List<string>() { newConvId };
                    return idleFail;
                }

                // Re-verify post-creation mount binding in connected_folders.json (H10)
                AccountFolderContext acctAfter = AccountAndFolders.ResolveAccountAndConnectedFolders();
                string postMountErr = null;
                if (acctAfter.state == AccountStateNames.AmbiguousOrMissing ||
                    !AccountAndFolders.MatchesExpectedAccount(expectedAccount, acctAfter.alias) ||
                    !WindowAndSidebar.VerifyConversationMountStrict(walker, mainDoc, newConvId, mountCanonical, acctAfter, false, out postMountErr))
                {
                    // Note: byChat may take a moment to flush to disk; wait up to remaining budget (capped at 2.0s) if dupBase requires byChat
                    bool mountFlushed = UiaCore.WaitUntil(remPrep(2.0), 250, delegate() {
                        acctAfter = AccountAndFolders.ResolveAccountAndConnectedFolders();
                        string mErr2;
                        return acctAfter.state != AccountStateNames.AmbiguousOrMissing &&
                               AccountAndFolders.MatchesExpectedAccount(expectedAccount, acctAfter.alias) &&
                               WindowAndSidebar.VerifyConversationMountStrict(walker, mainDoc, newConvId, mountCanonical, acctAfter, false, out mErr2);
                    });
                    if (!mountFlushed)
                    {
                        JSONResult mountFail = ErrResult(
                            HelperExitCode.UnmountedOrNoSlot,
                            postMountErr ?? "Post-creation folder mount verification failed for new slot.",
                            policy,
                            "submission_unknown");
                        mountFail.conv_id = newConvId;
                        mountFail.candidate_conv_ids = new List<string>() { newConvId };
                        return mountFail;
                    }
                }

                // Let Gemini's turn-1 auto-title push settle before renaming (strictly bounded by totalBudgetSec)
                string renameWarn = null;
                bool renamed = false;
                if (remPrep(20.0) >= 10.0)
                {
                    int preRenSleepMs = (int)Math.Min(1200.0, Math.Max(0.0, remPrep(1.2) * 1000.0));
                    if (preRenSleepMs > 0) Thread.Sleep(preRenSleepMs);
                    double renBudget1 = remPrep(16.0);
                    if (renBudget1 >= 4.0)
                    {
                        renamed = WindowAndSidebar.RenameConversationExplicit(
                            uia, walker, mainDoc, newConvId, targetSlotName, expectedAccount, renBudget1, out renameWarn);
                    }
                    else
                    {
                        renameWarn = "skipped_rename_due_to_remaining_budget";
                    }

                    bool titleOverwritten = false;
                    if (renamed)
                    {
                        int settleMs = (int)Math.Min(1000.0, Math.Max(0.0, remPrep(1.0) * 1000.0));
                        if (settleMs > 0) Thread.Sleep(settleMs);
                        SidebarConvItem afterRen = WindowAndSidebar.FindSidebarConversationById(walker, mainDoc, newConvId);
                        titleOverwritten = afterRen == null ||
                            string.IsNullOrEmpty(afterRen.title) ||
                            !string.Equals(GeminiUISelectors.StripSidebarBadgeSuffix(afterRen.title), targetSlotName, StringComparison.Ordinal);
                        if (titleOverwritten)
                        {
                            renamed = false;
                            renameWarn = "auto_title_overwrote_slot_name";
                        }
                    }

                    if ((!renamed && retryRename) || titleOverwritten)
                    {
                        double renBudget2 = remPrep(16.0);
                        if (renBudget2 >= 6.0)
                        {
                            string warn2;
                            renamed = WindowAndSidebar.RenameConversationExplicit(
                                uia, walker, mainDoc, newConvId, targetSlotName, expectedAccount, renBudget2, out warn2);
                            renameWarn = renamed ? null : (warn2 ?? renameWarn);
                        }
                    }
                }
                else
                {
                    renameWarn = "skipped_rename_due_to_remaining_budget";
                }

                SidebarConvItem finalItem = WindowAndSidebar.FindSidebarConversationById(walker, mainDoc, newConvId);
                bool finalTitleConfirmed = renamed &&
                    finalItem != null &&
                    !string.IsNullOrEmpty(finalItem.title) &&
                    string.Equals(GeminiUISelectors.StripSidebarBadgeSuffix(finalItem.title), targetSlotName, StringComparison.Ordinal);
                if (!finalTitleConfirmed && renamed)
                {
                    renamed = false;
                    if (string.IsNullOrEmpty(renameWarn)) renameWarn = "final_sidebar_title_not_confirmed";
                }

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
                pr.display_name = finalTitleConfirmed ? targetSlotName : "";
                pr.renamed = finalTitleConfirmed;
                pr.rename_warning = renameWarn;
                return pr;
            }

            return ErrResult(HelperExitCode.InvalidArgs, "Unknown subcommand: " + cmd, policy, null);
        }
    }
}
