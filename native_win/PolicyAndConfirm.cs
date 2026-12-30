using System;
using System.Collections.Generic;
using System.Text;
using System.Text.RegularExpressions;

namespace GeminiAgentUia
{
    public sealed class ToolConfirmInspection
    {
        public string detectedToolName;
        public string approvedToolName;
        public bool accountDrift;
        public bool scanUncertain;
        public string error;
    }

    public sealed class PrePressGuardResult
    {
        public string error;
        public bool accountDrift;
        public IUIAutomationElement liveDoc;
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

        private static bool IsExplicitAllowOnceLabel(string label)
        {
            string t = (label ?? "").Trim();
            if (t.Length == 0) return false;
            return GeminiUISelectors.ExplicitAllowOnceExactLabels.Contains(t) ||
                   GeminiUISelectors.ExplicitAllowOnceLowerLabels.Contains(t);
        }

        private static bool IsBareAllowLabel(string label)
        {
            string t = (label ?? "").Trim();
            if (t.Length == 0) return false;
            return GeminiUISelectors.BareAllowExactLabels.Contains(t) ||
                   GeminiUISelectors.BareAllowLowerLabels.Contains(t);
        }

        public static bool IsExplicitAllowOnceButton(string id, string title, string desc)
        {
            // Strict ordering: exclude negative directives, forbidden scopes, and session/permanent patterns FIRST across ALL fields
            if (ContainsNegativeAllowDirective(id, title, desc)) return false;
            if (ContainsForbiddenAllowScope(id, title, desc)) return false;
            if (IsPermanentOrSessionAllowButton(id, title, desc)) return false;

            string idTrim = (id ?? "").Trim();
            string titleTrim = (title ?? "").Trim();
            string descTrim = (desc ?? "").Trim();

            // Explicit Allow-Once (bypassing permanent-sibling proof) MUST have a visible non-empty Allow-Once title.
            if (titleTrim.Length == 0)
            {
                return false;
            }

            if (GeminiUISelectors.ExplicitAllowOnceExactIds.Contains(idTrim) ||
                GeminiUISelectors.ExplicitAllowOnceLowerIds.Contains(idTrim))
            {
                return IsExplicitAllowOnceLabel(titleTrim);
            }

            // If ID is a known technical tab_stop_* ID other than allow_once, do not let title override a conflicting ID
            if (idTrim.StartsWith(GeminiUISelectors.TechnicalButtonIdPrefix, StringComparison.OrdinalIgnoreCase) &&
                !GeminiUISelectors.BareAllowExactIds.Contains(idTrim) &&
                !GeminiUISelectors.BareAllowLowerIds.Contains(idTrim))
            {
                return false;
            }

            return IsExplicitAllowOnceLabel(titleTrim);
        }

