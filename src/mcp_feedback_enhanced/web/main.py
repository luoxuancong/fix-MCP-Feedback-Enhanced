#!/usr/bin/env python3
"""
Web UI 主要管理類

基於 FastAPI 的 Web 用戶介面主要管理類，採用現代化架構設計。
提供回饋收集、圖片上傳、會話管理等功能。
"""

import asyncio
import concurrent.futures
import os
import socket
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import psutil
import uvicorn
from fastapi import FastAPI, Request, WebSocket
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.websockets import WebSocketState

from ..debug import user_notice
from ..debug import web_debug_log as debug_log
from ..utils.error_handler import ErrorHandler, ErrorType
from ..utils.memory_monitor import get_memory_monitor
from .models import CleanupReason, SessionStatus, WebFeedbackSession
from .models.feedback_session import (
    RESUME_OVERDUE_SECONDS,
    TEMP_DIR,
    FeedbackConflictError,
    SoftTimeoutError,
)
from .routes import setup_routes
from .utils import get_browser_opener, interrupt_inbox
from .utils.compression_config import get_compression_manager
from .utils.port_manager import PortManager


class WebUIManager:
    """Web UI 管理器 - 重構為單一活躍會話模式"""

    def __init__(self, host: str = "127.0.0.1", port: int | None = None):
        # 確定偏好主機：環境變數 > 參數 > 預設值 127.0.0.1
        env_host = os.getenv("MCP_WEB_HOST")
        if env_host:
            self.host = env_host
            debug_log(f"使用環境變數指定的主機: {self.host}")
        else:
            self.host = host
            debug_log(f"未設定 MCP_WEB_HOST 環境變數，使用預設主機 {self.host}")

        # 確定偏好端口：環境變數 > 參數 > 預設值 8765
        preferred_port = 8765

        # 檢查環境變數 MCP_WEB_PORT
        env_port = os.getenv("MCP_WEB_PORT")
        if env_port:
            try:
                custom_port = int(env_port)
                if custom_port == 0:
                    # 特殊值 0 表示使用系統自動分配的端口
                    preferred_port = 0
                    debug_log("使用環境變數指定的自動端口分配 (0)")
                elif 1024 <= custom_port <= 65535:
                    preferred_port = custom_port
                    debug_log(f"使用環境變數指定的端口: {preferred_port}")
                else:
                    debug_log(
                        f"MCP_WEB_PORT 值無效 ({custom_port})，必須在 1024-65535 範圍內或為 0，使用預設端口 8765"
                    )
            except ValueError:
                debug_log(
                    f"MCP_WEB_PORT 格式錯誤 ({env_port})，必須為數字，使用預設端口 8765"
                )
        else:
            debug_log(f"未設定 MCP_WEB_PORT 環境變數，使用預設端口 {preferred_port}")

        # 使用增強的端口管理，測試模式下禁用自動清理避免權限問題
        auto_cleanup = os.environ.get("MCP_TEST_MODE", "").lower() != "true"

        if port is not None:
            # 如果明確指定了端口，使用指定的端口
            self.port = port
            # 檢查指定端口是否可用
            if not PortManager.is_port_available(self.host, self.port):
                debug_log(f"警告：指定的端口 {self.port} 可能已被佔用")
                # 在測試模式下，嘗試尋找替代端口
                if os.environ.get("MCP_TEST_MODE", "").lower() == "true":
                    debug_log("測試模式：自動尋找替代端口")
                    original_port = self.port
                    self.port = PortManager.find_free_port_enhanced(
                        preferred_port=self.port, auto_cleanup=False, host=self.host
                    )
                    if self.port != original_port:
                        debug_log(f"自動切換到可用端口: {original_port} → {self.port}")
        elif preferred_port == 0:
            # 如果偏好端口為 0，使用系統自動分配
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind((self.host, 0))
                self.port = s.getsockname()[1]
            debug_log(f"系統自動分配端口: {self.port}")
        else:
            # 使用增強的端口管理
            self.port = PortManager.find_free_port_enhanced(
                preferred_port=preferred_port, auto_cleanup=auto_cleanup, host=self.host
            )
        self.app = FastAPI(title="MCP Feedback Enhanced")

        # 設置壓縮和緩存中間件
        self._setup_compression_middleware()

        # 設置內存監控
        self._setup_memory_monitoring()

        # 重構：使用單一活躍會話而非會話字典
        self.current_session: WebFeedbackSession | None = None
        self.sessions: dict[str, WebFeedbackSession] = {}  # 保留用於向後兼容
        self._feedback_call_lock = threading.Lock()

        # 會話更新通知標記
        self._pending_session_update = False

        # 會話清理統計
        self.cleanup_stats: dict[str, Any] = {
            "total_cleanups": 0,
            "expired_cleanups": 0,
            "memory_pressure_cleanups": 0,
            "manual_cleanups": 0,
            "last_cleanup_time": None,
            "total_cleanup_duration": 0.0,
            "sessions_cleaned": 0,
        }

        self.server_thread: threading.Thread | None = None
        # 目前這次嘗試的 uvicorn 伺服器；設 should_exit 可讓伺服器執行緒結束
        self.server: uvicorn.Server | None = None
        # uvicorn 所在线程的事件循环：WebSocket 都归它管，AI 调用（MCP 主循环）要向
        # 页面推送时必须经它转发（见 notify_status_threadsafe）
        self.server_loop: asyncio.AbstractEventLoop | None = None
        self.server_process = None
        self.desktop_app_instance: Any = None  # 桌面應用實例引用

        # 初始化標記，用於追蹤異步初始化狀態
        self._initialization_complete = False
        self._initialization_lock = threading.Lock()

        # 同步初始化基本組件
        self._init_basic_components()

        debug_log(f"WebUIManager 基本初始化完成，將在 {self.host}:{self.port} 啟動")
        debug_log("回饋模式: web")

    def _init_basic_components(self):
        """同步初始化基本組件"""
        # 基本組件初始化（必須同步）
        # 移除 i18n 管理器，因為翻譯已移至前端

        # 設置靜態文件和模板（必須同步）
        self._setup_static_files()
        self._setup_templates()

        # 設置路由（必須同步）
        setup_routes(self)

    async def _init_async_components(self):
        """異步初始化組件（並行執行）"""
        with self._initialization_lock:
            if self._initialization_complete:
                return

        debug_log("開始並行初始化組件...")
        start_time = time.time()

        # 創建並行任務
        tasks = []

        # 任務：I18N 預載入（如果需要）
        tasks.append(self._preload_i18n_async())

        # 並行執行所有任務
        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=True)

            # 檢查結果
            for i, result in enumerate(results):
                if isinstance(result, Exception):
                    debug_log(f"並行初始化任務 {i} 失敗: {result}")

        with self._initialization_lock:
            self._initialization_complete = True

        elapsed = time.time() - start_time
        debug_log(f"並行初始化完成，耗時: {elapsed:.2f}秒")

    async def _preload_i18n_async(self):
        """異步預載入 I18N 資源"""

        def preload_i18n():
            try:
                # I18N 在前端處理，這裡只記錄預載入完成
                debug_log("I18N 資源預載入完成（前端處理）")
                return True
            except Exception as e:
                debug_log(f"I18N 資源預載入失敗: {e}")
                return False

        # 在線程池中執行
        loop = asyncio.get_event_loop()
        with concurrent.futures.ThreadPoolExecutor() as executor:
            await loop.run_in_executor(executor, preload_i18n)

    def _setup_compression_middleware(self):
        """設置壓縮和緩存中間件"""
        # 獲取壓縮管理器
        compression_manager = get_compression_manager()
        config = compression_manager.config

        # 添加 Gzip 壓縮中間件（MCP_GZIP_MIN_SIZE／MCP_GZIP_LEVEL）
        self.app.add_middleware(
            GZipMiddleware,
            minimum_size=config.minimum_size,
            compresslevel=config.compression_level,
        )

        # 添加緩存和壓縮統計中間件
        @self.app.middleware("http")
        async def compression_and_cache_middleware(request: Request, call_next):
            """壓縮和緩存中間件"""
            response = await call_next(request)

            # 添加緩存頭
            if not config.should_exclude_path(request.url.path):
                cache_headers = config.get_cache_headers(request.url.path)
                for key, value in cache_headers.items():
                    response.headers[key] = value

            # 更新壓縮統計（如果可能）
            try:
                content_length = int(response.headers.get("content-length", 0))
                content_encoding = response.headers.get("content-encoding", "")
                was_compressed = "gzip" in content_encoding

                if content_length > 0:
                    # 估算原始大小（如果已壓縮，假設壓縮比為 30%）
                    original_size = (
                        content_length
                        if not was_compressed
                        else int(content_length / 0.7)
                    )
                    compression_manager.update_stats(
                        original_size, content_length, was_compressed
                    )
            except (ValueError, TypeError):
                # 忽略統計錯誤，不影響正常響應
                pass

            return response

        debug_log("壓縮和緩存中間件設置完成")

    def _setup_memory_monitoring(self):
        """設置內存監控"""
        try:
            self.memory_monitor = get_memory_monitor()

            # 添加 Web 應用特定的警告回調
            def web_memory_alert(alert):
                debug_log(f"Web UI 內存警告 [{alert.level}]: {alert.message}")

                # 根據警告級別觸發不同的清理策略
                if alert.level == "critical":
                    # 危險級別：清理過期會話
                    cleaned = self.cleanup_expired_sessions()
                    debug_log(f"內存危險警告觸發，清理了 {cleaned} 個過期會話")
                elif alert.level == "emergency":
                    # 緊急級別：強制清理會話
                    cleaned = self.cleanup_sessions_by_memory_pressure(force=True)
                    debug_log(f"內存緊急警告觸發，強制清理了 {cleaned} 個會話")

            self.memory_monitor.add_alert_callback(web_memory_alert)

            # 添加會話清理回調到內存監控
            def session_cleanup_callback(force: bool = False):
                """內存監控觸發的會話清理回調"""
                try:
                    if force:
                        # 強制清理：包括內存壓力清理
                        cleaned = self.cleanup_sessions_by_memory_pressure(force=True)
                        debug_log(f"內存監控強制清理了 {cleaned} 個會話")
                    else:
                        # 常規清理：只清理過期會話
                        cleaned = self.cleanup_expired_sessions()
                        debug_log(f"內存監控清理了 {cleaned} 個過期會話")
                except Exception as e:
                    error_id = ErrorHandler.log_error_with_context(
                        e,
                        context={"operation": "內存監控會話清理", "force": force},
                        error_type=ErrorType.SYSTEM,
                    )
                    debug_log(f"內存監控會話清理失敗 [錯誤ID: {error_id}]: {e}")

            self.memory_monitor.add_cleanup_callback(session_cleanup_callback)

            # 確保內存監控已啟動（ResourceManager 可能已經啟動了）
            if not self.memory_monitor.is_monitoring:
                self.memory_monitor.start_monitoring()

            debug_log("Web UI 內存監控設置完成，已集成會話清理回調")

        except Exception as e:
            error_id = ErrorHandler.log_error_with_context(
                e,
                context={"operation": "設置 Web UI 內存監控"},
                error_type=ErrorType.SYSTEM,
            )
            debug_log(f"設置 Web UI 內存監控失敗 [錯誤ID: {error_id}]: {e}")

    def _setup_static_files(self):
        """設置靜態文件服務"""
        # Web UI 靜態文件
        web_static_path = Path(__file__).parent / "static"
        if web_static_path.exists():
            self.app.mount(
                "/static", StaticFiles(directory=str(web_static_path)), name="static"
            )
        else:
            raise RuntimeError(f"Static files directory not found: {web_static_path}")

    def _setup_templates(self):
        """設置模板引擎"""
        # Web UI 模板
        web_templates_path = Path(__file__).parent / "templates"
        if web_templates_path.exists():
            self.templates = Jinja2Templates(directory=str(web_templates_path))
        else:
            raise RuntimeError(f"Templates directory not found: {web_templates_path}")

    def create_session(self, project_directory: str, summary: str) -> str:
        """創建新的回饋會話 - 重構為單一活躍會話模式"""
        # 保存舊會話的引用和 WebSocket 連接
        old_session = self.current_session
        old_websocket = None
        if old_session and old_session.websocket:
            old_websocket = old_session.websocket
            debug_log("保存舊會話的 WebSocket 連接以發送更新通知")

        # 創建新會話
        session_id = str(uuid.uuid4())
        session = WebFeedbackSession(session_id, project_directory, summary)

        # 如果有舊會話，處理狀態轉換和清理
        if old_session:
            debug_log(
                f"處理舊會話 {old_session.session_id} 的狀態轉換，當前狀態: {old_session.status.value}"
            )

            # 如果舊會話是已提交狀態，進入下一步（已完成）
            if old_session.status == SessionStatus.FEEDBACK_SUBMITTED:
                debug_log(
                    f"舊會話 {old_session.session_id} 進入下一步：已提交 → 已完成"
                )
                success = old_session.next_step("回饋已處理，會話完成")
                if success:
                    debug_log(f"✅ 舊會話 {old_session.session_id} 成功進入已完成狀態")
                else:
                    debug_log(f"❌ 舊會話 {old_session.session_id} 無法進入下一步")
            else:
                debug_log(
                    f"舊會話 {old_session.session_id} 狀態為 {old_session.status.value}，無需轉換"
                )

            # 確保舊會話仍在字典中（用於API獲取）
            if old_session.session_id in self.sessions:
                debug_log(f"舊會話 {old_session.session_id} 仍在會話字典中")
            else:
                debug_log(f"⚠️ 舊會話 {old_session.session_id} 不在會話字典中，重新添加")
                self.sessions[old_session.session_id] = old_session

            # 同步清理會話資源（但保留 WebSocket 連接）
            old_session._cleanup_sync()

        # 設置為當前活躍會話
        self.current_session = session
        # 同時保存到字典中以保持向後兼容
        self.sessions[session_id] = session

        debug_log(f"創建新的活躍會話: {session_id}")

        # 處理WebSocket連接轉移
        if old_websocket:
            # 直接轉移連接到新會話，消息發送由 smart_open_browser 統一處理
            session.websocket = old_websocket
            debug_log("已將舊 WebSocket 連接轉移到新會話")
        else:
            # 沒有舊連接，標記需要發送會話更新通知（當新 WebSocket 連接建立時）
            self._pending_session_update = True
            debug_log("沒有舊 WebSocket 連接，設置待更新標記")

        return session_id

    def get_session(self, session_id: str) -> WebFeedbackSession | None:
        """獲取回饋會話 - 保持向後兼容"""
        return self.sessions.get(session_id)

    def get_current_session(self) -> WebFeedbackSession | None:
        """獲取當前活躍會話"""
        return self.current_session

    def remove_session(self, session_id: str):
        """移除回饋會話"""
        if session_id in self.sessions:
            session = self.sessions[session_id]
            session.cleanup()
            del self.sessions[session_id]

            # 如果移除的是當前活躍會話，清空當前會話
            if self.current_session and self.current_session.session_id == session_id:
                self.current_session = None
                debug_log("清空當前活躍會話")

            debug_log(f"移除回饋會話: {session_id}")

    def clear_current_session(self):
        """清空當前活躍會話"""
        if self.current_session:
            session_id = self.current_session.session_id
            self.current_session.cleanup()
            self.current_session = None

            # 同時從字典中移除
            if session_id in self.sessions:
                del self.sessions[session_id]

            debug_log("已清空當前活躍會話")

    def start_server(self):
        """啟動 Web 伺服器（優化版本，支援並行初始化）"""

        def run_server_with_retry():
            max_retries = 5
            retry_count = 0
            original_port = self.port

            while retry_count < max_retries:
                try:
                    # 在嘗試啟動前先檢查端口是否可用
                    if not PortManager.is_port_available(self.host, self.port):
                        debug_log(f"端口 {self.port} 已被佔用，自動尋找替代端口")

                        # 查找占用端口的進程信息
                        process_info = PortManager.find_process_using_port(self.port)
                        if process_info:
                            debug_log(
                                f"端口 {self.port} 被進程 {process_info['name']} "
                                f"(PID: {process_info['pid']}) 佔用"
                            )

                        # 自動尋找新端口
                        try:
                            new_port = PortManager.find_free_port_enhanced(
                                preferred_port=self.port,
                                auto_cleanup=False,  # 不自動清理其他進程
                                host=self.host,
                            )
                            debug_log(f"自動切換端口: {self.port} → {new_port}")
                            self.port = new_port
                        except RuntimeError as port_error:
                            error_id = ErrorHandler.log_error_with_context(
                                port_error,
                                context={
                                    "operation": "端口查找",
                                    "original_port": original_port,
                                    "current_port": self.port,
                                },
                                error_type=ErrorType.NETWORK,
                            )
                            debug_log(
                                f"無法找到可用端口 [錯誤ID: {error_id}]: {port_error}"
                            )
                            raise RuntimeError(
                                f"無法找到可用端口，原始端口 {original_port} 被佔用"
                            ) from port_error

                    debug_log(
                        f"嘗試啟動伺服器在 {self.host}:{self.port} (嘗試 {retry_count + 1}/{max_retries})"
                    )

                    config = uvicorn.Config(
                        app=self.app,
                        host=self.host,
                        port=self.port,
                        log_level="warning",
                        access_log=False,
                    )

                    server_instance = uvicorn.Server(config)
                    self.server = server_instance

                    # 創建事件循環並啟動服務器
                    async def serve_with_async_init(server=server_instance):
                        # 记下本线程的事件循环：AI 调用端要靠它跨线程向页面推送消息
                        self.server_loop = asyncio.get_running_loop()
                        # 在服務器啟動的同時進行異步初始化
                        server_task = asyncio.create_task(server.serve())
                        init_task = asyncio.create_task(self._init_async_components())

                        # 等待兩個任務完成
                        await asyncio.gather(
                            server_task, init_task, return_exceptions=True
                        )

                    asyncio.run(serve_with_async_init())

                    # 成功啟動，顯示最終使用的端口
                    if self.port != original_port:
                        debug_log(
                            f"✅ 服務器成功啟動在替代端口 {self.port} (原端口 {original_port} 被佔用)"
                        )

                    break

                except OSError as e:
                    if e.errno in {
                        10048,
                        98,
                    }:  # Windows: 10048, Linux: 98 (位址已在使用中)
                        retry_count += 1
                        if retry_count < max_retries:
                            debug_log(
                                f"端口 {self.port} 啟動失敗 (OSError)，嘗試下一個端口"
                            )
                            # 嘗試下一個端口
                            self.port = self.port + 1
                        else:
                            debug_log("已達到最大重試次數，無法啟動伺服器")
                            break
                    else:
                        # 使用統一錯誤處理
                        error_id = ErrorHandler.log_error_with_context(
                            e,
                            context={
                                "operation": "伺服器啟動",
                                "host": self.host,
                                "port": self.port,
                            },
                            error_type=ErrorType.NETWORK,
                        )
                        debug_log(f"伺服器啟動錯誤 [錯誤ID: {error_id}]: {e}")
                        break
                except Exception as e:
                    # 使用統一錯誤處理
                    error_id = ErrorHandler.log_error_with_context(
                        e,
                        context={
                            "operation": "伺服器運行",
                            "host": self.host,
                            "port": self.port,
                        },
                        error_type=ErrorType.SYSTEM,
                    )
                    debug_log(f"伺服器運行錯誤 [錯誤ID: {error_id}]: {e}")
                    break

        # 在新線程中啟動伺服器
        self.server_thread = threading.Thread(target=run_server_with_retry, daemon=True)
        self.server_thread.start()

        # 等待伺服器啟動
        time.sleep(2)

    def open_browser(self, url: str) -> bool:
        """開啟瀏覽器；失敗時無條件提示使用者附上網址，讓使用者能手動開啟"""
        try:
            opened = get_browser_opener()(url)
        except Exception as e:
            debug_log(f"無法開啟瀏覽器: {e}")
            opened = False
        if opened:
            debug_log(f"已開啟瀏覽器：{url}")
        else:
            user_notice(f"無法自動開啟瀏覽器，請手動開啟：{url}")
        return opened

    async def smart_open_browser(self, url: str) -> bool:
        """智能開啟瀏覽器 - 檢測是否已有活躍標籤頁

        Returns:
            bool: True 表示檢測到活躍標籤頁或桌面模式，False 表示開啟了新視窗
        """

        try:
            # 檢查是否為桌面模式
            if os.environ.get("MCP_DESKTOP_MODE", "").lower() == "true":
                debug_log("檢測到桌面模式，跳過瀏覽器開啟")
                return True

            # 檢查是否有活躍標籤頁
            has_active_tabs = await self._check_active_tabs()

            if has_active_tabs:
                debug_log("檢測到活躍標籤頁，發送刷新通知")
                debug_log(f"向現有標籤頁發送刷新通知：{url}")

                # 向現有標籤頁發送刷新通知
                refresh_success = await self.notify_existing_tab_to_refresh()

                debug_log(f"刷新通知發送結果: {refresh_success}")
                debug_log("檢測到活躍標籤頁，不開啟新瀏覽器視窗")
                return True

            # 沒有活躍標籤頁，開啟新瀏覽器視窗
            debug_log("沒有檢測到活躍標籤頁，開啟新瀏覽器視窗")
            self.open_browser(url)
            return False

        except Exception as e:
            debug_log(f"智能瀏覽器開啟失敗，回退到普通開啟：{e}")
            self.open_browser(url)
            return False

    async def launch_desktop_app(self, url: str) -> bool:
        """
        啟動桌面應用程式

        Args:
            url: Web 服務 URL

        Returns:
            bool: True 表示桌面應用程式已啟動；False 表示啟動失敗，
            由呼叫端決定退回 Web 模式（本方法不再自行開瀏覽器）
        """
        try:
            # 嘗試導入桌面應用程式模組
            def import_desktop_app():
                # 首先嘗試從發佈包位置導入
                try:
                    # 延遲匯入：desktop_app 匯入本模組，頂層匯入會循環
                    from mcp_feedback_enhanced.desktop_app import (  # noqa: PLC0415
                        launch_desktop_app as desktop_func,
                    )

                    debug_log("使用發佈包中的桌面應用程式模組")
                    return desktop_func
                except ImportError:
                    debug_log("發佈包中未找到桌面應用程式模組，嘗試開發環境...")

                # 回退到開發環境路徑
                project_root = os.path.dirname(
                    os.path.dirname(os.path.dirname(__file__))
                )
                desktop_module_path = os.path.join(project_root, "src-tauri", "python")
                if desktop_module_path not in sys.path:
                    sys.path.insert(0, desktop_module_path)
                try:
                    # 延遲匯入：模組路徑在上面才加進 sys.path
                    from mcp_feedback_enhanced_desktop import (  # type: ignore # noqa: PLC0415
                        launch_desktop_app as dev_func,
                    )

                    debug_log("使用開發環境桌面應用程式模組")
                    return dev_func
                except ImportError:
                    debug_log("無法從開發環境路徑導入桌面應用程式模組")
                    debug_log("這可能是 PyPI 安裝的版本，桌面應用功能不可用")
                    raise

            launch_desktop_app_func = import_desktop_app()

            # 啟動桌面應用程式
            desktop_app = await launch_desktop_app_func()
            # 保存桌面應用實例引用，以便後續控制
            self.desktop_app_instance = desktop_app
            debug_log("桌面應用程式啟動成功")
            return True

        except Exception as e:
            # 原因要讓使用者看到：Defender 隔離、glibc、Gatekeeper 三者處置完全不同
            user_notice(f"桌面應用程式無法啟動：{e}")
            return False

    def close_desktop_app(self):
        """關閉桌面應用程式"""
        if self.desktop_app_instance:
            try:
                debug_log("正在關閉桌面應用程式...")
                self.desktop_app_instance.stop()
                self.desktop_app_instance = None
                debug_log("桌面應用程式已關閉")
            except Exception as e:
                debug_log(f"關閉桌面應用程式失敗: {e}")
        else:
            debug_log("沒有活躍的桌面應用程式實例")

    async def _safe_close_websocket(self, websocket):
        """安全關閉 WebSocket 連接，避免事件循環衝突 - 僅在連接已轉移後調用"""
        if not websocket:
            return

        # 注意：此方法現在主要用於清理，因為連接已經轉移到新會話
        # 只有在確認連接沒有被新會話使用時才關閉
        try:
            # 檢查連接狀態
            if (
                hasattr(websocket, "client_state")
                and websocket.client_state.DISCONNECTED
            ):
                debug_log("WebSocket 已斷開，跳過關閉操作")
                return

            # 由於連接已轉移到新會話，這裡不再主動關閉
            # 讓新會話管理這個連接的生命週期
            debug_log("WebSocket 連接已轉移到新會話，跳過關閉操作")

        except Exception as e:
            debug_log(f"檢查 WebSocket 連接狀態時發生錯誤: {e}")

    async def notify_existing_tab_to_refresh(self) -> bool:
        """通知現有標籤頁刷新顯示新會話內容

        Returns:
            bool: True 表示成功發送，False 表示失敗
        """
        try:
            if not self.current_session or not self.current_session.websocket:
                debug_log("沒有活躍的WebSocket連接，無法發送刷新通知")
                return False

            # 構建刷新通知消息
            refresh_message = {
                "type": "session_updated",
                "action": "new_session_created",
                "messageCode": "session.created",
                "session_info": {
                    "session_id": self.current_session.session_id,
                    "project_directory": self.current_session.project_directory,
                    "summary": self.current_session.summary,
                    "status": self.current_session.status.value,
                },
            }

            # 發送刷新通知
            await self.current_session.websocket.send_json(refresh_message)
            debug_log(f"已向現有標籤頁發送刷新通知: {self.current_session.session_id}")

            # 簡單等待一下讓消息發送完成
            await asyncio.sleep(0.2)
            debug_log("刷新通知發送完成")
            return True

        except Exception as e:
            debug_log(f"發送刷新通知失敗: {e}")
            return False

    def notify_status_threadsafe(self) -> bool:
        """把当前会话的最新状态推给页面；可在任意线程、任意事件循环里调用，不阻塞、不抛错

        WebSocket 归 uvicorn 线程的事件循环管，而 AI 调用跑在 MCP 主循环里。调用被
        取消时当前协程处于取消状态，其中任何 await 都会立刻再被取消，所以这里只把
        发送排进 uvicorn 的循环就返回，不等结果。

        Returns:
            是否已把发送排进队列；页面没连上或服务没起来时为 False
        """
        session = self.current_session
        loop = self.server_loop
        websocket = session.websocket if session else None
        if session is None or websocket is None or loop is None or loop.is_closed():
            return False

        message = {"type": "status_update", "status_info": session.get_status_info()}

        async def send(ws: WebSocket) -> None:
            # 调度期间可能已切换会话或重连，旧快照不能让页面回退到上一轮。
            if (
                self.current_session is not session
                or session.websocket is not websocket
            ):
                return
            try:
                await ws.send_json(message)
            except Exception as e:
                debug_log(f"推送狀態更新失敗: {e}")

        coro = send(websocket)
        try:
            asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError as e:
            # 循环恰好在此刻关闭：协程没有机会运行，主动关掉以免「从未被 await」警告
            coro.close()
            debug_log(f"推送狀態更新失敗，事件循環已關閉: {e}")
            return False
        return True

    async def _check_active_tabs(self) -> bool:
        """檢查是否有活躍標籤頁 - 使用分層檢測機制"""
        try:
            # 快速檢測層：檢查 WebSocket 物件是否存在
            if not self.current_session or not self.current_session.websocket:
                debug_log("快速檢測：沒有當前會話或 WebSocket 連接")
                return False

            # 檢查心跳（如果有心跳記錄）
            last_heartbeat = getattr(self.current_session, "last_heartbeat", None)
            if last_heartbeat:
                heartbeat_age = time.time() - last_heartbeat
                if heartbeat_age > 10:  # 超過 10 秒沒有心跳
                    debug_log(f"快速檢測：心跳超時 ({heartbeat_age:.1f}秒)")
                    # 可能連接已死，需要進一步檢測
                else:
                    debug_log(f"快速檢測：心跳正常 ({heartbeat_age:.1f}秒前)")
                    return True  # 心跳正常，認為連接活躍

            # 準確檢測層：實際測試連接是否活著
            try:
                # 檢查 WebSocket 連接狀態
                websocket = self.current_session.websocket

                # 檢查連接是否已關閉
                if hasattr(websocket, "client_state"):
                    if websocket.client_state != WebSocketState.CONNECTED:
                        debug_log(
                            f"準確檢測：WebSocket 狀態不是 CONNECTED，而是 {websocket.client_state}"
                        )
                        # 清理死連接
                        self.current_session.websocket = None
                        return False

                # 如果連接看起來是活的，嘗試發送 ping（非阻塞）
                # 注意：FastAPI WebSocket 沒有內建的 ping 方法，這裡使用自定義消息
                await websocket.send_json({"type": "ping", "timestamp": time.time()})
                debug_log("準確檢測：成功發送 ping 消息，連接是活躍的")
                return True

            except Exception as e:
                debug_log(f"準確檢測：連接測試失敗 - {e}")
                # 連接已死，清理它
                if self.current_session:
                    self.current_session.websocket = None
                return False

        except Exception as e:
            debug_log(f"檢查活躍連接時發生錯誤：{e}")
            return False

    def get_server_url(self) -> str:
        """獲取伺服器 URL"""
        return f"http://{self.host}:{self.port}"

    def cleanup_expired_sessions(self) -> int:
        """清理過期會話"""
        cleanup_start_time = time.time()
        expired_sessions = []

        # 掃描過期會話
        for session_id, session in self.sessions.items():
            if session.is_expired():
                expired_sessions.append(session_id)

        # 批量清理過期會話
        cleaned_count = 0
        for session_id in expired_sessions:
            try:
                if session_id in self.sessions:
                    session = self.sessions[session_id]
                    # 使用增強清理方法
                    session._cleanup_sync_enhanced(CleanupReason.EXPIRED)
                    del self.sessions[session_id]
                    cleaned_count += 1

                    # 如果清理的是當前活躍會話，清空當前會話
                    if (
                        self.current_session
                        and self.current_session.session_id == session_id
                    ):
                        self.current_session = None
                        debug_log("清空過期的當前活躍會話")

            except Exception as e:
                error_id = ErrorHandler.log_error_with_context(
                    e,
                    context={"session_id": session_id, "operation": "清理過期會話"},
                    error_type=ErrorType.SYSTEM,
                )
                debug_log(f"清理過期會話 {session_id} 失敗 [錯誤ID: {error_id}]: {e}")

        # 更新統計
        cleanup_duration = time.time() - cleanup_start_time
        self.cleanup_stats.update(
            {
                "total_cleanups": self.cleanup_stats["total_cleanups"] + 1,
                "expired_cleanups": self.cleanup_stats["expired_cleanups"] + 1,
                "last_cleanup_time": datetime.now().isoformat(),
                "total_cleanup_duration": self.cleanup_stats["total_cleanup_duration"]
                + cleanup_duration,
                "sessions_cleaned": self.cleanup_stats["sessions_cleaned"]
                + cleaned_count,
            }
        )

        if cleaned_count > 0:
            debug_log(
                f"清理了 {cleaned_count} 個過期會話，耗時: {cleanup_duration:.2f}秒"
            )

        return cleaned_count

    def cleanup_sessions_by_memory_pressure(self, force: bool = False) -> int:
        """根據內存壓力清理會話"""
        cleanup_start_time = time.time()
        sessions_to_clean = []

        # 根據優先級選擇要清理的會話
        # 優先級：已完成 > 已提交反饋 > 錯誤狀態 > 空閒時間最長
        for session_id, session in self.sessions.items():
            # 跳過當前活躍會話（除非強制清理）
            if (
                not force
                and self.current_session
                and session.session_id == self.current_session.session_id
            ):
                continue

            # 優先清理已完成或錯誤狀態的會話
            if session.status in [
                SessionStatus.COMPLETED,
                SessionStatus.ERROR,
                SessionStatus.TIMEOUT,
            ]:
                sessions_to_clean.append((session_id, session, 1))  # 高優先級
            elif session.status == SessionStatus.FEEDBACK_SUBMITTED:
                # 已提交反饋但空閒時間較長的會話
                if session.get_idle_time() > 300:  # 5分鐘空閒
                    sessions_to_clean.append((session_id, session, 2))  # 中優先級
            elif session.get_idle_time() > 600:  # 10分鐘空閒
                sessions_to_clean.append((session_id, session, 3))  # 低優先級

        # 按優先級排序
        sessions_to_clean.sort(key=lambda x: x[2])

        # 清理會話（限制數量避免過度清理）
        max_cleanup = min(
            len(sessions_to_clean), 5 if not force else len(sessions_to_clean)
        )
        cleaned_count = 0

        for i in range(max_cleanup):
            session_id, session, _priority = sessions_to_clean[i]
            try:
                # 使用增強清理方法
                session._cleanup_sync_enhanced(CleanupReason.MEMORY_PRESSURE)
                del self.sessions[session_id]
                cleaned_count += 1

                # 如果清理的是當前活躍會話，清空當前會話
                if (
                    self.current_session
                    and self.current_session.session_id == session_id
                ):
                    self.current_session = None
                    debug_log("因內存壓力清空當前活躍會話")

            except Exception as e:
                error_id = ErrorHandler.log_error_with_context(
                    e,
                    context={"session_id": session_id, "operation": "內存壓力清理"},
                    error_type=ErrorType.SYSTEM,
                )
                debug_log(
                    f"內存壓力清理會話 {session_id} 失敗 [錯誤ID: {error_id}]: {e}"
                )

        # 更新統計
        cleanup_duration = time.time() - cleanup_start_time
        self.cleanup_stats.update(
            {
                "total_cleanups": self.cleanup_stats["total_cleanups"] + 1,
                "memory_pressure_cleanups": self.cleanup_stats[
                    "memory_pressure_cleanups"
                ]
                + 1,
                "last_cleanup_time": datetime.now().isoformat(),
                "total_cleanup_duration": self.cleanup_stats["total_cleanup_duration"]
                + cleanup_duration,
                "sessions_cleaned": self.cleanup_stats["sessions_cleaned"]
                + cleaned_count,
            }
        )

        if cleaned_count > 0:
            debug_log(
                f"因內存壓力清理了 {cleaned_count} 個會話，耗時: {cleanup_duration:.2f}秒"
            )

        return cleaned_count

    def get_session_cleanup_stats(self) -> dict:
        """獲取會話清理統計"""
        stats = self.cleanup_stats.copy()
        stats.update(
            {
                "active_sessions": len(self.sessions),
                "current_session_id": self.current_session.session_id
                if self.current_session
                else None,
                "expired_sessions": sum(
                    1 for s in self.sessions.values() if s.is_expired()
                ),
                "idle_sessions": sum(
                    1 for s in self.sessions.values() if s.get_idle_time() > 300
                ),
                "memory_usage_mb": 0,  # 將在下面計算
            }
        )

        # 計算內存使用（如果可能）
        try:
            process = psutil.Process()
            stats["memory_usage_mb"] = round(
                process.memory_info().rss / (1024 * 1024), 2
            )
        except:
            pass

        return stats

    def _scan_expired_sessions(self) -> list[str]:
        """掃描過期會話ID列表"""
        expired_sessions = []
        for session_id, session in self.sessions.items():
            if session.is_expired():
                expired_sessions.append(session_id)
        return expired_sessions

    def stop(self):
        """停止 Web UI 服務"""
        # 清理所有會話
        cleanup_start_time = time.time()
        session_count = len(self.sessions)

        for session in list(self.sessions.values()):
            try:
                session._cleanup_sync_enhanced(CleanupReason.SHUTDOWN)
            except Exception as e:
                debug_log(f"停止服務時清理會話失敗: {e}")

        self.sessions.clear()
        self.current_session = None

        # 更新統計
        cleanup_duration = time.time() - cleanup_start_time
        self.cleanup_stats.update(
            {
                "total_cleanups": self.cleanup_stats["total_cleanups"] + 1,
                "manual_cleanups": self.cleanup_stats["manual_cleanups"] + 1,
                "last_cleanup_time": datetime.now().isoformat(),
                "total_cleanup_duration": self.cleanup_stats["total_cleanup_duration"]
                + cleanup_duration,
                "sessions_cleaned": self.cleanup_stats["sessions_cleaned"]
                + session_count,
            }
        )

        debug_log(
            f"停止服務時清理了 {session_count} 個會話，耗時: {cleanup_duration:.2f}秒"
        )

        # 停止伺服器（注意：uvicorn 的 graceful shutdown 需要額外處理）
        if self.server_thread is not None and self.server_thread.is_alive():
            debug_log("正在停止 Web UI 服務")


