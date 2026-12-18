#!/usr/bin/env python3
"""撤回窗口與 AI 工作期間糾正的前端資源回歸測試

這兩個功能的頁面邏輯寫在 JS 裡，沒有瀏覽器就沒辦法端到端驗證，
所以這裡守住幾個「一旦壞掉頁面就用不了」的約定：

1. 頁面模板有各模組依賴的元素，且 id 不重複；
2. 新模組在 app.js 之前載入，引用的檔案都存在；
3. 前端用到的翻譯 key，三種語言都有；
4. 前端發送的新訊息類型伺服器都處理，伺服器回的新訊息類型頁面都處理；
5. 管理器邏輯的 Node 測試（tests/js）全部通過。
"""

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader


PROJECT_ROOT = Path(__file__).resolve().parents[2]
WEB = PROJECT_ROOT / "src" / "mcp_feedback_enhanced" / "web"
STATIC_JS = WEB / "static" / "js"
STATIC_CSS = WEB / "static" / "css"
LOCALES = WEB / "locales"
LANGUAGES = ("zh-TW", "zh-CN", "en")

# 頁面上的元素：視圖模組、設定管理器依賴它們，缺了功能就悄悄失效
REQUIRED_ELEMENT_IDS = (
    "pendingSendBar",
    "pendingSendText",
    "pendingSendRetractBtn",
    "pendingSendFlushBtn",
    "interruptPanel",
    "interruptHint",
    "interruptList",
    "interruptInput",
    "interruptSendBtn",
    "retractWindowSeconds",
    "combinedFeedbackText",
    "submitBtn",
)

NEW_MODULES = (
    "modules/pending-send-manager.js",
    "modules/interrupt-manager.js",
)

# 頁面發給伺服器的新訊息類型
CLIENT_MESSAGE_TYPES = (
    "retract_feedback",
    "flush_feedback",
    "submit_interrupt",
    "revoke_interrupt",
    "interrupt_status",
)

# 伺服器回給頁面的新訊息類型
SERVER_MESSAGE_TYPES = (
    "interrupt_posted",
    "interrupt_rejected",
    "interrupt_update",
)

# 伺服器的新通知碼（頁面 notification 分支、翻譯、前端常量都要有）
NEW_NOTIFICATION_CODES = (
    "session.feedbackPending",
    "session.feedbackRetracted",
    "session.feedbackNotPending",
)

# 前端用到的新翻譯 key：字面量形式，或模板裡的 data-i18n 屬性
TRANSLATION_KEY = re.compile(
    r"""['"]((?:pendingSend|interrupt|retractWindow|status\.pendingSend|
        buttons\.pendingSend)(?:\.[A-Za-z]+)*)['"]""",
    re.VERBOSE,
)
DATA_I18N_KEY = re.compile(r'data-i18n(?:-placeholder)?="([^"]+)"')


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _flatten(data: dict, prefix: str = "") -> dict[str, object]:
    flat: dict[str, object] = {}
    for key, value in data.items():
        full = f"{prefix}{key}"
        if isinstance(value, dict):
            flat.update(_flatten(value, f"{full}."))
        else:
            flat[full] = value
    return flat


class _IdsInsideDiv(HTMLParser):
    """收集某個 id 的 <div> 之內所有元素的 id；只追蹤 div 的嵌套層數"""

    def __init__(self, container_id: str) -> None:
        super().__init__()
        self.container_id = container_id
        self.depth = 0  # 0 表示還沒進入容器；大於 0 是容器內 div 的嵌套層數
        self.inside_ids: set[str] = set()

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if self.depth == 0:
            if tag == "div" and attributes.get("id") == self.container_id:
                self.depth = 1
            return
        if tag == "div":
            self.depth += 1
        if attributes.get("id"):
            self.inside_ids.add(attributes["id"])

    def handle_endtag(self, tag):
        if self.depth and tag == "div":
            self.depth -= 1


class _DirectChildDivs(HTMLParser):
    """找出某個 class 的 <div>，記錄它每個直接子 <div> 之內（含自身）出現的 id；
    用來確認幾個元素分屬容器的哪一個直接子塊。只追蹤 div 的嵌套層數"""

    def __init__(self, container_class: str) -> None:
        super().__init__()
        self.container_class = container_class
        self.depth = 0  # 0 表示還沒進入容器；1 是容器本身，2 起是直接子塊的內部
        self.children: list[set[str]] = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if self.depth == 0:
            classes = (attributes.get("class") or "").split()
            if tag == "div" and self.container_class in classes:
                self.depth = 1
            return
        if tag == "div":
            self.depth += 1
            if self.depth == 2:
                self.children.append(set())
        if self.depth >= 2 and attributes.get("id"):
            self.children[-1].add(attributes["id"])

    def handle_endtag(self, tag):
        if self.depth and tag == "div":
            self.depth -= 1


