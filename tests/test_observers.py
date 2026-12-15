"""只读辅助观测器测试：日志轮转/半行、ChatInfo2 WAL 拷贝只读与 CoreData 2001 纪元、设置库多行 unknown。"""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from gemini_agent.observers.chatinfo_meta import (
    COREDATA_EPOCH_OFFSET_SEC,
    ChatInfoMetaObserver,
    coredata_ts_to_unix,
    inspect_app_settings_readonly,
    inspect_local_mcp_servers_readonly,
)
from gemini_agent.observers.diagnostic_log import DiagnosticLogObserver


class TestObservers(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ga-obs-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_diagnostic_log_partial_line_and_rotation(self) -> None:
        log_dir = self.tmp / "Logs"
        log_dir.mkdir()
        f1 = log_dir / "diagnostic20261214-000001-AAAA.log"
        f1.write_text("old line finishGenerateResponse(isMessageTreeCompleted=true)\n", encoding="utf-8")

        obs = DiagnosticLogObserver(log_dir)
        prime = obs.prime_to_tail()
        self.assertTrue(prime["available"])

        # 追加大量 treeComplete=false（绝不应触发 wake_recheck）+ 一个半行
        with f1.open("a", encoding="utf-8") as fh:
            fh.write("12-14 [Stream] finishGenerateResponse treeComplete=false\n")
            fh.write("12-14 [Stream] finishGenerateResponse(isMessage")
        sig1 = obs.poll()
        self.assertFalse(sig1.wake_recheck)
        self.assertEqual(sig1.metrics["stream_active_frames"], 1)

        # 补齐半行 -> 触发 wake_recheck 提示
        with f1.open("a", encoding="utf-8") as fh:
            fh.write("TreeCompleted=true)\n")
        sig2 = obs.poll()
        self.assertTrue(sig2.wake_recheck)
        self.assertIn("stream_tree_completed_hint", sig2.hints)

        # 模拟日志轮转出新文件
        f2 = log_dir / "diagnostic20261214-000002-BBBB.log"
        f2.write_text("12-14 [Quota] Recorded client-observed Remy quota exhaustion for standard-chat fallback\n", encoding="utf-8")
        sig3 = obs.poll()
        self.assertTrue(sig3.metrics["rotated"])
        self.assertTrue(sig3.wake_recheck)
        self.assertIn("quota_or_downgrade_hint", sig3.hints)

    def test_chatinfo_wal_readonly_and_duplicate_index_handling(self) -> None:
        acct_dir = self.tmp / "Gemini" / "user2"
        acct_dir.mkdir(parents=True)
        store = acct_dir / "ChatInfo2.store"

        conn = sqlite3.connect(str(store), isolation_level=None)
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute(
            "CREATE TABLE ZCHATINFOSTOREDMODEL (Z_PK INTEGER PRIMARY KEY, ZLASTUPDATEDTIME TIMESTAMP, ZCHATUUID VARCHAR, ZROBINCONVERSATIONID VARCHAR, ZENCRYPTEDPROTOBYTES BLOB)"
        )
        conn.execute(
            "CREATE TABLE ZCHATMESSAGESTOREDMODEL (Z_PK INTEGER PRIMARY KEY, ZBYTESIZE INTEGER, ZHASTASKARTIFACTS INTEGER, ZISUSERTURN INTEGER, ZMESSAGEINDEX INTEGER, ZCREATEDTIME TIMESTAMP, ZCHATUUID VARCHAR, ZMESSAGEUUID VARCHAR, ZENCRYPTEDPROTOBYTES BLOB)"
        )
        # CoreData 2001 纪元时间（787000000 -> 2025/2026）
        conn.execute(
            "INSERT INTO ZCHATINFOSTOREDMODEL VALUES (1, 787000000.0, 'c_aaaaaaaaaaaaaaaa', NULL, X'DEADBEEF')"
        )
        # 故意构造重复 ZMESSAGEINDEX=0 的两条不同 ZMESSAGEUUID 用户消息，测试集合差而非 MAX(index)
        conn.execute(
            "INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES (1, 100, 0, 1, 0, 787000010.0, 'c_aaaaaaaaaaaaaaaa', 'm_u1', X'01')"
        )
        conn.execute(
            "INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES (2, 120, 0, 1, 0, 787000020.0, 'c_aaaaaaaaaaaaaaaa', 'm_u2', X'02')"
        )
        # 故意不 checkpoint，保留活跃连接模拟活 WAL
        obs = ChatInfoMetaObserver(self.tmp / "Gemini")
        probe = obs.probe_store("user2")
        self.assertEqual(probe["status"], "available")
        self.assertEqual(probe["message_rows"], 2)

        snap = obs.capture_message_uuids("user2", "sidebar.conversation.c_aaaaaaaaaaaaaaaa")
        self.assertTrue(snap["matched"])
        self.assertEqual(snap["user_uuids"], ["m_u1", "m_u2"])
        self.assertEqual(snap["latest_msg_unix"], round(787000020.0 + COREDATA_EPOCH_OFFSET_SEC, 3))
        self.assertEqual(coredata_ts_to_unix(787000000.0), round(787000000.0 + COREDATA_EPOCH_OFFSET_SEC, 3))
        conn.close()

    def test_app_settings_multi_row_returns_unknown(self) -> None:
        settings = self.tmp / "app-settings.store"
        conn = sqlite3.connect(str(settings))
        conn.execute(
            "CREATE TABLE ZPERSISTENTSETTINGS (Z_PK INTEGER PRIMARY KEY, ZENABLEADVANCEDBACKUPS INTEGER, ZPREVENTSLEEPDURINGTASKS INTEGER)"
        )
        conn.execute("INSERT INTO ZPERSISTENTSETTINGS VALUES (1, 1, 1)")
        conn.execute("INSERT INTO ZPERSISTENTSETTINGS VALUES (2, 0, 1)")
        conn.commit()
        conn.close()

        res = inspect_app_settings_readonly(settings)
        self.assertEqual(res["status"], "observed")
        self.assertTrue(res["prevent_sleep_during_tasks"])
        self.assertEqual(res["enable_advanced_backups"], "unknown_multi_row")

    def test_local_mcp_servers_readonly_filters_bundled_and_missing(self) -> None:
        # 缺失文件安全降级
        missing = inspect_local_mcp_servers_readonly(self.tmp / "nonexistent-mcp.store")
        self.assertEqual(missing["status"], "unknown")
        self.assertEqual(missing["custom_names"], [])
        self.assertEqual(missing["bundled_names"], [])

        # 构造模拟 custom-local-mcp-servers.store（含敏感列但绝不返回，仅提取 ZNAME 与 ZISBUNDLED）
        store = self.tmp / "custom-local-mcp-servers.store"
        conn = sqlite3.connect(str(store))
        conn.execute(
            "CREATE TABLE ZPERSISTENTCUSTOMLOCALMCPSERVER "
            "(Z_PK INTEGER PRIMARY KEY, ZISBUNDLED INTEGER, ZNAME VARCHAR, ZCOMMAND VARCHAR, ZENVIRONMENTVARIABLES BLOB)"
        )
        conn.execute("INSERT INTO ZPERSISTENTCUSTOMLOCALMCPSERVER VALUES (1, 1, 'BuiltInCalendar', '/usr/bin/cal', X'CAFE')")
        conn.execute("INSERT INTO ZPERSISTENTCUSTOMLOCALMCPSERVER VALUES (2, 0, 'sample-ssh-mcp', '/usr/bin/ssh-mcp', X'BEEF')")
        conn.execute("INSERT INTO ZPERSISTENTCUSTOMLOCALMCPSERVER VALUES (3, 0, 'SAMPLE-SSH-MCP', '/usr/bin/dup', X'0000')")
        conn.execute("INSERT INTO ZPERSISTENTCUSTOMLOCALMCPSERVER VALUES (4, 0, 'demo-tools-mcp', '/usr/bin/demo', X'1111')")
        conn.execute("INSERT INTO ZPERSISTENTCUSTOMLOCALMCPSERVER VALUES (5, 0, '   ', '/usr/bin/empty', NULL)")
        conn.commit()
        conn.close()

        obs = inspect_local_mcp_servers_readonly(store)
        self.assertEqual(obs["status"], "observed")
        self.assertEqual(obs["custom_names"], ["sample-ssh-mcp", "demo-tools-mcp"])
        self.assertEqual(obs["bundled_names"], ["BuiltInCalendar"])
        # 确认绝不暴露任何命令或敏感列
        self.assertNotIn("ZCOMMAND", str(obs))
        self.assertNotIn("/usr/bin/ssh-mcp", str(obs))


if __name__ == "__main__":
    unittest.main()
