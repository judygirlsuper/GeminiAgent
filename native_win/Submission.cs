using System;
using System.Collections.Generic;
using System.Threading;

namespace GeminiAgentUia
{
    public sealed class SubmissionResult
    {
        public string state; // confirmed | pending_send | submission_unknown | pre_send_failed
        public HelperExitCode code;
        public string error;
        public bool draftProtected;
        public int draftLen;
    }

    public static class Submission
    {
        /// <summary>
        /// Pure value + placeholder evaluation for composer emptiness:
        /// NEVER trusts ql-blank alone without verifying ValuePattern.CurrentValue is empty or equals the placeholder.
        /// </summary>
        public static bool EvaluateEditorEmptyValue(string className, string rawValue, string childPlaceholder, out int draftLen)
        {
            draftLen = 0;
            string trimmedVal = (rawValue ?? "").Trim('\r', '\n', ' ', '\t');
            if (trimmedVal.Length == 0)
            {
                return true;
            }
            bool hasQlBlank = (className ?? "").IndexOf("ql-blank", StringComparison.OrdinalIgnoreCase) >= 0;
            if (hasQlBlank)
            {
                string trimmedPh = (childPlaceholder ?? "").Trim('\r', '\n', ' ', '\t');
                if (trimmedPh.Length > 0 && string.Equals(trimmedVal, trimmedPh, StringComparison.Ordinal))
                {
                    return true;
                }
                for (int i = 0; i < GeminiUISelectors.KnownEmptyComposerPlaceholders.Length; i++)
                {
                    if (string.Equals(trimmedVal, GeminiUISelectors.KnownEmptyComposerPlaceholders[i], StringComparison.OrdinalIgnoreCase))
                    {
                        return true;
                    }
                }
            }
            draftLen = trimmedVal.Length;
            return false;
        }

        private static string ReadEditorChildPlaceholder(IUIAutomationTreeWalker walker, IUIAutomationElement editor)
        {
            if (walker == null || editor == null) return "";
            IUIAutomationElement phNode = UiaCore.FindFirst(walker, editor, 4, delegate(IUIAutomationElement el) {
                if (UiaCore.SafeControlType(el) != UiaCore.CT_Text) return false;
                string role = UiaCore.SafeAriaRole(el);
                string cls = UiaCore.SafeClassName(el);
                return role == "description" ||
                       cls.IndexOf("placeholder", StringComparison.OrdinalIgnoreCase) >= 0;
            });
            if (phNode != null)
            {
                return UiaCore.SafeName(phNode);
            }
            return "";
        }

        public static bool IsEditorEmptyStrict(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement editor,
            out int draftLen,
            out string readErr)
        {
            draftLen = 0;
            readErr = null;
            if (editor == null)
            {
                readErr = "editor_null";
                return false;
            }
            string cls;
            if (!UiaCore.TryClassName(editor, out cls))
            {
                readErr = "editor_class_unreadable";
                return false;
            }
            try
            {
                // Read child placeholder FIRST so vp.CurrentValue is the freshest read with zero intervening tree walks.
                string ph = ReadEditorChildPlaceholder(walker, editor);
                IUIAutomationValuePattern vp = editor.GetCurrentPattern(UiaCore.UIA_ValuePatternId) as IUIAutomationValuePattern;
                if (vp == null)
                {
                    readErr = "value_pattern_missing";
                    return false;
                }
                string val = vp.CurrentValue ?? "";
                return EvaluateEditorEmptyValue(cls, val, ph, out draftLen);
            }
            catch (Exception ex)
            {
                readErr = ex.Message;
                return false;
            }
        }

        public static bool PromptReadbackMatches(string expected, string actual)
        {
            string e = (expected ?? "").Trim('\r', '\n', ' ', '\t');
            string a = (actual ?? "").Trim('\r', '\n', ' ', '\t');
            return e.Length > 0 && string.Equals(e, a, StringComparison.Ordinal);
        }

        public static bool CanRollbackDraftSnapshot(string currentRawValue, string writtenRawSnapshot)
        {
            if (string.IsNullOrEmpty(writtenRawSnapshot)) return false;
            return string.Equals(currentRawValue ?? "", writtenRawSnapshot, StringComparison.Ordinal);
        }

        /// <summary>
        /// Single-shot pure-UIA composer write: calls SetValue(text) AT MOST ONCE (never performs a second
        /// select-all overwrite that could clobber concurrent user edits) and captures the exact untrimmed
        /// readback snapshot for draft-safe rollback verification.
        /// </summary>
        public static bool WriteEditorSingleShot(
            IUIAutomationElement editor,
            string text,
            out string writtenRawSnapshot,
            out string err)
        {
            writtenRawSnapshot = null;
            err = null;
            if (editor == null)
            {
                err = "editor_null";
                return false;
            }
            try
            {
                IUIAutomationValuePattern vp = editor.GetCurrentPattern(UiaCore.UIA_ValuePatternId) as IUIAutomationValuePattern;
                if (vp == null)
                {
                    err = "value_pattern_unavailable";
                    return false;
                }
                vp.SetValue(text);

                string lastRaw = "";
                string capturedSnap = null;
                bool matched = UiaCore.WaitUntil(0.75, 90, delegate() {
                    try
                    {
                        lastRaw = vp.CurrentValue ?? "";
                    }
                    catch
                    {
                        lastRaw = "";
                        return false;
                    }
                    if (PromptReadbackMatches(text, lastRaw))
                    {
                        capturedSnap = lastRaw;
                        return true;
                    }
                    return false;
                });
                if (matched)
                {
                    writtenRawSnapshot = capturedSnap;
                    return true;
                }

                // Only record snapshot for rollback if current content equals what we attempted to set
                if (PromptReadbackMatches(text, lastRaw))
                {
                    writtenRawSnapshot = lastRaw;
                    return true;
                }
                err = string.Format("readback_mismatch (actual_len={0}, expected_len={1})", lastRaw.Length, (text ?? "").Length);
                return false;
            }
            catch (Exception ex)
            {
                err = ex.Message;
                return false;
            }
        }

