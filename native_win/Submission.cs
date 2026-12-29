using System;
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
        public static bool IsEditorEmptyStrict(IUIAutomationElement editor, out int draftLen, out string readErr)
        {
            draftLen = 0;
            readErr = null;
            if (editor == null)
            {
                readErr = "editor_null";
                return false;
            }
            string cls = UiaCore.SafeClassName(editor);
            if (cls.IndexOf("ql-blank", StringComparison.OrdinalIgnoreCase) >= 0)
            {
                return true;
            }
            try
            {
                IUIAutomationValuePattern vp = editor.GetCurrentPattern(UiaCore.UIA_ValuePatternId) as IUIAutomationValuePattern;
                if (vp != null)
                {
                    string val = (vp.CurrentValue ?? "").Trim('\r', '\n', ' ', '\t');
                    if (val.Length == 0) return true;
                    draftLen = val.Length;
                    return false;
                }
            }
            catch (Exception ex)
            {
                readErr = ex.Message;
                return false;
            }
            readErr = "value_pattern_missing";
            return false;
        }

        public static bool PromptReadbackMatches(string expected, string actual)
        {
            string e = (expected ?? "").Trim('\r', '\n', ' ', '\t');
            string a = (actual ?? "").Trim('\r', '\n', ' ', '\t');
            return e.Length > 0 && string.Equals(e, a, StringComparison.Ordinal);
        }

        public static bool WriteEditorExact(IUIAutomationElement editor, string text, out string err)
        {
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
                try
                {
                    IUIAutomationTextPattern tp = editor.GetCurrentPattern(UiaCore.UIA_TextPatternId) as IUIAutomationTextPattern;
                    if (tp != null && tp.DocumentRange != null)
                    {
                        tp.DocumentRange.Select();
                        Thread.Sleep(80);
                    }
                }
                catch { }

                vp.SetValue(text);
                Thread.Sleep(220);
                string rb = (vp.CurrentValue ?? "").Trim('\r', '\n');
                if (PromptReadbackMatches(text, rb))
                {
                    return true;
                }

                // Second attempt via TextPattern select + SetValue in case initial blank Quill state needed selection activation
                try
                {
                    IUIAutomationTextPattern tp2 = editor.GetCurrentPattern(UiaCore.UIA_TextPatternId) as IUIAutomationTextPattern;
                    if (tp2 != null && tp2.DocumentRange != null)
                    {
                        tp2.DocumentRange.Select();
                        Thread.Sleep(80);
                    }
                }
                catch { }
                vp.SetValue(text);
                Thread.Sleep(220);
                rb = (vp.CurrentValue ?? "").Trim('\r', '\n');
                if (PromptReadbackMatches(text, rb))
                {
                    return true;
                }
                err = string.Format("readback_mismatch (actual_len={0}, expected_len={1})", rb.Length, (text ?? "").Length);
                return false;
            }
            catch (Exception ex)
            {
                err = ex.Message;
                return false;
            }
        }

        public static bool ClearEditorExact(IUIAutomationElement editor)
        {
            if (editor == null) return false;
            try
            {
                IUIAutomationValuePattern vp = editor.GetCurrentPattern(UiaCore.UIA_ValuePatternId) as IUIAutomationValuePattern;
                if (vp == null) return false;
                try
                {
                    IUIAutomationTextPattern tp = editor.GetCurrentPattern(UiaCore.UIA_TextPatternId) as IUIAutomationTextPattern;
                    if (tp != null && tp.DocumentRange != null)
                    {
                        tp.DocumentRange.Select();
                        Thread.Sleep(60);
                    }
                }
                catch { }
                vp.SetValue("");
                Thread.Sleep(180);
                int dummyLen;
                string dummyErr;
                return IsEditorEmptyStrict(editor, out dummyLen, out dummyErr);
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
            string mountCanonical)
        {
            SubmissionResult fail = new SubmissionResult();
            IUIAutomationTreeWalker walker = uia.ControlViewWalker;
            IntPtr fgBefore = NativeWin32.GetForegroundWindow();

            try
            {
                if (!string.IsNullOrEmpty(convId))
                {
                    SidebarConvItem initialSel = WindowAndSidebar.FindSidebarConversationById(walker, mainDoc, convId);
                    if (!WindowAndSidebar.IsConversationSelected(mainDoc, initialSel, convId))
                    {
                        fail.state = "pre_send_failed";
                        fail.code = HelperExitCode.SlotUnhealthy;
                        fail.error = "Target conversation is not active before writing prompt.";
                        return fail;
                    }
                }

                IUIAutomationElement editor = WindowAndSidebar.FindComposerEditor(walker, mainDoc);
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

                // 1. Strict draft protection (must have ql-blank or empty value)
                int draftLen;
                string readErr;
                if (!IsEditorEmptyStrict(editor, out draftLen, out readErr))
                {
                    fail.state = "pre_send_failed";
                    fail.draftProtected = true;
                    fail.draftLen = draftLen;
                    if (!string.IsNullOrEmpty(readErr))
                    {
                        fail.code = HelperExitCode.SendFailed;
                        fail.error = "Unable to read composer draft state: " + readErr;
                    }
                    else
                    {
                        fail.code = HelperExitCode.StrictBackgroundBlocked;
                        fail.error = string.Format("Composer contains an unsent draft ({0} chars); refusing to overwrite user input.", draftLen);
                    }
                    return fail;
                }

                // 2. Account & mount re-check immediately before write
                if (!string.IsNullOrEmpty(expectedAccount))
                {
                    AccountFolderContext acctNow = AccountAndFolders.ResolveAccountAndConnectedFolders();
                    if (acctNow.state == AccountStateNames.AmbiguousOrMissing ||
                        !AccountAndFolders.MatchesExpectedAccount(expectedAccount, acctNow.alias))
                    {
                        fail.state = "pre_send_failed";
                        fail.code = HelperExitCode.AccountAmbiguous;
                        fail.error = "Active account drifted immediately before writing prompt.";
                        return fail;
                    }
                    if (!string.IsNullOrEmpty(mountCanonical) &&
                        !ContainsPath(acctNow.connectedFolders, mountCanonical))
                    {
                        fail.state = "pre_send_failed";
                        fail.code = HelperExitCode.UnmountedOrNoSlot;
                        fail.error = "Authorized mount root no longer present before writing prompt.";
                        return fail;
                    }
                }

                // 3. Pure-UIA exact write & readback (NO clipboard, NO SendInput)
                string writeErr;
                if (!WriteEditorExact(editor, prompt, out writeErr))
                {
                    bool cleared = ClearEditorExact(editor);
                    fail.state = cleared ? "pre_send_failed" : "submission_unknown";
                    fail.code = cleared ? HelperExitCode.SendFailed : HelperExitCode.SubmissionUnknown;
                    fail.error = "Pure-UIA prompt write verification failed: " + writeErr;
                    return fail;
                }

                // 4. Wait for Send message button to become enabled
                IUIAutomationElement sendBtn = null;
                bool hasSend = UiaCore.WaitUntil(3.5, 80, delegate() {
                    IUIAutomationElement sb = WindowAndSidebar.FindSendButton(walker, mainDoc);
                    if (sb != null && UiaCore.SafeIsEnabled(sb))
                    {
                        sendBtn = sb;
                        return true;
                    }
                    return false;
                });
                if (!hasSend || sendBtn == null)
                {
                    bool cleared = ClearEditorExact(editor);
                    fail.state = cleared ? "pre_send_failed" : "submission_unknown";
                    fail.code = cleared ? HelperExitCode.SendFailed : HelperExitCode.SubmissionUnknown;
                    fail.error = cleared
                        ? "Send message button did not enable; safely rolled back prompt draft."
                        : "Send message button did not enable and draft rollback could not be confirmed; slot quarantined.";
                    return fail;
                }

                // 5. Final pre-click invariants: account, active conversation URL, stop button absent, exact readback
                if (!string.IsNullOrEmpty(expectedAccount))
                {
                    AccountFolderContext acctPre = AccountAndFolders.ResolveAccountAndConnectedFolders();
                    if (acctPre.state == AccountStateNames.AmbiguousOrMissing ||
                        !AccountAndFolders.MatchesExpectedAccount(expectedAccount, acctPre.alias))
                    {
                        fail.state = "submission_unknown";
                        fail.code = HelperExitCode.AccountAmbiguous;
                        fail.error = "Active account drifted before pressing Send message; slot quarantined.";
                        return fail;
                    }
                }
                if (!string.IsNullOrEmpty(convId))
                {
                    SidebarConvItem curSel = WindowAndSidebar.FindSidebarConversationById(walker, mainDoc, convId);
                    if (!WindowAndSidebar.IsConversationSelected(mainDoc, curSel, convId))
                    {
                        fail.state = "submission_unknown";
                        fail.code = HelperExitCode.SubmissionUnknown;
                        fail.error = "Target conversation lost active state before pressing Send message; slot quarantined.";
                        return fail;
                    }
                }
                if (WindowAndSidebar.FindStopButton(walker, mainDoc) != null)
                {
                    bool cleared = ClearEditorExact(editor);
                    fail.state = cleared ? "pre_send_failed" : "submission_unknown";
                    fail.code = HelperExitCode.SlotUnhealthy;
                    fail.error = "Stop button appeared before pressing Send message; refusing to send.";
                    return fail;
                }
                string prePressVal = UiaCore.SafeValue(editor).Trim('\r', '\n');
                if (!PromptReadbackMatches(prompt, prePressVal))
                {
                    fail.state = "submission_unknown";
                    fail.code = HelperExitCode.SubmissionUnknown;
                    fail.error = "Composer text changed before pressing Send message; refusing to send.";
                    return fail;
                }

                // 6. Invoke Send message ONCE (never retry blind!)
                bool invoked = UiaCore.InvokeElement(sendBtn);
                double waitSec = skipPostWait ? 0.6 : 4.0;
                bool confirmed = UiaCore.WaitUntil(waitSec, 120, delegate() {
                    if (WindowAndSidebar.FindStopButton(walker, mainDoc) != null) return true;
                    IUIAutomationElement edNow = WindowAndSidebar.FindComposerEditor(walker, mainDoc);
                    if (edNow != null)
                    {
                        int dLen;
                        string rErr;
                        if (IsEditorEmptyStrict(edNow, out dLen, out rErr)) return true;
                    }
                    return false;
                });

                SubmissionResult okRes = new SubmissionResult();
                if (confirmed)
                {
                    okRes.state = "confirmed";
                    okRes.code = HelperExitCode.Ok;
                    return okRes;
                }
                okRes.state = "submission_unknown";
                okRes.code = HelperExitCode.SubmissionUnknown;
                okRes.error = string.Format("Send message clicked (invoked={0}) but submission could not be confirmed within verification window; slot quarantined.", invoked);
                return okRes;
            }
            finally
            {
                // Restore previous foreground window if Chromium UIA focus shifted it
                if (fgBefore != IntPtr.Zero && NativeWin32.GetForegroundWindow() != fgBefore)
                {
                    NativeWin32.SetForegroundWindow(fgBefore);
                }
            }
        }

        private static bool ContainsPath(System.Collections.Generic.List<string> list, string target)
        {
            string ct = AccountAndFolders.CanonicalPath(target);
            for (int i = 0; i < list.Count; i++)
            {
                if (string.Equals(AccountAndFolders.CanonicalPath(list[i]), ct, StringComparison.OrdinalIgnoreCase))
                {
                    return true;
                }
            }
            return false;
        }
    }
}