# 全域實例
_web_ui_manager: WebUIManager | None = None


def get_web_ui_manager() -> WebUIManager:
    """獲取 Web UI 管理器實例"""
    global _web_ui_manager
    if _web_ui_manager is None:
        _web_ui_manager = WebUIManager()
    return _web_ui_manager


# 调用事件日志：调用被取消、软超时返回后迟迟没有续调等值得事后追查的事件，以及每次
# 调用的开始与结束原因，都追加一行带时间的记录，便于与 Cursor 日志里的断流时间点对照。
# MCP 自己的 stderr 会不会进 Cursor 的日志面板取决于客户端，文件是确定可查的
CALL_EVENT_LOG = TEMP_DIR / "call-events.log"
CALL_EVENT_LOG_MAX_BYTES = 256 * 1024
# 软超时每轮都会返回一次，逐次记录会刷屏：只记第 1 次和之后每第 10 次，
# 累计次数在「未续调」事件里带出
SOFT_TIMEOUT_LOG_EVERY = 10


def _append_call_event_log(line: str) -> None:
    """追加一行事件日志；超过上限时轮转为 .1。写失败只记调试日志，不影响主流程"""
    try:
        CALL_EVENT_LOG.parent.mkdir(parents=True, exist_ok=True)
        if (
            CALL_EVENT_LOG.exists()
            and CALL_EVENT_LOG.stat().st_size > CALL_EVENT_LOG_MAX_BYTES
        ):
            CALL_EVENT_LOG.replace(CALL_EVENT_LOG.with_name("call-events.log.1"))
        with CALL_EVENT_LOG.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")
    except OSError as e:
        debug_log(f"寫入調用事件日誌失敗: {e}")


