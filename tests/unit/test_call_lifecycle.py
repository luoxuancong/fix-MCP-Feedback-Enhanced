#!/usr/bin/env python3
"""软超时返回后 AI 迟迟不续调的感知、调用生命周期日志的回归测试

背景：用户反馈「没有主动结束、也没提交反馈，聊天窗口却自动结束了对话」。软超时返回后
会话和页面都好好的，服务端却无从知道 AI 有没有按提示再次调用。现在：

1. 软超时返回后给一段宽限，AI 仍没有接续调用就给会话打「未续调」标记，通知页面并记日志；
2. 每次调用的开始、结束及原因都记日志，行首带 [端口/项目目录名] 区分多个 Cursor 窗口；
3. 会话被清理（过期、手动、出错）唤醒等待者时，不再被当成用户提交了空回馈；
4. 「空回馈」「没有结果」两种回给 AI 的文字带上继续指令。
"""

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from mcp.types import ImageContent

from mcp_feedback_enhanced import server
from mcp_feedback_enhanced.web import main as web_main
from mcp_feedback_enhanced.web.models.feedback_session import (
    RESUME_OVERDUE_SECONDS,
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


@pytest.fixture
def env(monkeypatch, tmp_path, web_ui_manager, test_project_dir):
    """不启动真实伺服器、不开浏览器、事件日志写到临时目录

    「未续调」宽限缩短到 0.3 秒，免得每个用例都要等 5 分钟；
    软超时窗口由各用例通过 launch() 传 1 秒。
    """
    monkeypatch.delenv("MCP_DESKTOP_MODE", raising=False)
    monkeypatch.setattr(web_main, "get_web_ui_manager", lambda: web_ui_manager)
    monkeypatch.setattr(web_ui_manager, "start_server", lambda: None)
    monkeypatch.setattr(web_ui_manager, "open_browser", lambda url: True)
    log = tmp_path / "call-events.log"
    monkeypatch.setattr(web_main, "CALL_EVENT_LOG", log)
    monkeypatch.setattr(web_main, "RESUME_OVERDUE_SECONDS", 0.3)
    return SimpleNamespace(
        manager=web_ui_manager, project_dir=str(test_project_dir), log=log
    )


def log_text(env) -> str:
    return env.log.read_text(encoding="utf-8") if env.log.exists() else ""


async def launch(
    env, summary="问题", *, continue_waiting=False, soft_timeout=1, timeout=60
):
    return await web_main.launch_web_feedback_ui(
        env.project_dir,
        summary,
        timeout,
        soft_timeout=soft_timeout,
        continue_waiting=continue_waiting,
    )


def new_waiting_session(env, server_loop=None):
    """预先建好一个等待中的会话并挂上页面替身：continue_waiting=True 的调用会沿用它"""
    env.manager.create_session(env.project_dir, "摘要")
    session = env.manager.get_current_session()
    page = FakeWebSocket()
    session.websocket = page
    if server_loop is not None:
        env.manager.server_loop = server_loop
    return session, page


async def immediate_soft_timeout(self, *args, **kwargs):
    """替身：等待窗口立刻结束，用来快速重复软超时返回"""
    raise SoftTimeoutError("窗口结束")


class TestFeedbackDelivery:
    """通过实际 MCP 工具入口验证接续、并发和存档失败时的交付结果。"""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("state", ["waiting", "pending", "submitted"])
    async def test_another_project_cannot_take_over(self, env, tmp_path, state):
        session, page = new_waiting_session(env)
        other = tmp_path / "other"
        other.mkdir()
        try:
            if state != "waiting":
                window = 30 if state == "pending" else 0
                await session.submit_feedback("只给原项目", [], {}, window)
            page.sent.clear()
            result = await asyncio.wait_for(
                server.interactive_feedback(
                    project_directory=str(other),
                    summary="新问题" if state == "submitted" else "继续等待",
                ),
                timeout=2,
            )
            assert "只给原项目" not in result[0].text
            assert "其他项目" in result[0].text
            assert env.manager.get_current_session() is session
            assert not page.sent
            if state == "waiting":
                await session.submit_feedback("只给原项目", [], {})
            elif state == "pending":
                assert await session.flush_pending_send()
            reply = await launch(env, "继续等待", continue_waiting=True)
            assert reply["interactive_feedback"] == "只给原项目"
        finally:
            session._cleanup_sync_enhanced(CleanupReason.MANUAL)

    @pytest.mark.asyncio
    async def test_project_switch_does_not_copy_previous_summary(
        self, env, monkeypatch, tmp_path
    ):
        previous, _ = new_waiting_session(env)
        await previous.submit_feedback("第一轮", [], {})
        await launch(env)
        other = tmp_path / "other"
        other.mkdir()
        monkeypatch.setattr(
            WebFeedbackSession, "wait_for_feedback", immediate_soft_timeout
        )
        with pytest.raises(SoftTimeoutError):
            await web_main.launch_web_feedback_ui(
                str(other), "继续等待", soft_timeout=1, continue_waiting=True
            )
        current = env.manager.get_current_session()
        assert current.project_directory == str(other)
        assert current.summary != previous.summary

    @pytest.mark.asyncio
    async def test_invalid_project_never_falls_back_to_cwd(self, env, monkeypatch):
        monkeypatch.chdir(env.project_dir)
        session, _ = new_waiting_session(env)
        await session.submit_feedback("保留在原项目", [], {})
        result = await server.interactive_feedback(
            project_directory="missing-project", summary="继续等待"
        )
        assert "项目目录" in result[0].text
        assert "保留在原项目" not in result[0].text
        assert session.has_pending_feedback()

    @pytest.mark.asyncio
    async def test_overlapping_retries_deliver_once(self, env, monkeypatch):
        session, _ = new_waiting_session(env)
        await session.submit_feedback("这一条只能收到一次", [], {})
        saved: list[dict] = []
        monkeypatch.setattr(server, "save_feedback_to_file", saved.append)
        results = await asyncio.gather(
            *(
                server.interactive_feedback(
                    project_directory=env.project_dir, summary="继续等待"
                )
                for _ in range(2)
            )
        )
        assert sum("这一条只能收到一次" in r[0].text for r in results) == 1
        assert sum("其他调用" in r[0].text for r in results) == 1
        assert len(saved) == 1
        assert env.manager.get_current_session() is session
        assert not session.has_pending_feedback()

    @pytest.mark.asyncio
    async def test_only_one_waiter_can_take_the_same_reply(self, env):
        session, _ = new_waiting_session(env)
        await session.submit_feedback("单次交付", [], {})
        results = await asyncio.gather(
            session.wait_for_feedback(5),
            session.wait_for_feedback(5),
            return_exceptions=True,
        )
        assert sum(isinstance(r, dict) for r in results) == 1
        assert sum(isinstance(r, RuntimeError) for r in results) == 1
        assert not session._cleanup_done
        assert session.status == SessionStatus.FEEDBACK_SUBMITTED

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [OSError, TimeoutError, TypeError])
    async def test_save_failure_preserves_text_and_image(
        self, env, monkeypatch, error, capsys
    ):
        session, _ = new_waiting_session(env)
        image = {"name": "test.png", "data": b"hi", "size": 2}
        await session.submit_feedback("存档失败也要送达", [image], {})

        def fail_save(_result):
            raise error("private-file-name")

        monkeypatch.setattr(server, "save_feedback_to_file", fail_save)
        items = await server.interactive_feedback(
            project_directory=env.project_dir, summary="继续等待"
        )
        assert "存档失败也要送达" in items[0].text
        assert isinstance(items[1], ImageContent) and items[1].data == "aGk="
        assert items[-1].text == server.end_turn_reminder_text()
        assert not session.has_pending_feedback()
        stderr = capsys.readouterr().err
        assert error.__name__ in stderr
        assert "private-file-name" not in stderr


