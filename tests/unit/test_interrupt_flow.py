#!/usr/bin/env python3
"""AI 干活期间的用户插话：会话层、WebSocket 层与补发的回归测试

用户在 AI 干活期间（回馈已提交、AI 还没有再次调用本工具）发现它走偏了，在页面上发
「插话」。插话先落进收件箱，由 Cursor 的 hook 在 AI 下一次工具调用时送达；hook 没装、
或 AI 一直没有再调用工具时，下一次 interactive_feedback 调用会把插话补发。

守住的约定：
1. 只有回馈已提交（AI 干活中）的会话才接受插话；
2. 插话经过的 WebSocket 必须通过 Origin 校验，跨站网页不能往收件箱里写东西；
3. hook 没来得及送达的插话，在下一次调用时补发，且只补发一次；
4. 日志只记数量，不记插话内容。
"""

import base64
import json
import time
from types import SimpleNamespace

import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient

from mcp_feedback_enhanced.web import main as web_main
from mcp_feedback_enhanced.web.models import feedback_session as session_module
from mcp_feedback_enhanced.web.models.feedback_session import (
    INTERRUPT_HISTORY_LIMIT,
    CleanupReason,
    SessionStatus,
    SoftTimeoutError,
)
from mcp_feedback_enhanced.web.routes.main_routes import handle_websocket_message
from mcp_feedback_enhanced.web.utils import interrupt_inbox as inbox


# 纠正附带的图片：服务端只按文件头识别类型，不解码图片
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
IMG = {
    "name": "shot.png",
    "size": len(PNG),
    "type": "image/png",
    "data": base64.b64encode(PNG).decode("ascii"),
}


class FakeWebSocket:
    """只需要能收 send_json 的最小 WebSocket 替身"""

    def __init__(self):
        self.sent: list[dict] = []

    async def send_json(self, message):
        self.sent.append(message)

    def last(self, message_type: str) -> dict:
        return [m for m in self.sent if m.get("type") == message_type][-1]


@pytest.fixture
def box(tmp_path, monkeypatch):
    root = tmp_path / "inbox"
    monkeypatch.setenv(inbox.INBOX_ENV, str(root))
    return root


@pytest.fixture
def env(monkeypatch, tmp_path, box, web_ui_manager, test_project_dir):
    """不启动真实伺服器、不开浏览器、事件日志写到临时目录；家目录由 conftest 隔离"""
    monkeypatch.delenv("MCP_DESKTOP_MODE", raising=False)
    monkeypatch.setattr(web_main, "get_web_ui_manager", lambda: web_ui_manager)
    monkeypatch.setattr(web_ui_manager, "start_server", lambda: None)
    monkeypatch.setattr(web_ui_manager, "open_browser", lambda url: True)
    log = tmp_path / "call-events.log"
    monkeypatch.setattr(web_main, "CALL_EVENT_LOG", log)
    return SimpleNamespace(
        manager=web_ui_manager, project_dir=str(test_project_dir), log=log
    )


@pytest.fixture
def session(env):
    """挂着页面替身的会话"""
    env.manager.create_session(env.project_dir, "摘要")
    s = env.manager.get_current_session()
    s.websocket = FakeWebSocket()
    yield s
    s._cleanup_sync()


async def submit(session, text="好的，开始吧"):
    await session.submit_feedback(text, [], {})
    assert session.status == SessionStatus.FEEDBACK_SUBMITTED


async def launch(env, summary="新的问题", *, continue_waiting=False):
    return await web_main.launch_web_feedback_ui(
        env.project_dir, summary, 60, soft_timeout=1, continue_waiting=continue_waiting
    )


