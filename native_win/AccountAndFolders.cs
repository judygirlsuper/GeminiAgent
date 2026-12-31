using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Web.Script.Serialization;

namespace GeminiAgentUia
{
    public sealed class AccountFolderContext
    {
        public string state;
        public string alias;
        public List<string> connectedFolders;
        public Dictionary<string, List<string>> byChat;
        public string error;

        public AccountFolderContext()
        {
            connectedFolders = new List<string>();
            byChat = new Dictionary<string, List<string>>(StringComparer.OrdinalIgnoreCase);
        }
    }

    public static class AccountAndFolders
    {
        [StructLayout(LayoutKind.Sequential)]
        private struct BY_HANDLE_FILE_INFORMATION
        {
            public uint dwFileAttributes;
            public System.Runtime.InteropServices.ComTypes.FILETIME ftCreationTime;
            public System.Runtime.InteropServices.ComTypes.FILETIME ftLastAccessTime;
            public System.Runtime.InteropServices.ComTypes.FILETIME ftLastWriteTime;
            public uint dwVolumeSerialNumber;
            public uint nFileSizeHigh;
            public uint nFileSizeLow;
            public uint nNumberOfLinks;
            public uint nFileIndexHigh;
            public uint nFileIndexLow;
        }

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern uint GetFileAttributesW(string lpFileName);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern IntPtr CreateFileW(
            string lpFileName,
            uint dwDesiredAccess,
            uint dwShareMode,
            IntPtr lpSecurityAttributes,
            uint dwCreationDisposition,
            uint dwFlagsAndAttributes,
            IntPtr hTemplateFile);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool GetFileInformationByHandle(IntPtr hFile, out BY_HANDLE_FILE_INFORMATION lpFileInformation);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool CloseHandle(IntPtr hObject);

        private const uint INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF;
        private const uint FILE_ATTRIBUTE_DIRECTORY = 0x00000010;
        private const uint FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400;
        private const uint FILE_READ_ATTRIBUTES = 0x0080;
        private const uint FILE_SHARE_READ = 0x00000001;
        private const uint FILE_SHARE_WRITE = 0x00000002;
        private const uint FILE_SHARE_DELETE = 0x00000004;
        private const uint OPEN_EXISTING = 3;
        private const uint FILE_FLAG_BACKUP_SEMANTICS = 0x02000000;
        private const uint FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000;
        private const int ERROR_FILE_NOT_FOUND = 2;
        private const int ERROR_PATH_NOT_FOUND = 3;
        private const int MAX_METADATA_FILE_BYTES = 16 * 1024 * 1024;
        private static readonly IntPtr INVALID_HANDLE_VALUE = new IntPtr(-1);

        private static byte[] ReadRegularFileBytesShared(string path, out bool notFound, out string err)
        {
            notFound = false;
            err = null;
            uint attrs = GetFileAttributesW(path);
            if (attrs == INVALID_FILE_ATTRIBUTES)
            {
                int werr = Marshal.GetLastWin32Error();
                if (werr == ERROR_FILE_NOT_FOUND || werr == ERROR_PATH_NOT_FOUND)
                {
                    notFound = true;
                    return null;
                }
                err = string.Format("Win32 attribute check failed (winerr={0})", werr);
                return null;
            }
            if ((attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0 || (attrs & FILE_ATTRIBUTE_DIRECTORY) != 0)
            {
                err = "Metadata path is a reparse point or directory.";
                return null;
            }
            try
            {
                using (FileStream fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
                {
                    if (fs.Length > MAX_METADATA_FILE_BYTES)
                    {
                        err = string.Format("Metadata file exceeds {0} bytes.", MAX_METADATA_FILE_BYTES);
                        return null;
                    }
                    int total = (int)fs.Length;
                    byte[] buf = new byte[total];
                    int read = 0;
                    while (read < total)
                    {
                        int n = fs.Read(buf, read, total - read);
                        if (n <= 0) break;
                        read += n;
                    }
                    if (read != total)
                    {
                        byte[] trimmed = new byte[read];
                        Buffer.BlockCopy(buf, 0, trimmed, 0, read);
                        return trimmed;
                    }
                    return buf;
                }
            }
            catch (Exception ex)
            {
                err = ex.Message;
                return null;
            }
        }

        public static string CanonicalPath(string raw)
        {
            if (string.IsNullOrEmpty(raw)) return "";
            string s = raw.Trim();
            if (s == "~")
            {
                s = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
            }
            else if (s.StartsWith("~/") || s.StartsWith("~\\"))
            {
                s = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), s.Substring(2));
            }
            try
            {
                s = Path.GetFullPath(s);
            }
            catch
            {
                return s;
            }
            // Normalize drive letter to uppercase for consistent comparison
            if (s.Length >= 2 && s[1] == ':')
            {
                s = char.ToUpperInvariant(s[0]) + s.Substring(1);
            }
            string root = Path.GetPathRoot(s);
            if (!string.IsNullOrEmpty(root) && !string.Equals(s, root, StringComparison.OrdinalIgnoreCase))
            {
                s = s.TrimEnd('\\', '/');
            }
            return s;
        }