def _log_call_event(
    manager: WebUIManager, session: WebFeedbackSession, text: str
) -> str:
    """追加一行带实例标识的调用事件日志，并返回完整的一行（供同时输出到 stderr）

    多个 Cursor 窗口各有一个 MCP 实例，却共用同一份日志文件：行首的
    [端口/项目目录名] 用来区分这条事件来自哪个窗口。
    """
    project = Path(session.project_directory).name or session.project_directory
    line = f"[{manager.port}/{project}] {text}"
    _append_call_event_log(line)
    return line


def _on_call_cancelled(
    manager: WebUIManager,
    session: WebFeedbackSession,
    waiting_since: float,
    continue_waiting: bool,
) -> None:
    """interactive_feedback 调用被客户端（Cursor）取消：记日志、标记会话、尽力通知页面

    取消可能来自用户点了停止、Cursor 断流后重试、客户端放弃等待等。MCP SDK 取消处理
    函数用的是 anyio 取消范围，取消后其中每个 await 都会再次被取消，所以这里必须
    全程同步、不 await。会话本身不动：用户随后提交的回馈留在会话里，下一次调用先交付。
    """
    waited = time.monotonic() - waiting_since
    marked = session.mark_call_interrupted()
    notified = manager.notify_status_threadsafe() if marked else False
    pending = session.has_pending_feedback()
    text = (
        f"interactive_feedback 调用被客户端取消：会话 {session.session_id[:8]}，"
        f"已等待 {waited:.0f} 秒，会话状态 {session.status.value}，"
        f"待交付回馈 {'有' if pending else '无'}，"
        f"接续调用 {'是' if continue_waiting else '否'}，"
        f"页面提示 {'已推送' if notified else '未推送'}"
    )
    user_notice(_log_call_event(manager, session, text))