class TestSessionAcceptsInterruptOnlyWhileAIIsWorking:
    @pytest.mark.asyncio
    async def test_accepted_after_feedback_is_submitted(self, session):
        await submit(session)

        item = session.post_interrupt("方向不对，先别改数据库")

        assert item["text"] == "方向不对，先别改数据库"
        info = session.get_status_info()
        assert info["capabilities"]["interrupt"] is True
        assert [(i["id"], i["status"]) for i in info["interrupts"]] == [
            (item["id"], "pending")
        ]
        assert isinstance(info["interrupt_hook_installed"], bool)

    @pytest.mark.asyncio
    async def test_status_announces_image_support_and_reports_only_image_counts(
        self, session
    ):
        await submit(session)
        session.post_interrupt("看图", [IMG])

        info = session.get_status_info()

        assert info["capabilities"]["interrupt_images"] is True
        # 页面只拿到张数：图片内容与文件名都不进状态消息
        assert set(info["interrupts"][0]) == {
            "id",
            "text",
            "created_at",
            "image_count",
            "status",
        }
        assert info["interrupts"][0]["image_count"] == 1

    @pytest.mark.asyncio
    async def test_image_only_interrupt_is_accepted(self, session):
        await submit(session)

        item = session.post_interrupt("", [IMG])

        assert item["text"] == ""
        assert item["image_count"] == 1

    def test_rejected_while_waiting_for_user(self, session):
        """还在等用户回复：用户应该直接提交回馈，而不是发插话"""
        with pytest.raises(inbox.InterruptRejected) as exc:
            session.post_interrupt("x")

        assert exc.value.reason == "not_submitted"
        assert session.get_status_info()["interrupt_hook_installed"] is None

    @pytest.mark.asyncio
    async def test_rejected_while_retract_window_holds_the_feedback(self, session):
        await session.submit_feedback("还在窗口里", [], {}, retract_window=5)

        with pytest.raises(inbox.InterruptRejected) as exc:
            session.post_interrupt("x")

        assert exc.value.reason == "not_submitted"

    @pytest.mark.asyncio
    async def test_rejected_after_cleanup(self, session):
        await submit(session)
        session._cleanup_sync_enhanced(CleanupReason.EXPIRED)

        with pytest.raises(inbox.InterruptRejected) as exc:
            session.post_interrupt("x")

        assert exc.value.reason == "not_submitted"

    @pytest.mark.asyncio
    async def test_history_is_capped_and_status_follows_the_inbox(self, session):
        await submit(session)
        first = session.post_interrupt("第一条")
        # 模拟 hook 取走了第一条
        assert inbox._transition(
            inbox.project_inbox_dir(session.project_directory), first["id"], "consumed"
        )

        statuses = {i["id"]: i["status"] for i in session.get_interrupt_infos()}
        assert statuses[first["id"]] == "consumed"

        for n in range(INTERRUPT_HISTORY_LIMIT + 5):
            session._remember_interrupts(
                [{"id": f"{n:013d}-deadbeef", "text": "x", "created_at": 0}]
            )
        assert len(session.interrupts) == INTERRUPT_HISTORY_LIMIT


