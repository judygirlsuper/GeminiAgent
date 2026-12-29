using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

namespace GeminiAgentUia
{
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

        public static bool InvokeElement(IUIAutomationElement el)
        {
            if (el == null) return false;
            try
            {
                IUIAutomationInvokePattern inv = el.GetCurrentPattern(UIA_InvokePatternId) as IUIAutomationInvokePattern;
                if (inv != null)
                {
                    inv.Invoke();
                    return true;
                }
            }
            catch { }
            // Empirically verified on Gemini.exe (app-1.29.3): Angular Material haspopup=menu/dialog
            // triggers open reliably via ExpandCollapsePattern.Expand() (NOT Legacy.DoDefaultAction()).
            try
            {
                IUIAutomationExpandCollapsePattern ec = el.GetCurrentPattern(UIA_ExpandCollapsePatternId) as IUIAutomationExpandCollapsePattern;
                if (ec != null)
                {
                    if (ec.CurrentExpandCollapseState == 1)
                    {
                        return true;
                    }
                    ec.Expand();
                    return true;
                }
            }
            catch { }
            try
            {
                IUIAutomationTogglePattern tg = el.GetCurrentPattern(UIA_TogglePatternId) as IUIAutomationTogglePattern;
                if (tg != null)
                {
                    tg.Toggle();
                    return true;
                }
            }
            catch { }
            try
            {
                IUIAutomationLegacyIAccessiblePattern leg = el.GetCurrentPattern(UIA_LegacyIAccessiblePatternId) as IUIAutomationLegacyIAccessiblePattern;
                if (leg != null)
                {
                    leg.DoDefaultAction();
                    return true;
                }
            }
            catch { }
            return false;
        }

        public static bool SameElement(IUIAutomation uia, IUIAutomationElement a, IUIAutomationElement b)
        {
            if (a == null || b == null) return false;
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

        public static bool WaitUntil(double timeoutSec, int intervalMs, Func<bool> cond)
        {
            DateTime deadline = DateTime.UtcNow.AddSeconds(timeoutSec);
            while (DateTime.UtcNow < deadline)
            {
                if (cond()) return true;
                Thread.Sleep(intervalMs);
            }
            return cond();
        }
    }
}
