#!/usr/bin/env python3
"""用户插话收件箱与 Cursor hook 脚本的回归测试

背景：AI 干活期间用户发现它走偏了，页面上发出「插话」，经收件箱（文件）交给 Cursor
的 hook，由 hook 在 AI 下一次工具调用前后送到它面前。几个必须守住的约定：

1. Python 与 hook 脚本（Node）对项目路径的规范化必须一致，否则插话写进一个目录、
   hook 却去读另一个目录，功能静默失效；
2. 每条插话只会被送达一次：hook、MCP 补发、页面撤销同时抢，rename 保证只有一个成功；
3. hook 永远 fail-open：任何异常输出 {} 并正常退出，绝不能拖垮 AI 的正常工作；
4. interactive_feedback 工具本身不被拦截；过期的插话不再送达；项目之间互不串扰。
"""

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from mcp_feedback_enhanced.web.utils import interrupt_inbox as inbox


NODE = shutil.which("node")
HOOK = Path(__file__).resolve().parents[2] / "hooks" / "mcp_interrupt_hook.js"
needs_node = pytest.mark.skipif(NODE is None, reason="需要 node 才能测 hook 脚本")

PROJECT = r"D:\01_code\mes-h5"
# Cursor 在 Windows 上给 hook 的 workspace_roots 格式
HOOK_ROOT = "/D:/01_code/mes-h5"


@pytest.fixture
def box(tmp_path, monkeypatch):
    """收件箱根目录指到临时目录（Python 与 hook 子进程都读这个环境变量）"""
    root = tmp_path / "inbox"
    monkeypatch.setenv(inbox.INBOX_ENV, str(root))
    return root


def project_dir(project=PROJECT) -> Path:
    return inbox.project_inbox_dir(project)


def old_id(seconds_ago: float, suffix: str = "deadbeef") -> str:
    """构造一个「很久以前发的」插话 id（有效期按 id 里的时间戳算）"""
    return f"{int((time.time() - seconds_ago) * 1000):013d}-{suffix}"


def plant(project: str, item_id: str, text: str, status: str = "pending") -> Path:
    """直接在收件箱里放一个文件，绕过 post_interrupt 的校验（造过期、造已处理等场景）"""
    directory = project_dir(project)
    directory.mkdir(parents=True, exist_ok=True)
    path = inbox._item_path(directory, item_id, status)
    path.write_text(json.dumps({"id": item_id, "text": text}), encoding="utf-8")
    return path


class TestProjectKey:
    @pytest.mark.parametrize(
        "variant",
        [
            r"D:\01_code\mes-h5",
            "d:/01_code/mes-h5",
            "/D:/01_code/mes-h5",
            "D:/01_code/mes-h5/",
            "D:\\\\01_code\\\\mes-h5\\",
            "D:/01_code/./mes-h5",
            "  D:/01_code/mes-h5  ",
        ],
    )
    def test_equivalent_windows_paths_share_one_key(self, variant):
        assert inbox.project_key(variant) == inbox.project_key(PROJECT)

    def test_different_projects_have_different_keys(self):
        assert inbox.project_key(r"D:\01_code\mes-h5") != inbox.project_key(
            r"D:\01_code\mes-web"
        )

    def test_posix_paths_are_case_sensitive(self):
        assert inbox.project_key("/home/u/Proj") != inbox.project_key("/home/u/proj")
        assert inbox.project_key("/home/u/proj/") == inbox.project_key("/home/u/proj")

    @pytest.mark.parametrize("value", ["", None, ".", "/"])
    def test_degenerate_input_does_not_raise(self, value):
        assert len(inbox.project_key(value)) == 16

    @needs_node
    def test_python_and_node_agree(self, tmp_path):
        """两边的规范化算法必须一致：对拍一批真实会遇到的路径形式"""
        paths = [
            r"D:\01_code\mes-h5",
            "d:/01_code/mes-h5",
            "/D:/01_code/mes-h5",
            "/d:/01_code/mes-h5/",
            r"C:\Users\用户 名\项目 A",
            "/C:/Users/用户 名/项目 A/",
            "/home/user/My Project/",
            "/home//user/./proj",
            "relative/path",
            "",
            ".",
            "/",
            "D:",
            "D:\\",
            r"\\server\share\proj",
        ]
        paths_file = tmp_path / "paths.json"
        paths_file.write_text(json.dumps(paths), encoding="utf-8")
        script = (
            "const h=require(process.argv[1]);"
            "const ps=JSON.parse(require('fs').readFileSync(process.argv[2],'utf8'));"
            "console.log(JSON.stringify(ps.map(p=>[h.normalizeProjectPath(p),h.projectKey(p)])))"
        )
        out = subprocess.run(
            [NODE, "-e", script, str(HOOK), str(paths_file)],
            capture_output=True,
            timeout=20,
            check=True,
        ).stdout.decode("utf-8")

        node_result = json.loads(out)
        python_result = [
            [inbox.normalize_project_path(p), inbox.project_key(p)] for p in paths
        ]
        assert node_result == python_result