class TestResumeWatchState:
    """会话层：软超时返回后「等 AI 接续调用」的观察状态"""

    @pytest.fixture
    def session(self, test_project_dir):
        s = WebFeedbackSession("t-watch", str(test_project_dir), "摘要")
        yield s
        s._cleanup_sync()

    def test_resume_overdue_grace_defaults_to_five_minutes(self):
        """宽限太短会把 AI 处理长命令、断线重试期间的等待误报成「未续调」"""
        assert RESUME_OVERDUE_SECONDS == 300

    def test_new_session_has_no_watch(self, session):
        info = session.get_status_info()

        assert info["resume_overdue"] is False
        assert info["resume_overdue_at"] is None
        assert session.soft_timeout_count == 0

    def test_begin_counts_and_issues_increasing_tokens(self, session):
        first = session.begin_resume_watch()
        second = session.begin_resume_watch()

        assert second > first
        assert session.soft_timeout_count == 2
        assert session.awaiting_resume_since is not None

    def test_mark_with_current_token_sets_flag_and_status(self, session):
        token = session.begin_resume_watch()

        assert session.mark_resume_overdue(token) is True

        info = session.get_status_info()
        assert info["resume_overdue"] is True
        assert info["resume_overdue_at"] is not None

    def test_mark_with_stale_token_is_ignored(self, session):
        old = session.begin_resume_watch()
        session.begin_resume_watch()  # 又一轮软超时返回：旧令牌作废

        assert session.mark_resume_overdue(old) is False
        assert session.resume_overdue_at is None

    def test_mark_without_watch_is_ignored(self, session):
        assert session.mark_resume_overdue(0) is False

    def test_mark_rejected_for_cleaned_up_session(self, session):
        token = session.begin_resume_watch()
        session._cleanup_sync_enhanced(CleanupReason.MANUAL)

        assert session.mark_resume_overdue(token) is False

    def test_mark_rejected_for_terminal_session(self, session):
        token = session.begin_resume_watch()
        session.status = SessionStatus.TIMEOUT  # 用户关了页面

        assert session.mark_resume_overdue(token) is False

    @pytest.mark.asyncio
    async def test_mark_allowed_when_feedback_waits_for_delivery(self, session):
        """软超时返回后用户提交了回复：回复留在会话里，AI 仍没来取，同样要提示"""
        token = session.begin_resume_watch()
        await session.submit_feedback("返回之后提交的回复", [], {})

        assert session.has_pending_feedback()
        assert session.mark_resume_overdue(token) is True

    def test_end_reports_overdue_and_invalidates_token(self, session):
        token = session.begin_resume_watch()
        session.mark_resume_overdue(token)

        was_overdue, away = session.end_resume_watch()

        assert was_overdue is True
        assert away >= 0
        assert session.resume_overdue_at is None
        assert session.awaiting_resume_since is None
        assert session.mark_resume_overdue(token) is False, "接手之后旧令牌必须作废"

    def test_end_before_overdue_reports_false(self, session):
        session.begin_resume_watch()

        assert session.end_resume_watch()[0] is False

    def test_end_without_watch_is_noop(self, session):
        assert session.end_resume_watch() == (False, 0.0)


