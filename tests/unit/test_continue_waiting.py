#!/usr/bin/env python3
"""「继续等待」机制的回归测试

背景：Cursor 等 MCP 客户端约 2 分钟就会让 interactive_feedback 以请求超时报错，
旧版 AI 把它当成结束信号；而每次重试都会新建会话、刷新页面，用户写到一半的
回馈随之丢失。现在：

1. 服务端在客户端超时之前主动返回「用户尚未回复」（软超时），会话与页面保持原样；
2. AI 以「继续等待」暗号再次调用时沿用同一个会话；
3. 用户在两次调用之间提交的回馈留在会话里，下一次调用先交付它。
"""

import time

import pytest

from mcp_feedback_enhanced import server
from mcp_feedback_enhanced.server import (
    DEFAULT_SOFT_TIMEOUT,
    MIN_SOFT_TIMEOUT,
    SOFT_TIMEOUT_ENV,
    is_continue_waiting,
    resolve_soft_timeout,
)
from mcp_feedback_enhanced.web import main as web_main
from mcp_feedback_enhanced.web.models.feedback_session import (
    SessionStatus,
    SoftTimeoutError,
    WebFeedbackSession,
)


class TestResolveSoftTimeout:
    """环境变量到等待窗口的解析"""

    def test_unset_uses_default(self, monkeypatch):
        monkeypatch.delenv(SOFT_TIMEOUT_ENV, raising=False)

        assert resolve_soft_timeout() == DEFAULT_SOFT_TIMEOUT

    @pytest.mark.parametrize("raw", ["", "   ", "abc", "1.5"])
    def test_blank_or_unparseable_uses_default(self, monkeypatch, raw):
        monkeypatch.setenv(SOFT_TIMEOUT_ENV, raw)

        assert resolve_soft_timeout() == DEFAULT_SOFT_TIMEOUT

    @pytest.mark.parametrize("raw", ["0", "-1", "-600"])
    def test_non_positive_disables(self, monkeypatch, raw):
        monkeypatch.setenv(SOFT_TIMEOUT_ENV, raw)

        assert resolve_soft_timeout() is None

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("1", MIN_SOFT_TIMEOUT),
            ("9", MIN_SOFT_TIMEOUT),
            ("10", 10),
            ("90", 90),
            (" 45 ", 45),
        ],
    )
    def test_positive_is_clamped_to_minimum(self, monkeypatch, raw, expected):
        monkeypatch.setenv(SOFT_TIMEOUT_ENV, raw)

        assert resolve_soft_timeout() == expected

    def test_default_leaves_margin_below_cursor_request_timeout(self):
        """Cursor 的 MCP 请求超时约 120 秒：默认窗口必须留出余量"""
        assert DEFAULT_SOFT_TIMEOUT <= 110


class TestIsContinueWaiting:
    """「继续等待」暗号的识别"""

    @pytest.mark.parametrize(
        "summary",
        [
            "继续等待",
            "  继续等待  ",
            "「继续等待」",
            '"继续等待"',
            "[继续等待]",
            "继续等待。",
            "繼續等待",
            "Continue Waiting",
        ],
    )
    def test_accepts_sentinel_variants(self, summary):
        assert is_continue_waiting(summary)

    @pytest.mark.parametrize(
        "summary",
        ["", "我已完成了您請求的任務。", "继续等待用户确认后再部署", None, 123],
    )
    def test_rejects_other_summaries(self, summary):
        assert not is_continue_waiting(summary)