def _on_soft_timeout(
    manager: WebUIManager, session: WebFeedbackSession, waiting_since: float
) -> None:
    """软超时返回：开始观察 AI 是否按提示接续调用

    软超时本身是正常返回，只在第 1 次和之后每第 10 次留一行日志。真正要追查的是
    返回之后 AI 没有再来：宽限到期仍没有接续调用时由 _on_resume_overdue 处理。
    全程同步（见 _on_call_cancelled 的说明）：anyio 取消范围里的 await 会被再次取消。
    """
    token = session.begin_resume_watch()
    count = session.soft_timeout_count
    if count == 1 or count % SOFT_TIMEOUT_LOG_EVERY == 0:
        waited = time.monotonic() - waiting_since
        _log_call_event(
            manager,
            session,
            f"interactive_feedback 调用结束：软超时返回（本会话第 {count} 次），"
            f"会话 {session.session_id[:8]}，已等待 {waited:.0f} 秒",
        )
    asyncio.get_running_loop().call_later(
        RESUME_OVERDUE_SECONDS, _on_resume_overdue, manager, session, token
    )


def _on_resume_overdue(
    manager: WebUIManager, session: WebFeedbackSession, token: int
) -> None:
    """软超时返回后宽限到期：AI 仍没有接续调用，标记会话、通知页面并记日志

    这是「没提交反馈就被自动结束」最直接的证据：会话和页面都好好的，
    AI 却没有按提示再次调用，原因在 Cursor 或模型一侧（对话已结束、调用被审批拦下等）。
    """
    # 会话已被新会话取代（AI 带着新摘要重新调用了）：这次观察已经没有意义
    if manager.get_current_session() is not session:
        return
    if not session.mark_resume_overdue(token):
        return
    notified = manager.notify_status_threadsafe()
    pending = session.has_pending_feedback()
    user_notice(
        _log_call_event(
            manager,
            session,
            f"软超时返回后 {RESUME_OVERDUE_SECONDS} 秒仍未收到接续调用：会话 "
            f"{session.session_id[:8]}，累计软超时 {session.soft_timeout_count} 次，"
            f"会话状态 {session.status.value}，"
            f"待交付回馈 {'有' if pending else '无'}，"
            f"页面提示 {'已推送' if notified else '未推送'}",
        )
    )