class TestWaitGaveUp:
    """未取得回馈就被叫醒：不能当成用户提交了空回馈"""

    @pytest.fixture
    def session(self, test_project_dir):
        s = WebFeedbackSession("t-gu", str(test_project_dir), "摘要")
        yield s
        s._cleanup_sync()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("reason", "expected"),
        [
            (CleanupReason.EXPIRED, "已過期"),
            (CleanupReason.ERROR, "出錯"),
            (CleanupReason.MANUAL, "已被清理"),
            (CleanupReason.MEMORY_PRESSURE, "已被清理"),
            (CleanupReason.SHUTDOWN, "已被清理"),
        ],
    )
    async def test_cleanup_wakeup_raises_timeout_with_reason(
        self, session, reason, expected
    ):
        task = asyncio.create_task(
            session.wait_for_feedback(30, keep_alive_on_timeout=True)
        )
        await asyncio.sleep(0.1)  # 让等待真正阻塞在事件上

        session._cleanup_sync_enhanced(reason)

        with pytest.raises(TimeoutError) as excinfo:
            await asyncio.wait_for(task, timeout=5)
        assert not isinstance(excinfo.value, SoftTimeoutError), "会话已经结束"
        assert expected in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_user_closed_page_keeps_original_message(self, session):
        task = asyncio.create_task(
            session.wait_for_feedback(30, keep_alive_on_timeout=True)
        )
        await asyncio.sleep(0.1)

        with session._outcome_lock:
            session.status = SessionStatus.TIMEOUT
            session.status_message = "使用者已關閉回饋介面"
            session.feedback_completed.set()

        with pytest.raises(TimeoutError, match="使用者已關閉回饋介面"):
            await asyncio.wait_for(task, timeout=5)

    @pytest.mark.asyncio
    async def test_submitted_feedback_survives_later_cleanup(self, session):
        await session.submit_feedback("清理之前提交的回复", [], {})
        session._cleanup_sync_enhanced(CleanupReason.EXPIRED)

        result = await session.wait_for_feedback(5, keep_alive_on_timeout=True)

        assert result["interactive_feedback"] == "清理之前提交的回复"


