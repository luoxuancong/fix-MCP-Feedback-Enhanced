#!/usr/bin/env python3
"""
用户插话收件箱
==============

AI 干活期间（回馈已经提交、AI 还没有再次调用本工具），用户发现它走偏了想纠正，
页面上发出的「插话」经由这个收件箱交给 Cursor 的 hook，由 hook 在 AI 的下一次
工具调用前后把它送到 AI 面前。

数据流::

    页面 --WebSocket--> 本服务进程 --写文件--> hooks/mcp_interrupt_hook.js
         --stdout--> Cursor --> AI

收件箱目录：``<家目录>/.cache/interactive-feedback-mcp-web/interrupt-inbox/<项目键>/``。
项目键由项目路径规范化后取哈希得到，不同项目互不串扰；hook 脚本里有同一套规范化
算法（两边由测试对拍，改动时必须同步）。

每条插话一个文件，状态靠文件名后缀表示::

    <id>.json            待送达
    <id>.consumed.json   hook 已送给 AI
    <id>.fallback.json   AI 下次调用 interactive_feedback 时随调用结果补发
    <id>.revoked.json    用户撤销
    <id>.expired.json    超过有效期仍没送达
    <id>.lock            处理权标记（见下）

互斥靠「抢处理权」：处理一条插话（取走、补发、撤销）之前，先用 O_EXCL 创建
``<id>.lock``，只有一个调用者能创建成功；赢家再把 ``<id>.json`` 改名成目标状态。
不能只靠 rename 互斥：POSIX 上 rename 对同一个源只会成功一次，但 Windows 上两个
进程可以同时拿到同一个文件的句柄并各自改名成功，同一条插话就会既被撤销又被送达
（测试里复现过）。O_EXCL 创建在两个系统上都是原子的，Python 与 Node 的行为一致，
所以多个 hook 进程、MCP 补发、页面撤销同时抢同一条时只有一个人处理它。

``<id>`` 形如 ``1765432100123-1a2b3c4d``：13 位毫秒时间戳 + 8 位随机十六进制。
有效期直接由时间戳算出，不需要打开文件；这也让读写双方无需共享任何状态。

安全边界：只有本服务进程会写入，且文本来自已通过 Origin 校验的页面连接
（见 routes/main_routes.py 的 /ws）；收件箱在用户目录下。hook 读到的内容只当作
「用户指令」转交 AI，不会被当成命令执行。
"""

import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any

from ...debug import web_debug_log as debug_log


# 覆盖收件箱目录的环境变量（测试与 hook 脚本共用）
INBOX_ENV = "MCP_FEEDBACK_INTERRUPT_INBOX"

# 插话的有效期（秒）：超过这么久还没被取走，说明 AI 一直没有调用工具（对话已结束、
# 在长时间思考等），这时再送达早已不合时宜。hook 脚本里有同一个常量，改动要同步。
INTERRUPT_TTL_SECONDS = 15 * 60

# 单条插话的字数上限与同时待送达的条数上限：防止误操作或刷屏撑爆 AI 的上下文
INTERRUPT_MAX_CHARS = 4000
INTERRUPT_MAX_PENDING = 5

# 已处理（取走、补发、撤销、过期）的记录保留多久：页面刷新后要靠它们显示送达状态
FINISHED_KEEP_SECONDS = 60 * 60

# hook 脚本的文件名标记：用来判断某个 hooks.json 里是否已经安装了本功能的 hook
HOOK_MARKER = "mcp_interrupt_hook"

STATUS_PENDING = "pending"
STATUS_CONSUMED = "consumed"
STATUS_FALLBACK = "fallback"
STATUS_REVOKED = "revoked"
STATUS_EXPIRED = "expired"
STATUS_MISSING = "missing"
_FINISHED_STATUSES = (
    STATUS_CONSUMED,
    STATUS_FALLBACK,
    STATUS_REVOKED,
    STATUS_EXPIRED,
)

