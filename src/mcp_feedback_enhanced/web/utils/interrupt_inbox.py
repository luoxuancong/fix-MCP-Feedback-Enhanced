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
    <id>.img<N>.<ext>    插话附带的图片（N 从 1 起，ext 为 png/jpg/gif/webp）

图片文件不带状态后缀，也不以 .json 结尾，所以状态扫描看不到它们；记录里的
``images`` 只存文件名，读取时必须再校验一遍文件名属于这条插话。图片按 id 里的时间
戳算年龄统一清理（见 _expire_stale），撤销时立即删除。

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

import base64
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

# 单条插话附带图片的张数、单张与总量上限（字节）。总量必须远小于 WebSocket 单帧
# 上限（uvicorn 默认 16MB，base64 还会膨胀三分之一）：帧超限时整条连接会被关闭，
# 连回馈都提交不了。页面里有同一组常量（interrupt-manager.js），改动要同步。
INTERRUPT_MAX_IMAGES = 5
INTERRUPT_MAX_IMAGE_BYTES = 5 * 1024 * 1024
INTERRUPT_MAX_TOTAL_IMAGE_BYTES = 8 * 1024 * 1024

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
# 图片文件名：<插话 id>.img<序号>.<扩展名>；第 1 组是它所属插话的 id
_IMAGE_NAME_RE = re.compile(r"^(\d{13}-[0-9a-f]{8})\.img\d{1,2}\.(?:png|jpg|gif|webp)$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
# Cursor hook 的 workspace_roots 在 Windows 上形如 /D:/01_code/proj
_URL_STYLE_DRIVE_RE = re.compile(r"^/[A-Za-z]:(?=/|$)")


class InterruptRejected(ValueError):
    """插话被拒绝；reason 是原因码

    empty / too_long / too_many：文字与排队条数；
    bad_image / too_many_images / image_too_large：附带的图片不合格。
    """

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


def _detect_image_ext(data: bytes) -> str | None:
    """按文件头识别图片类型，返回扩展名；不信任页面传来的文件名和 MIME"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _decode_images(images: object) -> list[tuple[bytes, str]]:
    """校验并解码页面传来的图片，返回 [(原始字节, 扩展名)]

    外部输入：类型、大小、内容都不可信。任何一张不合格整条插话都拒绝，
    不做「挑能用的收下」，免得用户以为 AI 看到了、其实没有。
    """
    if not images:
        return []
    if not isinstance(images, list):
        raise InterruptRejected("bad_image")
    if len(images) > INTERRUPT_MAX_IMAGES:
        raise InterruptRejected("too_many_images")

    decoded: list[tuple[bytes, str]] = []
    total = 0
    for image in images:
        data = image.get("data") if isinstance(image, dict) else None
        if not isinstance(data, str) or not data:
            raise InterruptRejected("bad_image")
        # 容忍 data URL 前缀（data:image/png;base64,xxxx）
        if data.startswith("data:"):
            data = data.partition(",")[2]
        # 先按长度粗筛，免得为一份明显超限的数据白白解码
        if len(data) > INTERRUPT_MAX_IMAGE_BYTES * 4 // 3 + 4:
            raise InterruptRejected("image_too_large")
        try:
            raw = base64.b64decode(data, validate=True)
        except ValueError:
            raise InterruptRejected("bad_image") from None
        if not raw:
            raise InterruptRejected("bad_image")
        total += len(raw)
        if (
            len(raw) > INTERRUPT_MAX_IMAGE_BYTES
            or total > INTERRUPT_MAX_TOTAL_IMAGE_BYTES
        ):
            raise InterruptRejected("image_too_large")
        ext = _detect_image_ext(raw)
        if ext is None:
            raise InterruptRejected("bad_image")
        decoded.append((raw, ext))
    return decoded


def _remove_images(directory: Path, item_id: str) -> None:
    """删除一条插话的全部图片文件；已经不在、被占用都忽略"""
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        match = _IMAGE_NAME_RE.match(name)
        if match and match.group(1) == item_id:
            try:
                (directory / name).unlink()
            except OSError:
                pass


def _write_images(
    directory: Path, item_id: str, decoded: list[tuple[bytes, str]]
) -> list[dict[str, Any]]:
    """把图片写成 <id>.img<序号>.<扩展名>，返回要记进插话记录的信息

    任何一张写失败就把已经写好的删掉再抛出，不留下没有记录的孤儿文件。
    文件只有本用户可读写（POSIX；Windows 上继承用户目录的权限）。
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    saved: list[dict[str, Any]] = []
    try:
        for index, (raw, ext) in enumerate(decoded, 1):
            name = f"{item_id}.img{index}.{ext}"
            fd = os.open(str(directory / name), flags, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
            saved.append({"file": name, "size": len(raw)})
    except Exception:
        _remove_images(directory, item_id)
        raise
    return saved


def _image_files(item_id: str, raw: object) -> list[str]:
    """从插话记录里取出它的图片文件名

    记录是磁盘上的文件，内容不可全信：文件名必须形如 <本条 id>.img<序号>.<扩展名>，
    其余一律丢弃，不能让记录指向收件箱以外的任何文件。
    """
    if not isinstance(raw, list):
        return []
    files: list[str] = []
    for entry in raw:
        name = entry.get("file") if isinstance(entry, dict) else None
        if isinstance(name, str):
            match = _IMAGE_NAME_RE.match(name)
            if match and match.group(1) == item_id:
                files.append(name)
    return files[:INTERRUPT_MAX_IMAGES]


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
    # 图片按 id 里的时间戳算年龄，与终态记录同龄清理；不看记录还在不在，写入中途
    # 失败、进程被杀留下的孤儿图片也就一并清掉了。待送达的插话最久只活
    # INTERRUPT_TTL_SECONDS，远短于这里的保留期，不会误删还没送达的图片
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        match = _IMAGE_NAME_RE.match(name)
        if match and _is_expired(
            match.group(1), now, FINISHED_KEEP_SECONDS + INTERRUPT_TTL_SECONDS
        ):
            try:
                (directory / name).unlink()
            except OSError:
                pass


def post_interrupt(
    project_directory: str,
    text: str,
    session_id: str = "",
    images: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """把一条插话放进收件箱

    Args:
        images: 附带的图片，每项含 base64 的 data（与回馈的图片同格式）。
            文字与图片至少要有一样；只发图片也行

    Returns:
        新插话的信息：id、text、created_at（Unix 秒）、image_count

    Raises:
        InterruptRejected: 内容为空、过长，待送达的插话已经太多，或图片不合格
    """
    # 文字来自页面的 JSON，类型不可信：不是字符串一律按空处理
    text = text.strip() if isinstance(text, str) else ""
    decoded = _decode_images(images)
    if not text and not decoded:
        raise InterruptRejected("empty")
    if len(text) > INTERRUPT_MAX_CHARS:
        raise InterruptRejected("too_long")

    directory = project_inbox_dir(project_directory)
    directory.mkdir(parents=True, exist_ok=True)
    _expire_stale(directory)
    if len(_list_ids(directory, STATUS_PENDING)) >= INTERRUPT_MAX_PENDING:
        raise InterruptRejected("too_many")

    item_id = _new_id()
    # 图片先于记录落盘：记录一出现 hook 就可能取走它，那时图片必须已经就位
    image_files = _write_images(directory, item_id, decoded)
    payload = {
        "version": 1,
        "id": item_id,
        "text": text,
        "images": image_files,
        "created_at": time.time(),
        "session_id": session_id,
        "source": "mcp-feedback-page",
    }
    # 先写临时文件再 rename：hook 只认 <id>.json，永远读不到写了一半的内容。
    # 文件只有本用户可读写（POSIX；Windows 上继承用户目录的权限）
    final = _item_path(directory, item_id, STATUS_PENDING)
    tmp = directory / f"{item_id}.tmp"
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, final)
    except Exception:
        # 记录没写成，已落盘的图片没有人会再引用它
        _remove_images(directory, item_id)
        raise
    debug_log(
        f"插话已放入收件箱: {item_id}（{len(text)} 字，{len(image_files)} 张图片）"
    )
    return {
        "id": item_id,
        "text": text,
        "created_at": payload["created_at"],
        "image_count": len(image_files),
    }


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
        # 撤销就是不想让 AI 看到，图片没有必要再留
        _remove_images(directory, item_id)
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
        按时间先后排列的插话：id、text、created_at、images（图片文件名，
        用 load_images 读出内容）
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
            # 只留文件还在的图片：补发文字里写的张数要与实际附上的一致
            images = [
                name
                for name in _image_files(item_id, data.get("images"))
                if (directory / name).is_file()
            ]
            # 与 hook 一致：没写文字、图片也都不在了，就没有东西可补发
            if data["text"].strip() or images:
                claimed.append(
                    {
                        "id": item_id,
                        "text": data["text"],
                        "created_at": data.get("created_at", 0),
                        "images": images,
                    }
                )
    return claimed


def load_images(
    project_directory: str, items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """读出补发的插话所带的图片，格式同回馈的图片：name / data（bytes）/ size

    按插话先后、图片序号排列。文件已被清理或读不出来的跳过，不影响文字补发。
    """
    directory = project_inbox_dir(project_directory)
    loaded: list[dict[str, Any]] = []
    for item in items:
        # 文件名在 claim_pending 里已按「属于这条插话」校验过
        for name in item.get("images") or []:
            try:
                data = (directory / name).read_bytes()
            except OSError:
                continue
            loaded.append({"name": name, "data": data, "size": len(data)})
    return loaded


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


def _fallback_item_text(item: dict[str, Any]) -> str:
    """一条补发插话的文字；带图片时说明图片在哪（补发是随回馈直接附上，不给路径）"""
    text = str(item.get("text") or "").strip()
    count = len(item.get("images") or [])
    if not count:
        return text
    if text:
        return f"{text}\n（附带 {count} 张图片，已附在本次回馈的图片末尾）"
    return f"（用户没有写文字，只发来 {count} 张图片，已附在本次回馈的图片末尾）"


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
        lines.append(_fallback_item_text(items[0]))
    else:
        lines.extend(
            f"{i}. {_fallback_item_text(item)}" for i, item in enumerate(items, 1)
        )
    lines.append(
        "注意：这不是对你本次 interactive_feedback 摘要的回复。请先按上述纠正调整做法；"
        "处理完之后如果仍需要用户确认，请再次调用 interactive_feedback。"
    )
    return "\n".join(lines)