class TestNullFeedbackBoundary:
    """外部输入边界：feedback 为 JSON null 时按空回复处理

    放宽 gave_up（只看有没有回馈）之后，None 若直接写进 feedback_result，会被当成
    「被清理叫醒」。路由层把它规范成空字符串，保持「提交过 ⇔ feedback_result 非 None」
    这条会话层一直依赖的约定（has_pending_feedback、重复提交判断同样依赖它）。
    """

    @pytest.mark.asyncio
    async def test_null_feedback_is_delivered_as_empty_reply(
        self, web_ui_manager, test_project_dir
    ):
        session = WebFeedbackSession("t-null", str(test_project_dir), "摘要")
        try:
            await handle_websocket_message(
                web_ui_manager,
                session,
                {
                    "type": "submit_feedback",
                    "feedback": None,
                    "images": [],
                    "settings": {},
                },
            )

            assert session.has_pending_feedback()
            result = await session.wait_for_feedback(5, keep_alive_on_timeout=True)

            assert result["interactive_feedback"] == ""
        finally:
            session._cleanup_sync()


class TestResumeOverdueFlow:
    """launch_web_feedback_ui：软超时返回后 AI 没有按时接续调用"""

    @pytest.mark.asyncio
    async def test_marks_overdue_notifies_page_and_logs(self, env, server_loop):
        session, page = new_waiting_session(env, server_loop)

        with pytest.raises(SoftTimeoutError):
            await launch(env, "继续等待", continue_waiting=True)
        assert session.resume_overdue_at is None, "宽限没到不能提前标记"

        await asyncio.sleep(0.6)  # 超过 0.3 秒的宽限

        assert session.resume_overdue_at is not None
        wait_until(
            lambda: any(m["status_info"].get("resume_overdue") for m in page.sent)
        )
        text = log_text(env)
        assert "仍未收到接续调用" in text
        assert "累计软超时 1 次" in text
        assert "页面提示 已推送" in text
        session.websocket = None

    @pytest.mark.asyncio
    async def test_resume_within_grace_cancels_the_watch(self, env):
        session, _ = new_waiting_session(env)
        with pytest.raises(SoftTimeoutError):
            await launch(env, "继续等待", continue_waiting=True)

        # AI 在宽限内接续调用：此时第一轮的宽限（0.3 秒）已过，第二轮的等待窗口还没结束
        task = asyncio.create_task(launch(env, "继续等待", continue_waiting=True))
        await asyncio.sleep(0.6)

        assert session.resume_overdue_at is None
        assert "仍未收到接续调用" not in log_text(env)
        with pytest.raises(SoftTimeoutError):
            await task
        session.websocket = None

    @pytest.mark.asyncio
    async def test_late_resume_clears_mark_and_notifies_page(self, env, server_loop):
        session, page = new_waiting_session(env, server_loop)
        with pytest.raises(SoftTimeoutError):
            await launch(env, "继续等待", continue_waiting=True)
        await asyncio.sleep(0.6)
        assert session.resume_overdue_at is not None
        page.sent.clear()

        task = asyncio.create_task(launch(env, "继续等待", continue_waiting=True))
        await asyncio.sleep(0.1)

        assert session.resume_overdue_at is None
        wait_until(
            lambda: any(
                m["status_info"].get("resume_overdue") is False for m in page.sent
            )
        )
        assert "接续调用已接手会话" in log_text(env)
        with pytest.raises(SoftTimeoutError):
            await task
        session.websocket = None

    @pytest.mark.asyncio
    async def test_replaced_session_is_not_marked(self, env):
        """AI 带着新摘要重新调用、旧会话被取代：旧会话的观察不再相关"""
        old, _ = new_waiting_session(env)
        with pytest.raises(SoftTimeoutError):
            await launch(env, "继续等待", continue_waiting=True)
        env.manager.create_session(env.project_dir, "新摘要")
        new = env.manager.get_current_session()

        await asyncio.sleep(0.6)

        assert old.resume_overdue_at is None
        assert new.resume_overdue_at is None
        assert "仍未收到接续调用" not in log_text(env)

    @pytest.mark.asyncio
    async def test_cleaned_up_session_is_not_marked(self, env):
        session, _ = new_waiting_session(env)
        with pytest.raises(SoftTimeoutError):
            await launch(env, "继续等待", continue_waiting=True)
        session._cleanup_sync_enhanced(CleanupReason.MANUAL)  # 页面关了、会话被清理

        await asyncio.sleep(0.6)

        assert session.resume_overdue_at is None
        assert "仍未收到接续调用" not in log_text(env)

    @pytest.mark.asyncio
    async def test_pending_feedback_is_reported_in_log(self, env):
        session, _ = new_waiting_session(env)
        with pytest.raises(SoftTimeoutError):
            await launch(env, "继续等待", continue_waiting=True)
        await session.submit_feedback("返回之后提交的回复", [], {})

        await asyncio.sleep(0.6)

        assert session.resume_overdue_at is not None
        assert "待交付回馈 有" in log_text(env)
        session.websocket = None

    @pytest.mark.asyncio
    async def test_hard_timeout_does_not_start_a_watch(self, env):
        """关闭软超时时没有「返回后等续调」这回事：硬超时直接结束会话"""
        with pytest.raises(TimeoutError):
            await launch(env, "问题", soft_timeout=None, timeout=2)
        session = env.manager.get_current_session()

        await asyncio.sleep(0.6)

        assert session.soft_timeout_count == 0
        assert session.resume_overdue_at is None
        assert "仍未收到接续调用" not in log_text(env)