class TestWebSocketMessages:
    @pytest.mark.asyncio
    async def test_submit_interrupt_replies_with_the_posted_item(self, env, session):
        await submit(session)

        await handle_websocket_message(
            env.manager, session, {"type": "submit_interrupt", "text": "换个思路"}
        )

        reply = session.websocket.last("interrupt_posted")
        assert reply["item"]["text"] == "换个思路"
        assert reply["item"]["status"] == "pending"
        assert [i["text"] for i in reply["interrupts"]] == ["换个思路"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("payload", "reason"),
        [
            ({"text": ""}, "empty"),
            ({"text": "   "}, "empty"),
            ({"text": None}, "empty"),
            ({"text": 123}, "empty"),
            ({}, "empty"),
            ({"text": "x" * (inbox.INTERRUPT_MAX_CHARS + 1)}, "too_long"),
        ],
    )
    async def test_bad_text_is_rejected_with_a_reason(
        self, env, session, payload, reason
    ):
        await submit(session)

        await handle_websocket_message(
            env.manager, session, {"type": "submit_interrupt", **payload}
        )

        assert session.websocket.last("interrupt_rejected")["reason"] == reason
        assert session.interrupts == []

    @pytest.mark.asyncio
    async def test_submit_interrupt_with_images(self, env, session):
        await submit(session)

        await handle_websocket_message(
            env.manager,
            session,
            {"type": "submit_interrupt", "text": "看图", "images": [IMG, IMG]},
        )

        reply = session.websocket.last("interrupt_posted")
        assert reply["item"]["image_count"] == 2
        assert reply["interrupts"][0]["image_count"] == 2
        assert "images" not in reply["item"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("images", "reason"),
        [
            ([{"data": "!!!"}], "bad_image"),
            ("not a list", "bad_image"),
            ([IMG] * (inbox.INTERRUPT_MAX_IMAGES + 1), "too_many_images"),
        ],
    )
    async def test_bad_images_are_rejected_with_a_reason(
        self, env, session, images, reason
    ):
        await submit(session)

        await handle_websocket_message(
            env.manager,
            session,
            {"type": "submit_interrupt", "text": "x", "images": images},
        )

        assert session.websocket.last("interrupt_rejected")["reason"] == reason
        assert session.interrupts == []

    @pytest.mark.asyncio
    async def test_rejected_when_not_submitted_yet(self, env, session):
        await handle_websocket_message(
            env.manager, session, {"type": "submit_interrupt", "text": "太早了"}
        )

        assert session.websocket.last("interrupt_rejected")["reason"] == "not_submitted"
        assert not inbox.project_inbox_dir(session.project_directory).exists()

    @pytest.mark.asyncio
    async def test_revoke_before_delivery(self, env, session):
        await submit(session)
        item = session.post_interrupt("发错了")

        await handle_websocket_message(
            env.manager, session, {"type": "revoke_interrupt", "id": item["id"]}
        )

        reply = session.websocket.last("interrupt_update")
        assert reply["revoke_result"] == "revoked"
        assert reply["interrupts"][0]["status"] == "revoked"
        assert inbox.claim_pending(session.project_directory) == []

    @pytest.mark.asyncio
    async def test_revoke_after_ai_received_it_reports_consumed(self, env, session):
        await submit(session)
        item = session.post_interrupt("已经送到了")
        inbox._transition(
            inbox.project_inbox_dir(session.project_directory), item["id"], "consumed"
        )

        await handle_websocket_message(
            env.manager, session, {"type": "revoke_interrupt", "id": item["id"]}
        )

        assert session.websocket.last("interrupt_update")["revoke_result"] == "consumed"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_id", [None, "", "../../x", 42, {"a": 1}])
    async def test_revoke_with_bad_id_is_harmless(self, env, session, bad_id):
        await submit(session)
        item = session.post_interrupt("不能被误撤销")

        await handle_websocket_message(
            env.manager, session, {"type": "revoke_interrupt", "id": bad_id}
        )

        assert session.get_interrupt_infos()[0]["status"] == "pending"
        assert session.get_interrupt_infos()[0]["id"] == item["id"]

    @pytest.mark.asyncio
    async def test_interrupt_status_polling(self, env, session):
        await submit(session)
        item = session.post_interrupt("轮询")
        inbox._transition(
            inbox.project_inbox_dir(session.project_directory), item["id"], "consumed"
        )

        await handle_websocket_message(
            env.manager, session, {"type": "interrupt_status"}
        )

        update = session.websocket.last("interrupt_update")
        assert update["interrupts"][0]["status"] == "consumed"
        assert "revoke_result" not in update


class TestCrossSiteCannotWriteToInbox:
    """插话只走 /ws：它必须和其他会改状态的入口一样挡住跨站网页"""

    @pytest.mark.asyncio
    async def test_foreign_origin_websocket_is_refused(self, env, session):
        await submit(session)
        client = TestClient(env.manager.app)
        inbox_dir = inbox.project_inbox_dir(session.project_directory)

        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect(
                "/ws", headers={"Origin": "https://evil.example"}
            ) as ws:
                ws.send_json({"type": "submit_interrupt", "text": "删库跑路"})
        assert exc.value.code == 4003

        assert session.interrupts == []
        assert not inbox_dir.exists() or not list(inbox_dir.iterdir())

    @pytest.mark.asyncio
    async def test_same_origin_websocket_works(self, env, session):
        """对照：同源页面走同一条路必须正常，证明上面的拒绝确实来自 Origin 校验"""
        await submit(session)
        client = TestClient(env.manager.app)
        origin = f"http://127.0.0.1:{env.manager.port}"

        with client.websocket_connect("/ws", headers={"Origin": origin}) as ws:
            assert ws.receive_json()["type"] == "connection_established"
            ws.send_json({"type": "submit_interrupt", "text": "同源插话"})
            # 连接建立后服务端还可能推送 status_update 等消息：读到插话回执为止
            replies = []
            while not replies or replies[-1]["type"] not in (
                "interrupt_posted",
                "interrupt_rejected",
            ):
                replies.append(ws.receive_json())

        assert replies[-1]["type"] == "interrupt_posted", replies
        assert [i["text"] for i in session.interrupts] == ["同源插话"]