async def _deliver_fallback_interrupts(
    manager: WebUIManager, session: WebFeedbackSession, project_directory: str
) -> None:
    """新会话刚建好：补发 AI 上一轮工作期间用户发来、hook 没能送达的插话

    补发就是把插话当作用户对本次调用的回馈立即提交：这次 interactive_feedback 随即
    返回，AI 先处理纠正。hook 没装、或 AI 工作期间一直没有调用工具时，插话靠这里送达，
    不会因为 hook 没生效而丢掉。
    """
    items = interrupt_inbox.claim_pending(project_directory)
    if not items:
        return
    session.adopt_fallback_interrupts(items)
    # 插话的图片在 post_interrupt 时已按自己的上限校验过；这里不再套用回馈的图片大小
    # 设置（0 表示不限），否则页面设置比图片小时，图片会被静默丢掉
    await session.submit_feedback(
        interrupt_inbox.format_fallback_feedback(items),
        interrupt_inbox.load_images(project_directory, items),
        {"image_size_limit": 0},
    )
    _log_call_event(
        manager,
        session,
        f"interactive_feedback 调用开始：补发 {len(items)} 条用户在 AI 工作期间发来的插话，"
        f"会话 {session.session_id[:8]}",
    )


def _append_fallback_interrupts(
    manager: WebUIManager,
    session: WebFeedbackSession,
    project_directory: str,
    result: dict,
) -> dict:
    """沿用已有会话时：回馈取走后，把此后才发来的插话追加在回馈文字末尾一并交给 AI

    覆盖「回馈已提交、AI 还没有取走时用户又发了纠正」的间隙：这时没有新会话，
    _deliver_fallback_interrupts 不会执行。
    """
    items = interrupt_inbox.claim_pending(project_directory)
    if not items:
        return result
    session.adopt_fallback_interrupts(items)
    text = result.get("interactive_feedback") or ""
    fallback = interrupt_inbox.format_fallback_feedback(items)
    result["interactive_feedback"] = f"{text}\n\n{fallback}" if text else fallback
    # 插话的图片排在回馈自己的图片之后；format_fallback_feedback 的说明就是这么写的
    images = interrupt_inbox.load_images(project_directory, items)
    if images:
        result["images"] = [*(result.get("images") or []), *images]
    _log_call_event(
        manager,
        session,
        f"interactive_feedback 调用结束：随回馈补发 {len(items)} 条用户插话，"
        f"会话 {session.session_id[:8]}",
    )
    return result


