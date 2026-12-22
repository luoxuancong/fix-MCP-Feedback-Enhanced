#!/usr/bin/env python3
"""撤回窗口（提交后短暂扣留、可撤回或立即送达）的回归测试

背景：提交反馈后回馈立刻交给 AI，内容发错了也收不回来。现在页面提交时可以带上
retract_window（秒）：回馈先扣留在服务端，窗口内用户可以撤回（修改后重发）或点
「立即送达」，到期自动送达。窗口内会话状态与结果都不动，等待端看不到这份回馈。

守住的约定：
1. 不带 retract_window（旧版页面）、0、负数、非数字、超出上限都等同立即送达；
2. 窗口内撤回 / 立即送达 / 到期三者只有一个生效，旧窗口的计时器不会影响新窗口；
3. 窗口内的回馈不会被用户超时、断线宽限、等待窗口结束、会话替换丢掉。
"""

import asyncio
import base64
import threading
import time
from types import SimpleNamespace

import pytest

from mcp_feedback_enhanced.web import main as web_main
from mcp_feedback_enhanced.web.models import feedback_session as fs_module
from mcp_feedback_enhanced.web.models.feedback_session import (
    RETRACT_WINDOW_MAX_SECONDS,
    CleanupReason,
    SessionStatus,
    SoftTimeoutError,
    WebFeedbackSession,
)
from mcp_feedback_enhanced.web.routes.main_routes import handle_websocket_message


PENDING = "session.feedbackPending"
RETRACTED = "session.feedbackRetracted"
NOT_PENDING = "session.feedbackNotPending"
SUBMITTED = "session.feedbackSubmitted"
ALREADY = "feedback.alreadySubmitted"


class FakeWebSocket:
    """只需要能收 send_json 的最小 WebSocket 替身"""

    def __init__(self):
        self.sent: list[dict] = []

    async def send_json(self, message):
        self.sent.append(message)


def codes(page: FakeWebSocket) -> list[str]:
    return [m["code"] for m in page.sent if m.get("type") == "notification"]


def wait_until(predicate, timeout=3.0):
    """轮询等条件成立：计时器回调与推送都发生在别的线程里，没有可 await 的对象"""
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
def env(monkeypatch, tmp_path, web_ui_manager, test_project_dir, server_loop):
    """不启动真实伺服器、不开浏览器、事件日志写到临时目录"""
    monkeypatch.delenv("MCP_DESKTOP_MODE", raising=False)
    monkeypatch.setattr(web_main, "get_web_ui_manager", lambda: web_ui_manager)
    monkeypatch.setattr(web_ui_manager, "start_server", lambda: None)
    monkeypatch.setattr(web_ui_manager, "open_browser", lambda url: True)
    monkeypatch.setattr(web_main, "CALL_EVENT_LOG", tmp_path / "call-events.log")
    web_ui_manager.server_loop = server_loop
    return SimpleNamespace(manager=web_ui_manager, project_dir=str(test_project_dir))


@pytest.fixture
def session(env):
    """挂着页面替身的等待中会话；计时器回调通过 server_loop 推送到替身上"""
    env.manager.create_session(env.project_dir, "摘要")
    s = env.manager.get_current_session()
    s.websocket = FakeWebSocket()
    yield s
    s._cleanup_sync()


@pytest.fixture
def page(session):
    return session.websocket


class TestNormalizeWindow:
    @pytest.mark.parametrize(
        "value", [None, 0, -1, "abc", float("nan"), float("inf"), 31, 999, [], {}]
    )
    def test_out_of_range_or_invalid_means_immediate(self, value):
        assert WebFeedbackSession._normalize_retract_window(value) == 0

    @pytest.mark.parametrize(
        ("value", "expected"),
        [(5, 5), ("5", 5), (0.2, 0.2), (RETRACT_WINDOW_MAX_SECONDS, 30)],
    )
    def test_valid_window_is_kept(self, value, expected):
        assert WebFeedbackSession._normalize_retract_window(value) == expected


