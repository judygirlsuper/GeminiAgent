using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

namespace GeminiAgentUia
{
    public enum UiaProbeState
    {
        Present,
        Absent,
        Uncertain
    }

    public static class NativeWin32
    {
        public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

        [DllImport("user32.dll")]
        public static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

        [DllImport("user32.dll")]
        public static extern bool EnumChildWindows(IntPtr hWndParent, EnumWindowsProc lpEnumFunc, IntPtr lParam);

        [DllImport("user32.dll")]
        public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        public static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        public static extern int GetClassName(IntPtr hWnd, StringBuilder lpClassName, int nMaxCount);

        [DllImport("user32.dll")]
        public static extern bool IsWindowVisible(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool IsIconic(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern IntPtr GetForegroundWindow();

        [DllImport("user32.dll")]
        public static extern bool SetForegroundWindow(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

        [DllImport("user32.dll")]
        public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);

        [DllImport("user32.dll")]
        public static extern IntPtr SendMessageTimeout(
            IntPtr hWnd, uint Msg, UIntPtr wParam, IntPtr lParam,
            uint fuFlags, uint uTimeout, out UIntPtr lpdwResult);

        [StructLayout(LayoutKind.Sequential)]
        public struct RECT
        {
            public int Left, Top, Right, Bottom;
        }
    }

    [ComImport, Guid("ff48dba4-60ef-4201-aa87-54103eef594e")]
    public class CUIAutomation { }

    [ComImport, Guid("30cbe57d-d9d0-452a-ab13-7ac5ac4825ee"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IUIAutomation
    {
        int CompareElements(IUIAutomationElement el1, IUIAutomationElement el2);
        int CompareRuntimeIds(IntPtr runtimeId1, IntPtr runtimeId2);
        IUIAutomationElement GetRootElement();
        IUIAutomationElement ElementFromHandle(IntPtr hwnd);
        IUIAutomationElement ElementFromPoint(tagPOINT pt);
        IUIAutomationElement GetFocusedElement();
        IUIAutomationElement GetRootElementBuildCache(IntPtr cacheRequest);
        IUIAutomationElement ElementFromHandleBuildCache(IntPtr hwnd, IntPtr cacheRequest);
        IUIAutomationElement ElementFromPointBuildCache(tagPOINT pt, IntPtr cacheRequest);
        IUIAutomationElement GetFocusedElementBuildCache(IntPtr cacheRequest);
        IUIAutomationTreeWalker CreateTreeWalker(IntPtr pCondition);
        IUIAutomationTreeWalker ControlViewWalker { get; }
        IUIAutomationTreeWalker ContentViewWalker { get; }
        IUIAutomationTreeWalker RawViewWalker { get; }
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct tagPOINT { public int x; public int y; }

    [StructLayout(LayoutKind.Sequential)]
    public struct tagRECT { public int left, top, right, bottom; }

    [ComImport, Guid("4042c624-389c-4afc-a630-9df854a541fc"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IUIAutomationTreeWalker
    {
        IUIAutomationElement GetParentElement(IUIAutomationElement element);
        IUIAutomationElement GetFirstChildElement(IUIAutomationElement element);
        IUIAutomationElement GetLastChildElement(IUIAutomationElement element);
        IUIAutomationElement GetNextSiblingElement(IUIAutomationElement element);
        IUIAutomationElement GetPreviousSiblingElement(IUIAutomationElement element);
        IUIAutomationElement NormalizeElement(IUIAutomationElement element);
    }

    [ComImport, Guid("fb377fbe-8ea6-46d5-9c73-6499642d3059"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IUIAutomationInvokePattern
    {
        void Invoke();
    }

    [ComImport, Guid("a94cd8b1-0844-4cd6-9d2d-640537ab39e9"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IUIAutomationValuePattern
    {
        void SetValue([MarshalAs(UnmanagedType.BStr)] string val);
        string CurrentValue { [return: MarshalAs(UnmanagedType.BStr)] get; }
        int CurrentIsReadOnly { get; }
        string CachedValue { [return: MarshalAs(UnmanagedType.BStr)] get; }
        int CachedIsReadOnly { get; }
    }

    [ComImport, Guid("619be086-1f4e-4ee4-bafa-210128738730"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IUIAutomationExpandCollapsePattern
    {
        void Expand();
        void Collapse();
        int CurrentExpandCollapseState { get; }
        int CachedExpandCollapseState { get; }
    }

    [ComImport, Guid("94cf8058-9b8d-4ab9-8bfd-4cd0a33c8c70"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IUIAutomationTogglePattern
    {
        void Toggle();
        int CurrentToggleState { get; }
        int CachedToggleState { get; }
    }

    [ComImport, Guid("32eba289-3583-42c9-9c59-3b6d9a1e9b6a"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IUIAutomationTextPattern
    {
        IntPtr RangeFromPoint(tagPOINT pt);
        IntPtr RangeFromChild(IUIAutomationElement child);
        IUIAutomationTextRangeArray GetSelection();
        IUIAutomationTextRangeArray GetVisibleRanges();
        IUIAutomationTextRange DocumentRange { get; }
        int SupportedTextSelection { get; }
    }

    [ComImport, Guid("ce4ae76a-e717-4c98-81ea-47371d028eb6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IUIAutomationTextRangeArray
    {
        int Length { get; }
        IUIAutomationTextRange GetElement(int index);
    }

    [ComImport, Guid("a543cc6a-f4ae-494b-8239-c814481187a8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IUIAutomationTextRange
    {
        IUIAutomationTextRange Clone();
        int Compare(IUIAutomationTextRange range);
        int CompareEndpoints(int srcEndPoint, IUIAutomationTextRange range, int targetEndPoint);
        void ExpandToEnclosingUnit(int textUnit);
        IUIAutomationTextRange FindAttribute(int attr, object val, int backward);
        IUIAutomationTextRange FindText([MarshalAs(UnmanagedType.BStr)] string text, int backward, int ignoreCase);
        object GetAttributeValue(int attr);
        [return: MarshalAs(UnmanagedType.SafeArray, SafeArraySubType = VarEnum.VT_R8)]
        double[] GetBoundingRectangles();
        IUIAutomationElement GetEnclosingElement();
        [return: MarshalAs(UnmanagedType.BStr)]
        string GetText(int maxLength);
        int Move(int unit, int count);
        int MoveEndpointByUnit(int endpoint, int unit, int count);
        void MoveEndpointByRange(int srcEndPoint, IUIAutomationTextRange range, int targetEndPoint);
        void Select();
        void AddToSelection();
        void RemoveFromSelection();
        void ScrollIntoView(int alignToTop);
        IntPtr GetChildren();
    }

    [ComImport, Guid("828055ad-355b-4435-86d5-3b51c14a9b1b"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IUIAutomationLegacyIAccessiblePattern
    {
        void Select(int flagsSelect);
        void DoDefaultAction();
        void SetValue([MarshalAs(UnmanagedType.BStr)] string szValue);
        int CurrentChildId { get; }
        string CurrentName { [return: MarshalAs(UnmanagedType.BStr)] get; }
        string CurrentValue { [return: MarshalAs(UnmanagedType.BStr)] get; }
        string CurrentDescription { [return: MarshalAs(UnmanagedType.BStr)] get; }
        uint CurrentRole { get; }
        uint CurrentState { get; }
        string CurrentHelp { [return: MarshalAs(UnmanagedType.BStr)] get; }
        string CurrentKeyboardShortcut { [return: MarshalAs(UnmanagedType.BStr)] get; }
        IntPtr GetCurrentSelection();
        string CurrentDefaultAction { [return: MarshalAs(UnmanagedType.BStr)] get; }
    }

    [ComImport, Guid("88f4d42a-e881-459d-a77c-73bbbb7e02dc"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IUIAutomationScrollPattern
    {
        void Scroll(int horizontalAmount, int verticalAmount);
        void SetScrollPercent(double horizontalPercent, double verticalPercent);
        double CurrentHorizontalScrollPercent { get; }
        double CurrentVerticalScrollPercent { get; }
        double CurrentHorizontalViewSize { get; }
        double CurrentVerticalViewSize { get; }
        int CurrentHorizontallyScrollable { get; }
        int CurrentVerticallyScrollable { get; }
    }

    [ComImport, Guid("d22108aa-8ac5-49a5-837b-37bbb3d7591e"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IUIAutomationElement
    {
        void SetFocus();
        [return: MarshalAs(UnmanagedType.SafeArray, SafeArraySubType = VarEnum.VT_I4)]
        int[] GetRuntimeId();
        IUIAutomationElement FindFirst(int scope, IntPtr condition);
        IntPtr FindAll(int scope, IntPtr condition);
        IUIAutomationElement FindFirstBuildCache(int scope, IntPtr condition, IntPtr cacheRequest);
        IntPtr FindAllBuildCache(int scope, IntPtr condition, IntPtr cacheRequest);
        IUIAutomationElement BuildUpdatedCache(IntPtr cacheRequest);
        object GetCurrentPropertyValue(int propertyId);
        object GetCurrentPropertyValueEx(int propertyId, int ignoreDefaultValue);
        object GetCachedPropertyValue(int propertyId);
        object GetCachedPropertyValueEx(int propertyId, int ignoreDefaultValue);
        IntPtr GetCurrentPatternAs(int patternId, ref Guid riid);
        IntPtr GetCachedPatternAs(int patternId, ref Guid riid);
        [return: MarshalAs(UnmanagedType.IUnknown)]
        object GetCurrentPattern(int patternId);
        [return: MarshalAs(UnmanagedType.IUnknown)]
        object GetCachedPattern(int patternId);
        IUIAutomationElement GetCachedParent();
        IntPtr GetCachedChildren();
        int CurrentProcessId { get; }
        int CurrentControlType { get; }
        string CurrentLocalizedControlType { [return: MarshalAs(UnmanagedType.BStr)] get; }
        string CurrentName { [return: MarshalAs(UnmanagedType.BStr)] get; }
        string CurrentAcceleratorKey { [return: MarshalAs(UnmanagedType.BStr)] get; }
        string CurrentAccessKey { [return: MarshalAs(UnmanagedType.BStr)] get; }
        int CurrentHasKeyboardFocus { get; }
        int CurrentIsKeyboardFocusable { get; }
        int CurrentIsEnabled { get; }
        string CurrentAutomationId { [return: MarshalAs(UnmanagedType.BStr)] get; }
        string CurrentClassName { [return: MarshalAs(UnmanagedType.BStr)] get; }
        string CurrentHelpText { [return: MarshalAs(UnmanagedType.BStr)] get; }
        int CurrentCulture { get; }
        int CurrentIsControlElement { get; }
        int CurrentIsContentElement { get; }
        int CurrentIsPassword { get; }
        IntPtr CurrentNativeWindowHandle { get; }
        string CurrentItemType { [return: MarshalAs(UnmanagedType.BStr)] get; }
        int CurrentIsOffscreen { get; }
        int CurrentOrientation { get; }
        string CurrentFrameworkId { [return: MarshalAs(UnmanagedType.BStr)] get; }
        int CurrentIsRequiredForForm { get; }
        string CurrentItemStatus { [return: MarshalAs(UnmanagedType.BStr)] get; }
        tagRECT CurrentBoundingRectangle { get; }
        IUIAutomationElement CurrentLabeledBy { get; }
        string CurrentAriaRole { [return: MarshalAs(UnmanagedType.BStr)] get; }
        string CurrentAriaProperties { [return: MarshalAs(UnmanagedType.BStr)] get; }
    }

    public static class UiaCore
    {
        public const int UIA_InvokePatternId = 10000;
        public const int UIA_ValuePatternId = 10002;
        public const int UIA_ScrollPatternId = 10004;
        public const int UIA_ExpandCollapsePatternId = 10005;
        public const int UIA_TextPatternId = 10014;
        public const int UIA_TogglePatternId = 10015;
        public const int UIA_LegacyIAccessiblePatternId = 10018;

        public const int CT_Button = 50000;
        public const int CT_Edit = 50004;
        public const int CT_Hyperlink = 50005;
        public const int CT_ListItem = 50007;
        public const int CT_MenuItem = 50011;
        public const int CT_Text = 50020;
        public const int CT_Group = 50026;
        public const int CT_Document = 50030;

        public const int UIA_E_ELEMENTNOTAVAILABLE = unchecked((int)0x80040201);
        public const int E_ACCESSDENIED = unchecked((int)0x80070005);

        public static IUIAutomation CreateAutomation()
        {
            return (IUIAutomation)new CUIAutomation();
        }

        public static void WakeChromiumUia(IntPtr hwnd)
        {
            UIntPtr res;
            NativeWin32.SendMessageTimeout(hwnd, 0x003D, UIntPtr.Zero, new IntPtr(-4), 2, 1000, out res);
            NativeWin32.EnumChildWindows(hwnd, delegate(IntPtr ch, IntPtr lp) {
                UIntPtr r2;
                NativeWin32.SendMessageTimeout(ch, 0x003D, UIntPtr.Zero, new IntPtr(-4), 2, 1000, out r2);
                return true;
            }, IntPtr.Zero);
        }

        // Checked UIA getters: distinguish COM read failure from genuinely empty values (fail-closed)
        public static bool TryControlType(IUIAutomationElement el, out int ct)
        {
            ct = 0;
            if (el == null) return false;
            try { ct = el.CurrentControlType; return true; } catch { return false; }
        }

        public static bool TryName(IUIAutomationElement el, out string name)
        {
            name = "";
            if (el == null) return false;
            try { name = el.CurrentName ?? ""; return true; } catch { return false; }
        }

        public static bool TryClassName(IUIAutomationElement el, out string cls)
        {
            cls = "";
            if (el == null) return false;
            try { cls = el.CurrentClassName ?? ""; return true; } catch { return false; }
        }

        public static bool TryAutomationId(IUIAutomationElement el, out string aid)
        {
            aid = "";
            if (el == null) return false;
            try { aid = el.CurrentAutomationId ?? ""; return true; } catch { return false; }
        }

        public static bool TryAriaRole(IUIAutomationElement el, out string role)
        {
            role = "";
            if (el == null) return false;
            try { role = el.CurrentAriaRole ?? ""; return true; } catch { return false; }
        }

        public static bool TryAriaProperties(IUIAutomationElement el, out string aria)
        {
            aria = "";
            if (el == null) return false;
            try { aria = el.CurrentAriaProperties ?? ""; return true; } catch { return false; }
        }

        public static bool TryHelpText(IUIAutomationElement el, out string help)
        {
            help = "";
            if (el == null) return false;
            try { help = el.CurrentHelpText ?? ""; return true; } catch { return false; }
        }

        public static bool TryIsEnabled(IUIAutomationElement el, out bool enabled)
        {
            enabled = false;
            if (el == null) return false;
            try { enabled = el.CurrentIsEnabled != 0; return true; } catch { return false; }
        }

        public static bool TryLegacyDescriptionAndHelp(IUIAutomationElement el, out string legDesc, out string legHelp)
        {
            legDesc = "";
            legHelp = "";
            if (el == null) return false;
            try
            {
                IUIAutomationLegacyIAccessiblePattern leg = el.GetCurrentPattern(UIA_LegacyIAccessiblePatternId) as IUIAutomationLegacyIAccessiblePattern;
                if (leg == null) return true;
                legDesc = leg.CurrentDescription ?? "";
                legHelp = leg.CurrentHelp ?? "";
                return true;
            }
            catch
            {
                return false;
            }
        }

        public static bool TryLegacyValue(IUIAutomationElement el, out string val)
        {
            val = "";
            if (el == null) return false;
            try
            {
                IUIAutomationLegacyIAccessiblePattern leg = el.GetCurrentPattern(UIA_LegacyIAccessiblePatternId) as IUIAutomationLegacyIAccessiblePattern;
                if (leg == null) return true;
                val = leg.CurrentValue ?? "";
                return true;
            }
            catch
            {
                return false;
            }
        }

        public static int SafeControlType(IUIAutomationElement el)
        {
            try { return el.CurrentControlType; } catch { return 0; }
        }

        public static string SafeName(IUIAutomationElement el)
        {
            try { return el.CurrentName ?? ""; } catch { return ""; }
        }

        public static string SafeClassName(IUIAutomationElement el)
        {
            try { return el.CurrentClassName ?? ""; } catch { return ""; }
        }

        public static string SafeAutomationId(IUIAutomationElement el)
        {
            try { return el.CurrentAutomationId ?? ""; } catch { return ""; }
        }

        public static string SafeAriaRole(IUIAutomationElement el)
        {
            try { return el.CurrentAriaRole ?? ""; } catch { return ""; }
        }

        public static string SafeAriaProperties(IUIAutomationElement el)
        {
            try { return el.CurrentAriaProperties ?? ""; } catch { return ""; }
        }

        public static bool SafeIsEnabled(IUIAutomationElement el)
        {
            try { return el.CurrentIsEnabled != 0; } catch { return false; }
        }

        public static tagRECT SafeRect(IUIAutomationElement el)
        {
            try { return el.CurrentBoundingRectangle; } catch { return new tagRECT(); }
        }

        public static string SafeValue(IUIAutomationElement el)
        {
            try
            {
                IUIAutomationValuePattern vp = el.GetCurrentPattern(UIA_ValuePatternId) as IUIAutomationValuePattern;
                if (vp != null) return vp.CurrentValue ?? "";
            }
            catch { }
            return "";
        }

        public static string SafeLegacyValue(IUIAutomationElement el)
        {
            try
            {
                IUIAutomationLegacyIAccessiblePattern leg = el.GetCurrentPattern(UIA_LegacyIAccessiblePatternId) as IUIAutomationLegacyIAccessiblePattern;
                if (leg != null) return leg.CurrentValue ?? "";
            }
            catch { }
            return "";
        }

        /// <summary>
        /// Strict single-shot button invocation for side-effecting action buttons (Send, Allow Once, Stop):
        /// picks AT MOST ONE action pattern (InvokePattern, else LegacyIAccessiblePattern) and NEVER falls through
        /// to another pattern if the action call throws COMException after firing.
        /// </summary>
        public static bool InvokeActionButtonOnce(IUIAutomationElement el, out bool actionAttempted, out string diag)
        {
            actionAttempted = false;
            diag = null;
            if (el == null)
            {
                diag = "element_null";
                return false;
            }
            IUIAutomationInvokePattern inv = null;
            try
            {
                inv = el.GetCurrentPattern(UIA_InvokePatternId) as IUIAutomationInvokePattern;
            }
            catch (Exception ex)
            {
                diag = "get_invoke_pattern_failed: " + ex.Message;
                return false;
            }
            if (inv != null)
            {
                actionAttempted = true;
                try
                {
                    inv.Invoke();
                    return true;
                }
                catch (Exception ex)
                {
                    diag = "invoke_threw_after_dispatch: " + ex.Message;
                    return false;
                }
            }

            IUIAutomationLegacyIAccessiblePattern leg = null;
            try
            {
                leg = el.GetCurrentPattern(UIA_LegacyIAccessiblePatternId) as IUIAutomationLegacyIAccessiblePattern;
            }
            catch (Exception ex)
            {
                diag = "get_legacy_pattern_failed: " + ex.Message;
                return false;
            }
            if (leg != null)
            {
                actionAttempted = true;
                try
                {
                    leg.DoDefaultAction();
                    return true;
                }
                catch (Exception ex)
                {
                    diag = "legacy_default_action_threw_after_dispatch: " + ex.Message;
                    return false;
                }
            }

            diag = "no_action_pattern_available";
            return false;
        }

        /// <summary>
        /// Single-pattern UIA invocation for general UI controls (buttons, Angular Material haspopup=menu triggers,
        /// toggle buttons, hyperlinks). Selects the first supported pattern BEFORE executing and NEVER falls through
        /// to a second pattern if the chosen action throws.
        /// </summary>
        public static bool InvokeSinglePatternStrict(IUIAutomationElement el, out bool actionAttempted, out string diag)
        {
            actionAttempted = false;
            diag = null;
            if (el == null)
            {
                diag = "element_null";
                return false;
            }

            IUIAutomationInvokePattern inv = null;
            try { inv = el.GetCurrentPattern(UIA_InvokePatternId) as IUIAutomationInvokePattern; } catch { }
            if (inv != null)
            {
                actionAttempted = true;
                try
                {
                    inv.Invoke();
                    return true;
                }
                catch (Exception ex)
                {
                    diag = "invoke_failed: " + ex.Message;
                    return false;
                }
            }

            // Empirically verified on Gemini.exe (app-1.29.3): Angular Material haspopup=menu/dialog
            // triggers open reliably via ExpandCollapsePattern.Expand() (checking state == 1 first).
            IUIAutomationExpandCollapsePattern ec = null;
            try { ec = el.GetCurrentPattern(UIA_ExpandCollapsePatternId) as IUIAutomationExpandCollapsePattern; } catch { }
            if (ec != null)
            {
                try
                {
                    if (ec.CurrentExpandCollapseState == 1)
                    {
                        return true;
                    }
                }
                catch (Exception ex)
                {
                    diag = "expand_state_read_failed: " + ex.Message;
                    return false;
                }
                actionAttempted = true;
                try
                {
                    ec.Expand();
                    return true;
                }
                catch (Exception ex)
                {
                    diag = "expand_failed: " + ex.Message;
                    return false;
                }
            }

            IUIAutomationTogglePattern tg = null;
            try { tg = el.GetCurrentPattern(UIA_TogglePatternId) as IUIAutomationTogglePattern; } catch { }
            if (tg != null)
            {
                actionAttempted = true;
                try
                {
                    tg.Toggle();
                    return true;
                }
                catch (Exception ex)
                {
                    diag = "toggle_failed: " + ex.Message;
                    return false;
                }
            }

            IUIAutomationLegacyIAccessiblePattern leg = null;
            try { leg = el.GetCurrentPattern(UIA_LegacyIAccessiblePatternId) as IUIAutomationLegacyIAccessiblePattern; } catch { }
            if (leg != null)
            {
                actionAttempted = true;
                try
                {
                    leg.DoDefaultAction();
                    return true;
                }
                catch (Exception ex)
                {
                    diag = "legacy_action_failed: " + ex.Message;
                    return false;
                }
            }

            diag = "no_supported_pattern";
            return false;
        }

        public static bool InvokeElement(IUIAutomationElement el)
        {
            bool attempted;
            string diag;
            return InvokeSinglePatternStrict(el, out attempted, out diag);
        }

        public static bool SameElement(IUIAutomation uia, IUIAutomationElement a, IUIAutomationElement b)
        {
            if (uia == null || a == null || b == null) return false;
            try
            {
                return uia.CompareElements(a, b) != 0;
            }
            catch
            {
                return false;
            }
        }

        public static IUIAutomationElement FindFirst(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement root,
            int maxDepth,
            Func<IUIAutomationElement, bool> pred)
        {
            if (root == null) return null;
            return FindFirstRec(walker, root, 0, maxDepth, pred);
        }

        private static IUIAutomationElement FindFirstRec(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement el,
            int depth,
            int maxDepth,
            Func<IUIAutomationElement, bool> pred)
        {
            if (el == null || depth > maxDepth) return null;
            try { if (pred(el)) return el; } catch { }
            IUIAutomationElement child = null;
            try { child = walker.GetFirstChildElement(el); } catch { }
            int guard = 0;
            while (child != null && guard < 400)
            {
                guard++;
                IUIAutomationElement hit = FindFirstRec(walker, child, depth + 1, maxDepth, pred);
                if (hit != null) return hit;
                try { child = walker.GetNextSiblingElement(child); } catch { child = null; }
            }
            return null;
        }

        public static void FindAll(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement root,
            int maxDepth,
            Func<IUIAutomationElement, bool> pred,
            List<IUIAutomationElement> outList,
            int maxResults)
        {
            if (root == null) return;
            FindAllRec(walker, root, 0, maxDepth, pred, outList, maxResults);
        }

        private static void FindAllRec(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement el,
            int depth,
            int maxDepth,
            Func<IUIAutomationElement, bool> pred,
            List<IUIAutomationElement> outList,
            int maxResults)
        {
            if (el == null || depth > maxDepth || outList.Count >= maxResults) return;
            try { if (pred(el)) outList.Add(el); } catch { }
            IUIAutomationElement child = null;
            try { child = walker.GetFirstChildElement(el); } catch { }
            int guard = 0;
            while (child != null && guard < 400 && outList.Count < maxResults)
            {
                guard++;
                FindAllRec(walker, child, depth + 1, maxDepth, pred, outList, maxResults);
                try { child = walker.GetNextSiblingElement(child); } catch { child = null; }
            }
        }

        /// <summary>
        /// Checked subtree scan: returns false if any COM/traversal error occurs, if pred returns null (uncertain read),
        /// if sibling cap (maxSiblings) is exceeded, or if matches exceed maxResults.
        /// </summary>
        public static bool FindAllChecked(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement root,
            int maxDepth,
            Func<IUIAutomationElement, bool?> pred,
            List<IUIAutomationElement> outList,
            int maxResults,
            int maxSiblings)
        {
            if (walker == null || root == null || pred == null || outList == null) return false;
            bool complete = true;
            FindAllCheckedRec(walker, root, 0, maxDepth, pred, outList, maxResults, maxSiblings, ref complete);
            return complete;
        }

        private static void FindAllCheckedRec(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement el,
            int depth,
            int maxDepth,
            Func<IUIAutomationElement, bool?> pred,
            List<IUIAutomationElement> outList,
            int maxResults,
            int maxSiblings,
            ref bool complete)
        {
            if (el == null) return;
            bool? matched;
            try
            {
                matched = pred(el);
            }
            catch
            {
                complete = false;
                return;
            }
            if (!matched.HasValue)
            {
                complete = false;
                return;
            }
            if (matched.Value)
            {
                if (outList.Count >= maxResults)
                {
                    complete = false;
                    return;
                }
                outList.Add(el);
            }
            if (depth >= maxDepth)
            {
                IUIAutomationElement deepChild = null;
                try
                {
                    deepChild = walker.GetFirstChildElement(el);
                }
                catch
                {
                    complete = false;
                    return;
                }
                if (deepChild != null)
                {
                    complete = false;
                }
                return;
            }

            IUIAutomationElement child = null;
            try
            {
                child = walker.GetFirstChildElement(el);
            }
            catch
            {
                complete = false;
                return;
            }

            int count = 0;
            while (child != null)
            {
                count++;
                if (count > maxSiblings)
                {
                    complete = false;
                    return;
                }
                FindAllCheckedRec(walker, child, depth + 1, maxDepth, pred, outList, maxResults, maxSiblings, ref complete);
                if (!complete) return;
                try
                {
                    child = walker.GetNextSiblingElement(child);
                }
                catch
                {
                    complete = false;
                    return;
                }
            }
        }

        public static bool WaitUntil(double timeoutSec, int intervalMs, Func<bool> cond)
        {
            if (cond == null || timeoutSec <= 0.0) return false;
            Stopwatch sw = Stopwatch.StartNew();
            if (cond()) return true;
            while (true)
            {
                double remMs = (timeoutSec * 1000.0) - sw.Elapsed.TotalMilliseconds;
                if (remMs <= 0.0) return false;
                int sleepMs = (int)Math.Min((double)Math.Max(1, intervalMs), Math.Max(1.0, remMs));
                Thread.Sleep(sleepMs);
                if (sw.Elapsed.TotalSeconds >= timeoutSec) return false;
                if (cond()) return true;
            }
        }
    }
}