        public static bool IsAllowedMountRoot(string path)
        {
            if (string.IsNullOrEmpty(path)) return false;
            string canon = CanonicalPath(path);
            string root = Path.GetPathRoot(canon);
            if (string.IsNullOrEmpty(root)) return false;
            // Reject drive roots (C:\, D:\) and UNC roots
            if (string.Equals(canon.TrimEnd('\\'), root.TrimEnd('\\'), StringComparison.OrdinalIgnoreCase))
            {
                return false;
            }
            // Reject C:\Users and temp roots
            string usersDir = CanonicalPath(Path.Combine(root, "Users"));
            if (string.Equals(canon, usersDir, StringComparison.OrdinalIgnoreCase))
            {
                return false;
            }
            string tempDir = CanonicalPath(Path.GetTempPath());
            if (string.Equals(canon, tempDir, StringComparison.OrdinalIgnoreCase))
            {
                return false;
            }
            return true;
        }

        public static bool IsPathUnder(string targetCanonical, string rootCanonical)
        {
            if (!IsAllowedMountRoot(rootCanonical)) return false;
            string t = CanonicalPath(targetCanonical);
            string r = CanonicalPath(rootCanonical);
            if (string.Equals(t, r, StringComparison.OrdinalIgnoreCase)) return true;
            string prefix = r.EndsWith("\\") ? r : (r + "\\");
            return t.StartsWith(prefix, StringComparison.OrdinalIgnoreCase);
        }

        public static string FindBestConnectedRoot(string targetCanonical, List<string> roots)
        {
            string best = null;
            for (int i = 0; i < roots.Count; i++)
            {
                string r = CanonicalPath(roots[i]);
                if (!IsPathUnder(targetCanonical, r)) continue;
                if (best == null || r.Length > best.Length)
                {
                    best = r;
                }
            }
            return best;
        }

        public static bool HasDuplicateFolderBasename(string targetCanonical, List<string> connectedFolders)
        {
            string baseName = Path.GetFileName(CanonicalPath(targetCanonical));
            if (string.IsNullOrEmpty(baseName)) return false;
            HashSet<string> matches = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            for (int i = 0; i < connectedFolders.Count; i++)
            {
                string c = CanonicalPath(connectedFolders[i]);
                if (string.Equals(Path.GetFileName(c), baseName, StringComparison.OrdinalIgnoreCase))
                {
                    matches.Add(c);
                }
            }
            return matches.Count > 1;
        }

        public static bool MatchesExpectedAccount(string expected, string actual)
        {
            if (string.IsNullOrEmpty(expected)) return true;
            if (string.IsNullOrEmpty(actual)) return false;
            return string.Equals(expected.Trim(), actual.Trim(), StringComparison.Ordinal);
        }