def _describe_feedback(result: dict) -> str:
    """回馈的概要，只记数量不记内容：日志文件里不应留下用户输入的文字和图片"""
    text = result.get("interactive_feedback") or ""
    images = result.get("images") or []
    if not text and not images:
        return "空回馈（没有文字也没有图片）"
    return f"文字 {len(text)} 字，图片 {len(images)} 张"


async def launch_web_feedback_ui(
    project_directory: str,
    summary: str,
    timeout: int = 600,
    soft_timeout: int | None = None,
    continue_waiting: bool = False,
) -> dict:
    """
    啟動 Web 回饋介面並等待用戶回饋 - 重構為使用根路徑

    Args:
        project_directory: 專案目錄路徑
        summary: AI 工作摘要
        timeout: 超時時間（秒）
        soft_timeout: 单次等待窗口（秒）。设置后，等待窗口取 min(timeout, soft_timeout)，
            超时只结束这一次等待并抛出 SoftTimeoutError，会话与页面保持原样；
            None 表示沿用 timeout 的旧行为（超时即清理会话）
        continue_waiting: True 表示这是对「用户尚未回复」结果的接续调用，
            会沿用仍在等待的会话，不新建会话、不刷新页面

    Returns:
        dict: 回饋結果，包含 logs、interactive_feedback 和 images
    """
    manager = get_web_ui_manager()

    # 一个实例只有一个反馈窗口。重叠调用不能替换页面，也不能排队领取下一轮的回复。
    if not manager._feedback_call_lock.acquire(blocking=False):
        raise FeedbackConflictError("其他调用正在等待反馈，本次调用未接管会话。")
    try:
        return await _run_feedback_call(
            manager,
            project_directory,
            summary,
            timeout,
            soft_timeout=soft_timeout,
            continue_waiting=continue_waiting,
        )
    finally:
        manager._feedback_call_lock.release()


