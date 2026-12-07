#!/usr/bin/env python3
"""interactive_feedback 调用被客户端取消时的感知与提示的回归测试

背景：Cursor 与云端的流被重置、用户点了停止等情况，会让客户端发出取消通知，
MCP 的调用协程随之被取消，而回馈页面（会话）本身一切正常。旧版对此毫无反应：
页面看起来仍在等待，用户一直白等，事后也无从判断调用是否被中断过。现在：

1. 取消时给会话打「调用已中断」标记，并通过 WebSocket 尽力通知页面显示提示条；
2. 追加一行事件日志，便于与 Cursor 日志里的断流时间点对照；
3. 会话本身保持不变：用户随后提交的回馈留着，下一次调用接手时先交付并撤销标记。
"""

import asyncio
import re
import threading
import time
from types import SimpleNamespace

import anyio
import pytest

from mcp_feedback_enhanced.web import main as web_main
from mcp_feedback_enhanced.web.models.feedback_session import (
    CleanupReason,
    SessionStatus,
    SoftTimeoutError,
    WebFeedbackSession,
)
from mcp_feedback_enhanced.web.routes.main_routes import handle_websocket_message


class FakeWebSocket:
    """只需要能收 send_json 的最小 WebSocket 替身"""

    def __init__(self):
        self.sent: list[dict] = []

    async def send_json(self, message):
        self.sent.append(message)


