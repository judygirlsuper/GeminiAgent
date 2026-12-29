"""交付协议安全边界（防软链接/质量正则修复/不可变快照）与 Git Worktree 完整导出测试。"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from gemini_agent.protocol import (
    build_dispatch_prompt,
    check_result_delivered,
    check_result_quality,
    expected_done_marker,
    extract_prompt_mentions,
    freeze_immutable_snapshot,
    prepare_ipc_bundle,
    read_immutable_snapshot_page,
)
from gemini_agent.worktree import WorktreeError, create_worktree, export_worktree_patch


def _git(cwd: Path, *args: str) -> None:
    res = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"git {args} failed: {res.stderr}")


class TestProtocolAndWorktree(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ga-proto-test-"))
        self.mount = self.tmp / "mount"
        self.repo = self.mount / "repo"
        self.mount.mkdir()
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "Tester")
        (self.repo / "hello.txt").write_text("line1\nline2\n", encoding="utf-8")
        (self.repo / "bin.dat").write_bytes(b"\x00\x01\x02\x03")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "init")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ipc_outside_repo_and_symlink_escape_blocked(self) -> None:
        bundle = prepare_ipc_bundle(
            canonical_mount=str(self.mount),
            canonical_project=str(self.repo),
            work_dir=str(self.repo),
            task_id="t1",
            attempt_id="a1",
            brief_text="请完成测试",
            caller_id="c1",
            isolation_mode="none",
        )
        self.assertFalse(bundle.ipc_inside_repo)
        # 挂载根等于仓根时如实报告 ipc_inside_repo=True
        bundle_in = prepare_ipc_bundle(
            canonical_mount=str(self.repo),
            canonical_project=str(self.repo),
            work_dir=str(self.repo),
            task_id="t2",
            attempt_id="a1",
            brief_text="x",
            caller_id="c1",
            isolation_mode="none",
        )
        self.assertTrue(bundle_in.ipc_inside_repo)

        # 伪造软链接指向仓库外敏感文件 -> 必须被拒绝（Windows 非管理员/未开开发者模式不支持文件 symlink，由 test_windows_compat 覆盖 NTFS Junction）
        if os.name == "posix":
            secret = self.tmp / "secret.txt"
            secret.write_text("TOP_SECRET\nDONE:t1:a1\n", encoding="utf-8")
            bundle.result_path.symlink_to(secret)
            ok, reason, content = check_result_delivered(
                bundle.result_path,
                ipc_root=bundle.ipc_root,
                task_id="t1",
                attempt_id="a1",
            )
            self.assertFalse(ok)
            self.assertIn("unsafe_result_file", reason)
            self.assertEqual(content, "")

    def test_done_marker_rejects_empty_body_and_quality_regex_fixed(self) -> None:
        bundle = prepare_ipc_bundle(
            canonical_mount=str(self.mount),
            canonical_project=str(self.repo),
            work_dir=str(self.repo),
            task_id="t3",
            attempt_id="a3",
            brief_text="## 怎么算过\n运行 pytest 测试通过\n",
            caller_id="c1",
            isolation_mode="none",
        )
        # 单独一行 DONE 或无本轮身份标记的裸 DONE 均必须判失败
        bundle.result_path.write_text("DONE\n", encoding="utf-8")
        ok, _, _ = check_result_delivered(bundle.result_path, ipc_root=bundle.ipc_root, task_id="t3", attempt_id="a3")
        self.assertFalse(ok)
        bundle.result_path.write_text("只有正文\nDONE\n", encoding="utf-8")
        ok_legacy, _, _ = check_result_delivered(bundle.result_path, ipc_root=bundle.ipc_root, task_id="t3", attempt_id="a3")
        self.assertFalse(ok_legacy)

        # 合法正文 + 身份标记通过交付校验
        marker = expected_done_marker("t3", "a3")
        bad_quality_text = (
            "状态: ok\n"
            "## 结果\n完成了 2 项改动\n"
            "## 改动\n- hello.txt\n"
            "## 验证\n未执行\n"
            "## 没做完\n无\n"
            "## 要我接手\n无\n"
            f"{marker}\n"
        )
        bundle.result_path.write_text(bad_quality_text, encoding="utf-8")
        ok2, reason2, txt2 = check_result_delivered(bundle.result_path, ipc_root=bundle.ipc_root, task_id="t3", attempt_id="a3")
        self.assertTrue(ok2)
        self.assertEqual(reason2, "delivered_exact_marker")

        # 关键回归：结果段虽然有数字 "2"，但「验证」段是"未执行"，质量门禁必须判不通过（原版 regex bug 会误判通过！）
        q_ok, q_issues = check_result_quality(txt2, "## 怎么算过\n运行 pytest 测试通过\n", self.repo)
        self.assertFalse(q_ok)
        self.assertTrue(any("验证" in i for i in q_issues))

        # 不可变快照分页：即使原文件后续被改写，快照分页不受影响
        snap_res, _ = freeze_immutable_snapshot(
            snapshots_root=self.tmp / "snaps",
            task_id="t3",
            attempt_id="a3",
            result_text="ABCDEFGHIJ",
            receipt_data={"state": "completed"},
        )
        bundle.result_path.write_text("MUTATED", encoding="utf-8")
        p1 = read_immutable_snapshot_page(snap_res, offset_chars=0, max_chars=4)
        p2 = read_immutable_snapshot_page(snap_res, offset_chars=p1["next_offset_chars"], max_chars=10)
        self.assertEqual(p1["content"], "ABCD")
        self.assertTrue(p1["truncated"])
        self.assertEqual(p2["content"], "EFGHIJ")
        self.assertFalse(p2["truncated"])

    def test_worktree_dirty_reject_and_full_export_roundtrip(self) -> None:
        # 脏工作区默认拒绝
        (self.repo / "dirty.tmp").write_text("unsaved", encoding="utf-8")
        with self.assertRaises(WorktreeError):
            create_worktree(canonical_mount=str(self.mount), canonical_project=str(self.repo), task_id="wt_dirty")
        (self.repo / "dirty.tmp").unlink()

        sess = create_worktree(canonical_mount=str(self.mount), canonical_project=str(self.repo), task_id="wt_ok")
        wt = Path(sess.worktree_path)
        self.assertTrue(wt.is_dir())

        # 同时制造 4 种变动：修改已有文件 + 修改二进制 + 在 detached HEAD 新建 commit + 未跟踪新文件
        (wt / "hello.txt").write_text("line1\nchanged\n", encoding="utf-8")
        _git(wt, "add", "hello.txt")
        _git(wt, "commit", "-m", "agent commit in detached head")
        (wt / "bin.dat").write_bytes(b"\x00\xFF\xFE\x03\x04")
        (wt / "brand_new.py").write_text("def added():\n    return 42\n", encoding="utf-8")

        exp = export_worktree_patch(sess, auto_cleanup=True)
        self.assertTrue(exp.ok)
        self.assertTrue(exp.apply_verified)
        self.assertFalse(exp.preserved)
        self.assertFalse(wt.exists())  # 校验通过后自动清理
        self.assertEqual(len(exp.extra_commits), 1)
        self.assertIn("brand_new.py", exp.untracked_files)
        self.assertIn("brand_new.py", exp.changed_files)
        self.assertIn("hello.txt", exp.changed_files)
        self.assertIn("bin.dat", exp.changed_files)

        # 将导出的补丁应用回原主仓库，验证 3 类改动字节级 100% 还原！
        patch_file = self.tmp / "out.patch"
        patch_file.write_bytes(exp.patch_bytes)
        _git(self.repo, "apply", str(patch_file))
        self.assertEqual((self.repo / "hello.txt").read_text(encoding="utf-8"), "line1\nchanged\n")
        self.assertEqual((self.repo / "bin.dat").read_bytes(), b"\x00\xFF\xFE\x03\x04")
        self.assertEqual((self.repo / "brand_new.py").read_text(encoding="utf-8"), "def added():\n    return 42\n")

    def test_extract_prompt_mentions_and_dispatch_prompt_formatting(self) -> None:
        known = ["sample-ssh-mcp", "demo-sync-mcp", "dataclass"]
        brief = (
            "请先用 sample-ssh-mcp 检查主机状态，再结合 @Gmail. 与 `@DEMO-SYNC-MCP` 汇总结果；\n"
            "注意排除邮箱 dev@example.com、模型标记 model-v2@128k、scoped 包 @types/node、"
            "属性链 @pytest.mark.parametrize 以及装饰器 @MainActor / @override，\n"
            "但已注册的自定义 MCP 即使与停用词同名（@dataclass）也必须保留。\n"
        )
        mentions = extract_prompt_mentions(brief, known_custom_mcps=known)
        # 显式 @mention 在前（并归一化到已注册自定义 MCP 的大小写），随后补齐裸出现的已知自定义 MCP
        self.assertEqual(mentions, ["Gmail", "demo-sync-mcp", "dataclass", "sample-ssh-mcp"])

        # 无关装饰器与邮箱全部忽略
        noise_only = "联系 user@corp.io 使用 @types/node @property @MainActor @pytest.mark @v1.2"
        self.assertEqual(extract_prompt_mentions(noise_only, known_custom_mcps=["sample-ssh-mcp"]), [])

        bundle = prepare_ipc_bundle(
            canonical_mount=str(self.mount),
            canonical_project=str(self.repo),
            work_dir=str(self.repo),
            task_id="task_m1",
            attempt_id="att_m1",
            brief_text=brief,
            caller_id="c1",
            isolation_mode="none",
        )
        # 无 mentions、无 quality_gate 时不加前缀也不加质量门禁提示
        plain_prompt = build_dispatch_prompt(
            bundle=bundle,
            work_dir=str(self.repo),
            task_id="task_m1",
            attempt_id="att_m1",
        )
        self.assertTrue(plain_prompt.startswith("【独立新任务】"))
        self.assertNotIn("本次已开启质量门禁", plain_prompt)

        # 带 mentions + enable_quality_gate=True 时：@mention 前置于句首，并附带五章节规范说明
        rich_prompt = build_dispatch_prompt(
            bundle=bundle,
            work_dir=str(self.repo),
            task_id="task_m1",
            attempt_id="att_m1",
            mentions=["sample-ssh-mcp", "@Gmail", "sample-ssh-mcp", "bad/name"],
            enable_quality_gate=True,
        )
        self.assertTrue(rich_prompt.startswith("@sample-ssh-mcp @Gmail 【独立新任务】"))
        self.assertNotIn("bad/name", rich_prompt)
        self.assertIn("本次已开启质量门禁", rich_prompt)
        for sec in ("## 结果", "## 改动", "## 验证", "## 没做完", "## 要我接手"):
            self.assertIn(sec, rich_prompt)


if __name__ == "__main__":
    unittest.main()
