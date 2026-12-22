#!/usr/bin/env python3
"""
Web 回饋會話模型
===============

管理 Web 回饋會話的資料和邏輯。
"""

import asyncio
import base64
import os
import threading
import time
from collections.abc import Callable
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

import psutil
from fastapi import WebSocket

from ...debug import web_debug_log as debug_log
from ...utils.error_handler import ErrorHandler, ErrorType
from ...utils.resource_manager import get_resource_manager
from ..constants import get_message_code
from ..utils import interrupt_inbox


class SessionStatus(Enum):
    """會話狀態枚舉 - 單向流轉設計"""

    WAITING = "waiting"  # 等待中
    ACTIVE = "active"  # 活躍狀態
    FEEDBACK_SUBMITTED = "feedback_submitted"  # 已提交反饋
    COMPLETED = "completed"  # 已完成
    ERROR = "error"  # 錯誤（終態）
    TIMEOUT = "timeout"  # 超時（終態）
    EXPIRED = "expired"  # 已過期（終態）


class CleanupReason(Enum):
    """清理原因枚舉"""

    TIMEOUT = "timeout"  # 超時清理
    EXPIRED = "expired"  # 過期清理
    MEMORY_PRESSURE = "memory_pressure"  # 內存壓力清理
    MANUAL = "manual"  # 手動清理
    ERROR = "error"  # 錯誤清理
    SHUTDOWN = "shutdown"  # 系統關閉清理


# 常數定義
MAX_IMAGE_SIZE = 1 * 1024 * 1024  # 1MB 圖片大小限制
SUPPORTED_IMAGE_TYPES = {
    "image/png",
    "image/jpeg",
    "image/jpg",
    "image/gif",
    "image/bmp",
    "image/webp",
}
TEMP_DIR = Path.home() / ".cache" / "interactive-feedback-mcp-web"

# 最後一條登記的前端連線斷開後，等多久才把會話視為「使用者已關閉介面」（#162）。
# 後端只登記最新的一條 WebSocket：舊分頁的連線要等它下一次應用層心跳
# （websocket-manager.js，60 秒）才會被判定失效並重連，寬限必須大於「一次心跳
# 週期 + 首次重連」，否則「開兩個分頁、關掉後開的那個」會把還在的使用者判成離開。
# 75 秒只保證正常網路下的這條路徑；首次重連就失敗而走完整個退避序列
# （1+2+4+8+16 秒 + jitter，再 31-36 秒）會超過寬限，那種情況視同斷線收尾。
CLIENT_DISCONNECT_GRACE_SECONDS = 75

# 软超时返回后，等 AI 接续调用的宽限（秒）。AI 收到「用户尚未回复」后通常几秒内就会
# 以「继续等待」再次调用；超过宽限仍没来，说明 AI 那边没有继续（对话已结束、调用在
# 客户端被审批拦下、被取消等），页面据此提示用户回 Cursor 查看。只用于诊断提示，
# 不改变会话的任何处理。
# 取 5 分钟：AI 可能正在处理长命令或遇到断线重试，30 秒就提示「未续调」太早，
# 容易让用户误以为对话已结束。
RESUME_OVERDUE_SECONDS = 300

# 撤回窗口（秒）的上限。提交后回馈先在服务端扣留一小段时间，期间用户可以撤回、
# 修改后重发，或点「立即送达」（见 submit_feedback）。前端传来的值超出
# 0..上限一律按 0（立即送达）处理，避免异常参数把回馈无限期扣在服务端。
RETRACT_WINDOW_MAX_SECONDS = 30

# 会话里最多记住多少条用户在 AI 干活期间发来的插话（页面据此显示送达状态）
INTERRUPT_HISTORY_LIMIT = 20


class FeedbackConflictError(RuntimeError):
    """当前调用不能接管反馈；原会话与页面保持不变。"""


class SoftTimeoutError(TimeoutError):
    """单次等待窗口结束，但会话仍然有效：资源未清理，页面与草稿都保持原样。

    继承 TimeoutError，没有专门处理它的调用方仍会把它当作「暂时没有回馈」。
    调用方可以沿用同一个会话再等一轮，不需要新建会话。
    """


# 訊息代碼現在從統一的常量文件導入
# 使用 get_message_code 函數來獲取訊息代碼