@pytest.fixture(scope="module")
def page_html() -> str:
    """不帶任何上下文渲染頁面模板：模板有語法或 include 問題時這裡就會失敗"""
    env = Environment(loader=FileSystemLoader(str(WEB / "templates")), autoescape=True)
    return env.get_template("feedback.html").render()


@pytest.fixture(scope="module")
def translations() -> dict[str, dict[str, object]]:
    return {
        lang: _flatten(json.loads(_read(LOCALES / lang / "translation.json")))
        for lang in LANGUAGES
    }


@pytest.fixture(scope="module")
def frontend_sources() -> str:
    """新功能涉及的前端檔案原文"""
    files = [
        STATIC_JS / "app.js",
        STATIC_JS / "modules" / "ui-manager.js",
        STATIC_JS / "modules" / "settings-manager.js",
        *(STATIC_JS / module for module in NEW_MODULES),
    ]
    return "\n".join(_read(path) for path in files)


class TestPageTemplate:
    @pytest.mark.parametrize("element_id", REQUIRED_ELEMENT_IDS)
    def test_required_element_exists_exactly_once(self, page_html, element_id):
        """id 重複時 getElementById 只會拿到第一個，視圖會操作到錯的元素"""
        assert len(re.findall(rf'\bid="{element_id}"', page_html)) == 1

    def test_interrupt_input_lives_inside_the_panel_apart_from_feedback_input(
        self, page_html
    ):
        """糾正有自己的輸入框與發送按鈕：必須在面板裡（面板收起時一起消失），
        且與回饋輸入框互相獨立，不能再共用同一個輸入框"""
        parser = _IdsInsideDiv("interruptPanel")
        parser.feed(page_html)
        assert {"interruptInput", "interruptSendBtn"} <= parser.inside_ids
        assert "combinedFeedbackText" not in parser.inside_ids
        assert "submitBtn" not in parser.inside_ids

    def test_panel_and_feedback_blocks_can_swap_places(self, page_html):
        """現在能填的那一塊要排在最上面：糾正面板靠 CSS order 在最前與最後之間切換，
        所以面板必須與回饋輸入框、圖片附件是同一個 compose-stack 的直接子塊。
        回饋輸入框（含提交與提示詞按鈕）和圖片附件是一體的：圖片附件緊跟在輸入框後面，
        中間沒有別的塊，兩者都不單獨排序，換位置時永遠一起走"""
        parser = _DirectChildDivs("compose-stack")
        parser.feed(page_html)

        def block_of(element_id):
            return next(
                (
                    index
                    for index, ids in enumerate(parser.children)
                    if element_id in ids
                ),
                None,
            )

        panel = block_of("interruptPanel")
        feedback = block_of("combinedFeedbackText")
        assert panel is not None, "糾正面板不在 compose-stack 的直接子塊裡"
        assert feedback is not None, "回饋輸入框不在 compose-stack 的直接子塊裡"
        # 模板順序是面板在前：AI 工作中時糾正排最上面
        assert panel < feedback
        for element_id in ("submitBtn", "combinedPromptButtons"):
            assert block_of(element_id) == feedback, element_id
        assert block_of("combinedImageUploadArea") == feedback + 1

    def test_compose_stack_styles_reorder_the_panel(self):
        """面板排到最後靠的是 flex 的 order：容器不是 flex 列、或規則被改掉，排序就失效；
        回饋輸入框與圖片附件不能被單獨設 order，否則兩者會被拆開"""
        css = _read(STATIC_CSS / "styles.css")
        stack = re.search(r"\.compose-stack\s*\{([^}]*)\}", css)
        assert stack is not None
        assert re.search(r"display:\s*flex\b", stack.group(1))
        assert re.search(r"flex-direction:\s*column\b", stack.group(1))
        last = re.search(r"\.interrupt-panel\.interrupt-panel-last\s*\{([^}]*)\}", css)
        assert last is not None
        assert re.search(r"order:\s*1\b", last.group(1))
        # 整份樣式表裡只有面板的這條規則設了 order（flex 排序專用）
        order_rules = re.findall(r"(?<![\w-])order:\s*-?\d+", css)
        assert len(order_rules) == 1, order_rules

    def test_changed_stylesheet_is_cache_busted(self, page_html):
        """樣式表和腳本一樣會被瀏覽器快取：改了樣式沒換版本號，舊頁面會一直用舊排版"""
        assert re.search(r"/static/css/styles\.css\?v=\d+", page_html)

    def test_new_modules_load_after_namespace_and_before_app(self, page_html):
        scripts = re.findall(r'<script src="/static/js/([^"?]+)', page_html)
        app_index = scripts.index("app.js")
        utils_index = scripts.index("modules/utils.js")
        for module in NEW_MODULES:
            assert module in scripts, module
            assert utils_index < scripts.index(module) < app_index, module

    def test_every_referenced_static_file_exists(self, page_html):
        referenced = re.findall(r'(?:src|href)="/static/([^"?]+)', page_html)
        missing = [
            path
            for path in referenced
            if not path.startswith("data:") and not (WEB / "static" / path).exists()
        ]
        assert missing == []

    def test_changed_assets_are_cache_busted(self, page_html):
        """頁面靠 ?v= 讓瀏覽器重新抓檔案；新增的模組沒有版本號會被舊快取卡住"""
        for module in NEW_MODULES:
            assert re.search(rf"/static/js/{re.escape(module)}\?v=\d+", page_html)

    def test_retract_window_setting_is_limited_to_server_range(self, page_html):
        """頁面上限必須和伺服器端規範化的上限（30 秒）一致"""
        match = re.search(r'<input[^>]*id="retractWindowSeconds"[^>]*>', page_html)
        assert match is not None
        tag = match.group(0)
        assert 'min="0"' in tag
        assert 'max="30"' in tag