class TestImmediateSubmit:
    """没有撤回窗口时行为与旧版完全一致"""

    @pytest.mark.parametrize("window", [0, None, -3, "x", 999])
    @pytest.mark.asyncio
    async def test_submits_immediately(self, session, page, window):
        await session.submit_feedback("你好", [], {}, retract_window=window)

        assert session.feedback_result == "你好"
        assert session.status == SessionStatus.FEEDBACK_SUBMITTED
        assert session.feedback_completed.is_set()
        assert session.pending_send is None
        assert codes(page) == [SUBMITTED]

    @pytest.mark.asyncio
    async def test_default_argument_is_immediate(self, session):
        await session.submit_feedback("旧调用方式", [], {})

        assert session.feedback_result == "旧调用方式"
        assert session.pending_send is None

    @pytest.mark.asyncio
    async def test_new_session_has_no_pending_and_declares_capability(self, session):
        info = session.get_status_info()

        assert info["pending_send"] is None
        assert info["capabilities"]["retract_window"] is True


class TestWindowHoldsFeedback:
    @pytest.mark.asyncio
    async def test_remaining_stays_inside_window(self, session, monkeypatch):
        # 4096.0 + 0.3 再相减会略大于 0.3，固定会话时钟即可稳定复现。
        now = 4096.0
        clock = SimpleNamespace(monotonic=lambda: now, time=time.time)
        monkeypatch.setattr(fs_module, "time", clock)
        await session.submit_feedback("倒计时", [], {}, retract_window=0.3)
        assert session.get_status_info()["pending_send"]["remaining"] == 0.3
        assert session._pending_send_remaining() == 0.3
        now += 0.1
        assert session._pending_send_remaining() == pytest.approx(0.2)
        now += 0.3
        assert session._pending_send_remaining() == 0

    @pytest.mark.asyncio
    async def test_holds_then_delivers_on_due(self, session, page):
        await session.submit_feedback("你好", [], {"k": 1}, retract_window=0.3)

        # 窗口内：结果、状态、等待事件都不动，页面只收到「待送达」
        assert session.feedback_result is None
        assert session.status == SessionStatus.WAITING
        assert not session.feedback_completed.is_set()
        assert session.settings == {}
        info = session.get_status_info()["pending_send"]
        assert info["window"] == 0.3
        assert 0 < info["remaining"] <= 0.3
        assert codes(page) == [PENDING]
        assert page.sent[0]["pending_send"]["window"] == 0.3

        # 到期：计时器线程写入会话并推送「已送达」
        wait_until(session.feedback_completed.is_set)
        assert session.feedback_result == "你好"
        assert session.status == SessionStatus.FEEDBACK_SUBMITTED
        assert session.settings == {"k": 1}
        assert session.pending_send is None
        wait_until(lambda: SUBMITTED in codes(page))
        assert session.get_status_info()["pending_send"] is None

    @pytest.mark.asyncio
    async def test_images_are_processed_with_the_pending_settings(self, session):
        small = {"name": "a.png", "data": base64.b64encode(b"x" * 10).decode()}
        small["size"] = 10
        big = {"name": "b.png", "data": base64.b64encode(b"y" * 500).decode()}
        big["size"] = 500

        await session.submit_feedback(
            "附图", [small, big], {"image_size_limit": 100}, retract_window=0.2
        )

        # 窗口内会话的设置与图片不被污染
        assert session.settings == {}
        assert session.images == []
        wait_until(session.feedback_completed.is_set)
        assert [i["name"] for i in session.images] == ["a.png"]
        assert session.settings == {"image_size_limit": 100}

    @pytest.mark.asyncio
    async def test_has_pending_feedback_covers_the_window(self, session):
        assert session.has_pending_feedback() is False

        await session.submit_feedback("你好", [], {}, retract_window=5)
        assert session.has_pending_feedback() is True

        await session.retract_pending_send()
        assert session.has_pending_feedback() is False