class TestPostAndStatus:
    def test_post_writes_a_pending_item(self, box):
        item = inbox.post_interrupt(PROJECT, "  别动配置文件  ", "sess-1")

        assert item["text"] == "别动配置文件"
        assert inbox._is_valid_id(item["id"])
        files = sorted(os.listdir(project_dir()))
        assert files == [f"{item['id']}.json"]  # 没有 .tmp 残留
        data = json.loads((project_dir() / files[0]).read_text(encoding="utf-8"))
        assert data["text"] == "别动配置文件"
        assert data["session_id"] == "sess-1"
        assert inbox.get_statuses(PROJECT, [item["id"]]) == {item["id"]: "pending"}

    @pytest.mark.parametrize("text", ["", "   ", "\n\t", None, 123, ["x"]])
    def test_empty_or_non_string_rejected(self, box, text):
        with pytest.raises(inbox.InterruptRejected) as exc:
            inbox.post_interrupt(PROJECT, text)
        assert exc.value.reason == "empty"

    def test_length_limit(self, box):
        inbox.post_interrupt(PROJECT, "x" * inbox.INTERRUPT_MAX_CHARS)

        with pytest.raises(inbox.InterruptRejected) as exc:
            inbox.post_interrupt(PROJECT, "x" * (inbox.INTERRUPT_MAX_CHARS + 1))
        assert exc.value.reason == "too_long"

    def test_pending_limit_and_recovery(self, box):
        ids = [
            inbox.post_interrupt(PROJECT, f"第{i}条")["id"]
            for i in range(inbox.INTERRUPT_MAX_PENDING)
        ]

        with pytest.raises(inbox.InterruptRejected) as exc:
            inbox.post_interrupt(PROJECT, "多余的一条")
        assert exc.value.reason == "too_many"

        # 撤销一条后又能发了
        assert inbox.revoke(PROJECT, ids[0]) == "revoked"
        inbox.post_interrupt(PROJECT, "补上")

    def test_projects_are_isolated(self, box):
        inbox.post_interrupt(PROJECT, "给 h5 的")

        assert inbox.claim_pending(r"D:\01_code\mes-web") == []
        assert [i["text"] for i in inbox.claim_pending(PROJECT)] == ["给 h5 的"]

    @pytest.mark.parametrize(
        "bad", ["", "../../etc/passwd", "x", "1" * 13, "1765432100123-ZZZZZZZZ", None]
    )
    def test_invalid_ids_are_never_resolved_to_paths(self, box, bad):
        inbox.post_interrupt(PROJECT, "存在的")

        assert inbox.get_statuses(PROJECT, [bad]) == {bad: "missing"}
        assert inbox.revoke(PROJECT, bad) == "missing"


class TestRevoke:
    def test_revoke_pending(self, box):
        item = inbox.post_interrupt(PROJECT, "发错了")

        assert inbox.revoke(PROJECT, item["id"]) == "revoked"
        assert inbox.get_statuses(PROJECT, [item["id"]])[item["id"]] == "revoked"
        assert inbox.claim_pending(PROJECT) == []

    def test_revoke_too_late_reports_actual_state(self, box):
        item = inbox.post_interrupt(PROJECT, "已经被 AI 收到")
        directory = project_dir()
        os.replace(
            directory / f"{item['id']}.json", directory / f"{item['id']}.consumed.json"
        )

        assert inbox.revoke(PROJECT, item["id"]) == "consumed"
        assert (directory / f"{item['id']}.consumed.json").exists()

    def test_revoke_unknown(self, box):
        assert inbox.revoke(PROJECT, "1765432100123-deadbeef") == "missing"