        public static bool IsBareAllowCandidateButton(string id, string title, string desc)
        {
            if (ContainsNegativeAllowDirective(id, title, desc)) return false;
            if (ContainsForbiddenAllowScope(id, title, desc)) return false;
            if (IsPermanentOrSessionAllowButton(id, title, desc)) return false;

            string idTrim = (id ?? "").Trim();
            string titleTrim = (title ?? "").Trim();
            string descTrim = (desc ?? "").Trim();

            // If technical ID says allow_once or title is empty, demote to bare candidate
            // so PickAllowOnceButtonIndex still requires an affirmative permanent/session sibling button on the card.
            if (GeminiUISelectors.ExplicitAllowOnceExactIds.Contains(idTrim) ||
                GeminiUISelectors.ExplicitAllowOnceLowerIds.Contains(idTrim))
            {
                if (titleTrim.Length > 0)
                {
                    return IsBareAllowLabel(titleTrim);
                }
                return IsBareAllowLabel(descTrim) || IsExplicitAllowOnceLabel(descTrim);
            }

            if (GeminiUISelectors.BareAllowExactIds.Contains(idTrim) ||
                GeminiUISelectors.BareAllowLowerIds.Contains(idTrim))
            {
                if (titleTrim.Length > 0)
                {
                    return IsBareAllowLabel(titleTrim);
                }
                return IsBareAllowLabel(descTrim) || IsExplicitAllowOnceLabel(descTrim);
            }

            if (idTrim.StartsWith(GeminiUISelectors.TechnicalButtonIdPrefix, StringComparison.OrdinalIgnoreCase))
            {
                return false;
            }

            if (IsBareAllowLabel(titleTrim))
            {
                return true;
            }
            if (titleTrim.Length == 0 && (IsBareAllowLabel(descTrim) || IsExplicitAllowOnceLabel(descTrim)))
            {
                return true;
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

        public static bool TryReadButtonSpecStrict(IUIAutomationElement btn, out ButtonSpec spec)
        {
            spec = null;
            string aid;
            string name;
            string help;
            string aria;
            string legDesc;
            string legHelp;
            if (!UiaCore.TryAutomationId(btn, out aid)) return false;
            if (!UiaCore.TryName(btn, out name)) return false;
            if (!UiaCore.TryHelpText(btn, out help)) return false;
            if (!UiaCore.TryAriaProperties(btn, out aria)) return false;
            if (!UiaCore.TryLegacyDescriptionAndHelp(btn, out legDesc, out legHelp)) return false;

            StringBuilder descSb = new StringBuilder();
            AppendNonEmpty(descSb, help);
            AppendNonEmpty(descSb, legDesc);
            AppendNonEmpty(descSb, legHelp);
            AppendNonEmpty(descSb, aria);
            spec = new ButtonSpec(aid, name, descSb.ToString(), btn);
            return true;
        }

        private static void AppendNonEmpty(StringBuilder sb, string part)
        {
            if (string.IsNullOrEmpty(part)) return;
            string trimmed = part.Trim();
            if (trimmed.Length == 0) return;
            if (sb.Length > 0) sb.Append(' ');
            sb.Append(trimmed);
        }

        private static bool HasAncestorInList(
            IUIAutomation uia,
            IUIAutomationTreeWalker walker,
            IUIAutomationElement el,
            List<IUIAutomationElement> candidates)
        {
            IUIAutomationElement cur = el;
            for (int depth = 0; depth < 8; depth++)
            {
                IUIAutomationElement parent = null;
                try { parent = walker.GetParentElement(cur); } catch { parent = null; }
                if (parent == null) return false;
                for (int i = 0; i < candidates.Count; i++)
                {
                    if (UiaCore.SameElement(uia, parent, candidates[i])) return true;
                }
                cur = parent;
            }
            return false;
        }

        private static IUIAutomationElement FindTightConfirmationCardContainer(
            IUIAutomation uia,
            IUIAutomationTreeWalker walker,
            IUIAutomationElement mainDoc,
            IUIAutomationElement titleEl,
            string expectedToolName,
            out List<IUIAutomationElement> outCardButtons,
            out string err)
        {
            outCardButtons = null;
            err = null;
            IUIAutomationElement cur = titleEl;
            for (int step = 0; step < 5; step++)
            {
                if (step > 0)
                {
                    IUIAutomationElement parent = null;
                    try { parent = walker.GetParentElement(cur); } catch { parent = null; }
                    if (parent == null || UiaCore.SameElement(uia, parent, mainDoc))
                    {
                        break;
                    }
                    cur = parent;
                }

                // Card container must NEVER encompass the main composer or sidebar navigation
                if (WindowAndSidebar.FindComposerEditor(walker, cur) != null ||
                    WindowAndSidebar.FindRecentChatsNav(walker, cur) != null)
                {
                    break;
                }

                List<IUIAutomationElement> btns = new List<IUIAutomationElement>();
                bool btnScanOk = UiaCore.FindAllChecked(walker, cur, 18, delegate(IUIAutomationElement el) {
                    int ct;
                    if (!UiaCore.TryControlType(el, out ct)) return null;
                    if (ct != UiaCore.CT_Button) return false;
                    bool en;
                    if (!UiaCore.TryIsEnabled(el, out en)) return null;
                    return en;
                }, btns, 20, 300);
                if (!btnScanOk)
                {
                    err = "UIA button scan inside confirmation card failed; falling back to manual confirmation.";
                    return null;
                }
                if (btns.Count == 0)
                {
                    continue;
                }

                // Verify every confirmation title inside this tight container belongs exclusively to expectedToolName
                List<IUIAutomationElement> titlesInCard = new List<IUIAutomationElement>();
                List<string> titleNamesInCard = new List<string>();
                bool titleScanOk = UiaCore.FindAllChecked(walker, cur, 18, delegate(IUIAutomationElement el) {
                    string nm;
                    if (!UiaCore.TryName(el, out nm)) return null;
                    string extracted = GeminiUISelectors.ExtractToolConfirmationName(nm);
                    if (extracted != null)
                    {
                        titleNamesInCard.Add(extracted);
                        return true;
                    }
                    return false;
                }, titlesInCard, 8, 300);
                if (!titleScanOk || titlesInCard.Count == 0 || titleNamesInCard.Count != titlesInCard.Count)
                {
                    err = "Could not verify exclusive confirmation title ownership on card container.";
                    return null;
                }
                for (int t = 0; t < titleNamesInCard.Count; t++)
                {
                    if (!string.Equals(titleNamesInCard[t], expectedToolName, StringComparison.Ordinal))
                    {
                        err = "Confirmation container mixes multiple tool titles; refusing auto-approval.";
                        return null;
                    }
                }

                outCardButtons = btns;
                return cur;
            }
            err = "Could not isolate a tight confirmation card container with enabled action buttons.";
            return null;
        }

        private sealed class ConfirmTitleHit
        {
            public IUIAutomationElement element;
            public string toolName;

            public ConfirmTitleHit(IUIAutomationElement element, string toolName)
            {
                this.element = element;
                this.toolName = toolName;
            }
        }

        private static bool ScanDistinctConfirmationTitleElements(
            IUIAutomation uia,
            IUIAutomationTreeWalker walker,
            IUIAutomationElement doc,
            out List<ConfirmTitleHit> distinctTitleHits)
        {
            distinctTitleHits = new List<ConfirmTitleHit>();
            List<IUIAutomationElement> rawTitleEls = new List<IUIAutomationElement>();
            List<string> rawToolNames = new List<string>();
            bool docScanOk = UiaCore.FindAllChecked(walker, doc, 36, delegate(IUIAutomationElement el) {
                string nm;
                if (!UiaCore.TryName(el, out nm)) return null;
                string extracted = GeminiUISelectors.ExtractToolConfirmationName(nm);
                if (extracted != null)
                {
                    rawToolNames.Add(extracted);
                    return true;
                }
                return false;
            }, rawTitleEls, 32, 600);

            if (rawToolNames.Count != rawTitleEls.Count)
            {
                return false;
            }
            for (int i = 0; i < rawTitleEls.Count; i++)
            {
                if (!HasAncestorInList(uia, walker, rawTitleEls[i], rawTitleEls))
                {
                    distinctTitleHits.Add(new ConfirmTitleHit(rawTitleEls[i], rawToolNames[i]));
                }
            }
            return docScanOk;
        }

        public static ToolConfirmInspection InspectOrApproveToolConfirmation(
            IUIAutomation uia,
            IUIAutomationTreeWalker walker,
            IUIAutomationElement mainDoc,
            HashSet<string> allowedTools,
            string projectDir,
            string expectedDevIno,
            Func<PrePressGuardResult> prePressGuard)
        {
            ToolConfirmInspection res = new ToolConfirmInspection();
            if (uia == null || walker == null || mainDoc == null)
            {
                res.scanUncertain = true;
                res.error = "UIA context unavailable while checking for tool confirmations.";
                return res;
            }

            List<ConfirmTitleHit> distinctTitleHits;
            bool docScanOk = ScanDistinctConfirmationTitleElements(uia, walker, mainDoc, out distinctTitleHits);

            if (distinctTitleHits.Count == 0)
            {
                if (!docScanOk)
                {
                    res.scanUncertain = true;
                    res.error = "UIA tree scan incomplete while checking for tool confirmations.";
                }
                return res;
            }

            string toolName = distinctTitleHits[0].toolName;
            if (string.IsNullOrEmpty(toolName))
            {
                res.scanUncertain = true;
                res.error = "Confirmation card title could not be read reliably.";
                return res;
            }
            res.detectedToolName = toolName;

            if (!docScanOk)
            {
                res.scanUncertain = true;
                res.error = "UIA tree scan incomplete while confirmation card present; falling back to manual confirmation.";
                return res;
            }
            if (distinctTitleHits.Count > 1)
            {
                res.error = string.Format("Detected {0} simultaneous tool confirmation cards; refusing auto-approval.", distinctTitleHits.Count);
                return res;
            }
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

            IUIAutomationElement titleEl = distinctTitleHits[0].element;
            List<IUIAutomationElement> btns;
            string cardErr;
            IUIAutomationElement card = FindTightConfirmationCardContainer(
                uia, walker, mainDoc, titleEl, toolName, out btns, out cardErr);
            if (card == null || btns == null)
            {
                res.scanUncertain = true;
                res.error = cardErr ?? "Could not isolate unique confirmation card.";
                return res;
            }

            List<ButtonSpec> specs = new List<ButtonSpec>();
            for (int b = 0; b < btns.Count; b++)
            {
                ButtonSpec sp;
                if (!TryReadButtonSpecStrict(btns[b], out sp))
                {
                    res.scanUncertain = true;
                    res.error = "Failed to read all accessible metadata fields on confirmation button; falling back to manual confirmation.";
                    return res;
                }
                specs.Add(sp);
            }

            string pickErr;
            int chosenIdx = PickAllowOnceButtonIndex(specs, out pickErr);
            if (chosenIdx < 0)
            {
                res.error = pickErr ?? "No safe Allow Once button found on confirmation card.";
                return res;
            }

            ButtonSpec chosenSpec = specs[chosenIdx];

            // Final pre-click live verification: dev:ino, account + live target conversation document, AND full live card re-selection
            // (re-verifies card uniqueness, permanent/session sibling presence for bare Allow, and button identity)
            if (!AccountAndFolders.VerifyProjectDevInoStrict(projectDir, expectedDevIno))
            {
                res.error = "Project directory dev:ino changed immediately before clicking Allow Once; aborting auto-approval.";
                return res;
            }
            IUIAutomationElement liveDoc = mainDoc;
            if (prePressGuard != null)
            {
                PrePressGuardResult gRes = prePressGuard();
                if (gRes != null)
                {
                    if (!string.IsNullOrEmpty(gRes.error))
                    {
                        res.error = gRes.error;
                        res.accountDrift = gRes.accountDrift;
                        return res;
                    }
                    if (gRes.liveDoc != null)
                    {
                        liveDoc = gRes.liveDoc;
                    }
                }
            }

            List<ConfirmTitleHit> liveDistinctHits;
            bool liveDocScanOk = ScanDistinctConfirmationTitleElements(uia, walker, liveDoc, out liveDistinctHits);
            if (!liveDocScanOk || liveDistinctHits.Count != 1)
            {
                res.scanUncertain = !liveDocScanOk;
                res.error = "Confirmation card uniqueness or document scan changed immediately before click; aborting auto-approval.";
                return res;
            }
            string liveToolName = liveDistinctHits[0].toolName;
            if (string.IsNullOrEmpty(liveToolName) || !string.Equals(liveToolName, toolName, StringComparison.Ordinal))
            {
                res.scanUncertain = string.IsNullOrEmpty(liveToolName);
                res.error = "Confirmation card title changed immediately before click; aborting auto-approval.";
                return res;
            }

            List<IUIAutomationElement> liveBtns;
            string liveCardErr;
            IUIAutomationElement liveCard = FindTightConfirmationCardContainer(
                uia, walker, liveDoc, liveDistinctHits[0].element, toolName, out liveBtns, out liveCardErr);
            if (liveCard == null || liveBtns == null)
            {
                res.scanUncertain = true;
                res.error = liveCardErr ?? "Could not re-verify confirmation card container before click.";
                return res;
            }

            List<ButtonSpec> liveSpecs = new List<ButtonSpec>();
            for (int b = 0; b < liveBtns.Count; b++)
            {
                ButtonSpec lsp;
                if (!TryReadButtonSpecStrict(liveBtns[b], out lsp))
                {
                    res.scanUncertain = true;
                    res.error = "Failed to re-read confirmation card buttons immediately before click; aborting auto-approval.";
                    return res;
                }
                liveSpecs.Add(lsp);
            }

            string livePickErr;
            int liveChosenIdx = PickAllowOnceButtonIndex(liveSpecs, out livePickErr);
            if (liveChosenIdx < 0)
            {
                res.error = livePickErr ?? "Allow Once button lost full single-use authorization proof before click; aborting auto-approval.";
                return res;
            }

            ButtonSpec liveChosenSpec = liveSpecs[liveChosenIdx];
            bool liveEnabled;
            if (!UiaCore.SameElement(uia, liveChosenSpec.element, chosenSpec.element) ||
                !UiaCore.TryIsEnabled(liveChosenSpec.element, out liveEnabled) || !liveEnabled)
            {
                res.error = "Target Allow Once button identity or enabled state changed before click; aborting auto-approval.";
                return res;
            }

            bool attempted;
            string invokeDiag;
            if (UiaCore.InvokeActionButtonOnce(liveChosenSpec.element, out attempted, out invokeDiag))
            {
                res.approvedToolName = toolName;
            }
            else
            {
                res.error = "Failed to invoke Allow Once button on confirmation card: " + (invokeDiag ?? "unknown");
            }
            return res;
        }
    }
}