class TestHeartbeatFallback:
    """心跳处理：软超时返回后迟迟没有续调时补发状态，兜底那次推送丢失的情况"""

    @pytest.mark.asyncio
    async def test_heartbeat_resends_status_when_resume_overdue(
        self, web_ui_manager, test_project_dir
    ):
        session = WebFeedbackSession("t-hb2", str(test_project_dir), "摘要")
        session.websocket = FakeWebSocket()
        session.mark_resume_overdue(session.begin_resume_watch())

        await handle_websocket_message(
            web_ui_manager, session, {"type": "heartbeat", "timestamp": 1}
        )

        sent = session.websocket.sent
        assert [m["type"] for m in sent] == ["heartbeat_response", "status_update"]
        assert sent[1]["status_info"]["resume_overdue"] is True
        session.websocket = None
        session._cleanup_sync()


class TestLifecycleLog:
    """调用生命周期日志：开始、结束及原因，行首带实例标识"""

    @pytest.mark.asyncio
    async def test_new_session_and_feedback_are_logged_without_content(self, env):
        task = asyncio.create_task(launch(env, "问题", soft_timeout=30))
        while env.manager.get_current_session() is None:
            await asyncio.sleep(0.01)
        await env.manager.get_current_session().submit_feedback("机密内容", [], {})

        result = await asyncio.wait_for(task, timeout=5)

        assert result["interactive_feedback"] == "机密内容"
        text = log_text(env)
        prefix = f"[{env.manager.port}/test_project]"
        assert text.count(prefix) == len(text.splitlines()), "每行都要带实例标识"
        assert "调用开始：新会话" in text
        assert "收到用户回馈（文字 4 字，图片 0 张）" in text
        assert "机密内容" not in text, "日志不得记录用户输入的内容"

    @pytest.mark.asyncio
    async def test_empty_feedback_is_described_as_empty(self, env):
        task = asyncio.create_task(launch(env, "问题", soft_timeout=30))
        while env.manager.get_current_session() is None:
            await asyncio.sleep(0.01)
        await env.manager.get_current_session().submit_feedback("", [], {})

        await asyncio.wait_for(task, timeout=5)

        assert "空回馈（没有文字也没有图片）" in log_text(env)

    @pytest.mark.asyncio
    async def test_soft_timeout_logging_is_throttled(self, env, monkeypatch):
        monkeypatch.setattr(
            WebFeedbackSession, "wait_for_feedback", immediate_soft_timeout
        )
        monkeypatch.setattr(web_main, "RESUME_OVERDUE_SECONDS", 3600)
        new_waiting_session(env)

        for _ in range(12):
            with pytest.raises(SoftTimeoutError):
                await launch(env, "继续等待", continue_waiting=True)

        lines = [line for line in log_text(env).splitlines() if "软超时返回" in line]
        assert len(lines) == 2, "只记第 1 次和第 10 次"
        assert "第 1 次" in lines[0]
        assert "第 10 次" in lines[1]

    @pytest.mark.asyncio
    async def test_hard_timeout_reason_is_logged(self, env, monkeypatch):
        async def page_closed(self, *args, **kwargs):
            raise TimeoutError("使用者已關閉回饋介面")

        monkeypatch.setattr(WebFeedbackSession, "wait_for_feedback", page_closed)

        with pytest.raises(TimeoutError):
            await launch(env, "问题")

        assert "调用结束：未取得回馈（使用者已關閉回饋介面）" in log_text(env)

    @pytest.mark.asyncio
    async def test_unexpected_error_logs_type_only(self, env, monkeypatch):
        async def boom(self, *args, **kwargs):
            raise ValueError(r"读取 C:\secret\token.txt 失败")

        monkeypatch.setattr(WebFeedbackSession, "wait_for_feedback", boom)

        with pytest.raises(ValueError, match="secret"):
            await launch(env, "问题")

        text = log_text(env)
        assert "调用结束：异常 ValueError" in text
        assert "secret" not in text, "异常信息可能带路径，日志只记类型"

    @pytest.mark.asyncio
    async def test_continue_call_on_ended_session_is_logged_as_new_session(
        self, env, monkeypatch
    ):
        monkeypatch.setattr(
            WebFeedbackSession, "wait_for_feedback", immediate_soft_timeout
        )
        old, _ = new_waiting_session(env)
        old._cleanup_sync_enhanced(CleanupReason.MANUAL)  # 页面关了、会话被清理

        with pytest.raises(SoftTimeoutError):
            await launch(env, "继续等待", continue_waiting=True)

        assert "接续调用 是（旧会话已结束，已新建会话）" in log_text(env)