class TestToolPassesWaitingOptions:
    """interactive_feedback 把软超时窗口与接续标记交给 Web 层"""

    @pytest.fixture
    def seen(self, monkeypatch):
        calls: list[tuple] = []

        async def fake_launch(*args):
            calls.append(args)
            return {"interactive_feedback": "好", "images": [], "settings": {}}

        monkeypatch.setattr(server, "launch_web_feedback_ui", fake_launch)
        monkeypatch.setattr(server, "save_feedback_to_file", lambda _result: "unused")
        return calls

    @staticmethod
    def _tool():
        return getattr(server.interactive_feedback, "fn", server.interactive_feedback)

    @pytest.mark.asyncio
    async def test_sentinel_summary_marks_continue(self, monkeypatch, seen):
        monkeypatch.setenv(SOFT_TIMEOUT_ENV, "45")

        await self._tool()(project_directory=".", summary="继续等待", timeout=1800)

        (_project, summary, timeout, soft_timeout, continue_waiting) = seen[0]
        assert (summary, timeout, soft_timeout, continue_waiting) == (
            "继续等待",
            1800,
            45,
            True,
        )

    @pytest.mark.asyncio
    async def test_regular_summary_is_not_continue(self, monkeypatch, seen):
        monkeypatch.delenv(SOFT_TIMEOUT_ENV, raising=False)

        await self._tool()(project_directory=".", summary="真实摘要", timeout=1800)

        (_project, _summary, _timeout, soft_timeout, continue_waiting) = seen[0]
        assert continue_waiting is False
        assert soft_timeout == DEFAULT_SOFT_TIMEOUT

    @pytest.mark.asyncio
    async def test_disabled_soft_timeout_is_passed_as_none(self, monkeypatch, seen):
        monkeypatch.setenv(SOFT_TIMEOUT_ENV, "0")

        await self._tool()(project_directory=".", summary="真实摘要", timeout=1800)

        assert seen[0][3] is None

    @pytest.mark.asyncio
    async def test_soft_timeout_reports_waiting_not_error(self, monkeypatch):
        """软超时对 AI 是正常结果：给出接续指令，而不是错误信息"""

        async def fake_launch(*_args):
            raise SoftTimeoutError("100 秒内没有收到用户回复，回馈页面仍保持开启")

        monkeypatch.setattr(server, "launch_web_feedback_ui", fake_launch)

        result = await self._tool()(project_directory=".", summary="摘要", timeout=1800)

        text = result[0].text
        assert server.CONTINUE_WAITING_SUMMARY in text
        assert "不要结束对话" in text
        assert "100 秒" in text


class TestSoftTimeoutKeepsSessionAlive:
    """WebFeedbackSession：软超时只结束这一次等待"""

    @pytest.fixture
    def session(self, test_project_dir):
        s = WebFeedbackSession("t-soft", str(test_project_dir), "摘要")
        yield s
        s._cleanup_sync()

    @pytest.mark.asyncio
    async def test_soft_timeout_does_not_clean_up(self, session):
        with pytest.raises(SoftTimeoutError):
            await session.wait_for_feedback(timeout=1, keep_alive_on_timeout=True)

        assert not session._cleanup_done, "软超时不得清理会话资源"
        assert session.status is SessionStatus.WAITING
        assert not session.feedback_completed.is_set()
        assert session.is_waiting_for_feedback()

    @pytest.mark.asyncio
    async def test_soft_timeout_is_a_timeout_error(self, session):
        """没有专门处理软超时的调用方仍把它当作「暂时没有回馈」"""
        with pytest.raises(TimeoutError):
            await session.wait_for_feedback(timeout=1, keep_alive_on_timeout=True)

    @pytest.mark.asyncio
    async def test_soft_timeout_refreshes_last_activity(self, session):
        """长时间等待不得被空闲清理误判为过期"""
        session.last_activity = time.time() - 1000

        with pytest.raises(SoftTimeoutError):
            await session.wait_for_feedback(timeout=1, keep_alive_on_timeout=True)

        assert time.time() - session.last_activity < 5

    @pytest.mark.asyncio
    async def test_hard_timeout_still_cleans_up(self, session):
        with pytest.raises(TimeoutError) as info:
            await session.wait_for_feedback(timeout=1)

        assert not isinstance(info.value, SoftTimeoutError)
        assert session._cleanup_done
        assert session.status is SessionStatus.TIMEOUT
        assert not session.is_waiting_for_feedback()

    @pytest.mark.asyncio
    async def test_same_session_receives_feedback_after_soft_timeout(self, session):
        with pytest.raises(SoftTimeoutError):
            await session.wait_for_feedback(timeout=1, keep_alive_on_timeout=True)

        await session.submit_feedback("软超时之后才回复", [], {})
        result = await session.wait_for_feedback(timeout=5, keep_alive_on_timeout=True)

        assert result["interactive_feedback"] == "软超时之后才回复"

    @pytest.mark.asyncio
    async def test_feedback_between_calls_is_pending_until_delivered(self, session):
        assert not session.has_pending_feedback()

        await session.submit_feedback("两次调用之间提交", [], {})
        assert session.has_pending_feedback()

        result = await session.wait_for_feedback(timeout=5)

        assert result["interactive_feedback"] == "两次调用之间提交"
        assert not session.has_pending_feedback(), "交付后不得再被当作待取走的回馈"