class TestRetract:
    @pytest.mark.asyncio
    async def test_retract_cancels_delivery(self, session, page):
        await session.submit_feedback("发错了", [], {}, retract_window=0.3)
        timer = session._pending_send_timer

        assert await session.retract_pending_send() is True

        assert session.pending_send is None
        assert timer.finished.is_set() or not timer.is_alive()
        assert codes(page) == [PENDING, RETRACTED]
        # 撤回通知带回被撤回的原文：页面窗口期间重新整理过、本地没有草稿时也能恢复
        retracted = next(m for m in page.sent if m.get("code") == RETRACTED)
        assert retracted["feedback"] == "发错了"
        await asyncio.sleep(0.5)
        assert session.feedback_result is None
        assert session.status == SessionStatus.WAITING
        assert not session.feedback_completed.is_set()

        # 撤回后可以重新提交
        await session.submit_feedback("改好了", [], {})
        assert session.feedback_result == "改好了"

    @pytest.mark.asyncio
    async def test_retract_without_pending_reports_not_pending(self, session, page):
        assert await session.retract_pending_send() is False
        assert codes(page) == [NOT_PENDING]

    @pytest.mark.asyncio
    async def test_retract_after_due_fails_and_keeps_feedback(self, session, page):
        await session.submit_feedback("已经送出", [], {}, retract_window=0.2)
        wait_until(session.feedback_completed.is_set)

        assert await session.retract_pending_send() is False
        assert session.feedback_result == "已经送出"
        assert NOT_PENDING in codes(page)

    @pytest.mark.asyncio
    async def test_old_timer_does_not_affect_new_window(self, session):
        await session.submit_feedback("第一版", [], {}, retract_window=0.3)
        await session.retract_pending_send()
        await session.submit_feedback("第二版", [], {}, retract_window=5)

        await asyncio.sleep(0.6)  # 旧窗口本应在 0.3 秒到期
        assert session.feedback_result is None
        assert session.pending_send["feedback"] == "第二版"

        await session.flush_pending_send()
        assert session.feedback_result == "第二版"

    @pytest.mark.asyncio
    async def test_stale_token_is_ignored(self, session):
        """计时器 cancel() 拦不住已开始执行的回呼：令牌不符的回呼必须什么都不做"""
        await session.submit_feedback("内容", [], {}, retract_window=5)

        session._on_pending_send_due(object())

        assert session.feedback_result is None
        assert session.pending_send is not None


class TestFlush:
    @pytest.mark.asyncio
    async def test_flush_delivers_immediately(self, session, page):
        await session.submit_feedback("赶时间", [], {}, retract_window=5)
        timer = session._pending_send_timer

        assert await session.flush_pending_send() is True

        assert session.feedback_result == "赶时间"
        assert session.status == SessionStatus.FEEDBACK_SUBMITTED
        assert session.pending_send is None
        assert timer.finished.is_set() or not timer.is_alive()
        assert codes(page) == [PENDING, SUBMITTED]

    @pytest.mark.asyncio
    async def test_flush_without_pending_reports_not_pending(self, session, page):
        assert await session.flush_pending_send() is False
        assert codes(page) == [NOT_PENDING]
        assert session.feedback_result is None


class TestDuplicateSubmit:
    @pytest.mark.parametrize("second_window", [0, 5])
    @pytest.mark.asyncio
    async def test_second_submit_during_window_is_ignored(
        self, session, page, second_window
    ):
        await session.submit_feedback("第一次", [], {}, retract_window=5)

        await session.submit_feedback("第二次", [], {}, retract_window=second_window)

        assert session.pending_send["feedback"] == "第一次"
        assert session.feedback_result is None
        assert codes(page) == [PENDING, ALREADY]

    @pytest.mark.asyncio
    async def test_submit_after_delivery_is_ignored(self, session, page):
        await session.submit_feedback("第一次", [], {})

        await session.submit_feedback("第二次", [], {}, retract_window=5)

        assert session.feedback_result == "第一次"
        assert session.pending_send is None
        assert codes(page) == [SUBMITTED, ALREADY]