        public static bool VerifyProjectDevInoStrict(string projectDir, string expectedDevIno)
        {
            if (string.IsNullOrEmpty(projectDir) || string.IsNullOrEmpty(expectedDevIno)) return false;
            string canon = CanonicalPath(projectDir);
            uint attrs = GetFileAttributesW(canon);
            if (attrs == INVALID_FILE_ATTRIBUTES) return false;
            if ((attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0) return false;
            if ((attrs & FILE_ATTRIBUTE_DIRECTORY) == 0) return false;

            IntPtr h = CreateFileW(
                canon,
                FILE_READ_ATTRIBUTES,
                FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                IntPtr.Zero,
                OPEN_EXISTING,
                FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                IntPtr.Zero);
            if (h == INVALID_HANDLE_VALUE) return false;
            try
            {
                BY_HANDLE_FILE_INFORMATION info;
                if (!GetFileInformationByHandle(h, out info)) return false;
                if ((info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0) return false;
                if ((info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) == 0) return false;
                ulong fileIndex = (((ulong)info.nFileIndexHigh) << 32) | info.nFileIndexLow;
                string actual = string.Format("{0}:{1}", info.dwVolumeSerialNumber, fileIndex);
                return string.Equals(actual, expectedDevIno.Trim(), StringComparison.Ordinal);
            }
            finally
            {
                CloseHandle(h);
            }
        }

        // Strict Protobuf field 4 parser (argo.auth.AccountManagerConfig.active_user_alias)
        private static bool ReadProtobufVarint(byte[] bytes, ref int offset, out ulong result)
        {
            result = 0;
            int shift = 0;
            while (offset < bytes.Length)
            {
                byte b = bytes[offset++];
                if (shift == 63 && b > 1) return false;
                result |= ((ulong)(b & 0x7F)) << shift;
                if ((b & 0x80) == 0) return true;
                shift += 7;
                if (shift > 63) return false;
            }
            return false;
        }

        public static string ParseActiveUserAliasFromAccountConfigData(byte[] bytes)
        {
            if (bytes == null || bytes.Length == 0) return null;
            int offset = 0;
            string activeAlias = null;

            while (offset < bytes.Length)
            {
                ulong tag;
                if (!ReadProtobufVarint(bytes, ref offset, out tag)) return null;
                ulong fieldNumber = tag >> 3;
                ulong wireType = tag & 0x7;
                if (fieldNumber == 0) return null;

                if (wireType == 0)
                {
                    ulong dummy;
                    if (!ReadProtobufVarint(bytes, ref offset, out dummy)) return null;
                }
                else if (wireType == 1)
                {
                    if (bytes.Length - offset < 8) return null;
                    offset += 8;
                }
                else if (wireType == 2)
                {
                    ulong lenU64;
                    if (!ReadProtobufVarint(bytes, ref offset, out lenU64)) return null;
                    if (lenU64 > (ulong)(bytes.Length - offset)) return null;
                    int len = (int)lenU64;
                    int start = offset;
                    offset += len;
                    if (fieldNumber == 4)
                    {
                        if (len == 0)
                        {
                            activeAlias = null;
                        }
                        else
                        {
                            string raw;
                            try
                            {
                                raw = new UTF8Encoding(false, true).GetString(bytes, start, len);
                            }
                            catch
                            {
                                return null;
                            }
                            string trimmed = raw.Trim();
                            if (trimmed.Length == 0 || !string.Equals(trimmed, raw, StringComparison.Ordinal)) return null;
                            for (int k = 0; k < trimmed.Length; k++)
                            {
                                if (trimmed[k] < 0x21 || trimmed[k] > 0x7E) return null;
                            }
                            activeAlias = trimmed;
                        }
                    }
                }
                else if (wireType == 5)
                {
                    if (bytes.Length - offset < 4) return null;
                    offset += 4;
                }
                else
                {
                    return null;
                }
            }
            return activeAlias;
        }

        private static string AccountConfigPath()
        {
            string custom = Environment.GetEnvironmentVariable("GEMINI_AGENT_ACCOUNT_CONFIG");
            if (custom != null)
            {
                string trimmed = custom.Trim();
                return trimmed.Length == 0 ? null : CanonicalPath(trimmed);
            }
            string customJson = Environment.GetEnvironmentVariable("GEMINI_AGENT_CONNECTED_FOLDERS_JSON");
            if (!string.IsNullOrEmpty(customJson) && customJson.Trim().Length > 0)
            {
                return null;
            }
            return AppPaths.DefaultAccountConfigPath();
        }

        private static string ConnectedFoldersJsonPath()
        {
            string custom = Environment.GetEnvironmentVariable("GEMINI_AGENT_CONNECTED_FOLDERS_JSON");
            if (!string.IsNullOrEmpty(custom) && custom.Trim().Length > 0)
            {
                return CanonicalPath(custom);
            }
            return AppPaths.DefaultConnectedFoldersJsonPath();
        }

        public static AccountFolderContext ResolveAccountAndConnectedFolders()
        {
            string parsedAlias = null;
            string envAlias = Environment.GetEnvironmentVariable("GEMINI_AGENT_USER_ALIAS");
            if (!string.IsNullOrEmpty(envAlias) && envAlias.Trim().Length > 0)
            {
                parsedAlias = envAlias.Trim();
            }
            else
            {
                string cfgPath = AccountConfigPath();
                if (!string.IsNullOrEmpty(cfgPath))
                {
                    bool cfgNotFound;
                    string cfgReadErr;
                    byte[] cfgData = ReadRegularFileBytesShared(cfgPath, out cfgNotFound, out cfgReadErr);
                    if (!cfgNotFound)
                    {
                        if (cfgReadErr != null)
                        {
                            AccountFolderContext cfgErrCtx = new AccountFolderContext();
                            cfgErrCtx.state = AccountStateNames.AmbiguousOrMissing;
                            cfgErrCtx.error = "Unable to read Gemini account_config: " + cfgReadErr;
                            return cfgErrCtx;
                        }
                        parsedAlias = ParseActiveUserAliasFromAccountConfigData(cfgData);
                        if (string.IsNullOrEmpty(parsedAlias))
                        {
                            AccountFolderContext cfgBadCtx = new AccountFolderContext();
                            cfgBadCtx.state = AccountStateNames.AmbiguousOrMissing;
                            cfgBadCtx.error = "Gemini account_config is present but contains no valid active_user_alias (signed out or malformed); refusing single-account fallback.";
                            return cfgBadCtx;
                        }
                    }
                }
            }

            string jsonPath = ConnectedFoldersJsonPath();
            bool jsonNotFound;
            string jsonReadErr;
            byte[] jsonBytes = ReadRegularFileBytesShared(jsonPath, out jsonNotFound, out jsonReadErr);
            if (jsonNotFound)
            {
                if (!string.IsNullOrEmpty(parsedAlias))
                {
                    AccountFolderContext ctxNoFile = new AccountFolderContext();
                    ctxNoFile.state = AccountStateNames.Resolved;
                    ctxNoFile.alias = parsedAlias;
                    return ctxNoFile;
                }
                AccountFolderContext errCtx = new AccountFolderContext();
                errCtx.state = AccountStateNames.AmbiguousOrMissing;
                errCtx.error = "Unable to read Gemini connected_folders.json or active account_config; refusing dispatch without cross-account fallback.";
                return errCtx;
            }
            if (jsonReadErr != null)
            {
                AccountFolderContext readErrCtx = new AccountFolderContext();
                readErrCtx.state = AccountStateNames.AmbiguousOrMissing;
                readErrCtx.error = "Unable to read connected_folders.json: " + jsonReadErr;
                return readErrCtx;
            }

            try
            {
                string rawJson = new UTF8Encoding(false, true).GetString(jsonBytes);
                return ParseConnectedFoldersJson(rawJson, parsedAlias);
            }
            catch (Exception ex)
            {
                AccountFolderContext errCtx = new AccountFolderContext();
                errCtx.state = AccountStateNames.AmbiguousOrMissing;
                errCtx.error = "Failed to parse connected_folders.json: " + ex.Message;
                return errCtx;
            }
        }

        public static AccountFolderContext ParseConnectedFoldersJson(string rawJson, string activeAliasHint)
        {
            JavaScriptSerializer js = new JavaScriptSerializer();
            Dictionary<string, object> root = js.DeserializeObject(rawJson) as Dictionary<string, object>;
            if (root == null)
            {
                AccountFolderContext bad = new AccountFolderContext();
                bad.state = AccountStateNames.AmbiguousOrMissing;
                bad.error = "connected_folders.json root is not a JSON object.";
                return bad;
            }

            object accountsObj;
            Dictionary<string, object> accounts = null;
            if (root.TryGetValue("accounts", out accountsObj))
            {
                accounts = accountsObj as Dictionary<string, object>;
            }
            if (accounts == null || accounts.Count == 0)
            {
                if (!string.IsNullOrEmpty(activeAliasHint))
                {
                    AccountFolderContext emptyCtx = new AccountFolderContext();
                    emptyCtx.state = AccountStateNames.Resolved;
                    emptyCtx.alias = activeAliasHint;
                    return emptyCtx;
                }
                AccountFolderContext miss = new AccountFolderContext();
                miss.state = AccountStateNames.AmbiguousOrMissing;
                miss.error = "No accounts recorded in connected_folders.json.";
                return miss;
            }

            Dictionary<string, object> matchedEntry = null;
            string matchedAlias = null;
            int matchCount = 0;

            if (!string.IsNullOrEmpty(activeAliasHint))
            {
                foreach (KeyValuePair<string, object> kv in accounts)
                {
                    Dictionary<string, object> entry = kv.Value as Dictionary<string, object>;
                    if (entry == null) continue;
                    string ua = GetDictString(entry, "userAlias");
                    if (string.Equals(ua, activeAliasHint, StringComparison.Ordinal))
                    {
                        matchedEntry = entry;
                        matchedAlias = ua;
                        matchCount++;
                    }
                }
                if (matchCount == 1 && matchedEntry != null)
                {
                    return BuildContextFromEntry(matchedEntry, AccountStateNames.Resolved, matchedAlias);
                }
                if (matchCount > 1)
                {
                    AccountFolderContext amb = new AccountFolderContext();
                    amb.state = AccountStateNames.AmbiguousOrMissing;
                    amb.error = string.Format("Multiple entries matched active account alias '{0}' in connected_folders.json.", activeAliasHint);
                    return amb;
                }
                // Active alias resolved from account_config but not yet mounted any folder in connected_folders.json
                AccountFolderContext resEmpty = new AccountFolderContext();
                resEmpty.state = AccountStateNames.Resolved;
                resEmpty.alias = activeAliasHint;
                return resEmpty;
            }

            if (accounts.Count == 1)
            {
                foreach (KeyValuePair<string, object> kv in accounts)
                {
                    Dictionary<string, object> entry = kv.Value as Dictionary<string, object>;
                    if (entry == null) break;
                    string ua = GetDictString(entry, "userAlias");
                    if (string.IsNullOrEmpty(ua)) ua = "default";
                    return BuildContextFromEntry(entry, AccountStateNames.SingleAccountVerified, ua);
                }
            }

            AccountFolderContext multi = new AccountFolderContext();
            multi.state = AccountStateNames.AmbiguousOrMissing;
            multi.error = string.Format("Unable to determine active Gemini account ({0} accounts in connected_folders.json); refusing to merge multi-account folders.", accounts.Count);
            return multi;
        }

        private static AccountFolderContext BuildContextFromEntry(Dictionary<string, object> entry, string state, string alias)
        {
            AccountFolderContext ctx = new AccountFolderContext();
            ctx.state = state;
            ctx.alias = alias;

            HashSet<string> mountedSet = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            object mountedObj;
            if (entry.TryGetValue("mounted", out mountedObj) && mountedObj is IEnumerable)
            {
                foreach (object item in (IEnumerable)mountedObj)
                {
                    string s = item as string;
                    if (string.IsNullOrEmpty(s)) continue;
                    string canon = CanonicalPath(s);
                    if (IsAllowedMountRoot(canon))
                    {
                        mountedSet.Add(canon);
                    }
                }
            }
            ctx.connectedFolders = new List<string>(mountedSet);
            ctx.connectedFolders.Sort(StringComparer.OrdinalIgnoreCase);

            object byChatObj;
            if (entry.TryGetValue("byChat", out byChatObj) && byChatObj is Dictionary<string, object>)
            {
                Dictionary<string, object> byChatDict = (Dictionary<string, object>)byChatObj;
                foreach (KeyValuePair<string, object> kv in byChatDict)
                {
                    string normId = GeminiUISelectors.NormalizeConversationId(kv.Key);
                    List<string> paths = new List<string>();
                    if (kv.Value is IEnumerable)
                    {
                        foreach (object pObj in (IEnumerable)kv.Value)
                        {
                            string ps = pObj as string;
                            if (!string.IsNullOrEmpty(ps))
                            {
                                paths.Add(CanonicalPath(ps));
                            }
                        }
                    }
                    ctx.byChat[normId] = paths;
                }
            }
            return ctx;
        }

        private static string GetDictString(Dictionary<string, object> d, string key)
        {
            object v;
            if (d.TryGetValue(key, out v) && v is string) return ((string)v).Trim();
            return "";
        }
    }
}