class TestTranslations:
    def test_every_used_key_exists_in_all_languages(
        self, translations, frontend_sources, page_html
    ):
        used = set(TRANSLATION_KEY.findall(frontend_sources))
        used |= {
            key
            for key in DATA_I18N_KEY.findall(_read(WEB / "templates" / "feedback.html"))
            if key.startswith(("pendingSend.", "interrupt.", "retractWindow."))
        }
        assert len(used) >= 20  # 抓取規則失效時別悄悄變成「什麼都沒檢查」

        for lang in LANGUAGES:
            missing = sorted(key for key in used if key not in translations[lang])
            assert missing == [], f"{lang} 缺少翻譯: {missing}"

    def test_languages_have_identical_keys(self, translations):
        reference = set(translations["zh-TW"])
        for lang in ("zh-CN", "en"):
            assert reference ^ set(translations[lang]) == set(), lang

    def test_notification_codes_are_translated_and_declared(self, translations):
        constants = _read(STATIC_JS / "modules" / "constants" / "message-codes.js")
        backend = _read(WEB / "constants" / "message_codes.py")
        for code in NEW_NOTIFICATION_CODES:
            assert f"'{code}'" in constants, code
            assert f'"{code}"' in backend, code
            for lang in LANGUAGES:
                assert translations[lang][code], (lang, code)

    @pytest.mark.parametrize("lang", LANGUAGES)
    def test_countdown_keeps_its_placeholder(self, translations, lang):
        assert "{seconds}" in translations[lang]["pendingSend.countdown"]


class TestMessageContract:
    @pytest.mark.parametrize("message_type", CLIENT_MESSAGE_TYPES)
    def test_client_message_is_sent_by_page_and_handled_by_server(
        self, frontend_sources, message_type
    ):
        routes = _read(WEB / "routes" / "main_routes.py")
        assert f"type: '{message_type}'" in frontend_sources
        assert f'message_type == "{message_type}"' in routes

    @pytest.mark.parametrize("message_type", SERVER_MESSAGE_TYPES)
    def test_server_message_is_sent_by_server_and_handled_by_page(
        self, frontend_sources, message_type
    ):
        routes = _read(WEB / "routes" / "main_routes.py")
        assert f'"{message_type}"' in routes
        assert f"case '{message_type}'" in frontend_sources

    @pytest.mark.parametrize("code", NEW_NOTIFICATION_CODES)
    def test_page_handles_new_notification_codes(self, frontend_sources, code):
        assert f"data.code === '{code}'" in frontend_sources

    def test_submit_feedback_carries_the_window_the_server_reads(
        self, frontend_sources
    ):
        routes = _read(WEB / "routes" / "main_routes.py")
        assert "message.retract_window" in frontend_sources
        assert 'data.get("retract_window"' in routes

    def test_interrupt_payload_fields_match_server(self, frontend_sources):
        routes = _read(WEB / "routes" / "main_routes.py")
        # 發送糾正讀 text，撤銷讀 id
        assert "type: 'submit_interrupt', text" in frontend_sources
        assert 'data.get("text")' in routes
        assert "type: 'revoke_interrupt', id" in frontend_sources
        assert 'data.get("id")' in routes


def _node_major_version() -> int | None:
    node = shutil.which("node")
    if node is None:
        return None
    result = subprocess.run(
        [node, "--version"], capture_output=True, text=True, timeout=20, check=False
    )
    match = re.match(r"v(\d+)", result.stdout.strip())
    return int(match.group(1)) if match else None


@pytest.mark.skipif(
    (_node_major_version() or 0) < 18, reason="需要 Node.js 18 以上（node:test）"
)
def test_manager_logic_passes_in_node():
    """撤回窗口與糾正管理器的邏輯測試：用假計時器、假 DOM 載入真正的模組檔案"""
    result = subprocess.run(
        [
            shutil.which("node"),
            "--test",
            str(PROJECT_ROOT / "tests" / "js" / "frontend_managers.test.js"),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