class TestInteractionWithSessionLifecycle:
    """窗口内的回馈不能被其他会话结束的路径丢掉"""

    @pytest.mark.asyncio
    async def test_user_timeout_does_not_override_pending(self, session):
        session.update_timeout_settings(enabled=True, timeout_seconds=0.2)
        await session.submit_feedback("赶在超时前提交", [], {}, retract_window=0.6)

        await asyncio.sleep(0.4)  # 用户超时回呼已在 0.2 秒触发
        assert session.status == SessionStatus.WAITING

        wait_until(session.feedback_completed.is_set)
        assert session.feedback_result == "赶在超时前提交"
        assert session.status == SessionStatus.FEEDBACK_SUBMITTED

    @pytest.mark.asyncio
    async def test_disconnect_grace_does_not_override_pending(
        self, session, monkeypatch
    ):
        monkeypatch.setattr(fs_module, "CLIENT_DISCONNECT_GRACE_SECONDS", 0.2)
        await session.submit_feedback("提交后关了页面", [], {}, retract_window=0.6)
        session.on_client_disconnected()

        await asyncio.sleep(0.4)  # 断线宽限已在 0.2 秒到期
        assert session.status == SessionStatus.WAITING

        wait_until(session.feedback_completed.is_set)
        assert session.feedback_result == "提交后关了页面"
        assert session.status == SessionStatus.FEEDBACK_SUBMITTED

    @pytest.mark.parametrize("cleanup", ["sync", "enhanced"])
    @pytest.mark.asyncio
    async def test_cleanup_cancels_pending(self, session, cleanup):
        await session.submit_feedback("会话要结束了", [], {}, retract_window=0.3)
        timer = session._pending_send_timer

        if cleanup == "sync":
            session._cleanup_sync()
        else:
            session._cleanup_sync_enhanced(CleanupReason.EXPIRED)

        assert session.pending_send is None
        assert timer.finished.is_set() or not timer.is_alive()
        await asyncio.sleep(0.5)
        assert session.feedback_result is None

    @pytest.mark.asyncio
    async def test_wait_returns_feedback_after_window(self, session):
        waiter = asyncio.create_task(session.wait_for_feedback(10))
        await asyncio.sleep(0.1)

        await session.submit_feedback("等窗口结束", [], {}, retract_window=0.4)
        assert not waiter.done()

        result = await asyncio.wait_for(waiter, timeout=5)
        assert result["interactive_feedback"] == "等窗口结束"
        assert session.feedback_delivered is True

    @pytest.mark.asyncio
    async def test_soft_timeout_inside_window_still_delivers(self, session):
        """等待窗口恰好在撤回窗口内结束：多等到回馈送达，不能当成「没有回复」"""
        waiter = asyncio.create_task(
            session.wait_for_feedback(1, keep_alive_on_timeout=True)
        )
        await asyncio.sleep(0.2)

        await session.submit_feedback("软超时前后提交", [], {}, retract_window=1.5)

        result = await asyncio.wait_for(waiter, timeout=8)
        assert result["interactive_feedback"] == "软超时前后提交"

    @pytest.mark.asyncio
    async def test_soft_timeout_without_pending_is_unchanged(self, session):
        with pytest.raises(SoftTimeoutError):
            await session.wait_for_feedback(1, keep_alive_on_timeout=True)

    @pytest.mark.asyncio
    async def test_next_call_reuses_session_with_pending(self, env, session):
        """AI 在窗口内重新调用（普通摘要、非「继续等待」）：必须沿用会话，不能新建而丢掉回馈"""
        await session.submit_feedback("窗口内的回复", [], {}, retract_window=0.4)

        result = await web_main.launch_web_feedback_ui(
            env.project_dir, "新的摘要", 60, soft_timeout=5, continue_waiting=False
        )

        assert result["interactive_feedback"] == "窗口内的回复"
        assert env.manager.get_current_session() is session