class TestServerTexts:
    """interactive_feedback 回给 AI 的文字：空回馈、没有结果都不是结束信号"""

    @staticmethod
    async def _call(monkeypatch, result):
        async def fake_launch(*args, **kwargs):
            return result

        monkeypatch.setattr(server, "launch_web_feedback_ui", fake_launch)
        monkeypatch.setattr(server, "save_feedback_to_file", lambda _: None)
        return await server.interactive_feedback(
            project_directory=".", summary="摘要", timeout=60
        )

    @pytest.mark.asyncio
    async def test_empty_feedback_is_not_an_end_signal(self, monkeypatch):
        items = await self._call(
            monkeypatch, {"interactive_feedback": "", "images": [], "settings": {}}
        )

        text = items[0].text
        assert "不是明确的结束指令" in text
        assert "请再次调用 interactive_feedback" in text
        assert "NOT an explicit end signal" in text
        assert "使用者未提供任何回饋內容" not in text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("missing", [None, {}])
    async def test_missing_result_asks_ai_to_continue_waiting(
        self, monkeypatch, missing
    ):
        items = await self._call(monkeypatch, missing)

        text = items[0].text
        assert "这不是结束信号" in text
        assert server.CONTINUE_WAITING_SUMMARY in text
        assert "使用者取消了回饋" not in text

    @pytest.mark.asyncio
    async def test_real_feedback_text_is_passed_through(self, monkeypatch):
        items = await self._call(
            monkeypatch,
            {"interactive_feedback": "继续做 B", "images": [], "settings": {}},
        )

        assert "继续做 B" in items[0].text
        assert "不是明确的结束指令" not in items[0].text

    @pytest.mark.asyncio
    async def test_real_feedback_ends_with_separate_end_turn_reminder(
        self, monkeypatch
    ):
        """正常回馈的末尾单独附一条收尾提醒，用户原文不被污染"""
        items = await self._call(
            monkeypatch,
            {"interactive_feedback": "继续做 B", "images": [], "settings": {}},
        )

        assert len(items) == 2
        assert "继续做 B" in items[0].text
        assert "系统提醒" not in items[0].text
        reminder = items[-1].text
        assert reminder == server.end_turn_reminder_text()
        assert "非用户内容" in reminder
        assert "再次调用 interactive_feedback" in reminder
        assert "重新计费" in reminder
        assert "LAST step" in reminder

    @pytest.mark.asyncio
    async def test_end_turn_reminder_comes_after_images(self, monkeypatch):
        """带图片时提醒仍在最后：这是 AI 决定怎么收尾前最后读到的内容"""
        image = ImageContent(type="image", data="aGk=", mimeType="image/png")
        monkeypatch.setattr(server, "process_images", lambda _: [image])
        items = await self._call(
            monkeypatch,
            {
                "interactive_feedback": "看这张图",
                "images": [{"name": "a.png", "size": 2, "data": b"hi"}],
                "settings": {},
            },
        )

        assert [item.type for item in items] == ["text", "image", "text"]
        assert items[-1].text == server.end_turn_reminder_text()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "result", [None, {"interactive_feedback": "", "images": [], "settings": {}}]
    )
    async def test_no_reminder_without_real_feedback(self, monkeypatch, result):
        """没有真实回馈时，原文字已带「再次调用」指令，不重复附加提醒"""
        items = await self._call(monkeypatch, result)

        assert len(items) == 1
        assert "系统提醒" not in items[0].text

    def test_no_response_text_tells_ai_to_continue_silently(self):
        """纯等待不必向用户汇报，否则每个软超时窗口 AI 都会多写一句话"""
        text = server.no_response_text("100 秒内没有收到用户回复")

        assert "无需向用户说明，直接再次调用" in text
        assert "no need to tell the user" in text
        # 加了「静默」不能冲淡原有的核心指令
        assert "这不是结束信号" in text
        assert "NOT a stop signal" in text
        assert server.CONTINUE_WAITING_SUMMARY in text
        assert "100 秒内没有收到用户回复" in text

    def test_empty_feedback_text_is_not_silent(self):
        """空回馈要 AI 简要说明进展并询问用户，不能套用「无需说明」"""
        text = server.empty_feedback_text()

        assert "无需向用户说明" not in text
        assert "no need to tell the user" not in text

    def test_tool_description_says_waiting_needs_no_explanation(self):
        """工具描述每轮都在上下文里，第一次续调之前模型就该知道不必说明"""
        doc = server.interactive_feedback.__doc__ or ""

        assert "no need to tell the user" in doc

    def test_tool_description_warns_that_ending_without_tool_is_billed(self):
        """工具描述每轮都在上下文里：写明只输出文字就结束会被当作新请求重新计费"""
        doc = server.interactive_feedback.__doc__ or ""

        assert "plain-text answers" in doc
        assert "billed as a new request" in doc