class TestClaimPending:
    def test_claims_in_order_and_only_once(self, box):
        first = inbox.post_interrupt(PROJECT, "第一条")
        time.sleep(0.01)
        second = inbox.post_interrupt(PROJECT, "第二条")

        claimed = inbox.claim_pending(PROJECT)

        assert [c["text"] for c in claimed] == ["第一条", "第二条"]
        assert inbox.get_statuses(PROJECT, [first["id"], second["id"]]) == {
            first["id"]: "fallback",
            second["id"]: "fallback",
        }
        assert inbox.claim_pending(PROJECT) == []

    def test_expired_items_are_marked_not_delivered(self, box):
        stale = old_id(inbox.INTERRUPT_TTL_SECONDS + 60)
        plant(PROJECT, stale, "太久以前的")

        assert inbox.claim_pending(PROJECT) == []
        assert inbox.get_statuses(PROJECT, [stale])[stale] == "expired"

    def test_missing_directory(self, box):
        assert inbox.claim_pending(PROJECT) == []

    def test_old_finished_records_are_cleaned_up(self, box):
        ancient = old_id(3 * 3600)
        path = plant(PROJECT, ancient, "早就处理完了", status="consumed")
        assert path.exists()

        inbox.post_interrupt(PROJECT, "触发一次清理")

        assert not path.exists()

    def test_racing_revoke_and_claim_have_exactly_one_winner(self, box):
        """页面撤销与 MCP 补发同时抢同一条：不能既撤销又送达，也不能都失败"""
        for _ in range(25):
            item = inbox.post_interrupt(PROJECT, "抢占")
            barrier = threading.Barrier(2)
            results: dict[str, object] = {}

            def do_revoke(item_id=item["id"], results=results, barrier=barrier):
                barrier.wait()
                results["revoke"] = inbox.revoke(PROJECT, item_id)

            def do_claim(results=results, barrier=barrier):
                barrier.wait()
                results["claim"] = inbox.claim_pending(PROJECT)

            threads = [threading.Thread(target=f) for f in (do_revoke, do_claim)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

            revoked = results["revoke"] == "revoked"
            claimed = len(results["claim"]) == 1
            assert revoked != claimed, results

    def test_item_locked_by_someone_else_cannot_be_processed(self, box):
        """处理权标记已存在 = 别人正在（或已经）处理这一条：其余人一律抢不到"""
        item = inbox.post_interrupt(PROJECT, "被锁住的")
        (project_dir() / f"{item['id']}.lock").write_text("", encoding="utf-8")

        assert inbox.revoke(PROJECT, item["id"]) == "pending"
        assert inbox.claim_pending(PROJECT) == []
        assert inbox.get_statuses(PROJECT, [item["id"]])[item["id"]] == "pending"

    def test_locks_are_removed_with_old_finished_records(self, box):
        ancient = old_id(3 * 3600)
        plant(PROJECT, ancient, "早就处理完了", status="consumed")
        lock = project_dir() / f"{ancient}.lock"
        lock.write_text("", encoding="utf-8")

        inbox.post_interrupt(PROJECT, "触发一次清理")

        assert not lock.exists()


class TestHookInstalled:
    def test_detects_project_level_hooks(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
        project = tmp_path / "proj"
        (project / ".cursor").mkdir(parents=True)

        assert inbox.is_hook_installed(str(project)) is False

        (project / ".cursor" / "hooks.json").write_text(
            '{"hooks": {"preToolUse": [{"command": "node x/mcp_interrupt_hook.js pre"}]}}',
            encoding="utf-8",
        )
        assert inbox.is_hook_installed(str(project)) is True

    def test_detects_user_level_hooks(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        (home / ".cursor").mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        (home / ".cursor" / "hooks.json").write_text(
            "mcp_interrupt_hook", encoding="utf-8"
        )

        assert inbox.is_hook_installed(str(tmp_path / "other")) is True

    def test_unrelated_hooks_do_not_count(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
        project = tmp_path / "proj"
        (project / ".cursor").mkdir(parents=True)
        (project / ".cursor" / "hooks.json").write_text(
            '{"hooks": {"preToolUse": [{"command": "node other.js"}]}}',
            encoding="utf-8",
        )

        assert inbox.is_hook_installed(str(project)) is False


class TestFormatFallback:
    def test_single_item_is_quoted_verbatim(self):
        text = inbox.format_fallback_feedback([{"text": "别删文件"}])

        assert "别删文件" in text
        assert "不是对你本次 interactive_feedback 摘要的回复" in text
        assert "1." not in text

    def test_multiple_items_are_numbered(self):
        text = inbox.format_fallback_feedback([{"text": "甲"}, {"text": "乙"}])

        assert "1. 甲" in text
        assert "2. 乙" in text


def run_hook(mode: str, payload, raw: bytes | None = None, env_extra=None):
    """像 Cursor 那样跑 hook：JSON 走 stdin，结果读 stdout"""
    stdin = raw if raw is not None else json.dumps(payload, ensure_ascii=False).encode()
    proc = subprocess.run(
        [NODE, str(HOOK), mode],
        input=stdin,
        capture_output=True,
        timeout=20,
        check=False,
        env={**os.environ, **(env_extra or {})},
    )
    return proc.returncode, proc.stdout.decode("utf-8"), proc.stderr.decode("utf-8")


def hook_input(tool="Shell", roots=None):
    return {
        "tool_name": tool,
        "tool_input": {"command": "echo hi"},
        "workspace_roots": [HOOK_ROOT] if roots is None else roots,
        "hook_event_name": "preToolUse",
    }


@needs_node
class TestHookScript:
    def test_no_inbox_lets_everything_through(self, box):
        code, out, _ = run_hook("pre", hook_input())

        assert code == 0
        assert json.loads(out) == {}

    def test_pre_denies_with_the_message_then_only_once(self, box):
        item = inbox.post_interrupt(PROJECT, "先别改接口，改完告诉我")

        code, out, _ = run_hook("pre", hook_input())

        assert code == 0
        result = json.loads(out)
        assert result["permission"] == "deny"
        assert "先别改接口，改完告诉我" in result["user_message"]
        assert "没有执行" in result["user_message"]  # 告诉 AI 这次调用没跑
        assert inbox.get_statuses(PROJECT, [item["id"]])[item["id"]] == "consumed"

        # 同一条不会再送第二次
        assert json.loads(run_hook("pre", hook_input())[1]) == {}

    def test_post_appends_context_without_denying(self, box):
        inbox.post_interrupt(PROJECT, "顺便把日志也看一下")

        _, out, _ = run_hook("post", hook_input())

        result = json.loads(out)
        assert "permission" not in result
        assert "顺便把日志也看一下" in result["additional_context"]

    def test_message_survives_special_characters(self, box):
        text = '改成 "双引号" 与 \\反斜杠\\\n第二行\t制表符 😀 <b>标签</b>'
        inbox.post_interrupt(PROJECT, text)

        _, out, _ = run_hook("post", hook_input())

        assert text in json.loads(out)["additional_context"]

    def test_multiple_items_are_merged_in_order(self, box):
        inbox.post_interrupt(PROJECT, "甲")
        time.sleep(0.01)
        inbox.post_interrupt(PROJECT, "乙")

        _, out, _ = run_hook("post", hook_input())

        context = json.loads(out)["additional_context"]
        assert context.index("1. 甲") < context.index("2. 乙")

    @pytest.mark.parametrize(
        "tool",
        [
            "interactive_feedback",
            "mcp_feedback-enhanced_interactive_feedback",
            "MCP:interactive_feedback",
        ],
    )
    def test_feedback_tool_itself_is_never_blocked(self, box, tool):
        item = inbox.post_interrupt(PROJECT, "留给补发机制")

        _, out, _ = run_hook("pre", hook_input(tool=tool))

        assert json.loads(out) == {}
        assert inbox.get_statuses(PROJECT, [item["id"]])[item["id"]] == "pending"

    def test_expired_item_is_marked_and_not_delivered(self, box):
        stale = old_id(inbox.INTERRUPT_TTL_SECONDS + 60)
        plant(PROJECT, stale, "太久以前的")

        _, out, _ = run_hook("pre", hook_input())

        assert json.loads(out) == {}
        assert inbox.get_statuses(PROJECT, [stale])[stale] == "expired"

    def test_other_project_is_not_affected(self, box):
        item = inbox.post_interrupt(PROJECT, "给 h5 的")

        _, out, _ = run_hook("pre", hook_input(roots=["/D:/01_code/mes-web"]))

        assert json.loads(out) == {}
        assert inbox.get_statuses(PROJECT, [item["id"]])[item["id"]] == "pending"

    def test_multi_root_workspace_checks_every_root(self, box):
        inbox.post_interrupt(PROJECT, "多根工作区")

        _, out, _ = run_hook(
            "pre", hook_input(roots=["/D:/01_code/mes-web", HOOK_ROOT])
        )

        assert "多根工作区" in json.loads(out)["user_message"]

    @pytest.mark.parametrize(
        "raw",
        [b"", b"not json at all", b"[1, 2, 3]", b"null", b"\xff\xfe\x00bad"],
    )
    def test_malformed_input_fails_open(self, box, raw):
        inbox.post_interrupt(PROJECT, "不该被吞掉")

        code, out, _ = run_hook("pre", None, raw=raw)

        assert code == 0
        assert json.loads(out) == {}

    def test_missing_workspace_roots_fails_open(self, box):
        inbox.post_interrupt(PROJECT, "x")

        code, out, _ = run_hook("pre", {"tool_name": "Shell"})

        assert code == 0
        assert json.loads(out) == {}

    @pytest.mark.parametrize("mode", ["", "other", "PRE"])
    def test_unknown_mode_fails_open(self, box, mode):
        inbox.post_interrupt(PROJECT, "x")

        code, out, _ = run_hook(mode, hook_input())

        assert code == 0
        assert json.loads(out) == {}

    def test_concurrent_hooks_deliver_each_item_exactly_once(self, box):
        """Cursor 可能并行执行多个工具调用，各自触发一次 hook：同一条只能被一个取走"""
        inbox.post_interrupt(PROJECT, "只送一次")
        payload = json.dumps(hook_input(), ensure_ascii=False).encode()

        procs = [
            subprocess.Popen(
                [NODE, str(HOOK), "pre"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=os.environ.copy(),
            )
            for _ in range(6)
        ]
        outputs = []
        for proc in procs:
            out, _ = proc.communicate(payload, timeout=30)
            outputs.append(json.loads(out.decode("utf-8")))

        delivered = [o for o in outputs if o.get("permission") == "deny"]
        assert len(delivered) == 1
        assert all(o == {} for o in outputs if o is not delivered[0])

    def test_hook_matches_what_the_server_writes(self, box):
        """端到端的路径互通：服务端用 MCP 的 Windows 路径写，hook 用 Cursor 的 URL 风格路径读"""
        inbox.post_interrupt(r"D:\01_code\mes-h5", "路径格式互通")

        _, out, _ = run_hook("pre", hook_input(roots=["/d:/01_code/mes-h5/"]))

        assert "路径格式互通" in json.loads(out)["user_message"]

    def test_hook_processes_and_python_race_have_exactly_one_winner(self, box):
        """最真实的竞争：两个 hook 进程、页面撤销、MCP 补发同时抢同一条插话

        只靠 rename 互斥时，这里会出现「既被撤销又被送达」（Windows 上两个进程可以
        同时拿到同一个文件的句柄并各自改名成功）。现在必须恰好一个赢家。
        """
        payload = json.dumps(hook_input(), ensure_ascii=False).encode()

        for _ in range(10):
            item = inbox.post_interrupt(PROJECT, "三方抢占")
            procs = [
                subprocess.Popen(
                    [NODE, str(HOOK), "pre"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                for _ in range(2)
            ]
            barrier = threading.Barrier(4)
            results: dict[str, object] = {}

            def feed(name, proc, results=results, barrier=barrier):
                barrier.wait()
                out, _ = proc.communicate(payload, timeout=30)
                results[name] = json.loads(out.decode("utf-8"))

            def do_revoke(item_id=item["id"], results=results, barrier=barrier):
                barrier.wait()
                results["revoke"] = inbox.revoke(PROJECT, item_id)

            def do_claim(results=results, barrier=barrier):
                barrier.wait()
                results["claim"] = inbox.claim_pending(PROJECT)

            threads = [
                threading.Thread(target=feed, args=("hook0", procs[0])),
                threading.Thread(target=feed, args=("hook1", procs[1])),
                threading.Thread(target=do_revoke),
                threading.Thread(target=do_claim),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=60)

            winners = [
                name
                for name in ("hook0", "hook1")
                if results[name].get("permission") == "deny"
            ]
            if results["revoke"] == "revoked":
                winners.append("revoke")
            if results["claim"]:
                winners.append("claim")
            assert len(winners) == 1, (winners, results)
            # 清掉这一轮的记录，下一轮重新发（避免 pending 数量上限）
            for path in project_dir().iterdir():
                path.unlink()