async def _run_feedback_call(
    manager: WebUIManager,
    project_directory: str,
    summary: str,
    timeout: int,
    *,
    soft_timeout: int | None,
    continue_waiting: bool,
) -> dict:
    session = manager.get_current_session()
    if session is not None and interrupt_inbox.normalize_project_path(
        session.project_directory
    ) != interrupt_inbox.normalize_project_path(project_directory):
        # 换项目时不能领取旧回复、取消撤回计时器或覆盖仍在编辑的页面。
        if session.is_waiting_for_feedback() or session.has_pending_feedback():
            raise FeedbackConflictError(
                "其他项目还有未完成的反馈，请等原会话结束后再试。"
            )
        # 已结束的其他项目也不能作为「继续等待」的摘要来源。
        session = None

    resume = session is not None and (
        # 用户在两次调用之间已提交：先交付。新建会话会把这份回馈连同旧会话一起丢掉
        session.has_pending_feedback()
        or (continue_waiting and session.is_waiting_for_feedback())
    )

    if not resume:
        if continue_waiting and session is not None:
            # 接续调用但旧会话已结束：页面沿用上一轮的真实摘要，不显示接续暗号
            summary = session.summary
        # 創建新會話（每次AI調用都應該創建新會話）
        manager.create_session(project_directory, summary)
        session = manager.get_current_session()

    if not session:
        raise RuntimeError("無法創建回饋會話")

    # 本次调用的起点：被取消时据此计算「已等待」时长（含启动界面的耗时）
    waiting_since = time.monotonic()

    if not resume:
        # 沿用会话的接续调用每个软超时窗口都有一次，不逐次记录；
        # 新会话才是一轮完整交互的开始，也是「AI 重新调用」的有效证据
        window = timeout if soft_timeout is None else min(timeout, soft_timeout)
        _log_call_event(
            manager,
            session,
            f"interactive_feedback 调用开始：新会话 {session.session_id[:8]}，"
            f"单次等待窗口 {window} 秒，"
            f"接续调用 {'是（旧会话已结束，已新建会话）' if continue_waiting else '否'}",
        )

    # 啟動伺服器（如果尚未啟動）
    if manager.server_thread is None or not manager.server_thread.is_alive():
        manager.start_server()

    # 使用根路徑 URL
    feedback_url = manager.get_server_url()  # 直接使用根路徑

    if resume:
        # 沿用会话：页面已经在显示它。不发刷新通知（会让页面重置），也不重复开浏览器；
        # 用户若关了页面，断线宽限到期会结束这次等待，下一次接续调用会新建会话并重新打开
        debug_log("沿用现有会话，跳过界面开启与刷新通知")
        # 上一次调用被 Cursor 取消、或软超时返回后 AI 迟迟没有接续：由这次调用接手，
        # 撤销页面上对应的提示。正常的接续调用每个软超时窗口都有一次，
        # 只有「迟到」的那一次值得记日志
        was_interrupted = session.clear_call_interrupted()
        was_overdue, away = session.end_resume_watch()
        if was_interrupted or was_overdue:
            manager.notify_status_threadsafe()
        if was_overdue:
            _log_call_event(
                manager,
                session,
                f"接续调用已接手会话 {session.session_id[:8]}："
                f"距上一次调用返回已过 {away:.0f} 秒",
            )
    else:
        # 檢查是否為桌面模式
        desktop_mode = os.environ.get("MCP_DESKTOP_MODE", "").lower() == "true"

        try:
            if desktop_mode and not await manager.launch_desktop_app(feedback_url):
                # 桌面殼起不來（binary 缺失、被防毒隔離、glibc／Gatekeeper 擋下、隨即退出）：
                # 本 process 改走 Web 模式。清掉環境變數是唯一的狀態來源——之後每次呼叫
                # 都走 smart_open_browser（含活躍分頁偵測與會話更新通知），不會每次再試桌面、
                # 再開一個新分頁。重啟 MCP server 會重新讀 IDE 設定再試桌面。
                user_notice(f"本次改用瀏覽器介面：{feedback_url}")
                os.environ.pop("MCP_DESKTOP_MODE", None)
                desktop_mode = False

            # 桌面殼本身就是介面；Web 模式才智能開啟瀏覽器（含活躍分頁偵測）
            has_active_tabs = desktop_mode or await manager.smart_open_browser(
                feedback_url
            )
        except asyncio.CancelledError:
            # 开界面期间调用就被取消了：start_server 会同步阻塞约 2 秒，这期间到达的
            # 取消通知要等事件循环走到这里的第一个 await 才生效，此时还没进入等待回馈。
            # 处理方式与等待期间的取消一致，会话和已连接的页面保持原样
            _on_call_cancelled(manager, session, waiting_since, continue_waiting)
            raise

        debug_log(f"[DEBUG] 服務器地址: {feedback_url}")

        # 如果檢測到活躍標籤頁，消息已在 smart_open_browser 中發送，無需額外處理
        if has_active_tabs:
            debug_log("檢測到活躍標籤頁，會話更新通知已發送")

        # 補發 AI 上一輪工作期間用戶發來、hook 沒能送達的插話（此時頁面已拿到新會話）
        await _deliver_fallback_interrupts(manager, session, project_directory)

    try:
        # 等待用戶回饋；有軟超時就只等一個窗口，逾時後會話與頁面保持原樣
        if soft_timeout is None:
            result = await session.wait_for_feedback(timeout)
        else:
            result = await session.wait_for_feedback(
                min(timeout, soft_timeout), keep_alive_on_timeout=True
            )
        # 标记领取后推送状态。提交通知与领取通知可能跨线程乱序到达。
        manager.notify_status_threadsafe()
        debug_log("收到用戶回饋")
        result = _append_fallback_interrupts(
            manager, session, project_directory, result
        )
        _log_call_event(
            manager,
            session,
            f"interactive_feedback 调用结束：收到用户回馈（{_describe_feedback(result)}），"
            f"会话 {session.session_id[:8]}，"
            f"已等待 {time.monotonic() - waiting_since:.0f} 秒",
        )
        return result
    except asyncio.CancelledError:
        # 客户端取消了这次调用（用户点了停止、断流后重试等）：会话与页面保持原样，
        # 只做标记、通知和日志，然后原样抛出让取消继续传播
        _on_call_cancelled(manager, session, waiting_since, continue_waiting)
        raise
    except SoftTimeoutError:
        # 软超时不是故障：会话与页面保持原样，开始观察 AI 会不会按提示接续调用。
        # 必须排在 TimeoutError 之前（它是 TimeoutError 的子类）
        debug_log("單次等待窗口結束，會話保留")
        _on_soft_timeout(manager, session, waiting_since)
        raise
    except TimeoutError as e:
        debug_log("會話超時")
        # 硬超时、用户关了页面、用户设定的超时、会话被清理：资源已在 wait_for_feedback
        # 中处理，这里记下原因（就是回给 AI 的那句话）后重新抛出
        _log_call_event(
            manager,
            session,
            f"interactive_feedback 调用结束：未取得回馈（{e}），"
            f"会话 {session.session_id[:8]}，"
            f"已等待 {time.monotonic() - waiting_since:.0f} 秒",
        )
        raise
    except Exception as e:
        debug_log(f"會話發生錯誤: {e}")
        # 日志只记异常类型：异常信息里可能带路径等细节，完整内容留在调试日志里
        _log_call_event(
            manager,
            session,
            f"interactive_feedback 调用结束：异常 {type(e).__name__}，"
            f"会话 {session.session_id[:8]}",
        )
        raise
    finally:
        # 注意：不再自動清理會話和停止服務器，保持持久性
        # 會話將保持活躍狀態，等待下次 MCP 調用
        debug_log("會話保持活躍狀態，等待下次 MCP 調用")