class TestInterruptImagesOverWebSocket:
    """图片随 JSON 帧经真实 WebSocket 发来：覆盖序列化、路由、落盘整条链路"""

    @pytest.mark.asyncio
    async def test_images_sent_over_websocket_are_saved_for_the_ai(self, env, session):
        await submit(session)
        client = TestClient(env.manager.app)
        origin = f"http://127.0.0.1:{env.manager.port}"

        with client.websocket_connect("/ws", headers={"Origin": origin}) as ws:
            assert ws.receive_json()["type"] == "connection_established"
            ws.send_json({"type": "submit_interrupt", "text": "看图", "images": [IMG]})
            replies = []
            while not replies or replies[-1]["type"] not in (
                "interrupt_posted",
                "interrupt_rejected",
            ):
                replies.append(ws.receive_json())

        reply = replies[-1]
        assert reply["type"] == "interrupt_posted", replies
        assert reply["item"]["image_count"] == 1
        # 图片落在收件箱里；回执只带张数，不带图片内容
        inbox_dir = inbox.project_inbox_dir(session.project_directory)
        assert len(list(inbox_dir.glob("*.img1.png"))) == 1
        assert IMG["data"] not in json.dumps(reply)


class TestFallbackDelivery:
    """hook 没来得及送达的插话，在 AI 下一次调用时补发"""

    @pytest.mark.asyncio
    async def test_new_call_delivers_pending_interrupts_immediately(self, env, box):
        env.manager.create_session(env.project_dir, "上一轮")
        old = env.manager.get_current_session()
        await old.submit_feedback("好的", [], {})
        first = old.post_interrupt("先别动配置")
        second = old.post_interrupt("改完告诉我")
        await old.wait_for_feedback(5, keep_alive_on_timeout=True)  # AI 取走了回馈

        # AI 带着新的摘要重新调用：不会等用户，立刻带着补发的插话返回
        result = await launch(env, "做完了，请确认")

        text = result["interactive_feedback"]
        assert "1. 先别动配置" in text
        assert "2. 改完告诉我" in text
        assert "不是对你本次 interactive_feedback 摘要的回复" in text
        new = env.manager.get_current_session()
        assert new is not old
        statuses = {i["id"]: i["status"] for i in new.get_interrupt_infos()}
        assert statuses == {first["id"]: "fallback", second["id"]: "fallback"}

        # 只补发一次：下一次调用回到正常等待
        with pytest.raises(SoftTimeoutError):
            await launch(env, "又一次")

    @pytest.mark.asyncio
    async def test_new_call_delivers_the_images_with_the_fallback(self, env, box):
        env.manager.create_session(env.project_dir, "上一轮")
        old = env.manager.get_current_session()
        await old.submit_feedback("好的", [], {})
        old.post_interrupt("看这张图", [IMG])
        await old.wait_for_feedback(5, keep_alive_on_timeout=True)

        result = await launch(env, "做完了")

        assert "附带 1 张图片" in result["interactive_feedback"]
        assert len(result["images"]) == 1
        assert result["images"][0]["data"] == PNG

    @pytest.mark.asyncio
    async def test_image_only_interrupt_is_delivered_by_the_fallback(self, env, box):
        env.manager.create_session(env.project_dir, "上一轮")
        old = env.manager.get_current_session()
        await old.submit_feedback("好的", [], {})
        old.post_interrupt("", [IMG])
        await old.wait_for_feedback(5, keep_alive_on_timeout=True)

        result = await launch(env, "做完了")

        assert "只发来 1 张图片" in result["interactive_feedback"]
        assert len(result["images"]) == 1

    @pytest.mark.asyncio
    async def test_fallback_images_ignore_the_default_image_size_limit(
        self, env, box, monkeypatch
    ):
        """图片在发送时已按自己的上限校验过：补发时不能再被回馈的默认大小限制静默丢掉"""
        monkeypatch.setattr(session_module, "MAX_IMAGE_SIZE", 8)
        env.manager.create_session(env.project_dir, "上一轮")
        old = env.manager.get_current_session()
        await old.submit_feedback("好的", [], {})
        old.post_interrupt("看这张图", [IMG])
        await old.wait_for_feedback(5, keep_alive_on_timeout=True)

        result = await launch(env, "做完了")

        assert len(result["images"]) == 1

    @pytest.mark.asyncio
    async def test_images_ride_along_after_the_feedbacks_own_images(self, env, session):
        await session.submit_feedback("原来的回复", [{**IMG, "name": "own.png"}], {})
        session.post_interrupt("补充一个纠正", [IMG])

        result = await launch(env, "新的摘要")

        names = [i["name"] for i in result["images"]]
        assert len(names) == 2
        assert names[0] == "own.png"
        assert names[1].endswith(".img1.png")

    @pytest.mark.asyncio
    async def test_hook_consumed_interrupt_is_not_delivered_again(self, env, box):
        env.manager.create_session(env.project_dir, "上一轮")
        old = env.manager.get_current_session()
        await old.submit_feedback("好的", [], {})
        item = old.post_interrupt("hook 已经送过了")
        inbox._transition(
            inbox.project_inbox_dir(env.project_dir), item["id"], "consumed"
        )
        await old.wait_for_feedback(5, keep_alive_on_timeout=True)

        with pytest.raises(SoftTimeoutError):
            await launch(env, "新的摘要")

    @pytest.mark.asyncio
    async def test_other_projects_interrupts_are_not_delivered(
        self, env, box, tmp_path
    ):
        inbox.post_interrupt(str(tmp_path / "another-project"), "别的项目的")

        with pytest.raises(SoftTimeoutError):
            await launch(env, "我的摘要")

    @pytest.mark.asyncio
    async def test_interrupt_sent_before_ai_takes_the_feedback_rides_along(
        self, env, session
    ):
        """回馈已提交、AI 还没取走时用户又发了纠正：沿用会话取回馈时一并交给 AI"""
        await submit(session, "原来的回复")
        session.post_interrupt("补充一个纠正")

        result = await launch(env, "新的摘要")

        text = result["interactive_feedback"]
        assert text.startswith("原来的回复")
        assert "补充一个纠正" in text
        assert env.manager.get_current_session() is session

    @pytest.mark.asyncio
    async def test_log_records_counts_not_content(self, env, box):
        env.manager.create_session(env.project_dir, "上一轮")
        old = env.manager.get_current_session()
        await old.submit_feedback("好的", [], {})
        old.post_interrupt("这是一段不该出现在日志里的机密内容")
        await old.wait_for_feedback(5, keep_alive_on_timeout=True)

        await launch(env, "新的摘要")

        log = env.log.read_text(encoding="utf-8")
        assert "补发 1 条" in log
        assert "机密内容" not in log

    @pytest.mark.asyncio
    async def test_expired_interrupts_are_not_delivered(self, env, box):
        stale = f"{int((time.time() - 3600) * 1000):013d}-deadbeef"
        directory = inbox.project_inbox_dir(env.project_dir)
        directory.mkdir(parents=True)
        (directory / f"{stale}.json").write_text(
            json.dumps({"id": stale, "text": "一小时前的"}), encoding="utf-8"
        )

        with pytest.raises(SoftTimeoutError):
            await launch(env, "新的摘要")
        assert inbox.get_statuses(env.project_dir, [stale])[stale] == "expired"