        /// <summary>
        /// Zero-gap verified empty check + single-shot SetValue on the EXACT same ValuePattern instance:
        /// completes class + placeholder reads FIRST, then reads vp.CurrentValue and immediately writes vp.SetValue(text)
        /// with zero intervening UIA tree walks so concurrent user typing cannot be overwritten in a check-then-write gap.
        /// </summary>
        public static bool WriteEditorFromVerifiedEmptyStrict(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement editor,
            string text,
            out bool draftProtected,
            out int draftLen,
            out string writtenRawSnapshot,
            out string err)
        {
            draftProtected = false;
            draftLen = 0;
            writtenRawSnapshot = null;
            err = null;
            if (editor == null)
            {
                draftProtected = true;
                err = "editor_null";
                return false;
            }
            string cls;
            if (!UiaCore.TryClassName(editor, out cls))
            {
                draftProtected = true;
                err = "editor_class_unreadable";
                return false;
            }
            string ph = ReadEditorChildPlaceholder(walker, editor);
            try
            {
                IUIAutomationValuePattern vp = editor.GetCurrentPattern(UiaCore.UIA_ValuePatternId) as IUIAutomationValuePattern;
                if (vp == null)
                {
                    draftProtected = true;
                    err = "value_pattern_unavailable";
                    return false;
                }
                string curVal = vp.CurrentValue ?? "";
                if (!EvaluateEditorEmptyValue(cls, curVal, ph, out draftLen))
                {
                    draftProtected = true;
                    return false;
                }
                vp.SetValue(text);

                string lastRaw = "";
                string capturedSnap = null;
                bool matched = UiaCore.WaitUntil(0.75, 90, delegate() {
                    try
                    {
                        lastRaw = vp.CurrentValue ?? "";
                    }
                    catch
                    {
                        lastRaw = "";
                        return false;
                    }
                    if (PromptReadbackMatches(text, lastRaw))
                    {
                        capturedSnap = lastRaw;
                        return true;
                    }
                    return false;
                });
                if (matched)
                {
                    writtenRawSnapshot = capturedSnap;
                    return true;
                }
                if (PromptReadbackMatches(text, lastRaw))
                {
                    writtenRawSnapshot = lastRaw;
                    return true;
                }
                err = string.Format("readback_mismatch (actual_len={0}, expected_len={1})", lastRaw.Length, (text ?? "").Length);
                return false;
            }
            catch (Exception ex)
            {
                err = ex.Message;
                return false;
            }
        }

        private static bool VerifyNewTaskPostSendLive(
            IUIAutomation uia,
            IntPtr hwnd,
            string expectedAccount,
            HashSet<string> forbiddenExistingConvIds,
            out IUIAutomationElement liveDoc,
            out bool accountDrift,
            out bool historicalDrift)
        {
            liveDoc = null;
            accountDrift = false;
            historicalDrift = false;
            if (!string.IsNullOrEmpty(expectedAccount))
            {
                AccountFolderContext aNow = AccountAndFolders.ResolveAccountAndConnectedFolders();
                if (aNow.state == AccountStateNames.AmbiguousOrMissing ||
                    !AccountAndFolders.MatchesExpectedAccount(expectedAccount, aNow.alias))
                {
                    accountDrift = true;
                    return false;
                }
            }
            WindowLookupResult wlr = WindowAndSidebar.FindGeminiMainWindow();
            if (wlr.hwnd == IntPtr.Zero || wlr.hwnd != hwnd) return false;
            bool uipi;
            IUIAutomationElement doc = WindowAndSidebar.GetMainWebDocument(uia, hwnd, out uipi);
            if (uipi || doc == null) return false;
            string url = WindowAndSidebar.ReadDocumentUrl(doc);
            string urlCid = GeminiUISelectors.ExtractConversationIdFromUrl(url);
            if (!string.IsNullOrEmpty(urlCid))
            {
                if (forbiddenExistingConvIds != null && forbiddenExistingConvIds.Contains(urlCid))
                {
                    historicalDrift = true;
                    return false;
                }
                liveDoc = doc;
                return true;
            }
            if (GeminiUISelectors.IsGeminiNewChatWebUrl(url))
            {
                liveDoc = doc;
                return true;
            }
            return false;
        }

        /// <summary>
        /// Dedicated writer for a verified Rename modal's single-line input box (never used on main composer).
        /// </summary>
        public static bool WriteModalInputExact(IUIAutomationElement edit, string text, out string err)
        {
            string snap;
            return WriteEditorSingleShot(edit, text, out snap, out err);
        }