def stop_web_ui():
    """停止 Web UI 服務"""
    global _web_ui_manager
    if _web_ui_manager:
        _web_ui_manager.stop()
        _web_ui_manager = None
        debug_log("Web UI 服務已停止")


# 測試用主函數
if __name__ == "__main__":

    async def main():
        try:
            project_dir = os.getcwd()
            summary = """# Markdown 功能測試

## 🎯 任務完成摘要

我已成功為 **mcp-feedback-enhanced** 專案實作了 Markdown 語法顯示功能！

### ✅ 完成的功能

1. **標題支援** - 支援 H1 到 H6 標題
2. **文字格式化**
   - **粗體文字** 使用雙星號
   - *斜體文字* 使用單星號
   - `行內程式碼` 使用反引號
3. **程式碼區塊**
4. **清單功能**
   - 無序清單項目
   - 有序清單項目

### 📋 技術實作

```javascript
// 使用 marked.js 進行 Markdown 解析
const renderedContent = this.renderMarkdownSafely(summary);
element.innerHTML = renderedContent;
```

### 🔗 相關連結

- [marked.js 官方文件](https://marked.js.org/)
- [DOMPurify 安全清理](https://github.com/cure53/DOMPurify)

> **注意**: 此功能包含 XSS 防護，使用 DOMPurify 進行 HTML 清理。

---

**測試狀態**: ✅ 功能正常運作"""

            debug_log("啟動 Web UI 測試...")
            debug_log(f"專案目錄: {project_dir}")
            debug_log("等待用戶回饋...")

            result = await launch_web_feedback_ui(project_dir, summary)

            debug_log("收到回饋結果:")
            debug_log(f"命令日誌: {result.get('logs', '')}")
            debug_log(f"互動回饋: {result.get('interactive_feedback', '')}")
            debug_log(f"圖片數量: {len(result.get('images', []))}")

        except KeyboardInterrupt:
            debug_log("\n用戶取消操作")
        except Exception as e:
            debug_log(f"錯誤: {e}")
        finally:
            stop_web_ui()

    asyncio.run(main())