_ID_RE = re.compile(r"^(\d{13})-[0-9a-f]{8}$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
# Cursor hook 的 workspace_roots 在 Windows 上形如 /D:/01_code/proj
_URL_STYLE_DRIVE_RE = re.compile(r"^/[A-Za-z]:(?=/|$)")


class InterruptRejected(ValueError):
    """插话被拒绝；reason 是原因码：empty / too_long / too_many"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def inbox_root() -> Path:
    """收件箱根目录；环境变量优先（测试用），否则在用户缓存目录下"""
    override = os.environ.get(INBOX_ENV)
    if override:
        return Path(override)
    return Path.home() / ".cache" / "interactive-feedback-mcp-web" / "interrupt-inbox"


def normalize_project_path(path: str) -> str:
    """把项目路径规范成可比较的形式；hook 脚本里有同一套算法，改动要同步

    MCP 传来的是 ``D:\\01_code\\proj``，Cursor hook 的 workspace_roots 是
    ``/D:/01_code/proj``，二者必须落到同一个键上：统一斜杠、去掉盘符前的斜杠、
    折叠重复斜杠、去掉末尾斜杠，Windows 路径（带盘符）不分大小写。
    """
    text = str(path or "").strip().replace("\\", "/")
    if _URL_STYLE_DRIVE_RE.match(text):
        text = text[1:]
    absolute = text.startswith("/")
    segments = [seg for seg in text.split("/") if seg not in ("", ".")]
    joined = "/".join(segments)
    if absolute:
        joined = "/" + joined
    if _WINDOWS_DRIVE_RE.match(joined):
        joined = joined.lower()
    return joined


def project_key(project_directory: str) -> str:
    """项目路径对应的收件箱子目录名"""
    normalized = normalize_project_path(project_directory)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def project_inbox_dir(project_directory: str) -> Path:
    return inbox_root() / project_key(project_directory)


def _new_id() -> str:
    return f"{int(time.time() * 1000):013d}-{secrets.token_hex(4)}"


def _is_valid_id(item_id: object) -> bool:
    return isinstance(item_id, str) and _ID_RE.match(item_id) is not None


def _is_expired(item_id: str, now: float, ttl: float = INTERRUPT_TTL_SECONDS) -> bool:
    created_ms = int(item_id[:13])
    return now * 1000 - created_ms > ttl * 1000


def _item_path(directory: Path, item_id: str, status: str) -> Path:
    name = f"{item_id}.json" if status == STATUS_PENDING else f"{item_id}.{status}.json"
    return directory / name


def _list_ids(directory: Path, status: str) -> list[str]:
    """目录里处于某个状态的插话 id，按时间先后排序"""
    suffix = ".json" if status == STATUS_PENDING else f".{status}.json"
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    ids = [
        name[: -len(suffix)]
        for name in names
        if name.endswith(suffix) and _is_valid_id(name[: -len(suffix)])
    ]
    return sorted(ids)


def _transition(directory: Path, item_id: str, target_status: str) -> bool:
    """抢到处理权后把待送达的插话改成目标状态；没抢到（别人已在处理）返回 False

    处理权标记 <id>.lock 留在原地不删：它同时表示「这一条已经被决定」，
    之后任何人再来都抢不到。随终态记录一起清理（见 _expire_stale）。
    """
    try:
        fd = os.open(
            str(directory / f"{item_id}.lock"), os.O_CREAT | os.O_EXCL | os.O_WRONLY
        )
    except OSError:
        return False  # 已存在（别人先到）、目录不存在等：都当作没抢到
    os.close(fd)
    try:
        os.replace(
            _item_path(directory, item_id, STATUS_PENDING),
            _item_path(directory, item_id, target_status),
        )
    except OSError:
        return False
    return True


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _expire_stale(directory: Path) -> None:
    """把过期未送达的标成 expired，并删除早已处理完的旧记录"""
    now = time.time()
    for item_id in _list_ids(directory, STATUS_PENDING):
        if _is_expired(item_id, now):
            # 过期的不再有人会送达它，直接改名即可：与此同时有人在处理的话，
            # 对方判定过期后改成的也是 expired，结果一致，不需要抢处理权
            try:
                os.replace(
                    _item_path(directory, item_id, STATUS_PENDING),
                    _item_path(directory, item_id, STATUS_EXPIRED),
                )
            except OSError:
                pass
    for status in _FINISHED_STATUSES:
        for item_id in _list_ids(directory, status):
            if _is_expired(item_id, now, FINISHED_KEEP_SECONDS + INTERRUPT_TTL_SECONDS):
                for path in (
                    _item_path(directory, item_id, status),
                    directory / f"{item_id}.lock",
                ):
                    try:
                        path.unlink()
                    except OSError:
                        pass


def post_interrupt(
    project_directory: str, text: str, session_id: str = ""
) -> dict[str, Any]:
    """把一条插话放进收件箱

    Returns:
        新插话的信息：id、text、created_at（Unix 秒）

    Raises:
        InterruptRejected: 内容为空、过长，或待送达的插话已经太多
    """
    # 文字来自页面的 JSON，类型不可信：不是字符串一律按空处理
    text = text.strip() if isinstance(text, str) else ""
    if not text:
        raise InterruptRejected("empty")
    if len(text) > INTERRUPT_MAX_CHARS:
        raise InterruptRejected("too_long")

    directory = project_inbox_dir(project_directory)
    directory.mkdir(parents=True, exist_ok=True)
    _expire_stale(directory)
    if len(_list_ids(directory, STATUS_PENDING)) >= INTERRUPT_MAX_PENDING:
        raise InterruptRejected("too_many")

    item_id = _new_id()
    payload = {
        "version": 1,
        "id": item_id,
        "text": text,
        "created_at": time.time(),
        "session_id": session_id,
        "source": "mcp-feedback-page",
    }
    # 先写临时文件再 rename：hook 只认 <id>.json，永远读不到写了一半的内容。
    # 文件只有本用户可读写（POSIX；Windows 上继承用户目录的权限）
    final = _item_path(directory, item_id, STATUS_PENDING)
    tmp = directory / f"{item_id}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(tmp, final)
    debug_log(f"插话已放入收件箱: {item_id}（{len(text)} 字）")
    return {"id": item_id, "text": text, "created_at": payload["created_at"]}


def get_statuses(project_directory: str, ids: list[str]) -> dict[str, str]:
    """查询一批插话当前的状态；id 不合法或文件已被清理时为 missing"""
    directory = project_inbox_dir(project_directory)
    if not directory.is_dir():
        return dict.fromkeys(ids, STATUS_MISSING)
    _expire_stale(directory)

    result: dict[str, str] = {}
    for item_id in ids:
        status = STATUS_MISSING
        if _is_valid_id(item_id):
            for candidate in (STATUS_PENDING, *_FINISHED_STATUSES):
                if _item_path(directory, item_id, candidate).exists():
                    status = candidate
                    break
        result[item_id] = status
    return result


def revoke(project_directory: str, item_id: str) -> str:
    """撤销一条还没送达的插话

    Returns:
        撤销后的状态：revoked 表示撤销成功；否则是它已经处于的状态
        （consumed 表示 AI 已经收到，来不及了）
    """
    if not _is_valid_id(item_id):
        return STATUS_MISSING
    directory = project_inbox_dir(project_directory)
    if _transition(directory, item_id, STATUS_REVOKED):
        return STATUS_REVOKED
    # 没抢到：已经被 hook 取走、补发、过期或根本不存在，如实告诉页面。
    # 对方刚抢到、还没来得及改名的瞬间这里会读到 pending，页面继续轮询就能看到最终状态
    return get_statuses(project_directory, [item_id])[item_id]


def claim_pending(project_directory: str) -> list[dict[str, Any]]:
    """AI 重新调用本工具时取走所有还没送达的插话，随调用结果补发

    hook 没安装、或 AI 在这段时间里一直没有调用工具时，插话就留在收件箱里；
    这里把它们改成 fallback 状态并返回内容，保证不会因为 hook 没生效而丢掉。
    过期的只标记 expired，不补发。

    Returns:
        按时间先后排列的插话：id、text、created_at
    """
    directory = project_inbox_dir(project_directory)
    if not directory.is_dir():
        return []

    now = time.time()
    claimed: list[dict[str, Any]] = []
    for item_id in _list_ids(directory, STATUS_PENDING):
        expired = _is_expired(item_id, now)
        status = STATUS_EXPIRED if expired else STATUS_FALLBACK
        if not _transition(directory, item_id, status):
            continue  # 恰好被 hook 取走或被用户撤销
        if expired:
            continue
        data = _read_json(_item_path(directory, item_id, status))
        if data and isinstance(data.get("text"), str):
            claimed.append(
                {
                    "id": item_id,
                    "text": data["text"],
                    "created_at": data.get("created_at", 0),
                }
            )
    return claimed


def is_hook_installed(project_directory: str) -> bool:
    """项目级或用户级的 hooks.json 里是否已经装了插话 hook（启发式，只看文件名标记）"""
    candidates = [Path.home() / ".cursor" / "hooks.json"]
    if project_directory:
        candidates.insert(0, Path(project_directory) / ".cursor" / "hooks.json")
    for path in candidates:
        try:
            if HOOK_MARKER in path.read_text(encoding="utf-8"):
                return True
        except OSError:
            continue
    return False


def format_fallback_feedback(items: list[dict[str, Any]]) -> str:
    """把补发的插话拼成交给 AI 的回馈文字

    AI 看到的是「调用 interactive_feedback 立刻返回了一段文字」，必须讲清楚这不是
    对它本次摘要的回复，而是之前发来、没能及时送到的纠正。
    """
    lines = [
        "【用户在你工作期间发来的纠正（当时没能在工具调用时送达，现随本次调用补发；"
        "以下为用户原话）】"
    ]
    if len(items) == 1:
        lines.append(items[0]["text"])
    else:
        lines.extend(f"{i}. {item['text']}" for i, item in enumerate(items, 1))
    lines.append(
        "注意：这不是对你本次 interactive_feedback 摘要的回复。请先按上述纠正调整做法；"
        "处理完之后如果仍需要用户确认，请再次调用 interactive_feedback。"
    )
    return "\n".join(lines)
