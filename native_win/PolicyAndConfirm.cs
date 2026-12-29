using System;
using System.Collections.Generic;
using System.Text.RegularExpressions;

namespace GeminiAgentUia
{
    public sealed class ToolConfirmInspection
    {
        public string detectedToolName;
        public string approvedToolName;
        public bool accountDrift;
        public string error;
    }

    public sealed class ButtonSpec
    {
        public string id;
        public string title;
        public string desc;
        public IUIAutomationElement element;

        public ButtonSpec(string id, string title, string desc, IUIAutomationElement element)
        {
            this.id = id ?? "";
            this.title = title ?? "";
            this.desc = desc ?? "";
            this.element = element;
        }
    }

    public static class PolicyAndConfirm
    {
        private static string StripTechnicalButtonIdPrefix(string id)
        {
            string trimmed = (id ?? "").Trim();
            if (trimmed.StartsWith(GeminiUISelectors.TechnicalButtonIdPrefix, StringComparison.OrdinalIgnoreCase))
            {
                return trimmed.Substring(GeminiUISelectors.TechnicalButtonIdPrefix.Length);
            }
            return trimmed;
        }

        private static bool ContainsForbiddenAllowScope(string id, string title, string desc)
        {
            string combined = (StripTechnicalButtonIdPrefix(id) + " " + (title ?? "") + " " + (desc ?? "")).ToLowerInvariant();
            string[] tokens = Regex.Split(combined, @"[^a-z0-9]+");
            for (int i = 0; i < tokens.Length; i++)
            {
                if (tokens[i].Length > 0 && GeminiUISelectors.ForbiddenAllowScopeWords.Contains(tokens[i]))
                {
                    return true;
                }
            }
            for (int i = 0; i < GeminiUISelectors.ForbiddenAllowScopeSubstrings.Length; i++)
            {
                if (combined.Contains(GeminiUISelectors.ForbiddenAllowScopeSubstrings[i]))
                {
                    return true;
                }
            }
            return false;
        }

        private static bool ContainsNegativeAllowDirective(string id, string title, string desc)
        {
            string combined = (StripTechnicalButtonIdPrefix(id) + " " + (title ?? "") + " " + (desc ?? "")).ToLowerInvariant();
            for (int i = 0; i < GeminiUISelectors.NegativeAllowEnSubstrings.Length; i++)
            {
                if (combined.Contains(GeminiUISelectors.NegativeAllowEnSubstrings[i])) return true;
            }
            string[] tokens = Regex.Split(combined, @"[^a-z0-9]+");
            for (int i = 0; i < tokens.Length; i++)
            {
                if (tokens[i].Length > 0 && GeminiUISelectors.NegativeAllowEnWords.Contains(tokens[i]))
                {
                    return true;
                }
            }
            for (int i = 0; i < GeminiUISelectors.NegativeAllowZhSubstrings.Length; i++)
            {
                if (combined.Contains(GeminiUISelectors.NegativeAllowZhSubstrings[i])) return true;
            }
            return false;
        }

        public static bool IsExplicitAllowOnceButton(string id, string title, string desc)
        {
            if (ContainsNegativeAllowDirective(id, title, desc)) return false;
            if (ContainsForbiddenAllowScope(id, title, desc)) return false;
            string idTrim = (id ?? "").Trim();
            if (GeminiUISelectors.ExplicitAllowOnceExactIds.Contains(idTrim) ||
                GeminiUISelectors.ExplicitAllowOnceLowerIds.Contains(idTrim))
            {
                return true;
            }
            string[] cands = new string[] { title ?? "", desc ?? "" };
            for (int i = 0; i < cands.Length; i++)
            {
                string t = cands[i].Trim();
                if (GeminiUISelectors.ExplicitAllowOnceExactLabels.Contains(t) ||
                    GeminiUISelectors.ExplicitAllowOnceLowerLabels.Contains(t))
                {
                    return true;
                }
            }
            return false;
        }

        public static bool IsBareAllowCandidateButton(string id, string title, string desc)
        {
            if (ContainsNegativeAllowDirective(id, title, desc)) return false;
            if (ContainsForbiddenAllowScope(id, title, desc)) return false;
            string idTrim = (id ?? "").Trim();
            if (GeminiUISelectors.BareAllowExactIds.Contains(idTrim) ||
                GeminiUISelectors.BareAllowLowerIds.Contains(idTrim))
            {
                return true;
            }
            string[] cands = new string[] { title ?? "", desc ?? "" };
            for (int i = 0; i < cands.Length; i++)
            {
                string t = cands[i].Trim();
                if (GeminiUISelectors.BareAllowExactLabels.Contains(t) ||
                    GeminiUISelectors.BareAllowLowerLabels.Contains(t))
                {
                    return true;
                }
            }
            return false;
        }