class TestBoundFeedback:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "action", ["submit_feedback", "retract_feedback", "flush_feedback"]
    )
    async def test_stale_page_cannot_change_current_round(
        self, env, session, page, action
    ):
        if action != "submit_feedback":
            await session.submit_feedback("新会话", [], {}, retract_window=20)
        original = session.pending_send
        await handle_websocket_message(
            env.manager,
            session,
            {"type": action, "session_id": "old", "feedback": "旧会话"},
        )
        assert session.feedback_result is None
        assert session.pending_send is original
        assert page.sent[-1]["code"] == "feedback.sessionChanged"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("window", [0, 5])
    @pytest.mark.parametrize("bad_data", ["!!!!", "YQ==?", "YWJjZA=="])
    async def test_bad_image_rejects_entire_reply_and_allows_retry(
        self, env, session, page, window, bad_data
    ):
        good = {"name": "ok.png", "data": "YQ==", "size": 1, "type": "image/png"}
        message = {
            "type": "submit_feedback",
            "session_id": session.session_id,
            "feedback": "请看图",
            "settings": {"image_size_limit": 3},
            "images": [good, dict(good, data=bad_data)],
            "retract_window": window,
            "recording": "full",
        }
        await handle_websocket_message(env.manager, session, message)
        assert page.sent[-1]["code"] == "feedback.invalidImages"
        assert not session.has_pending_feedback()
        assert not session.user_messages and not session.feedback_completed.is_set()
        assert not session.settings
        await handle_websocket_message(
            env.manager, session, dict(message, images=[good], retract_window=0)
        )
        assert session.images[0]["data"] == b"a"
        assert len(session.user_messages) == 1

    @pytest.mark.asyncio
    async def test_retract_after_refresh_and_record_only_on_commit(
        self, env, session, page
    ):
        image = {"name": "shot.png", "data": "YWJj", "type": "image/png", "size": 3}
        message = {
            "type": "submit_feedback",
            "session_id": session.session_id,
            "feedback": "附图",
            "images": [image],
            "retract_window": 20,
            "recording": "full",
        }
        await handle_websocket_message(env.manager, session, message)
        assert not session.user_messages
        session.websocket = restored = FakeWebSocket()
        await session.retract_pending_send()
        assert restored.sent[-1]["images"] == [image]
        assert not session.user_messages
        await handle_websocket_message(env.manager, session, message)
        await session.flush_pending_send()
        await handle_websocket_message(env.manager, session, message)
        assert len(session.user_messages) == 1
        assert session.user_messages[0]["content"] == "附图"
        assert "data" not in session.user_messages[0]["images"][0]
        assert session.get_status_info()["feedback_delivered"] is False
        assert restored.sent[-2]["session_id"] == session.session_id
        await session.wait_for_feedback(2)
        assert session.get_status_info()["feedback_delivered"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("level", ["basic", "disabled"])
    async def test_history_respects_recording_level(self, env, session, level):
        await handle_websocket_message(
            env.manager,
            session,
            {
                "type": "submit_feedback",
                "session_id": session.session_id,
                "feedback": "private",
                "submission_method": "auto",
                "recording": level,
            },
        )
        if level == "basic":
            record = session.user_messages[0]
            assert (
                record["content_length"] == 7 and record["submission_method"] == "auto"
            )
            assert "content" not in record and "images" not in record
        else:
            assert session.user_messages == []


class TestWebSocketMessages:
    @pytest.mark.asyncio
    async def test_submit_with_window_then_retract(self, env, session, page):
        await handle_websocket_message(
            env.manager,
            session,
            {
                "type": "submit_feedback",
                "feedback": "你好",
                "images": [],
                "settings": {},
                "retract_window": 5,
            },
        )
        assert session.pending_send is not None
        assert session.feedback_result is None

        await handle_websocket_message(
            env.manager, session, {"type": "retract_feedback"}
        )

        assert session.pending_send is None
        assert codes(page) == [PENDING, RETRACTED]

    @pytest.mark.asyncio
    async def test_flush_message(self, env, session):
        await handle_websocket_message(
            env.manager,
            session,
            {"type": "submit_feedback", "feedback": "你好", "retract_window": 5},
        )

        await handle_websocket_message(env.manager, session, {"type": "flush_feedback"})

        assert session.feedback_result == "你好"

    @pytest.mark.asyncio
    async def test_old_page_without_window_submits_immediately(self, env, session):
        await handle_websocket_message(
            env.manager,
            session,
            {"type": "submit_feedback", "feedback": "旧版页面", "images": []},
        )

        assert session.feedback_result == "旧版页面"
        assert session.pending_send is None

    @pytest.mark.parametrize("window", ["abc", -3, 999, None])
    @pytest.mark.asyncio
    async def test_bad_window_from_page_submits_immediately(self, env, session, window):
        await handle_websocket_message(
            env.manager,
            session,
            {
                "type": "submit_feedback",
                "feedback": "异常参数",
                "retract_window": window,
            },
        )

        assert session.feedback_result == "异常参数"