        /// <summary>
        /// Draft-safe rollback (1:1 port of Submission.swift:80-110):
        /// Clears the composer ONLY if active account, window handle, target conversation URL/selection,
        /// editor element identity, and exact untrimmed raw text snapshot all still match what we wrote.
        /// If the user edited the composer or switched conversations, leaves the draft untouched and returns false.
        /// </summary>
        public static bool TryRollbackOwnDraftStrict(
            IUIAutomation uia,
            IntPtr expectedHwnd,
            string convId,
            bool allowEmptyConvIdNewTask,
            string expectedAccount,
            IUIAutomationElement originalEditor,
            string writtenRawSnapshot)
        {
            if (uia == null || originalEditor == null || string.IsNullOrEmpty(writtenRawSnapshot))
            {
                return false;
            }
            try
            {
                if (!string.IsNullOrEmpty(expectedAccount))
                {
                    AccountFolderContext acctNow = AccountAndFolders.ResolveAccountAndConnectedFolders();
                    if (acctNow.state == AccountStateNames.AmbiguousOrMissing ||
                        !AccountAndFolders.MatchesExpectedAccount(expectedAccount, acctNow.alias))
                    {
                        return false;
                    }
                }

                WindowLookupResult wlr = WindowAndSidebar.FindGeminiMainWindow();
                if (wlr.hwnd == IntPtr.Zero || wlr.hwnd != expectedHwnd)
                {
                    return false;
                }

                IUIAutomationElement liveDoc = null;
                if (!string.IsNullOrEmpty(convId))
                {
                    SidebarConvItem liveItem;
                    string liveErr;
                    if (!WindowAndSidebar.RefreshAndVerifyTargetConversationLive(
                        uia, expectedHwnd, convId, out liveDoc, out liveItem, out liveErr))
                    {
                        return false;
                    }
                }
                else if (allowEmptyConvIdNewTask)
                {
                    bool uipi;
                    liveDoc = WindowAndSidebar.GetMainWebDocument(uia, expectedHwnd, out uipi);
                    if (uipi || liveDoc == null || !GeminiUISelectors.IsGeminiNewChatWebUrl(WindowAndSidebar.ReadDocumentUrl(liveDoc)))
                    {
                        return false;
                    }
                }
                else
                {
                    return false;
                }

                IUIAutomationTreeWalker walker = uia.ControlViewWalker;
                IUIAutomationElement edNow = WindowAndSidebar.FindComposerEditor(walker, liveDoc);
                if (edNow == null || !UiaCore.SameElement(uia, edNow, originalEditor))
                {
                    return false;
                }

                IUIAutomationValuePattern vp = edNow.GetCurrentPattern(UiaCore.UIA_ValuePatternId) as IUIAutomationValuePattern;
                if (vp == null) return false;
                string curVal = vp.CurrentValue ?? "";
                if (!CanRollbackDraftSnapshot(curVal, writtenRawSnapshot))
                {
                    return false;
                }

                vp.SetValue("");
                Thread.Sleep(180);
                int dummyLen;
                string dummyErr;
                return IsEditorEmptyStrict(walker, edNow, out dummyLen, out dummyErr);
            }
            catch
            {
                return false;
            }
        }