def wait_until(predicate, timeout=3.0):
    """轮询等条件成立：推送发生在另一个线程的事件循环里，没有可 await 的对象"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("等待条件成立超时")


@pytest.fixture
def server_loop():
    """模拟 uvicorn 线程里独立的事件循环：页面的 WebSocket 属于那个循环"""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=5)
    loop.close()


class TestSessionInterruptMark:
    """WebFeedbackSession：调用中断标记"""

    @pytest.fixture
    def session(self, test_project_dir):
        s = WebFeedbackSession("t-int", str(test_project_dir), "摘要")
        yield s
        s._cleanup_sync()

    def test_new_session_is_not_interrupted(self, session):
        info = session.get_status_info()

        assert info["call_interrupted"] is False
        assert info["call_interrupted_at"] is None

    def test_mark_is_reported_in_status_info(self, session):
        before = time.time()

        assert session.mark_call_interrupted() is True

        info = session.get_status_info()
        assert info["call_interrupted"] is True
        assert before <= info["call_interrupted_at"] <= time.time()

    def test_clear_reports_whether_it_was_marked(self, session):
        session.mark_call_interrupted()

        assert session.clear_call_interrupted() is True
        assert session.clear_call_interrupted() is False
        assert session.get_status_info()["call_interrupted"] is False

    def test_cleaned_up_session_is_not_marked(self, session):
        # _cleanup_sync 只取消定时器、保留 WebSocket，不算会话结束；
        # 真正的结束要走不保留 WebSocket 的清理（_cleanup_done 置位）
        session._cleanup_sync_enhanced(CleanupReason.MANUAL)
        assert session._cleanup_done

        assert session.mark_call_interrupted() is False
        assert session.call_interrupted_at is None

    def test_terminal_session_is_not_marked(self, session):
        """用户关了页面、断线宽限到期：状态已是终态，没有等待可言"""
        session.status = SessionStatus.TIMEOUT

        assert session.mark_call_interrupted() is False
        assert session.call_interrupted_at is None

    @pytest.mark.asyncio
    async def test_delivered_session_is_not_marked(self, session):
        """回馈已交付说明那次调用正常返回了，不存在被取消的等待"""
        await session.submit_feedback("已交付", [], {})
        await session.wait_for_feedback(timeout=5)
        assert session.feedback_delivered

        assert session.mark_call_interrupted() is False

    @pytest.mark.asyncio
    async def test_session_with_pending_feedback_is_marked(self, session):
        """回复已提交、还没被交付就遇到取消：照常标记，页面提示「回复已保存」"""
        await session.submit_feedback("尚未交付", [], {})
        assert session.has_pending_feedback()

        assert session.mark_call_interrupted() is True


class TestNotifyStatusThreadsafe:
    """WebUIManager.notify_status_threadsafe：从别的线程把状态推给页面"""

    @pytest.fixture
    def session(self, web_ui_manager, test_project_dir):
        web_ui_manager.create_session(str(test_project_dir), "摘要")
        s = web_ui_manager.get_current_session()
        yield s
        s.websocket = None
        s._cleanup_sync()

    def test_pushes_status_update_through_server_loop(
        self, web_ui_manager, session, server_loop
    ):
        page = FakeWebSocket()
        session.websocket = page
        session.mark_call_interrupted()
        web_ui_manager.server_loop = server_loop

        assert web_ui_manager.notify_status_threadsafe() is True

        wait_until(lambda: page.sent)
        message = page.sent[0]
        assert message["type"] == "status_update"
        assert message["status_info"]["call_interrupted"] is True
        assert message["status_info"]["session_id"] == session.session_id

    def test_send_failure_does_not_raise(self, web_ui_manager, session, server_loop):
        """页面刚好断线：推送失败只记调试日志，不能让取消处理抛出"""
        attempts: list[dict] = []

        class BrokenWebSocket:
            async def send_json(self, message):
                attempts.append(message)
                raise RuntimeError("连接已断开")

        session.websocket = BrokenWebSocket()
        web_ui_manager.server_loop = server_loop

        assert web_ui_manager.notify_status_threadsafe() is True

        # 等推送真正跑完（异常被吞掉）再结束用例：否则循环先被停掉，
        # 排队的推送协程从未执行，GC 时会报「coroutine was never awaited」
        wait_until(lambda: attempts)

    def test_false_without_session(self, web_ui_manager, server_loop):
        web_ui_manager.server_loop = server_loop

        assert web_ui_manager.notify_status_threadsafe() is False

    def test_false_without_page_connection(self, web_ui_manager, session, server_loop):
        web_ui_manager.server_loop = server_loop

        assert web_ui_manager.notify_status_threadsafe() is False

    def test_false_without_server_loop(self, web_ui_manager, session):
        session.websocket = FakeWebSocket()

        assert web_ui_manager.server_loop is None
        assert web_ui_manager.notify_status_threadsafe() is False

    def test_false_when_server_loop_is_closed(self, web_ui_manager, session):
        session.websocket = FakeWebSocket()
        closed = asyncio.new_event_loop()
        closed.close()
        web_ui_manager.server_loop = closed

        assert web_ui_manager.notify_status_threadsafe() is False


class TestCallEventLog:
    """事件日志：追加、轮转，写失败不影响主流程"""

    def test_appends_timestamped_lines(self, monkeypatch, tmp_path):
        log = tmp_path / "sub" / "call-events.log"
        monkeypatch.setattr(web_main, "CALL_EVENT_LOG", log)

        web_main._append_call_event_log("第一行")
        web_main._append_call_event_log("第二行")

        lines = log.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} 第一行", lines[0])
        assert lines[1].endswith(" 第二行")

    def test_rotates_when_too_large(self, monkeypatch, tmp_path):
        log = tmp_path / "call-events.log"
        monkeypatch.setattr(web_main, "CALL_EVENT_LOG", log)
        monkeypatch.setattr(web_main, "CALL_EVENT_LOG_MAX_BYTES", 10)

        web_main._append_call_event_log("旧内容" * 5)
        web_main._append_call_event_log("新内容")

        rotated = tmp_path / "call-events.log.1"
        assert "旧内容" in rotated.read_text(encoding="utf-8")
        assert "旧内容" not in log.read_text(encoding="utf-8")
        assert "新内容" in log.read_text(encoding="utf-8")

    def test_write_failure_is_swallowed(self, monkeypatch, tmp_path):
        """日志写不进去（权限、磁盘满等）不得影响取消的正常处理"""
        blocker = tmp_path / "blocker"
        blocker.write_text("文件占着目录的位置", encoding="utf-8")
        monkeypatch.setattr(web_main, "CALL_EVENT_LOG", blocker / "call-events.log")

        web_main._append_call_event_log("无法写入")

    def test_cleaned_up_session_is_logged_but_not_marked_or_pushed(
        self, monkeypatch, tmp_path, web_ui_manager, test_project_dir
    ):
        """会话已结束（如用户关了页面）：只留日志，不标记也不推送"""
        log = tmp_path / "call-events.log"
        monkeypatch.setattr(web_main, "CALL_EVENT_LOG", log)
        pushed: list[int] = []
        monkeypatch.setattr(
            web_ui_manager,
            "notify_status_threadsafe",
            lambda: pushed.append(1) or True,
        )
        session = WebFeedbackSession("t-gone", str(test_project_dir), "摘要")
        session._cleanup_sync_enhanced(CleanupReason.MANUAL)

        web_main._on_call_cancelled(
            web_ui_manager, session, time.monotonic() - 3, False
        )

        assert session.call_interrupted_at is None
        assert pushed == []
        text = log.read_text(encoding="utf-8")
        assert "t-gone" in text
        assert "页面提示 未推送" in text


class TestCancelDuringWait:
    """launch_web_feedback_ui：等待回馈期间调用被取消"""

    @pytest.fixture
    def env(self, monkeypatch, tmp_path, web_ui_manager, test_project_dir):
        """不启动真实伺服器、不开浏览器、事件日志写到临时目录；

        并记录调用何时真正进入等待回馈：取消只有落在那个 await 上才有意义。
        """
        monkeypatch.delenv("MCP_DESKTOP_MODE", raising=False)
        monkeypatch.setattr(web_main, "get_web_ui_manager", lambda: web_ui_manager)
        monkeypatch.setattr(web_ui_manager, "start_server", lambda: None)
        monkeypatch.setattr(web_ui_manager, "open_browser", lambda url: True)
        log = tmp_path / "call-events.log"
        monkeypatch.setattr(web_main, "CALL_EVENT_LOG", log)

        entered = asyncio.Event()
        original = WebFeedbackSession.wait_for_feedback

        async def spy(session, *args, **kwargs):
            entered.set()
            return await original(session, *args, **kwargs)

        monkeypatch.setattr(WebFeedbackSession, "wait_for_feedback", spy)
        return SimpleNamespace(
            manager=web_ui_manager,
            project_dir=str(test_project_dir),
            log=log,
            entered=entered,
        )

    @staticmethod
    async def _launch(env, summary, *, continue_waiting=False):
        return await web_main.launch_web_feedback_ui(
            env.project_dir,
            summary,
            60,
            soft_timeout=1,
            continue_waiting=continue_waiting,
        )

    async def _start_call(self, env, summary):
        """启动一次调用，等它真正进入等待回馈后返回任务"""
        env.entered.clear()
        task = asyncio.create_task(self._launch(env, summary))
        await asyncio.wait_for(env.entered.wait(), timeout=5)
        return task

    @staticmethod
    async def _cancel(task):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    @staticmethod
    async def _settle():
        """被取消的等待会留下一个线程，最多再等一个软超时窗口（1 秒）才退出。

        等它退出再结束用例，免得事件循环关闭之后它才回调。
        """
        await asyncio.sleep(1.1)

    @pytest.mark.asyncio
    async def test_cancel_marks_session_and_keeps_it_waiting(self, env):
        task = await self._start_call(env, "问题")

        await self._cancel(task)

        session = env.manager.get_current_session()
        assert session.call_interrupted_at is not None
        assert session.is_waiting_for_feedback(), "取消不得结束会话，页面还要能继续输入"
        assert not session._cleanup_done
        await self._settle()

    @pytest.mark.asyncio
    async def test_cancel_writes_event_log(self, env):
        task = await self._start_call(env, "问题")

        await self._cancel(task)

        session = env.manager.get_current_session()
        text = env.log.read_text(encoding="utf-8")
        # 每行都带 [端口/项目目录名]：多个 Cursor 窗口共用一份日志，靠它区分来源
        line_format = re.compile(
            r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} "
            rf"\[{env.manager.port}/test_project\] interactive_feedback"
        )
        assert all(line_format.match(line) for line in text.splitlines())
        assert "调用被客户端取消" in text
        assert session.session_id[:8] in text
        assert "页面提示 未推送" in text, "没有页面连接时不能谎称推送过"
        await self._settle()

    @pytest.mark.asyncio
    async def test_cancel_during_ui_launch_is_handled_too(self, env, monkeypatch):
        """取消落在开页面阶段（还没进入等待回馈）也要感知：

        start_server 会同步阻塞约 2 秒，这期间到达的取消通知要等事件循环走到
        第一个 await（开页面、通知旧页面刷新）才生效，那时还没有进入等待回馈。
        端到端实测中取消正是落在了这里，曾因此完全没有被感知。
        """
        in_launch = asyncio.Event()

        async def slow_open(_url):
            in_launch.set()
            await asyncio.sleep(10)
            return False

        monkeypatch.setattr(env.manager, "smart_open_browser", slow_open)
        task = asyncio.create_task(self._launch(env, "问题"))
        await asyncio.wait_for(in_launch.wait(), timeout=5)

        await self._cancel(task)

        session = env.manager.get_current_session()
        assert not env.entered.is_set(), "取消发生时应当还没进入等待回馈"
        assert session.call_interrupted_at is not None
        assert session.is_waiting_for_feedback(), "取消不得结束会话"
        assert "调用被客户端取消" in env.log.read_text(encoding="utf-8")

    @pytest.mark.asyncio
    async def test_anyio_cancel_scope_is_handled_too(self, env):
        """MCP SDK 用 anyio 取消范围取消处理函数，取消是电平触发的：

        进入取消范围之后每个 await 都会再被取消，所以取消分支必须全程同步。
        """
        holder = {}

        async def call_like_mcp_sdk():
            with anyio.CancelScope() as scope:
                holder["scope"] = scope
                await self._launch(env, "问题")

        task = asyncio.create_task(call_like_mcp_sdk())
        await asyncio.wait_for(env.entered.wait(), timeout=5)

        holder["scope"].cancel()
        await asyncio.wait_for(task, timeout=5)

        session = env.manager.get_current_session()
        assert session.call_interrupted_at is not None
        assert env.log.exists()
        await self._settle()

    @pytest.mark.asyncio
    async def test_cancel_pushes_status_update_to_page(self, env, server_loop):
        task = await self._start_call(env, "问题")
        session = env.manager.get_current_session()
        page = FakeWebSocket()
        session.websocket = page
        env.manager.server_loop = server_loop

        await self._cancel(task)

        wait_until(lambda: page.sent)
        message = page.sent[0]
        assert message["type"] == "status_update"
        assert message["status_info"]["call_interrupted"] is True
        assert "页面提示 已推送" in env.log.read_text(encoding="utf-8")
        session.websocket = None
        await self._settle()

    @pytest.mark.asyncio
    async def test_next_call_delivers_feedback_submitted_after_cancel(self, env):
        """取消之后用户在页面里提交的回复不能丢：下一次调用先交付并撤销标记"""
        task = await self._start_call(env, "问题")
        await self._cancel(task)
        session = env.manager.get_current_session()
        assert session.call_interrupted_at is not None
        await session.submit_feedback("取消之后提交的回复", [], {})

        result = await self._launch(env, "新的摘要")

        assert result["interactive_feedback"] == "取消之后提交的回复"
        assert env.manager.get_current_session() is session
        assert session.call_interrupted_at is None

    @pytest.mark.asyncio
    async def test_continue_call_clears_mark_and_notifies_page(self, env, monkeypatch):
        task = await self._start_call(env, "问题")
        await self._cancel(task)
        session = env.manager.get_current_session()
        assert session.call_interrupted_at is not None
        pushed: list[int] = []
        monkeypatch.setattr(
            env.manager, "notify_status_threadsafe", lambda: pushed.append(1) or True
        )

        with pytest.raises(SoftTimeoutError):
            await self._launch(env, "继续等待", continue_waiting=True)

        assert env.manager.get_current_session() is session, "必须沿用同一个会话"
        assert session.call_interrupted_at is None
        assert pushed == [1], "撤销标记后要通知页面把提示条收起来"

    @pytest.mark.asyncio
    async def test_soft_timeout_is_not_treated_as_cancel(self, env):
        """软超时是正常返回而不是取消：不得打标记、不得写取消日志"""
        with pytest.raises(SoftTimeoutError):
            await self._launch(env, "问题")

        assert env.manager.get_current_session().call_interrupted_at is None
        # 日志里有调用开始和软超时返回，但不能有取消记录
        assert "调用被客户端取消" not in env.log.read_text(encoding="utf-8")


class TestHeartbeatFallback:
    """心跳处理：调用已中断时补发状态，兜底取消当时那次推送丢失的情况"""

    @pytest.fixture
    def session(self, test_project_dir):
        s = WebFeedbackSession("t-hb", str(test_project_dir), "摘要")
        s.websocket = FakeWebSocket()
        yield s
        s.websocket = None
        s._cleanup_sync()

    @pytest.mark.asyncio
    async def test_heartbeat_only_responds_when_not_interrupted(
        self, web_ui_manager, session
    ):
        await handle_websocket_message(
            web_ui_manager, session, {"type": "heartbeat", "timestamp": 1}
        )

        assert [m["type"] for m in session.websocket.sent] == ["heartbeat_response"]

    @pytest.mark.asyncio
    async def test_heartbeat_resends_status_when_interrupted(
        self, web_ui_manager, session
    ):
        session.mark_call_interrupted()

        await handle_websocket_message(
            web_ui_manager, session, {"type": "heartbeat", "timestamp": 1}
        )

        sent = session.websocket.sent
        assert [m["type"] for m in sent] == ["heartbeat_response", "status_update"]
        assert sent[1]["status_info"]["call_interrupted"] is True