class FakeWebSocket:
    """只需要能收 send_json 的最小 WebSocket 替身"""

    def __init__(self):
        self.sent: list[dict] = []

    async def send_json(self, message):
        self.sent.append(message)


class TestLaunchReusesSession:
    """launch_web_feedback_ui：何时沿用会话、何时新建"""

    @pytest.fixture
    def env(self, monkeypatch, web_ui_manager, test_project_dir):
        """不启动真实伺服器，也不真的打开浏览器"""
        monkeypatch.delenv("MCP_DESKTOP_MODE", raising=False)
        monkeypatch.setattr(web_main, "get_web_ui_manager", lambda: web_ui_manager)
        monkeypatch.setattr(web_ui_manager, "start_server", lambda: None)
        opened: list[str] = []
        monkeypatch.setattr(
            web_ui_manager, "open_browser", lambda url: opened.append(url) or True
        )
        return web_ui_manager, str(test_project_dir), opened

    @staticmethod
    async def _launch(project_dir, summary, *, continue_waiting=False, timeout=60):
        return await web_main.launch_web_feedback_ui(
            project_dir,
            summary,
            timeout,
            soft_timeout=1,
            continue_waiting=continue_waiting,
        )

    @pytest.mark.asyncio
    async def test_continue_reuses_waiting_session(self, env):
        manager, project_dir, opened = env
        with pytest.raises(SoftTimeoutError):
            await self._launch(project_dir, "真实摘要")
        session = manager.get_current_session()
        # 模拟第一次开出来的分页已连上并有心跳
        tab = FakeWebSocket()
        session.websocket = tab
        session.last_heartbeat = time.time()

        with pytest.raises(SoftTimeoutError):
            await self._launch(project_dir, "继续等待", continue_waiting=True)

        assert manager.get_current_session() is session, "必须沿用同一个会话"
        assert len(manager.sessions) == 1, "不得新建会话"
        assert tab.sent == [], "沿用会话不得向页面发刷新通知，否则页面草稿会被重置"
        assert len(opened) == 1, "不得重复打开浏览器"

    @pytest.mark.asyncio
    async def test_continue_after_session_ended_keeps_previous_summary(self, env):
        manager, project_dir, _opened = env
        # soft_timeout=None：按旧行为硬超时，会话被清理
        with pytest.raises(TimeoutError):
            await web_main.launch_web_feedback_ui(project_dir, "真实摘要", 1)
        old = manager.get_current_session()
        assert old.status is SessionStatus.TIMEOUT

        with pytest.raises(SoftTimeoutError):
            await self._launch(project_dir, "继续等待", continue_waiting=True)

        new = manager.get_current_session()
        assert new is not old, "旧会话已结束，必须新建会话"
        assert new.summary == "真实摘要", "页面不得显示接续暗号"

    @pytest.mark.asyncio
    async def test_continue_without_any_session_creates_one(self, env):
        """MCP 服务重启后没有任何会话：接续调用也要能工作"""
        manager, project_dir, _opened = env
        assert manager.get_current_session() is None

        with pytest.raises(SoftTimeoutError):
            await self._launch(project_dir, "继续等待", continue_waiting=True)

        assert manager.get_current_session() is not None

    @pytest.mark.asyncio
    async def test_feedback_submitted_between_calls_is_delivered(self, env):
        manager, project_dir, _opened = env
        with pytest.raises(SoftTimeoutError):
            await self._launch(project_dir, "问题")
        session = manager.get_current_session()
        await session.submit_feedback("两次调用之间的回复", [], {})

        # 非接续调用也必须先交付：新建会话会把这份回馈丢掉
        result = await self._launch(project_dir, "新的摘要")

        assert result["interactive_feedback"] == "两次调用之间的回复"
        assert manager.get_current_session() is session
        assert len(manager.sessions) == 1

    @pytest.mark.asyncio
    async def test_delivered_feedback_does_not_block_next_session(self, env):
        manager, project_dir, _opened = env
        with pytest.raises(SoftTimeoutError):
            await self._launch(project_dir, "问题")
        first = manager.get_current_session()
        await first.submit_feedback("回复", [], {})
        await self._launch(project_dir, "新的摘要")  # 交付

        with pytest.raises(SoftTimeoutError):
            await self._launch(project_dir, "下一轮摘要")

        second = manager.get_current_session()
        assert second is not first, "已交付后的普通调用要新建会话"
        assert second.summary == "下一轮摘要"