        public static bool IsPermanentOrSessionAllowButton(string id, string title, string desc)
        {
            if (ContainsNegativeAllowDirective(id, title, desc)) return false;
            string idTrim = (id ?? "").Trim();
            if (GeminiUISelectors.PermanentAllowExactIds.Contains(idTrim)) return true;

            string[] cands = new string[] { title ?? "", desc ?? "" };
            for (int i = 0; i < cands.Length; i++)
            {
                string t = cands[i].Trim();
                if (t.Length == 0) continue;
                string tl = t.ToLowerInvariant();
                for (int p = 0; p < GeminiUISelectors.PermanentAllowEnPatterns.Length; p++)
                {
                    if (Regex.IsMatch(tl, GeminiUISelectors.PermanentAllowEnPatterns[p])) return true;
                }
                for (int p = 0; p < GeminiUISelectors.PermanentAllowZhPatterns.Length; p++)
                {
                    if (Regex.IsMatch(t, GeminiUISelectors.PermanentAllowZhPatterns[p])) return true;
                }
            }
            return false;
        }

        public static int PickAllowOnceButtonIndex(List<ButtonSpec> specs, out string error)
        {
            error = null;
            List<int> explicitHits = new List<int>();
            List<int> bareHits = new List<int>();
            bool hasPermSibling = false;

            for (int i = 0; i < specs.Count; i++)
            {
                ButtonSpec sp = specs[i];
                if (IsExplicitAllowOnceButton(sp.id, sp.title, sp.desc))
                {
                    explicitHits.Add(i);
                }
                else if (IsBareAllowCandidateButton(sp.id, sp.title, sp.desc))
                {
                    bareHits.Add(i);
                }
                else if (IsPermanentOrSessionAllowButton(sp.id, sp.title, sp.desc))
                {
                    hasPermSibling = true;
                }
            }

            if (explicitHits.Count + bareHits.Count > 1)
            {
                error = "Confirmation card matched multiple Allow buttons; refusing to click blindly.";
                return -1;
            }
            if (explicitHits.Count == 1) return explicitHits[0];
            if (bareHits.Count == 1)
            {
                if (hasPermSibling) return bareHits[0];
                error = "Confirmation card only has bare Allow/允许 without an affirmative Always/Session sibling; refusing to click blindly.";
                return -1;
            }
            return -1;
        }

        public static ToolConfirmInspection InspectOrApproveToolConfirmation(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement mainDoc,
            HashSet<string> allowedTools,
            string projectDir,
            string expectedDevIno,
            Func<string> prePressGuard)
        {
            ToolConfirmInspection res = new ToolConfirmInspection();
            List<IUIAutomationElement> cards = new List<IUIAutomationElement>();
            UiaCore.FindAll(walker, mainDoc, 16, delegate(IUIAutomationElement el) {
                string role = UiaCore.SafeAriaRole(el);
                if (role == "dialog" || role == "alertdialog") return true;
                string nm = UiaCore.SafeName(el);
                return GeminiUISelectors.ExtractToolConfirmationName(nm) != null;
            }, cards, 16);

            for (int i = 0; i < cards.Count; i++)
            {
                IUIAutomationElement card = cards[i];
                string toolName = GeminiUISelectors.ExtractToolConfirmationName(UiaCore.SafeName(card));
                if (toolName == null)
                {
                    IUIAutomationElement heading = UiaCore.FindFirst(walker, card, 6, delegate(IUIAutomationElement el) {
                        return GeminiUISelectors.ExtractToolConfirmationName(UiaCore.SafeName(el)) != null;
                    });
                    if (heading != null)
                    {
                        toolName = GeminiUISelectors.ExtractToolConfirmationName(UiaCore.SafeName(heading));
                    }
                }
                if (string.IsNullOrEmpty(toolName)) continue;

                res.detectedToolName = toolName;
                if (allowedTools == null || !allowedTools.Contains(toolName))
                {
                    return res;
                }
                if (string.IsNullOrEmpty(projectDir) || string.IsNullOrEmpty(expectedDevIno) ||
                    !AccountAndFolders.VerifyProjectDevInoStrict(projectDir, expectedDevIno))
                {
                    res.error = "Project directory dev:ino check failed before auto-approval; falling back to manual confirmation.";
                    return res;
                }

                List<IUIAutomationElement> btns = new List<IUIAutomationElement>();
                UiaCore.FindAll(walker, card, 8, delegate(IUIAutomationElement el) {
                    return UiaCore.SafeControlType(el) == UiaCore.CT_Button && UiaCore.SafeIsEnabled(el);
                }, btns, 20);

                List<ButtonSpec> specs = new List<ButtonSpec>();
                for (int b = 0; b < btns.Count; b++)
                {
                    specs.Add(new ButtonSpec(
                        UiaCore.SafeAutomationId(btns[b]),
                        UiaCore.SafeName(btns[b]),
                        UiaCore.SafeAriaProperties(btns[b]),
                        btns[b]));
                }

                string pickErr;
                int chosenIdx = PickAllowOnceButtonIndex(specs, out pickErr);
                if (chosenIdx < 0)
                {
                    res.error = pickErr ?? "No safe Allow Once button found on confirmation card.";
                    return res;
                }

                if (prePressGuard != null)
                {
                    string gErr = prePressGuard();
                    if (!string.IsNullOrEmpty(gErr))
                    {
                        res.error = gErr;
                        res.accountDrift = gErr.IndexOf("account", StringComparison.OrdinalIgnoreCase) >= 0;
                        return res;
                    }
                }

                if (UiaCore.InvokeElement(specs[chosenIdx].element))
                {
                    res.approvedToolName = toolName;
                }
                else
                {
                    res.error = "Failed to invoke Allow Once button on confirmation card.";
                }
                return res;
            }
            return res;
        }
    }
}