class WebFeedbackSession:
    """Web 回饋會話管理"""

    def __init__(
        self,
        session_id: str,
        project_directory: str,
        summary: str,
        auto_cleanup_delay: int = 3600,
        max_idle_time: int = 1800,
    ):
        self.session_id = session_id
        self.project_directory = project_directory
        self.summary = summary
        self.websocket: WebSocket | None = None
        self.feedback_result: str | None = None
        # 回馈是否已由 wait_for_feedback 交给 AI；提交发生在两次调用之间时保持 False
        self.feedback_delivered = False
        self.images: list[dict] = []
        self.settings: dict[str, Any] = {}  # 圖片設定
        self.feedback_completed = threading.Event()
        self.user_messages: list[dict] = []  # 用戶消息記錄
        self._cleanup_done = False  # 防止重複清理
        # 移除語言設定，改由前端處理

        # 新增：會話狀態管理
        self.status = SessionStatus.WAITING
        self.status_message = "等待使用者回饋"
        # 統一使用 time.time() 以避免時間基準不一致
        self.created_at = time.time()
        self.last_activity = self.created_at
        self.last_heartbeat = None  # 記錄最後一次心跳時間

        # 新增：自動清理配置
        self.auto_cleanup_delay = auto_cleanup_delay  # 自動清理延遲時間（秒）
        self.max_idle_time = max_idle_time  # 最大空閒時間（秒）
        self.cleanup_timer: threading.Timer | None = None
        self.cleanup_callbacks: list[Callable[..., None]] = []  # 清理回調函數列表

        # 新增：清理統計
        self.cleanup_stats: dict[str, Any] = {
            "cleanup_count": 0,
            "last_cleanup_time": None,
            "cleanup_reason": None,
            "cleanup_duration": 0.0,
            "memory_freed": 0,
            "resources_cleaned": 0,
        }

        # 新增：用戶設定的會話超時
        self.user_timeout_enabled = False
        self.user_timeout_seconds = 3600  # 預設 1 小時
        self.user_timeout_timer: threading.Timer | None = None

        # 前端斷線後的寬限計時器；期間若重新連上就取消（#162）
        self.disconnect_timer: threading.Timer | None = None
        # Cursor 取消了正在等待本会话的 interactive_feedback 调用（用户停止、断流
        # 重试等）的时间戳；下一次调用接手会话时清除。页面据此提示「需要回 Cursor
        # 发一句话」——否则页面看起来一切正常，用户会一直白等。
        self.call_interrupted_at: float | None = None
        # 软超时返回后「等 AI 接续调用」的观察状态：awaiting_resume_since 是这一轮返回的
        # 时刻，resume_overdue_at 是超过宽限仍没有接续的时刻（页面据此提示用户）；
        # 令牌每轮自增，让过期的定时检查失效；soft_timeout_count 是本会话累计的返回次数。
        self.awaiting_resume_since: float | None = None
        self.resume_overdue_at: float | None = None
        self.soft_timeout_count = 0
        self._resume_watch_token = 0
        # 撤回窗口：用户点了提交、但还没送达 AI 的回馈。窗口内可撤回或立即送达，
        # 到期由计时器写入（见 submit_feedback）。两个字段都在 _outcome_lock 内读写。
        self.pending_send: dict[str, Any] | None = None
        self._pending_send_timer: threading.Timer | None = None
        # AI 干活期间（回馈已提交后）用户发来的插话：id、text、created_at；
        # 送达状态存在收件箱的文件名里，随用随查（见 get_interrupt_infos）
        self.interrupts: list[dict[str, Any]] = []
        # 序列化「回饋提交」與「放棄等待」兩種結果的決定：submit_feedback 的寫入、
        # 計時器回呼的放棄、wait_for_feedback 的讀取都在此 lock 內，避免回呼
        # 在提交寫到一半時插入，讓等待端拿到文字有了、圖片還沒的半套回饋。
        self._outcome_lock = threading.Lock()

        # 確保臨時目錄存在
        TEMP_DIR.mkdir(parents=True, exist_ok=True)

        # 獲取資源管理器實例
        self.resource_manager = get_resource_manager()

        # 啟動自動清理定時器
        self._schedule_auto_cleanup()

        debug_log(
            f"會話 {self.session_id} 初始化完成，自動清理延遲: {auto_cleanup_delay}秒，最大空閒: {max_idle_time}秒"
        )

    def get_message_code(self, key: str) -> str:
        """
        獲取訊息代碼

        Args:
            key: 訊息 key

        Returns:
            訊息代碼（用於前端 i18n）
        """
        return get_message_code(key)

    def next_step(self, message: str | None = None) -> bool:
        """進入下一個狀態 - 單向流轉，不可倒退"""
        old_status = self.status

        # 定義狀態流轉路徑
        next_status_map = {
            SessionStatus.WAITING: SessionStatus.ACTIVE,
            SessionStatus.ACTIVE: SessionStatus.FEEDBACK_SUBMITTED,
            SessionStatus.FEEDBACK_SUBMITTED: SessionStatus.COMPLETED,
            SessionStatus.COMPLETED: None,  # 終態
            SessionStatus.ERROR: None,  # 終態
            SessionStatus.TIMEOUT: None,  # 終態
            SessionStatus.EXPIRED: None,  # 終態
        }

        next_status = next_status_map.get(self.status)

        if next_status is None:
            debug_log(
                f"⚠️ 會話 {self.session_id} 已處於終態 {self.status.value}，無法進入下一步"
            )
            return False

        # 執行狀態轉換
        self.status = next_status
        if message:
            self.status_message = message
        else:
            # 默認消息
            default_messages = {
                SessionStatus.ACTIVE: "會話已啟動",
                SessionStatus.FEEDBACK_SUBMITTED: "使用者已提交回饋",
                SessionStatus.COMPLETED: "會話已完成",
            }
            self.status_message = default_messages.get(next_status, "狀態已更新")

        self.last_activity = time.time()

        # 如果會話變為已提交狀態，重置清理定時器
        if next_status == SessionStatus.FEEDBACK_SUBMITTED:
            self._schedule_auto_cleanup()

        debug_log(
            f"✅ 會話 {self.session_id} 狀態流轉: {old_status.value} → {next_status.value} - {self.status_message}"
        )
        return True

    def can_proceed(self) -> bool:
        """檢查是否可以進入下一步"""
        return self.status in [SessionStatus.WAITING, SessionStatus.FEEDBACK_SUBMITTED]

    def is_terminal(self) -> bool:
        """檢查是否處於終態"""
        return self.status in [
            SessionStatus.COMPLETED,
            SessionStatus.ERROR,
            SessionStatus.TIMEOUT,
            SessionStatus.EXPIRED,
        ]

    def has_pending_feedback(self) -> bool:
        """是否有已提交、但还没交给 AI 的回馈

        提交发生在两次 interactive_feedback 调用之间时（上一轮等待刚结束、
        下一轮还没开始），回馈会留在本会话里。下一次调用必须先取走它，
        不能新建会话，否则回馈会连同旧会话一起丢失。撤回窗口内的待送达回馈同理：
        到期后它就是正式回馈，新建会话会把它的计时器一并取消，内容随之丢失。
        """
        with self._outcome_lock:
            return self.pending_send is not None or (
                self.feedback_result is not None and not self.feedback_delivered
            )

    def is_waiting_for_feedback(self) -> bool:
        """会话是否仍然有效且在等用户回复，即下一次调用可以沿用它"""
        return (
            not self._cleanup_done
            and not self.feedback_completed.is_set()
            and self.status in (SessionStatus.WAITING, SessionStatus.ACTIVE)
        )

    def mark_call_interrupted(self) -> bool:
        """Cursor 取消了等待本会话的调用：标记后页面会提示用户回 Cursor 继续

        只标记仍然有效的会话：已清理或进入终态（用户关了页面、会话完成）的不标记；
        回馈已经交付的也不标记——那次调用已正常返回，不存在被取消的等待。
        被标记的会话仍可由下一次调用接手（用户随后提交的回馈留在会话里，见
        has_pending_feedback），所以这里只改标记，不动会话状态。

        Returns:
            是否标记成功
        """
        with self._outcome_lock:
            if self._cleanup_done or self.is_terminal() or self.feedback_delivered:
                return False
            self.call_interrupted_at = time.time()
            return True

    def clear_call_interrupted(self) -> bool:
        """下一次调用接手了会话：撤销中断标记

        Returns:
            此前是否存在中断标记（用于决定要不要通知页面撤销提示）
        """
        with self._outcome_lock:
            was_interrupted = self.call_interrupted_at is not None
            self.call_interrupted_at = None
            return was_interrupted

    def begin_resume_watch(self) -> int:
        """软超时返回：开始观察 AI 是否在宽限内接续调用

        Returns:
            本轮观察的令牌；宽限到期的检查带着它回来，令牌已作废（AI 已接续、
            或又开始了新一轮）就什么都不做
        """
        with self._outcome_lock:
            self.soft_timeout_count += 1
            self._resume_watch_token += 1
            self.awaiting_resume_since = time.time()
            self.resume_overdue_at = None
            return self._resume_watch_token

    def mark_resume_overdue(self, token: int) -> bool:
        """宽限到期仍没有接续调用：打上「未续调」标记，页面据此提示用户

        只标记仍然有效的会话：令牌已作废、会话已清理或进入终态（用户关了页面）的不标记。
        回馈已提交但还没交付的会话照样标记，页面会提示「回复已保存，等 AI 重新调用」。

        Returns:
            是否标记成功
        """
        with self._outcome_lock:
            if token != self._resume_watch_token or self.awaiting_resume_since is None:
                return False
            if self._cleanup_done or self.is_terminal():
                return False
            self.resume_overdue_at = time.time()
            return True

    def end_resume_watch(self) -> tuple[bool, float]:
        """AI 的接续调用接手了会话：作废观察并撤销「未续调」标记

        Returns:
            (此前是否已打上「未续调」标记, 距上一轮软超时返回过了多少秒)；
            前者用于决定要不要通知页面撤销提示，后者写进事件日志
        """
        with self._outcome_lock:
            was_overdue = self.resume_overdue_at is not None
            away = (
                time.time() - self.awaiting_resume_since
                if self.awaiting_resume_since is not None
                else 0.0
            )
            self._resume_watch_token += 1
            self.awaiting_resume_since = None
            self.resume_overdue_at = None
            return was_overdue, away

    def get_status_info(self) -> dict[str, Any]:
        """獲取會話狀態信息"""
        return {
            "status": self.status.value,
            "message": self.status_message,
            "feedback_completed": self.feedback_completed.is_set(),
            "feedback_delivered": self.feedback_delivered,
            "has_websocket": self.websocket is not None,
            "created_at": self.created_at,
            "last_activity": self.last_activity,
            "project_directory": self.project_directory,
            "summary": self.summary,
            "session_id": self.session_id,
            # 页面据此显示「Cursor 端已中断本次等待」提示条；旧版页面忽略未知字段
            "call_interrupted": self.call_interrupted_at is not None,
            "call_interrupted_at": self.call_interrupted_at,
            # 软超时返回后 AI 迟迟没有重新调用：页面显示「AI 暂未重新发起等待」提示条
            "resume_overdue": self.resume_overdue_at is not None,
            "resume_overdue_at": self.resume_overdue_at,
            # 撤回窗口内的待送达回馈（没有则为 None）；页面据此显示倒计时与撤回按钮，
            # 刷新页面或断线重连后也靠它恢复
            "pending_send": self._pending_send_info(),
            # 服务端支持的新功能：页面据此决定是否启用对应界面。旧版服务端没有这个
            # 字段，页面就按旧行为（提交即送达、已提交后不能再输入）处理
            "capabilities": {
                "retract_window": True,
                "feedback_history": True,
                "interrupt": True,
                # 糾正可以附帶圖片；舊版伺服器沒有這個鍵，頁面據此隱藏圖片入口
                "interrupt_images": True,
            },
            # AI 干活期间用户发来的插话及其送达状态；hook 是否装好决定页面怎么提示
            "interrupts": self.get_interrupt_infos(),
            "interrupt_hook_installed": self._interrupt_hook_installed(),
        }

    def _pending_send_info(self) -> dict[str, Any] | None:
        """撤回窗口内的待送达状态；没有待送达回馈时为 None

        给页面的是「还剩多少秒」而不是到期时刻：页面按自己的时钟倒计时，
        浏览器与服务端的时钟差（远程访问时）不会影响显示。
        """
        pending = self.pending_send  # 引用赋值是原子的，字典建好后不再修改
        if pending is None:
            return None
        # 浮点时间戳加减可能略超出原窗口，页面倒计时和等待宽限使用同一边界。
        remaining = pending["deadline"] - time.monotonic()
        return {
            "window": pending["window"],
            "remaining": min(pending["window"], max(0.0, remaining)),
        }

    def is_active(self) -> bool:
        """檢查會話是否活躍"""
        return self.status in [
            SessionStatus.WAITING,
            SessionStatus.ACTIVE,
            SessionStatus.FEEDBACK_SUBMITTED,
        ]

    def is_expired(self) -> bool:
        """檢查會話是否已過期"""
        # 統一使用 time.time()
        current_time = time.time()

        # 檢查是否超過最大空閒時間
        idle_time = current_time - self.last_activity
        if idle_time > self.max_idle_time:
            debug_log(
                f"會話 {self.session_id} 空閒時間過長: {idle_time:.1f}秒 > {self.max_idle_time}秒"
            )
            return True

        # 檢查是否處於已過期狀態
        if self.status == SessionStatus.EXPIRED:
            return True

        # 檢查是否處於錯誤或超時狀態且超過一定時間
        if self.status in [SessionStatus.ERROR, SessionStatus.TIMEOUT]:
            error_time = current_time - self.last_activity
            if error_time > 300:  # 錯誤狀態超過5分鐘視為過期
                debug_log(
                    f"會話 {self.session_id} 錯誤狀態時間過長: {error_time:.1f}秒"
                )
                return True

        return False

    def get_age(self) -> float:
        """獲取會話年齡（秒）"""
        current_time = time.time()
        return current_time - self.created_at

    def get_idle_time(self) -> float:
        """獲取會話空閒時間（秒）"""
        current_time = time.time()
        return current_time - self.last_activity

    def _schedule_auto_cleanup(self):
        """安排自動清理定時器"""
        if self.cleanup_timer:
            self.cleanup_timer.cancel()

        def auto_cleanup():
            """自動清理回調"""
            try:
                if not self._cleanup_done and self.is_expired():
                    debug_log(f"會話 {self.session_id} 觸發自動清理（過期）")
                    # 使用異步方式執行清理
                    try:
                        loop = asyncio.get_event_loop()
                        loop.create_task(
                            self._cleanup_resources_enhanced(CleanupReason.EXPIRED)
                        )
                    except RuntimeError:
                        # 如果沒有事件循環，使用同步清理
                        self._cleanup_sync_enhanced(CleanupReason.EXPIRED)
                else:
                    # 如果還沒過期，重新安排定時器
                    self._schedule_auto_cleanup()
            except Exception as e:
                error_id = ErrorHandler.log_error_with_context(
                    e,
                    context={"session_id": self.session_id, "operation": "自動清理"},
                    error_type=ErrorType.SYSTEM,
                )
                debug_log(f"自動清理失敗 [錯誤ID: {error_id}]: {e}")

        self.cleanup_timer = threading.Timer(self.auto_cleanup_delay, auto_cleanup)
        self.cleanup_timer.daemon = True
        self.cleanup_timer.start()
        debug_log(
            f"會話 {self.session_id} 自動清理定時器已設置，{self.auto_cleanup_delay}秒後觸發"
        )

    def extend_cleanup_timer(self, additional_time: int | None = None):
        """延長清理定時器"""
        if additional_time is None:
            additional_time = self.auto_cleanup_delay

        if self.cleanup_timer:
            self.cleanup_timer.cancel()

        self.cleanup_timer = threading.Timer(additional_time, lambda: None)
        self.cleanup_timer.daemon = True
        self.cleanup_timer.start()

        debug_log(f"會話 {self.session_id} 清理定時器已延長 {additional_time} 秒")

    def add_cleanup_callback(self, callback: Callable[..., None]):
        """添加清理回調函數"""
        if callback not in self.cleanup_callbacks:
            self.cleanup_callbacks.append(callback)
            debug_log(f"會話 {self.session_id} 添加清理回調函數")

    def remove_cleanup_callback(self, callback: Callable[..., None]):
        """移除清理回調函數"""
        if callback in self.cleanup_callbacks:
            self.cleanup_callbacks.remove(callback)
            debug_log(f"會話 {self.session_id} 移除清理回調函數")

    def get_cleanup_stats(self) -> dict[str, Any]:
        """獲取清理統計信息"""
        stats = self.cleanup_stats.copy()
        stats.update(
            {
                "session_id": self.session_id,
                "age": self.get_age(),
                "idle_time": self.get_idle_time(),
                "is_expired": self.is_expired(),
                "is_active": self.is_active(),
                "status": self.status.value,
                "has_websocket": self.websocket is not None,
                "images_count": len(self.images),
            }
        )
        return stats

    def update_timeout_settings(self, enabled: bool, timeout_seconds: int = 3600):
        """
        更新用戶設定的會話超時

        Args:
            enabled: 是否啟用超時
            timeout_seconds: 超時秒數
        """
        debug_log(f"更新會話超時設定: enabled={enabled}, seconds={timeout_seconds}")

        # 先停止現有的計時器
        if self.user_timeout_timer:
            self.user_timeout_timer.cancel()
            self.user_timeout_timer = None

        self.user_timeout_enabled = enabled
        self.user_timeout_seconds = timeout_seconds

        # 如果啟用且會話還在等待中，啟動計時器
        if enabled and self.status == SessionStatus.WAITING:

            def timeout_handler():
                with self._outcome_lock:
                    # 撤回窗口內的回饋馬上就會送達：以回饋為準，不判超時
                    if (
                        self.feedback_completed.is_set()
                        or self.pending_send is not None
                    ):
                        return
                    debug_log(f"用戶設定的超時已到: {self.session_id}")
                    self.status = SessionStatus.TIMEOUT
                    self.status_message = "使用者設定的會話逾時"
                    # 設置完成事件，讓 wait_for_feedback 結束等待
                    self.feedback_completed.set()

            self.user_timeout_timer = threading.Timer(timeout_seconds, timeout_handler)
            self.user_timeout_timer.start()
            debug_log(f"已啟動用戶超時計時器: {timeout_seconds}秒")

    def _cancel_disconnect_timer(self) -> None:
        with self._outcome_lock:
            if self.disconnect_timer:
                self.disconnect_timer.cancel()
                self.disconnect_timer = None

    def on_client_connected(self) -> None:
        """前端建立連線：取消斷線寬限計時器"""
        if self.disconnect_timer:
            self._cancel_disconnect_timer()
            debug_log(f"會話 {self.session_id} 前端已重新連線，取消斷線寬限")

    def on_client_disconnected(self) -> None:
        """前端斷線：啟動寬限計時器，到期仍無連線則視為使用者關閉了介面

        舊版在使用者關掉分頁／視窗後，會一直等到 timeout（預設 600 秒）
        才回應 AI，期間整個對話卡住（#162）。
        """
        if self.feedback_completed.is_set():
            return

        def give_up():
            # Timer.cancel() 攔不住已開始執行的回呼：在 lock 內以身分比對確認
            # 這個計時器仍是現役的；被重連或清理取消過的就直接作廢。
            with self._outcome_lock:
                # 撤回窗口內的回饋馬上就會送達：使用者關頁面不影響它，以回饋為準
                if (
                    self.disconnect_timer is not timer
                    or self.feedback_completed.is_set()
                    or self.pending_send is not None
                ):
                    return
                self.disconnect_timer = None
                debug_log(
                    f"會話 {self.session_id} 前端斷線超過 {CLIENT_DISCONNECT_GRACE_SECONDS} 秒，視為使用者關閉介面"
                )
                self.status = SessionStatus.TIMEOUT
                self.status_message = "使用者已關閉回饋介面"
                self.feedback_completed.set()

        timer = threading.Timer(CLIENT_DISCONNECT_GRACE_SECONDS, give_up)
        timer.daemon = True
        with self._outcome_lock:
            if self.disconnect_timer:
                self.disconnect_timer.cancel()
            self.disconnect_timer = timer
            timer.start()
        debug_log(
            f"會話 {self.session_id} 前端斷線，{CLIENT_DISCONNECT_GRACE_SECONDS} 秒內未重連將結束等待"
        )

    def _give_up_reason(self) -> str:
        """未取得回饋就結束等待的原因：原樣回給 AI，方便事後從對話裡看出發生了什麼

        呼叫端必須已持有 _outcome_lock（status 與 status_message 要一致地讀）。
        """
        if self.status == SessionStatus.TIMEOUT:
            # 使用者設定的超時、使用者關閉介面等，原因已寫在 status_message
            return self.status_message
        if self.status == SessionStatus.EXPIRED:
            return "回饋會話已過期並被清理"
        if self.status == SessionStatus.ERROR:
            return "回饋會話出錯並被清理"
        return "回饋會話已被清理"

    async def wait_for_feedback(
        self, timeout: int = 600, *, keep_alive_on_timeout: bool = False
    ) -> dict[str, Any]:
        """
        等待用戶回饋，包含圖片，支援超時自動清理

        Args:
            timeout: 超時時間（秒）
            keep_alive_on_timeout: True 时，超时只结束这一次等待并抛出
                SoftTimeoutError：不清理资源、不关闭页面，调用方可沿用本会话再等一轮。
                False 时维持原行为：清理资源后抛出 TimeoutError。

        Returns:
            dict: 回饋結果
        """
        try:
            # 比呼叫端的超時稍早結束，避免與 MCP 層的超時競爭。
            # 短超時只讓 1 秒，長超時讓 5 秒；下限為 1 秒 ——
            # 舊版對 timeout<=30 用 max(timeout-1, 5)，在 timeout=1 時反而「延長」到 5 秒，
            # 與提前結束的本意相反（見 #212）。
            # 软超时的窗口远小于 MCP 客户端自身的超时，不需要提前量。
            if keep_alive_on_timeout:
                margin = 0
            else:
                margin = 5 if timeout > 30 else 1
            actual_timeout = max(timeout - margin, 1)
            debug_log(
                f"會話 {self.session_id} 開始等待回饋，超時時間: {actual_timeout} 秒（原始: {timeout} 秒）"
            )

            loop = asyncio.get_event_loop()

            def wait_in_thread():
                return self.feedback_completed.wait(actual_timeout)

            completed = await loop.run_in_executor(None, wait_in_thread)

            if not completed:
                # 等待窗口剛好在撤回窗口內結束：多等到待送達的回饋送達，
                # 否則使用者剛點下的提交會被當成「沒有回覆」丟掉
                grace = self._pending_send_remaining()
                if grace is not None:
                    debug_log(
                        f"會話 {self.session_id} 等待窗口結束時回饋仍在撤回窗口內"
                    )
                    completed = await loop.run_in_executor(
                        None, lambda: self.feedback_completed.wait(grace + 2)
                    )

            if completed:
                # 未收到回饋就被叫醒：使用者設定的超時、使用者關閉了介面，或會話被
                # 過期／記憶體壓力／手動清理叫醒。在 lock 內讀：提交是原子寫入，
                # 讀到 feedback_result 就是完整回饋；回呼即使在提交後才把狀態寫成
                # TIMEOUT，也以回饋為準。
                with self._outcome_lock:
                    # 只認「有沒有回饋」，不看狀態：清理叫醒時狀態是 EXPIRED／COMPLETED／
                    # ERROR，舊版只認 TIMEOUT，會把這些情況當成使用者提交，交給 AI 一份
                    # 空回饋，AI 無從分辨這是系統清理而不是使用者的決定
                    # 同一事件可能唤醒多个等待者。检查、取走与标记必须在同一把锁内完成。
                    if self.feedback_delivered:
                        raise FeedbackConflictError("这条反馈已由其他调用取走。")
                    if self.feedback_result is not None:
                        result = {
                            "interactive_feedback": self.feedback_result,
                            "images": self.images.copy(),
                            "settings": self.settings.copy(),
                        }
                        self.feedback_delivered = True
                        return result
                    give_up_reason = self._give_up_reason()
                debug_log(f"會話 {self.session_id} 未取得回饋即結束: {give_up_reason}")
                raise TimeoutError(give_up_reason)
            if keep_alive_on_timeout:
                # 软超时：会话、WebSocket 与页面上的草稿原样保留，等下一次调用接手。
                # 刷新 last_activity，避免长时间等待被空闲清理误判为过期。
                self.last_activity = time.time()
                debug_log(
                    f"會話 {self.session_id} 在 {actual_timeout} 秒後軟超時，保留會話"
                )
                raise SoftTimeoutError(
                    f"{actual_timeout} 秒内没有收到用户回复，回馈页面仍保持开启"
                )
            # 超時了，立即清理資源
            debug_log(
                f"會話 {self.session_id} 在 {actual_timeout} 秒後超時，開始清理資源..."
            )
            await self._cleanup_resources_on_timeout()
            raise TimeoutError(
                f"等待使用者回饋逾時（{actual_timeout}秒），介面已自動關閉"
            )

        except (SoftTimeoutError, FeedbackConflictError):
            # 软超时或重复领取均不能清理会话，避免影响有效调用。
            raise
        except Exception as e:
            # 任何異常都要確保清理資源
            debug_log(f"會話 {self.session_id} 發生異常: {e}")
            await self._cleanup_resources_on_timeout()
            raise

    async def submit_feedback(
        self,
        feedback: str,
        images: list[dict[str, Any]],
        settings: dict[str, Any] | None = None,
        retract_window: float = 0,
        *,
        history_record: dict[str, Any] | None = None,
    ):
        """
        提交回饋和圖片

        Args:
            feedback: 文字回饋
            images: 圖片列表
            settings: 圖片設定（可選）
            retract_window: 撤回窗口（秒）。大於 0 時回饋先扣留在服務端，窗口內可撤回
                （retract_pending_send）或立即送達（flush_pending_send），到期自動送達；
                0（預設）、負數、非數字或超過 RETRACT_WINDOW_MAX_SECONDS 都按立即送達
                處理，與舊版頁面的行為一致
        """
        window = self._normalize_retract_window(retract_window)
        if window > 0:
            await self._begin_pending_send(
                feedback, images, settings, window, history_record
            )
            return

        # 整段寫入在 outcome lock 內原子完成：等待端要嘛看到完整回饋，
        # 要嘛什麼都沒看到，不會拿到文字有了、圖片還沒處理完的半套。
        with self._outcome_lock:
            committed = self._store_feedback_locked(
                feedback, images, settings, history_record
            )

        if not committed:
            await self._notify_already_submitted()
            return

        # 發送反饋已收到的消息給前端
        await self._notify_feedback_submitted()

        # 重構：不再自動關閉 WebSocket，保持連接以支援頁面持久性

    @staticmethod
    def _normalize_retract_window(value: Any) -> float:
        """把前端傳來的撤回窗口規範成 0 或 (0, RETRACT_WINDOW_MAX_SECONDS] 內的秒數"""
        try:
            window = float(value)
        except (TypeError, ValueError):
            return 0.0
        # NaN 與無窮大在這個比較裡都不成立，一併歸 0
        if not 0 < window <= RETRACT_WINDOW_MAX_SECONDS:
            return 0.0
        return window

    def _already_submitted_locked(self) -> bool:
        """是否已有回饋、或已有回饋在撤回窗口內等待送達；呼叫端必須持有 _outcome_lock

        已收過回饋（重新整理後再送、快捷鍵重送）：等待端只會讀第一次，
        再寫只會讓伺服器端的回饋與 AI 拿到的不一致，所以整筆忽略。
        TIMEOUT 不在此列：寬限回呼寫成 TIMEOUT 後才送達的回饋仍以回饋為準（#162）
        """
        return (
            self.pending_send is not None
            or self.feedback_result is not None
            or self.status == SessionStatus.COMPLETED
        )

    def _finish_commit_locked(
        self, feedback: str, history_record: dict[str, Any] | None
    ) -> None:
        """設定與圖片都已寫入會話後：記下回饋、推進狀態、叫醒等待端

        呼叫端必須持有 _outcome_lock，且已確認沒有重複提交。
        """
        self.feedback_result = feedback
        # 只有实际提交才记历史。撤回、校验失败、重复消息均不会走到这里。
        if history_record is not None:
            self.user_messages.append(history_record)

        # 等待中 →（進行中）→ 已提交反饋：沒有程式把會話推到 ACTIVE，
        # 所以從 WAITING 提交時先走一步 ACTIVE，照單向流轉進入 FEEDBACK_SUBMITTED
        if self.status == SessionStatus.WAITING:
            self.next_step()
        self.next_step("已送出回饋，等待下次 MCP 呼叫")

        self.feedback_completed.set()

    def _store_feedback_locked(
        self,
        feedback: str,
        images: list[dict[str, Any]],
        settings: dict[str, Any] | None,
        history_record: dict[str, Any] | None,
    ) -> bool:
        """立即送達：處理圖片並寫進會話；呼叫端必須持有 _outcome_lock

        Returns:
            False 表示已收過回饋，本次整筆忽略
        """
        if self._already_submitted_locked():
            return False
        # 先設置設定，再處理圖片（因為處理圖片時需要用到設定）
        self.settings = settings or {}
        self.images = self._process_images(images)
        self._finish_commit_locked(feedback, history_record)
        return True

    async def _begin_pending_send(
        self,
        feedback: str,
        images: list[dict[str, Any]],
        settings: dict[str, Any] | None,
        window: float,
        history_record: dict[str, Any] | None,
    ) -> None:
        """進入撤回窗口：回饋暫存在服務端，到期由計時器送達

        窗口內會話的狀態、結果都不動，等待端看不到這份回饋；撤回就是把它丟掉。
        """
        with self._outcome_lock:
            duplicate = self._already_submitted_locked()
            if not duplicate:
                settings = settings or {}
                # 令牌用來區分「這一輪」窗口：撤回後重發時，舊計時器即使已開始執行，
                # 也認得出自己已經作廢（Timer.cancel() 攔不住已開始執行的回呼）
                token = object()
                timer = threading.Timer(
                    window, self._on_pending_send_due, args=(token,)
                )
                timer.daemon = True
                self.pending_send = {
                    "token": token,
                    "history_record": history_record,
                    "feedback": feedback,
                    # 圖片在這裡就處理好：到期時不再有可能失敗的步驟
                    "images": self._process_images(images, settings),
                    "settings": settings,
                    "window": window,
                    "deadline": time.monotonic() + window,
                }
                self._pending_send_timer = timer
                timer.start()

        if duplicate:
            await self._notify_already_submitted()
            return

        debug_log(f"會話 {self.session_id} 進入撤回窗口 {window:g} 秒")
        await self._send_json(
            {
                **self._notification("SESSION_FEEDBACK_PENDING", "info"),
                "pending_send": self._pending_send_info(),
            }
        )

    def _on_pending_send_due(self, token: object) -> None:
        """撤回窗口到期（計時器執行緒）：把待送達回饋寫進會話並通知頁面"""
        try:
            with self._outcome_lock:
                pending = self.pending_send
                # 窗口已被撤回、立即送達或隨會話清理作廢：以令牌確認這一輪仍是現役
                if pending is None or pending["token"] is not token:
                    return
                committed = self._commit_pending_locked(pending)
            if committed:
                debug_log(f"會話 {self.session_id} 撤回窗口到期，回饋已送達")
                self._notify_feedback_submitted_threadsafe()
        except Exception as e:
            debug_log(f"撤回窗口到期處理失敗: {e}")

    def _commit_pending_locked(self, pending: dict[str, Any]) -> bool:
        """把待送達回饋正式寫進會話，窗口隨之結束；呼叫端必須持有 _outcome_lock

        Returns:
            是否寫入；False 表示窗口期間會話已有回饋（窗口內的重複提交都被拒絕，
            正常不會發生，只作防禦）
        """
        self.pending_send = None
        self._pending_send_timer = None
        if self._already_submitted_locked():
            return False
        # 圖片在進入窗口時已按待送達回饋自己帶的設定處理好，這裡直接寫入
        self.settings = pending["settings"]
        self.images = pending["images"]
        self._finish_commit_locked(pending["feedback"], pending["history_record"])
        return True

    def _take_pending_send(self) -> dict[str, Any] | None:
        """取走（丟棄）撤回窗口內的待送達回饋並取消計時器

        Returns:
            被取走的待送達回饋；此前沒有待送達回饋時為 None
        """
        with self._outcome_lock:
            timer = self._pending_send_timer
            pending = self.pending_send
            self.pending_send = None
            self._pending_send_timer = None
        if timer:
            timer.cancel()
        return pending

    def _discard_pending_send(self) -> bool:
        """丟棄撤回窗口內的待送達回饋並取消計時器

        Returns:
            此前是否存在待送達回饋
        """
        return self._take_pending_send() is not None

    def _pending_send_remaining(self) -> float | None:
        """待送達回饋還剩多少秒到期；沒有待送達回饋時為 None"""
        info = self._pending_send_info()
        return float(info["remaining"]) if info is not None else None

    async def retract_pending_send(self) -> bool:
        """撤回窗口內的回饋：取消計時器、回饋不送達，頁面可以修改後重發

        Returns:
            是否撤回成功；False 表示已經沒有待送達回饋（已送達、已撤回或會話已結束）
        """
        pending = self._take_pending_send()
        if pending is None:
            await self._send_json(
                self._notification("SESSION_FEEDBACK_NOT_PENDING", "warning")
            )
            return False
        debug_log(f"會話 {self.session_id} 待送達回饋已撤回")
        await self._send_json(
            {
                **self._notification("SESSION_FEEDBACK_RETRACTED", "success"),
                # 页面刷新后内存中的图片已丢失，仅在撤回成功时回传，不塞入周期状态。
                "feedback": pending["feedback"],
                "images": [
                    {**image, "data": base64.b64encode(image["data"]).decode("ascii")}
                    for image in pending["images"]
                ],
            }
        )
        return True

    async def flush_pending_send(self) -> bool:
        """立即送達撤回窗口內的回饋，不再等到期

        Returns:
            是否送達成功；False 表示已經沒有待送達回饋
        """
        with self._outcome_lock:
            pending = self.pending_send
            timer = self._pending_send_timer
            committed = (
                self._commit_pending_locked(pending) if pending is not None else False
            )
        if timer:
            timer.cancel()

        if pending is None:
            await self._send_json(
                self._notification("SESSION_FEEDBACK_NOT_PENDING", "warning")
            )
            return False
        if committed:
            debug_log(f"會話 {self.session_id} 待送達回饋已立即送達")
            await self._notify_feedback_submitted()
        return committed

    def post_interrupt(
        self, text: str, images: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """AI 干活期間用戶發來的糾正：放進收件箱，由 hook 在 AI 下一次工具調用時送達

        只在回饋已經交給 AI 之後接受（FEEDBACK_SUBMITTED）：等待中的會話，用戶應當
        直接提交回饋；會話已結束的，糾正沒有對象可送。

        Args:
            images: 糾正附帶的圖片（與回饋的圖片同格式，data 為 base64）

        Returns:
            新插話的信息：id、text、created_at、image_count

        Raises:
            InterruptRejected: not_submitted（時機不對）、empty、too_long、too_many，
                以及圖片不合格的 bad_image、too_many_images、image_too_large
        """
        if self._cleanup_done or self.status != SessionStatus.FEEDBACK_SUBMITTED:
            raise interrupt_inbox.InterruptRejected("not_submitted")
        item = interrupt_inbox.post_interrupt(
            self.project_directory, text, self.session_id, images
        )
        self._remember_interrupts([item])
        return item

    def revoke_interrupt(self, item_id: str) -> str:
        """撤銷一條還沒送達的插話；返回它最終的狀態（revoked 表示撤銷成功）"""
        return interrupt_inbox.revoke(self.project_directory, item_id)

    def adopt_fallback_interrupts(self, items: list[dict[str, Any]]) -> None:
        """AI 重新調用時補發了插話：記進本會話，頁面據此顯示「已隨本次調用補發」"""
        self._remember_interrupts(items)

    def _remember_interrupts(self, items: list[dict[str, Any]]) -> None:
        # 只记页面要显示的字段：图片的内容与文件名不进内存历史，也不发给页面
        self.interrupts.extend(
            {
                "id": item["id"],
                "text": item["text"],
                "created_at": item.get("created_at", 0),
                "image_count": item.get("image_count", len(item.get("images") or [])),
            }
            for item in items
        )
        del self.interrupts[:-INTERRUPT_HISTORY_LIMIT]

    def get_interrupt_infos(self) -> list[dict[str, Any]]:
        """本會話裡用戶發過的插話及其當前送達狀態（頁面據此顯示「待送達 / AI 已收到」）"""
        interrupts = list(self.interrupts)
        if not interrupts:
            return []
        statuses = interrupt_inbox.get_statuses(
            self.project_directory, [item["id"] for item in interrupts]
        )
        return [
            {**item, "status": statuses.get(item["id"], interrupt_inbox.STATUS_MISSING)}
            for item in interrupts
        ]

    def _interrupt_hook_installed(self) -> bool | None:
        """插話 hook 是否已安裝；只在頁面用得上的「AI 干活中」才檢查，其餘狀態為 None"""
        if self.status != SessionStatus.FEEDBACK_SUBMITTED:
            return None
        return interrupt_inbox.is_hook_installed(self.project_directory)

    def _notification(self, key: str, severity: str) -> dict[str, Any]:
        """給頁面的通知消息：code 由前端翻成對應文案"""
        return {
            "type": "notification",
            "code": self.get_message_code(key),
            "session_id": self.session_id,
            "feedback_delivered": self.feedback_delivered,
            "severity": severity,
            "status": self.status.value,
        }

    async def _send_json(self, message: dict[str, Any]) -> bool:
        """向頁面發一條消息；頁面沒連上或發送失敗都不影響會話，只回報是否發出"""
        if not self.websocket:
            return False
        try:
            await self.websocket.send_json(message)
        except Exception as e:
            debug_log(f"發送消息失敗: {e}")
            return False
        return True

    def _push_json_threadsafe(self, message: dict[str, Any]) -> bool:
        """從任意執行緒把消息排進 uvicorn 的事件循環發給頁面，不等結果

        WebSocket 歸 uvicorn 執行緒的事件循環管，計時器回呼跑在別的執行緒，
        不能直接 await（見 WebUIManager.notify_status_threadsafe）。

        Returns:
            是否已排進隊列；頁面沒連上或服務沒起來時為 False
        """
        websocket = self.websocket
        if websocket is None:
            return False
        try:
            # 延遲匯入：web/main.py 匯入本模組，頂層匯入會循環
            from ..main import get_web_ui_manager  # noqa: PLC0415

            loop = get_web_ui_manager().server_loop
        except Exception as e:
            debug_log(f"推送消息失敗，取不到事件循環: {e}")
            return False
        if loop is None or loop.is_closed():
            return False

        async def send() -> None:
            try:
                await websocket.send_json(message)
            except Exception as e:
                debug_log(f"推送消息失敗: {e}")

        coro = send()
        try:
            asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError as e:
            # 循環恰好在此刻關閉：協程沒有機會運行，主動關掉以免「從未被 await」警告
            coro.close()
            debug_log(f"推送消息失敗，事件循環已關閉: {e}")
            return False
        return True

    async def _notify_already_submitted(self) -> None:
        """告訴頁面：伺服器忽略了這次重複提交"""
        debug_log(f"會話 {self.session_id} 已收過回饋，忽略重複提交")
        await self._send_json(
            self._notification("SESSION_FEEDBACK_ALREADY_SUBMITTED", "warning")
        )

    async def _notify_feedback_submitted(self) -> None:
        """回饋已寫進會話：通知頁面，桌面模式下順便關閉桌面應用程式"""
        if await self._send_json(self._notification("FEEDBACK_SUBMITTED", "success")):
            self._close_desktop_app_if_needed()

    def _notify_feedback_submitted_threadsafe(self) -> None:
        """同 _notify_feedback_submitted，給計時器執行緒用（撤回窗口到期時）"""
        if self._push_json_threadsafe(
            self._notification("FEEDBACK_SUBMITTED", "success")
        ):
            self._close_desktop_app_if_needed()

    def _close_desktop_app_if_needed(self) -> None:
        """檢查是否為桌面模式，如果是則立即關閉桌面應用程式"""
        if os.environ.get("MCP_DESKTOP_MODE", "").lower() != "true":
            return
        debug_log("桌面模式：反饋提交後立即關閉桌面應用程式")

        # 立即關閉桌面應用程式，無延遲
        try:
            # 延遲匯入：web/main.py 匯入本模組，頂層匯入會循環
            from ..main import get_web_ui_manager  # noqa: PLC0415

            manager = get_web_ui_manager()
            manager.close_desktop_app()
            debug_log("桌面應用程式立即關閉成功")
        except Exception as close_error:
            debug_log(f"立即關閉桌面應用程式失敗: {close_error}")

    def add_user_message(self, message_data: dict[str, Any]) -> None:
        """添加用戶消息記錄"""
        # 創建用戶消息記錄
        user_message = {
            "timestamp": int(time.time() * 1000),  # 毫秒時間戳
            "content": message_data.get("content", ""),
            "images": message_data.get("images", []),
            "submission_method": message_data.get("submission_method", "manual"),
            "type": "feedback",
        }

        self.user_messages.append(user_message)
        debug_log(
            f"會話 {self.session_id} 添加用戶消息，總數: {len(self.user_messages)}"
        )

    def _process_images(
        self, images: list[dict], settings: dict[str, Any] | None = None
    ) -> list[dict]:
        """
        處理圖片數據，轉換為統一格式

        Args:
            images: 原始圖片數據列表
            settings: 圖片設定；省略時用會話目前的設定（撤回窗口階段回饋還沒寫進
                會話，要用待送達回饋自己帶的設定）

        Returns:
            List[dict]: 處理後的圖片數據
        """
        processed_images = []

        # 從設定中獲取圖片大小限制，如果沒有設定則使用預設值
        size_limit = (self.settings if settings is None else settings).get(
            "image_size_limit", MAX_IMAGE_SIZE
        )

        for img in images:
            try:
                if not all(key in img for key in ["name", "data", "size"]):
                    continue

                # 檢查文件大小（只有當限制大於0時才檢查）
                if size_limit > 0 and img["size"] > size_limit:
                    debug_log(
                        f"圖片 {img['name']} 超過大小限制 ({size_limit} bytes)，跳過"
                    )
                    continue

                # 解碼 base64 數據
                if isinstance(img["data"], str):
                    try:
                        image_bytes = base64.b64decode(img["data"])
                    except Exception as e:
                        debug_log(f"圖片 {img['name']} base64 解碼失敗: {e}")
                        continue
                else:
                    image_bytes = img["data"]

                if len(image_bytes) == 0:
                    debug_log(f"圖片 {img['name']} 數據為空，跳過")
                    continue

                processed_images.append(
                    {
                        "name": img["name"],
                        "data": image_bytes,  # 保存原始 bytes 數據
                        **({"type": img["type"]} if img.get("type") else {}),
                        "size": len(image_bytes),
                    }
                )

                debug_log(
                    f"圖片 {img['name']} 處理成功，大小: {len(image_bytes)} bytes"
                )

            except Exception as e:
                debug_log(f"圖片處理錯誤: {e}")
                continue

        return processed_images

    async def _cleanup_resources_on_timeout(self):
        """超時時清理所有資源（保持向後兼容）"""
        await self._cleanup_resources_enhanced(CleanupReason.TIMEOUT)

    async def _cleanup_resources_enhanced(self, reason: CleanupReason):
        """增強的資源清理方法"""
        if self._cleanup_done:
            return  # 避免重複清理

        cleanup_start_time = time.time()
        self._cleanup_done = True

        debug_log(f"開始清理會話 {self.session_id} 的資源，原因: {reason.value}")

        # 更新清理統計
        self.cleanup_stats["cleanup_count"] += 1
        self.cleanup_stats["cleanup_reason"] = reason.value
        self.cleanup_stats["last_cleanup_time"] = datetime.now().isoformat()

        resources_cleaned = 0
        memory_before = 0

        try:
            # 記錄清理前的內存使用（如果可能）
            try:
                process = psutil.Process()
                memory_before = process.memory_info().rss
            except:
                pass

            # 1. 取消自動清理定時器
            if self.cleanup_timer:
                self.cleanup_timer.cancel()
                self.cleanup_timer = None
                resources_cleaned += 1

            # 1.5. 取消用戶超時計時器
            if self.user_timeout_timer:
                self.user_timeout_timer.cancel()
                self.user_timeout_timer = None
                resources_cleaned += 1

            # 1.6. 取消斷線寬限計時器
            if self.disconnect_timer:
                self._cancel_disconnect_timer()
                resources_cleaned += 1

            # 1.7. 取消撤回窗口：會話已結束，沒有人在等這份回饋
            if self._discard_pending_send():
                resources_cleaned += 1

            # 2. 關閉 WebSocket 連接
            if self.websocket:
                try:
                    # 根據清理原因獲取訊息代碼
                    code_key_map = {
                        CleanupReason.TIMEOUT: "TIMEOUT_CLEANUP",
                        CleanupReason.EXPIRED: "EXPIRED_CLEANUP",
                        CleanupReason.MEMORY_PRESSURE: "MEMORY_PRESSURE_CLEANUP",
                        CleanupReason.MANUAL: "MANUAL_CLEANUP",
                        CleanupReason.ERROR: "ERROR_CLEANUP",
                        CleanupReason.SHUTDOWN: "SHUTDOWN_CLEANUP",
                    }

                    code_key = code_key_map.get(reason, "SESSION_CLEANUP")

                    await self.websocket.send_json(
                        {
                            "type": "notification",
                            "code": self.get_message_code(code_key),
                            "severity": "warning",
                            "reason": reason.value,
                        }
                    )
                    await asyncio.sleep(0.1)  # 給前端一點時間處理消息

                    # 安全關閉 WebSocket
                    await self._safe_close_websocket()
                    debug_log(f"會話 {self.session_id} WebSocket 已關閉")
                    resources_cleaned += 1
                except Exception as e:
                    debug_log(f"關閉 WebSocket 時發生錯誤: {e}")
                finally:
                    self.websocket = None

            # 3. 設置完成事件（防止其他地方還在等待）
            self.feedback_completed.set()

            # 4. 清理臨時數據
            images_count = len(self.images)

            self.images.clear()
            self.settings.clear()

            if images_count > 0:
                resources_cleaned += images_count
                debug_log(f"清理了 {images_count} 張圖片")

            # 5. 更新會話狀態
            if reason == CleanupReason.EXPIRED:
                self.status = SessionStatus.EXPIRED
            elif reason == CleanupReason.TIMEOUT:
                self.status = SessionStatus.TIMEOUT
            elif reason == CleanupReason.ERROR:
                self.status = SessionStatus.ERROR
            else:
                self.status = SessionStatus.COMPLETED

            # 6. 調用清理回調函數
            for callback in self.cleanup_callbacks:
                try:
                    if asyncio.iscoroutinefunction(callback):
                        await callback(self, reason)
                    else:
                        callback(self, reason)
                except Exception as e:
                    debug_log(f"清理回調執行失敗: {e}")

            # 7. 計算清理效果
            cleanup_duration = time.time() - cleanup_start_time
            memory_after = 0
            try:
                process = psutil.Process()
                memory_after = process.memory_info().rss
            except:
                pass

            memory_freed = max(0, memory_before - memory_after)

            # 更新清理統計
            self.cleanup_stats.update(
                {
                    "cleanup_duration": cleanup_duration,
                    "memory_freed": memory_freed,
                    "resources_cleaned": resources_cleaned,
                }
            )

            debug_log(
                f"會話 {self.session_id} 資源清理完成，耗時: {cleanup_duration:.2f}秒，"
                f"清理資源: {resources_cleaned}個，釋放內存: {memory_freed}字節"
            )

        except Exception as e:
            error_id = ErrorHandler.log_error_with_context(
                e,
                context={
                    "session_id": self.session_id,
                    "cleanup_reason": reason.value,
                    "operation": "增強資源清理",
                },
                error_type=ErrorType.SYSTEM,
            )
            debug_log(
                f"清理會話 {self.session_id} 資源時發生錯誤 [錯誤ID: {error_id}]: {e}"
            )

            # 即使發生錯誤也要更新統計
            self.cleanup_stats["cleanup_duration"] = time.time() - cleanup_start_time

    def _cleanup_sync(self):
        """同步清理會話資源（但保留 WebSocket 連接）- 保持向後兼容"""
        self._cleanup_sync_enhanced(CleanupReason.MANUAL, preserve_websocket=True)

    def _cleanup_sync_enhanced(
        self, reason: CleanupReason, preserve_websocket: bool = False
    ):
        """增強的同步清理會話資源"""
        if self._cleanup_done and not preserve_websocket:
            return

        cleanup_start_time = time.time()
        debug_log(
            f"同步清理會話 {self.session_id} 資源，原因: {reason.value}，保留WebSocket: {preserve_websocket}"
        )

        # 更新清理統計
        self.cleanup_stats["cleanup_count"] += 1
        self.cleanup_stats["cleanup_reason"] = reason.value
        self.cleanup_stats["last_cleanup_time"] = datetime.now().isoformat()

        resources_cleaned = 0
        memory_before = 0

        try:
            # 記錄清理前的內存使用
            try:
                process = psutil.Process()
                memory_before = process.memory_info().rss
            except:
                pass

            # 1. 取消自動清理定時器
            if self.cleanup_timer:
                self.cleanup_timer.cancel()
                self.cleanup_timer = None
                resources_cleaned += 1

            if self.disconnect_timer:
                self._cancel_disconnect_timer()
                resources_cleaned += 1

            # 1.7. 取消撤回窗口：會話已結束，沒有人在等這份回饋
            if self._discard_pending_send():
                resources_cleaned += 1

            # 2. 清理臨時數據
            images_count = len(self.images)

            if not preserve_websocket:
                self.images.clear()
                self.settings.clear()
                resources_cleaned += images_count

            # 3. 設置完成事件
            if not preserve_websocket:
                self.feedback_completed.set()

            # 4. 更新狀態
            if not preserve_websocket:
                if reason == CleanupReason.EXPIRED:
                    self.status = SessionStatus.EXPIRED
                elif reason == CleanupReason.TIMEOUT:
                    self.status = SessionStatus.TIMEOUT
                elif reason == CleanupReason.ERROR:
                    self.status = SessionStatus.ERROR
                else:
                    self.status = SessionStatus.COMPLETED

                self._cleanup_done = True

            # 5. 調用清理回調函數（同步版本）
            for callback in self.cleanup_callbacks:
                try:
                    if not asyncio.iscoroutinefunction(callback):
                        callback(self, reason)
                except Exception as e:
                    debug_log(f"同步清理回調執行失敗: {e}")

            # 6. 計算清理效果
            cleanup_duration = time.time() - cleanup_start_time
            memory_after = 0
            try:
                process = psutil.Process()
                memory_after = process.memory_info().rss
            except:
                pass

            memory_freed = max(0, memory_before - memory_after)

            # 更新清理統計
            self.cleanup_stats.update(
                {
                    "cleanup_duration": cleanup_duration,
                    "memory_freed": memory_freed,
                    "resources_cleaned": resources_cleaned,
                }
            )

            debug_log(
                f"會話 {self.session_id} 同步清理完成，耗時: {cleanup_duration:.2f}秒，"
                f"清理資源: {resources_cleaned}個，釋放內存: {memory_freed}字節"
            )

        except Exception as e:
            error_id = ErrorHandler.log_error_with_context(
                e,
                context={
                    "session_id": self.session_id,
                    "cleanup_reason": reason.value,
                    "preserve_websocket": preserve_websocket,
                    "operation": "同步資源清理",
                },
                error_type=ErrorType.SYSTEM,
            )
            debug_log(
                f"同步清理會話 {self.session_id} 資源時發生錯誤 [錯誤ID: {error_id}]: {e}"
            )

            # 即使發生錯誤也要更新統計
            self.cleanup_stats["cleanup_duration"] = time.time() - cleanup_start_time

    def cleanup(self):
        """同步清理會話資源（保持向後兼容）"""
        self._cleanup_sync_enhanced(CleanupReason.MANUAL)

    async def _safe_close_websocket(self):
        """安全關閉 WebSocket 連接，避免事件循環衝突"""
        if not self.websocket:
            return

        try:
            # 檢查連接狀態
            if (
                hasattr(self.websocket, "client_state")
                and self.websocket.client_state.DISCONNECTED
            ):
                debug_log("WebSocket 已斷開，跳過關閉操作")
                return

            # 嘗試正常關閉
            await asyncio.wait_for(
                self.websocket.close(code=1000, reason="會話清理"), timeout=2.0
            )
            debug_log(f"會話 {self.session_id} WebSocket 已正常關閉")

        except TimeoutError:
            debug_log(f"會話 {self.session_id} WebSocket 關閉超時")
        except RuntimeError as e:
            if "attached to a different loop" in str(e):
                debug_log(
                    f"會話 {self.session_id} WebSocket 事件循環衝突，忽略關閉錯誤: {e}"
                )
            else:
                debug_log(f"會話 {self.session_id} WebSocket 關閉時發生運行時錯誤: {e}")
        except Exception as e:
            debug_log(f"會話 {self.session_id} 關閉 WebSocket 時發生未知錯誤: {e}")