        public static SubmissionResult SubmitPromptStrict(
            IUIAutomation uia,
            IntPtr hwnd,
            IUIAutomationElement mainDoc,
            string convId,
            string prompt,
            bool skipPostWait,
            string expectedAccount,
            string mountCanonical,
            bool allowEmptyConvIdNewTask,
            HashSet<string> forbiddenExistingConvIds)
        {
            SubmissionResult fail = new SubmissionResult();
            IUIAutomationTreeWalker walker = uia.ControlViewWalker;
            IntPtr fgBefore = NativeWin32.GetForegroundWindow();

            try
            {
                IUIAutomationElement liveDoc = mainDoc;
                SidebarConvItem liveItem = null;
                if (!string.IsNullOrEmpty(convId))
                {
                    string selErr;
                    if (!WindowAndSidebar.RefreshAndVerifyTargetConversationLive(
                        uia, hwnd, convId, out liveDoc, out liveItem, out selErr))
                    {
                        fail.state = "pre_send_failed";
                        fail.code = HelperExitCode.SlotUnhealthy;
                        fail.error = selErr ?? "Target conversation is not active before writing prompt.";
                        return fail;
                    }
                    if (!GeminiUISelectors.IsPreSendIdleBadge(liveItem.badge))
                    {
                        fail.state = "pre_send_failed";
                        fail.code = liveItem.badge == BadgeNames.NeedsAttention ? HelperExitCode.WaitingApproval : HelperExitCode.SlotUnhealthy;
                        fail.error = "Conversation has non-idle sidebar badge before writing prompt: " + liveItem.badge;
                        return fail;
                    }
                }
                else if (allowEmptyConvIdNewTask)
                {
                    if (!GeminiUISelectors.IsGeminiNewChatWebUrl(WindowAndSidebar.ReadDocumentUrl(liveDoc)))
                    {
                        fail.state = "pre_send_failed";
                        fail.code = HelperExitCode.SlotUnhealthy;
                        fail.error = "New Task slot does not have a clean new-chat URL before writing prompt.";
                        return fail;
                    }
                }
                else
                {
                    fail.state = "pre_send_failed";
                    fail.code = HelperExitCode.InvalidArgs;
                    fail.error = "Missing conversation ID for prompt submission.";
                    return fail;
                }

                IUIAutomationElement editor = WindowAndSidebar.FindComposerEditor(walker, liveDoc);
                if (editor == null)
                {
                    fail.state = "pre_send_failed";
                    fail.code = HelperExitCode.SendFailed;
                    fail.error = "Gemini composer editor (ql-editor) not found.";
                    return fail;
                }
                if (!UiaCore.SafeIsEnabled(editor))
                {
                    fail.state = "pre_send_failed";
                    fail.code = HelperExitCode.SendFailed;
                    fail.error = "Gemini composer editor is disabled.";
                    return fail;
                }

                // 1. Account & live mount verification BEFORE final atomic draft check + single-shot write
                AccountFolderContext acctNow = AccountAndFolders.ResolveAccountAndConnectedFolders();
                if (acctNow.state == AccountStateNames.AmbiguousOrMissing ||
                    (!string.IsNullOrEmpty(expectedAccount) && !AccountAndFolders.MatchesExpectedAccount(expectedAccount, acctNow.alias)))
                {
                    fail.state = "pre_send_failed";
                    fail.code = HelperExitCode.AccountAmbiguous;
                    fail.error = "Active account drifted or became ambiguous immediately before writing prompt.";
                    return fail;
                }
                if (!string.IsNullOrEmpty(mountCanonical))
                {
                    string mountErr;
                    if (!WindowAndSidebar.VerifyConversationMountStrict(
                        walker, liveDoc, convId, mountCanonical, acctNow, allowEmptyConvIdNewTask, out mountErr))
                    {
                        fail.state = "pre_send_failed";
                        fail.code = HelperExitCode.UnmountedOrNoSlot;
                        fail.error = mountErr ?? "Conversation mount verification failed before writing prompt.";
                        return fail;
                    }
                }

                // 2. Final tight pre-write guard (mirrors Submission.swift:171-216):
                //    Re-verify account, window handle, target conversation URL/selection, editor identity,
                //    and live empty-draft state IMMEDIATELY before SetValue(text) with zero intervening I/O.
                if (!string.IsNullOrEmpty(expectedAccount))
                {
                    AccountFolderContext acctTight = AccountAndFolders.ResolveAccountAndConnectedFolders();
                    if (acctTight.state == AccountStateNames.AmbiguousOrMissing ||
                        !AccountAndFolders.MatchesExpectedAccount(expectedAccount, acctTight.alias))
                    {
                        fail.state = "pre_send_failed";
                        fail.code = HelperExitCode.AccountAmbiguous;
                        fail.error = "Active account changed immediately before writing prompt.";
                        return fail;
                    }
                }
                if (!string.IsNullOrEmpty(convId))
                {
                    string tightSelErr;
                    if (!WindowAndSidebar.RefreshAndVerifyTargetConversationLive(
                        uia, hwnd, convId, out liveDoc, out liveItem, out tightSelErr))
                    {
                        fail.state = "pre_send_failed";
                        fail.code = HelperExitCode.SlotUnhealthy;
                        fail.error = tightSelErr ?? "Target conversation lost live selection immediately before writing prompt.";
                        return fail;
                    }
                    if (!GeminiUISelectors.IsPreSendIdleBadge(liveItem.badge))
                    {
                        fail.state = "pre_send_failed";
                        fail.code = liveItem.badge == BadgeNames.NeedsAttention ? HelperExitCode.WaitingApproval : HelperExitCode.SlotUnhealthy;
                        fail.error = "Conversation entered non-idle badge immediately before writing prompt: " + liveItem.badge;
                        return fail;
                    }
                }
                else if (allowEmptyConvIdNewTask)
                {
                    WindowLookupResult tightWlr = WindowAndSidebar.FindGeminiMainWindow();
                    if (tightWlr.hwnd == IntPtr.Zero || tightWlr.hwnd != hwnd)
                    {
                        fail.state = "pre_send_failed";
                        fail.code = HelperExitCode.AppUnavailable;
                        fail.error = "Gemini main window changed immediately before writing new-task prompt.";
                        return fail;
                    }
                    bool tightUipi;
                    liveDoc = WindowAndSidebar.GetMainWebDocument(uia, hwnd, out tightUipi);
                    if (tightUipi || liveDoc == null || !GeminiUISelectors.IsGeminiNewChatWebUrl(WindowAndSidebar.ReadDocumentUrl(liveDoc)))
                    {
                        fail.state = "pre_send_failed";
                        fail.code = HelperExitCode.SlotUnhealthy;
                        fail.error = "New Task document URL drifted immediately before writing prompt.";
                        return fail;
                    }
                }

                IUIAutomationElement liveEditorWrite = WindowAndSidebar.FindComposerEditor(walker, liveDoc);
                if (liveEditorWrite == null || !UiaCore.SameElement(uia, liveEditorWrite, editor) || !UiaCore.SafeIsEnabled(liveEditorWrite))
                {
                    fail.state = "pre_send_failed";
                    fail.code = HelperExitCode.SendFailed;
                    fail.error = "Composer editor element changed or became disabled immediately before writing prompt.";
                    return fail;
                }
                editor = liveEditorWrite;

                // 3. Zero-gap verified-empty check + single-shot pure-UIA write on the same ValuePattern instance
                bool draftProt;
                int draftLen;
                string writtenRawSnapshot;
                string writeErr;
                if (!WriteEditorFromVerifiedEmptyStrict(walker, editor, prompt, out draftProt, out draftLen, out writtenRawSnapshot, out writeErr))
                {
                    if (draftProt)
                    {
                        fail.state = "pre_send_failed";
                        fail.draftProtected = true;
                        fail.draftLen = draftLen;
                        if (!string.IsNullOrEmpty(writeErr))
                        {
                            fail.code = HelperExitCode.SendFailed;
                            fail.error = "Unable to read composer draft state: " + writeErr;
                        }
                        else
                        {
                            fail.code = HelperExitCode.StrictBackgroundBlocked;
                            fail.error = string.Format("Composer contains an unsent draft ({0} chars); refusing to overwrite user input.", draftLen);
                        }
                        return fail;
                    }
                    bool rolled = TryRollbackOwnDraftStrict(
                        uia, hwnd, convId, allowEmptyConvIdNewTask, expectedAccount, editor, writtenRawSnapshot);
                    fail.state = rolled ? "pre_send_failed" : "submission_unknown";
                    fail.code = rolled ? HelperExitCode.SendFailed : HelperExitCode.SubmissionUnknown;
                    fail.error = "Pure-UIA prompt write verification failed: " + writeErr;
                    return fail;
                }

                // 4. Wait for Send message button inside composer container to become enabled
                IUIAutomationElement sendBtn = null;
                bool hasSend = UiaCore.WaitUntil(3.5, 80, delegate() {
                    IUIAutomationElement sb = WindowAndSidebar.FindSendButton(walker, liveDoc);
                    if (sb != null && UiaCore.SafeIsEnabled(sb))
                    {
                        sendBtn = sb;
                        return true;
                    }
                    return false;
                });
                if (!hasSend || sendBtn == null)
                {
                    bool rolled = TryRollbackOwnDraftStrict(
                        uia, hwnd, convId, allowEmptyConvIdNewTask, expectedAccount, editor, writtenRawSnapshot);
                    fail.state = rolled ? "pre_send_failed" : "submission_unknown";
                    fail.code = rolled ? HelperExitCode.SendFailed : HelperExitCode.SubmissionUnknown;
                    fail.error = rolled
                        ? "Send message button did not enable; safely rolled back own prompt draft."
                        : "Send message button did not enable and draft changed or could not be safely rolled back; slot quarantined.";
                    return fail;
                }

                // 5. Final pre-click invariants: live account, live conversation URL/badge, live mount, stop button absent, and exact untrimmed draft snapshot
                AccountFolderContext acctPre = AccountAndFolders.ResolveAccountAndConnectedFolders();
                if (acctPre.state == AccountStateNames.AmbiguousOrMissing ||
                    (!string.IsNullOrEmpty(expectedAccount) && !AccountAndFolders.MatchesExpectedAccount(expectedAccount, acctPre.alias)))
                {
                    fail.state = "submission_unknown";
                    fail.code = HelperExitCode.AccountAmbiguous;
                    fail.error = "Active account drifted before pressing Send message; leaving draft untouched and quarantining slot.";
                    return fail;
                }
                if (!string.IsNullOrEmpty(convId))
                {
                    string preSelErr;
                    if (!WindowAndSidebar.RefreshAndVerifyTargetConversationLive(
                        uia, hwnd, convId, out liveDoc, out liveItem, out preSelErr))
                    {
                        fail.state = "submission_unknown";
                        fail.code = HelperExitCode.SubmissionUnknown;
                        fail.error = "Target conversation lost active URL/selection before pressing Send message (" + (preSelErr ?? "unknown") + "); slot quarantined.";
                        return fail;
                    }
                    if (!GeminiUISelectors.IsPreSendIdleBadge(liveItem.badge))
                    {
                        bool rolled = TryRollbackOwnDraftStrict(
                            uia, hwnd, convId, allowEmptyConvIdNewTask, expectedAccount, editor, writtenRawSnapshot);
                        fail.state = rolled ? "pre_send_failed" : "submission_unknown";
                        fail.code = HelperExitCode.SlotUnhealthy;
                        fail.error = "Conversation entered non-idle badge (" + liveItem.badge + ") before pressing Send message.";
                        return fail;
                    }
                }
                else if (allowEmptyConvIdNewTask)
                {
                    bool uipi;
                    liveDoc = WindowAndSidebar.GetMainWebDocument(uia, hwnd, out uipi);
                    if (uipi || liveDoc == null || !GeminiUISelectors.IsGeminiNewChatWebUrl(WindowAndSidebar.ReadDocumentUrl(liveDoc)))
                    {
                        fail.state = "submission_unknown";
                        fail.code = HelperExitCode.SubmissionUnknown;
                        fail.error = "New Task document URL drifted before pressing Send message; refusing to send.";
                        return fail;
                    }
                }

                if (!string.IsNullOrEmpty(mountCanonical))
                {
                    string preMountErr;
                    if (!WindowAndSidebar.VerifyConversationMountStrict(
                        walker, liveDoc, convId, mountCanonical, acctPre, allowEmptyConvIdNewTask, out preMountErr))
                    {
                        bool rolled = TryRollbackOwnDraftStrict(
                            uia, hwnd, convId, allowEmptyConvIdNewTask, expectedAccount, editor, writtenRawSnapshot);
                        fail.state = rolled ? "pre_send_failed" : "submission_unknown";
                        fail.code = HelperExitCode.UnmountedOrNoSlot;
                        fail.error = preMountErr ?? "Mount changed before pressing Send message.";
                        return fail;
                    }
                }

                IUIAutomationElement preStopEl;
                UiaProbeState preStopState = WindowAndSidebar.ProbeStopButtonStrict(walker, liveDoc, out preStopEl);
                if (preStopState != UiaProbeState.Absent)
                {
                    bool rolled = TryRollbackOwnDraftStrict(
                        uia, hwnd, convId, allowEmptyConvIdNewTask, expectedAccount, editor, writtenRawSnapshot);
                    fail.state = rolled ? "pre_send_failed" : "submission_unknown";
                    fail.code = HelperExitCode.SlotUnhealthy;
                    fail.error = preStopState == UiaProbeState.Present
                        ? "Stop button appeared before pressing Send message; refusing to send."
                        : "Stop button absence could not be verified (UIA uncertain) before pressing Send message; refusing to send.";
                    return fail;
                }

                // Locate editor and Send button BEFORE the final tight account + URL + draft snapshot guard
                IUIAutomationElement liveEditorPre = WindowAndSidebar.FindComposerEditor(walker, liveDoc);
                if (liveEditorPre == null || !UiaCore.SameElement(uia, liveEditorPre, editor))
                {
                    fail.state = "submission_unknown";
                    fail.code = HelperExitCode.SubmissionUnknown;
                    fail.error = "Composer editor element changed before pressing Send message; refusing to send.";
                    return fail;
                }
                sendBtn = WindowAndSidebar.FindSendButton(walker, liveDoc);
                if (sendBtn == null || !UiaCore.SafeIsEnabled(sendBtn))
                {
                    bool rolled = TryRollbackOwnDraftStrict(
                        uia, hwnd, convId, allowEmptyConvIdNewTask, expectedAccount, editor, writtenRawSnapshot);
                    fail.state = rolled ? "pre_send_failed" : "submission_unknown";
                    fail.code = rolled ? HelperExitCode.SendFailed : HelperExitCode.SubmissionUnknown;
                    fail.error = "Send message button became unavailable immediately before click.";
                    return fail;
                }

                // Tight final check with ZERO intervening UIA tree searches between vpPre.CurrentValue and InvokeActionButtonOnce
                IUIAutomationValuePattern vpPre = null;
                try { vpPre = liveEditorPre.GetCurrentPattern(UiaCore.UIA_ValuePatternId) as IUIAutomationValuePattern; } catch { vpPre = null; }
                if (vpPre == null)
                {
                    fail.state = "submission_unknown";
                    fail.code = HelperExitCode.SubmissionUnknown;
                    fail.error = "Composer ValuePattern unavailable immediately before click.";
                    return fail;
                }
                if (!string.IsNullOrEmpty(expectedAccount))
                {
                    AccountFolderContext acctFinal = AccountAndFolders.ResolveAccountAndConnectedFolders();
                    if (acctFinal.state == AccountStateNames.AmbiguousOrMissing ||
                        !AccountAndFolders.MatchesExpectedAccount(expectedAccount, acctFinal.alias))
                    {
                        fail.state = "submission_unknown";
                        fail.code = HelperExitCode.AccountAmbiguous;
                        fail.error = "Active account drifted immediately before clicking Send message; refusing to send.";
                        return fail;
                    }
                }
                string finalPreUrl = WindowAndSidebar.ReadDocumentUrl(liveDoc);
                if (!string.IsNullOrEmpty(convId))
                {
                    string fCid = GeminiUISelectors.ExtractConversationIdFromUrl(finalPreUrl);
                    if (!string.Equals(fCid, GeminiUISelectors.NormalizeConversationId(convId), StringComparison.OrdinalIgnoreCase))
                    {
                        fail.state = "submission_unknown";
                        fail.code = HelperExitCode.SubmissionUnknown;
                        fail.error = "Active URL drifted immediately before clicking Send message; refusing to send.";
                        return fail;
                    }
                }
                else if (allowEmptyConvIdNewTask && !GeminiUISelectors.IsGeminiNewChatWebUrl(finalPreUrl))
                {
                    fail.state = "submission_unknown";
                    fail.code = HelperExitCode.SubmissionUnknown;
                    fail.error = "New Task URL drifted immediately before clicking Send message; refusing to send.";
                    return fail;
                }
                bool sendStillEnabled;
                if (!UiaCore.TryIsEnabled(sendBtn, out sendStillEnabled) || !sendStillEnabled)
                {
                    bool rolled = TryRollbackOwnDraftStrict(
                        uia, hwnd, convId, allowEmptyConvIdNewTask, expectedAccount, editor, writtenRawSnapshot);
                    fail.state = rolled ? "pre_send_failed" : "submission_unknown";
                    fail.code = rolled ? HelperExitCode.SendFailed : HelperExitCode.SubmissionUnknown;
                    fail.error = "Send message button became disabled immediately before click.";
                    return fail;
                }
                string prePressRaw = "";
                try { prePressRaw = vpPre.CurrentValue ?? ""; } catch { prePressRaw = ""; }
                if (!CanRollbackDraftSnapshot(prePressRaw, writtenRawSnapshot))
                {
                    fail.state = "submission_unknown";
                    fail.code = HelperExitCode.SubmissionUnknown;
                    fail.error = "Composer text was modified concurrently before pressing Send message; preserving user input and refusing to send.";
                    return fail;
                }

                // 6. Invoke Send message STRICTLY ONCE (no multi-pattern fallthrough on COMException!)
                bool clickAttempted;
                string clickDiag;
                bool invoked = UiaCore.InvokeActionButtonOnce(sendBtn, out clickAttempted, out clickDiag);
                if (!invoked && !clickAttempted)
                {
                    bool rolled = TryRollbackOwnDraftStrict(
                        uia, hwnd, convId, allowEmptyConvIdNewTask, expectedAccount, editor, writtenRawSnapshot);
                    fail.state = rolled ? "pre_send_failed" : "submission_unknown";
                    fail.code = rolled ? HelperExitCode.SendFailed : HelperExitCode.SubmissionUnknown;
                    fail.error = "Send message button had no invokable UIA action pattern (" + (clickDiag ?? "none") + ").";
                    return fail;
                }

                double waitSec = skipPostWait ? 0.8 : 4.0;
                bool sawPendingSend = false;
                bool sawFailedBadge = false;
                bool sawAccountDrift = false;
                bool sawHistoricalDrift = false;
                bool confirmed = UiaCore.WaitUntil(waitSec, 120, delegate() {
                    if (!string.IsNullOrEmpty(expectedAccount))
                    {
                        AccountFolderContext postAcct = AccountAndFolders.ResolveAccountAndConnectedFolders();
                        if (postAcct.state == AccountStateNames.AmbiguousOrMissing ||
                            !AccountAndFolders.MatchesExpectedAccount(expectedAccount, postAcct.alias))
                        {
                            sawAccountDrift = true;
                            return true;
                        }
                    }

                    if (!string.IsNullOrEmpty(convId))
                    {
                        IUIAutomationElement postLiveDoc;
                        SidebarConvItem postItem;
                        string postLiveErr;
                        bool stillSelected = WindowAndSidebar.RefreshAndVerifyTargetConversationLive(
                            uia, hwnd, convId, out postLiveDoc, out postItem, out postLiveErr);
                        if (postItem != null)
                        {
                            if (postItem.badge == BadgeNames.PendingSend)
                            {
                                sawPendingSend = true;
                                return true;
                            }
                            if (postItem.badge == BadgeNames.Failed)
                            {
                                sawFailedBadge = true;
                                return true;
                            }
                        }
                        if (!stillSelected || postLiveDoc == null || postItem == null || postItem.badge == BadgeNames.Unknown)
                        {
                            // Target conversation is not currently selected in the active web document:
                            // NEVER use another conversation's Stop button or empty composer to confirm submission!
                            return false;
                        }

                        liveDoc = postLiveDoc;
                        bool bodySignal = false;
                        IUIAutomationElement postStopEl;
                        if (WindowAndSidebar.ProbeStopButtonStrict(walker, postLiveDoc, out postStopEl) == UiaProbeState.Present)
                        {
                            bodySignal = true;
                        }
                        else
                        {
                            IUIAutomationElement edNow = WindowAndSidebar.FindComposerEditor(walker, postLiveDoc);
                            if (edNow != null)
                            {
                                int dLen;
                                string rErr;
                                if (IsEditorEmptyStrict(walker, edNow, out dLen, out rErr))
                                {
                                    bodySignal = true;
                                }
                            }
                        }
                        if (!bodySignal) return false;

                        // Re-confirm live conversation URL/selection AFTER reading body signal to defeat mid-read tab switch
                        IUIAutomationElement postCheckDoc;
                        SidebarConvItem postCheckItem;
                        string postCheckErr;
                        if (!WindowAndSidebar.RefreshAndVerifyTargetConversationLive(
                            uia, hwnd, convId, out postCheckDoc, out postCheckItem, out postCheckErr))
                        {
                            return false;
                        }
                        if (postCheckItem != null)
                        {
                            if (postCheckItem.badge == BadgeNames.PendingSend)
                            {
                                sawPendingSend = true;
                                return true;
                            }
                            if (postCheckItem.badge == BadgeNames.Failed)
                            {
                                sawFailedBadge = true;
                                return true;
                            }
                            if (postCheckItem.badge == BadgeNames.Unknown) return false;
                        }
                        return true;
                    }

                    if (allowEmptyConvIdNewTask)
                    {
                        IUIAutomationElement postLiveDoc;
                        bool aDrift;
                        bool hDrift;
                        if (!VerifyNewTaskPostSendLive(uia, hwnd, expectedAccount, forbiddenExistingConvIds, out postLiveDoc, out aDrift, out hDrift))
                        {
                            if (aDrift) { sawAccountDrift = true; return true; }
                            if (hDrift) { sawHistoricalDrift = true; return true; }
                            return false;
                        }

                        liveDoc = postLiveDoc;
                        bool newBodySignal = false;
                        IUIAutomationElement postStopEl;
                        if (WindowAndSidebar.ProbeStopButtonStrict(walker, postLiveDoc, out postStopEl) == UiaProbeState.Present)
                        {
                            newBodySignal = true;
                        }
                        else
                        {
                            IUIAutomationElement edNow = WindowAndSidebar.FindComposerEditor(walker, postLiveDoc);
                            if (edNow != null)
                            {
                                int dLen;
                                string rErr;
                                if (IsEditorEmptyStrict(walker, edNow, out dLen, out rErr))
                                {
                                    newBodySignal = true;
                                }
                            }
                        }
                        if (!newBodySignal) return false;

                        IUIAutomationElement afterLiveDoc;
                        bool aDrift2;
                        bool hDrift2;
                        if (!VerifyNewTaskPostSendLive(uia, hwnd, expectedAccount, forbiddenExistingConvIds, out afterLiveDoc, out aDrift2, out hDrift2))
                        {
                            if (aDrift2) { sawAccountDrift = true; return true; }
                            if (hDrift2) { sawHistoricalDrift = true; return true; }
                            return false;
                        }
                        return true;
                    }

                    return false;
                });

                // Final authoritative post-send verification: any missing live evidence downgrades confirmed -> false (submission_unknown)!
                if (!string.IsNullOrEmpty(convId) && !sawAccountDrift)
                {
                    if (!string.IsNullOrEmpty(expectedAccount))
                    {
                        AccountFolderContext finalAcct = AccountAndFolders.ResolveAccountAndConnectedFolders();
                        if (finalAcct.state == AccountStateNames.AmbiguousOrMissing ||
                            !AccountAndFolders.MatchesExpectedAccount(expectedAccount, finalAcct.alias))
                        {
                            sawAccountDrift = true;
                            confirmed = false;
                        }
                    }
                    if (!sawAccountDrift)
                    {
                        IUIAutomationElement finalLiveDoc;
                        SidebarConvItem finalPostItem;
                        string finalErr;
                        bool finalSelected = WindowAndSidebar.RefreshAndVerifyTargetConversationLive(
                            uia, hwnd, convId, out finalLiveDoc, out finalPostItem, out finalErr);
                        if (finalPostItem != null)
                        {
                            if (finalPostItem.badge == BadgeNames.PendingSend) sawPendingSend = true;
                            if (finalPostItem.badge == BadgeNames.Failed) sawFailedBadge = true;
                        }
                        if (confirmed && (!finalSelected || finalPostItem == null || finalPostItem.badge == BadgeNames.Unknown))
                        {
                            confirmed = false;
                        }
                    }
                }
                else if (allowEmptyConvIdNewTask && confirmed && !sawAccountDrift && !sawHistoricalDrift)
                {
                    IUIAutomationElement finalNewDoc;
                    bool faDrift;
                    bool fhDrift;
                    if (!VerifyNewTaskPostSendLive(uia, hwnd, expectedAccount, forbiddenExistingConvIds, out finalNewDoc, out faDrift, out fhDrift))
                    {
                        if (faDrift) sawAccountDrift = true;
                        if (fhDrift) sawHistoricalDrift = true;
                        confirmed = false;
                    }
                }

                SubmissionResult outRes = new SubmissionResult();
                if (sawAccountDrift)
                {
                    outRes.state = "submission_unknown";
                    outRes.code = HelperExitCode.AccountAmbiguous;
                    outRes.error = "Active account drifted immediately after clicking Send message; slot quarantined.";
                    return outRes;
                }
                if (sawHistoricalDrift)
                {
                    outRes.state = "submission_unknown";
                    outRes.code = HelperExitCode.SubmissionUnknown;
                    outRes.error = "Document navigated to a pre-existing conversation after Send message during prepare-slot; refusing to confirm.";
                    return outRes;
                }
                if (sawPendingSend)
                {
                    outRes.state = "pending_send";
                    outRes.code = HelperExitCode.SendFailed;
                    outRes.error = "Prompt entered offline pendingSend queue; slot must not treat message as delivered.";
                    return outRes;
                }
                if (sawFailedBadge)
                {
                    outRes.state = "submission_unknown";
                    outRes.code = HelperExitCode.SubmissionUnknown;
                    outRes.error = "Conversation reported failed sidebar badge immediately after Send message; slot quarantined.";
                    return outRes;
                }
                if (confirmed)
                {
                    outRes.state = "confirmed";
                    outRes.code = HelperExitCode.Ok;
                    return outRes;
                }
                outRes.state = "submission_unknown";
                outRes.code = HelperExitCode.SubmissionUnknown;
                outRes.error = string.Format("Send message clicked (invoked={0}, diag={1}) but submission could not be confirmed within verification window; slot quarantined.", invoked, clickDiag ?? "ok");
                return outRes;
            }
            finally
            {
                // Restore previous foreground window ONLY if Gemini was not originally foreground AND Gemini itself took foreground focus
                IntPtr fgNow = NativeWin32.GetForegroundWindow();
                if (fgBefore != IntPtr.Zero && fgBefore != hwnd && fgNow == hwnd)
                {
                    NativeWin32.SetForegroundWindow(fgBefore);
                }
            }
        }
    }
}
