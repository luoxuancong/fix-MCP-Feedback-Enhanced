#!/usr/bin/env python3
"""
Cursor 断线统计
===============

只读统计 Cursor 日志里的网络断线情况，用于调整网络设置（代理节点、IPv6、
TUN stack 等）之后对比前后效果。不会修改任何文件。

统计内容：
  - Agent 断线：Cursor Agent Host 日志里「Stream ended without turnEnded」的
    次数和时间点。每次断线 Cursor 会自动重试，重试使用新的 requestId，会额外扣 1 次额度
  - 新一轮对话：Agent Host 日志里「Selected Agent Host turn runtime」，你发消息、
    或上一轮被终止后重开时记一条，每条也扣 1 次额度。它和断线重试合计，就是
    Dashboard 里 Usage 的条数（2026-12-07 实测 15 条 = 2 次新一轮 + 13 次断线重试）
    例外：新一轮开始 5 秒内就被服务端拒绝（invalid_argument、not_found 等非网络错误）
    的不扣额度，会单独列出、不计入预计扣费（2026-12-08 实测 3 次，Usage 里都没有记录）
  - 握手失败：普通请求「Connect error in unary AI connect」的次数和原因，
    例如「TLS 握手前 socket 被断开」
  - 断线阶段：结合 MCP 调用事件日志（call-events.log），判断断线发生在
    「等待你回复」还是「agent 工作」期间

使用方式：
  python scripts/cursor_drop_report.py                    # 统计今天
  python scripts/cursor_drop_report.py --compare 17:30    # 以 17:30 为界对比前后
  python scripts/cursor_drop_report.py --since 17:30      # 只统计 17:30 之后
  python scripts/cursor_drop_report.py --date 2026-12-06  # 统计指定日期

说明：
  - 时间一律为本机时间
  - Agent 断线按「独立中断」折合扣费：同一分钟内的连续重试只计 1 次。2026-12-07
    与 Dashboard 的 Usage 记录逐条核对过，独立中断次数和扣费条数一一对应
  - 有效观察时长按日志活跃度估算（5 分钟内有任何日志即视为 Cursor 在运行），
    已排除 Cursor 没开的时间，所以不同时段的速率可以直接比较
  - Agent 断线的速率按「Agent 会话时长」算：从第一次 MCP 调用起、Cursor 开着的时间。
    Agent 断线只会发生在和 agent 对话期间，Cursor 开着但没在对话的时间不该算进分母；
    没有 MCP 记录时退回按有效观察时长算
  - 阶段判断依赖 call-events.log 里的固定文案「调用开始：新会话」和
    「调用结束：收到用户回馈」，MCP 修改这两句文案后，阶段会显示为「未知」
"""

import argparse
import os
import re
import sys
import unicodedata
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from itertools import pairwise
from pathlib import Path


TS_FORMAT = "%Y-%m-%d %H:%M:%S"
TS_LENGTH = len("2026-12-07 09:44:29")
SESSION_DATE_LENGTH = len("20261207")  # 会话目录名以 Cursor 启动日期开头
BUCKET_MINUTES = 5  # 估算 Cursor 运行时间用的时间桶
MIN_RELIABLE_HOURS = 1.0  # 观察时长低于它时，对比结果只能参考
MAX_REASON_LENGTH = 88  # 报告里原因文字的最大长度
MAX_DETAIL_ROWS = 40  # 断线明细最多显示的行数
BAR_MAX = 40  # 按小时分布图的最长柱
SECONDS_PER_HOUR = 3600
SECONDS_PER_MINUTE = 60
REJECT_WITHIN_SECONDS = 5  # 新一轮开始后这么快就报非网络错误，视为请求被服务端拒绝

STREAM_DROP_MARK = "Stream ended without turnEnded"
TURN_START_MARK = "Selected Agent Host turn runtime"  # 每开始一轮新对话记一条，重试不记
UNARY_ERROR_MARK = "Connect error in unary AI connect"
TLS_BEFORE_HANDSHAKE = "before secure TLS connection was established"
CAUGHT_ERROR_RE = re.compile(r'"caughtError":"([^"]*)"')
ERROR_MESSAGE_RE = re.compile(r'"error\.message":"([^"]*)"')
DECISION_RE = re.compile(r"AGENT_ERROR_DIAGNOSTICS\].*?decision=(\w+)")
MCP_INSTANCE_RE = re.compile(r"^\S+ \S+ \[(\d+/[^\]]+)\]")
NETWORK_HINTS = (
    "websocket connection closed",
    "econnreset",
    "socket",
    "tls",
    "network",
    "timeout",
    "timed out",
    "aborted",
)

MCP_WAIT_MARK = "调用开始：新会话"  # agent 调用 interactive_feedback，开始等用户
MCP_WORK_MARK = "调用结束：收到用户回馈"  # 用户已回复，agent 开始工作
PHASE_TEXT = {"wait": "等待你回复", "work": "agent 工作", None: "未知"}
# 新一轮对话开始时所处的阶段，用来判断这一轮是怎么开始的
TURN_PHASE_HINT = {
    "work": "agent 工作中（异常：上一轮可能没调用反馈工具就结束了）",
    "wait": "等你回复时（你发了新消息，或手动打断后重开）",
    None: "没有 MCP 记录（多半是会话起点）",
}

AGENT_LOG_PATTERN = "anysphere.cursor-agent-host/Cursor Agent Host*.log"
STRUCTURED_LOG_PATTERN = "anysphere.cursor-always-local/Cursor Structured Logs*.log"


@dataclass
class LogData:
    """从日志里收集到的全部数据"""

    drops: list[tuple[datetime, str, str]]  # (时间, 原因, 窗口)
    turns: list[tuple[datetime, str]]  # 新一轮对话 (时间, 窗口)
    decisions: Counter[str]  # 重试决策分布
    failures: list[tuple[datetime, str]]  # (时间, 原因)
    buckets: list[datetime]  # 有日志活动的 5 分钟桶起点
    mcp_instance: str | None
    mcp_candidates: Counter[str]  # 统计区间内各 MCP 实例的事件数
    phases: list[tuple[datetime, str]]  # (时间, wait/work)
    rejected: list[tuple[datetime, str, str]]  # 被服务端拒绝的新一轮 (时间, 原因, 窗口)


# ===== 日志读取 =====
def default_logs_dir() -> Path:
    """Cursor 日志目录"""
    if os.name == "nt":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / "Cursor" / "logs"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Cursor" / "logs"
    return Path.home() / ".config" / "Cursor" / "logs"


def has_timestamp(line: str) -> bool:
    """行首是否像 "2026-12-07 09:44:29"（堆栈等续行没有时间戳）"""
    return len(line) >= TS_LENGTH and line[4] == "-" and line[10] == " "


def parse_line_time(line: str) -> datetime | None:
    """解析行首时间戳（本机时间），不是日志行时返回 None"""
    if not has_timestamp(line):
        return None
    try:
        return datetime.strptime(line[:TS_LENGTH], TS_FORMAT)
    except ValueError:
        return None


def read_lines(path: Path) -> Iterator[str]:
    """逐行读取日志；读不了只警告，不中断统计"""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            yield from f
    except OSError as e:
        print(f"  警告：读取 {path} 失败：{e}", file=sys.stderr)


def iter_log_files(logs_dir: Path, day: datetime, pattern: str) -> list[Path]:
    """某天相关的日志文件

    会话目录以 Cursor 启动时间命名，所以统计日和前一天启动的会话都要看；
    最后修改早于统计日零点的文件不可能有当天记录，直接跳过。
    """
    prefixes = {
        day.strftime("%Y%m%d"),
        (day - timedelta(days=1)).strftime("%Y%m%d"),
    }
    files: list[Path] = []
    for session in sorted(logs_dir.iterdir()):
        if not session.is_dir() or session.name[:SESSION_DATE_LENGTH] not in prefixes:
            continue
        for path in session.glob(f"window*/exthost/{pattern}"):
            try:
                if datetime.fromtimestamp(path.stat().st_mtime) >= day:
                    files.append(path)
            except OSError:
                continue
    return files


def window_label(path: Path) -> str:
    """日志所属的 会话/窗口；路径形如 <会话>/<窗口>/exthost/<扩展>/<文件>"""
    return f"{path.parents[3].name}/{path.parents[2].name}"


# ===== 数据收集 =====
def collect_agent_events(
    files: list[Path], start: datetime, end: datetime
) -> tuple[list[tuple[datetime, str, str]], list[tuple[datetime, str]], Counter[str]]:
    """从 Agent Host 日志收集断线记录、新一轮对话的开始时间和重试决策分布"""
    drops: list[tuple[datetime, str, str]] = []
    turns: list[tuple[datetime, str]] = []
    decisions: Counter[str] = Counter()
    for path in files:
        label = window_label(path)
        for line in read_lines(path):
            is_drop = STREAM_DROP_MARK in line
            is_turn = TURN_START_MARK in line
            if not (is_drop or is_turn or "AGENT_ERROR_DIAGNOSTICS" in line):
                continue
            at = parse_line_time(line)
            if at is None or not start <= at < end:
                continue
            if is_turn:
                turns.append((at, label))
            elif is_drop:
                match = CAUGHT_ERROR_RE.search(line)
                drops.append((at, match.group(1) if match else "未知原因", label))
            else:
                match = DECISION_RE.search(line)
                decisions[match.group(1) if match else "未知"] += 1
    drops.sort()
    turns.sort()
    return drops, turns, decisions


def bucket_starts(buckets: set[tuple[str, int]]) -> list[datetime]:
    """把 (小时文本, 桶序号) 还原为桶的起始时间"""
    starts: list[datetime] = []
    for hour_text, index in buckets:
        try:
            hour = datetime.strptime(f"{hour_text}:00:00", TS_FORMAT)
        except ValueError:
            continue
        starts.append(hour + timedelta(minutes=index * BUCKET_MINUTES))
    return sorted(starts)


def scan_structured_logs(
    files: list[Path], start: datetime, end: datetime
) -> tuple[list[tuple[datetime, str]], list[datetime]]:
    """单次遍历 Structured 日志：收集握手失败记录，并按时间桶估算 Cursor 运行时间

    后台轮询每分钟都会写日志，所以 5 分钟内有任何日志就视为 Cursor 在运行。
    """
    failures: list[tuple[datetime, str]] = []
    buckets: set[tuple[str, int]] = set()
    for path in files:
        for line in read_lines(path):
            if not has_timestamp(line):
                continue
            try:
                # 用字符串切片归桶，避免对每一行都做完整的时间解析
                buckets.add((line[:13], int(line[14:16]) // BUCKET_MINUTES))
            except ValueError:
                continue
            if UNARY_ERROR_MARK not in line:
                continue
            at = parse_line_time(line)
            if at is not None and start <= at < end:
                match = ERROR_MESSAGE_RE.search(line)
                failures.append((at, match.group(1) if match else "未知原因"))
    failures.sort()
    return failures, bucket_starts(buckets)


def load_phase_events(
    mcp_log: Path, project: str | None, since: datetime, end: datetime
) -> tuple[str | None, Counter[str], list[tuple[datetime, str]]]:
    """读取 MCP 调用事件日志，返回 (实例标识, 各实例事件数, 阶段事件列表)

    wait 表示 agent 开始等用户回复，work 表示用户已回复、agent 开始工作。
    多个 Cursor 窗口各有一个 MCP 实例、共用同一份日志，所以要先选定实例：
    优先按 --project 匹配，否则取 [since, end) 内事件最多的实例。日志里留有
    历史记录，只看这个区间内的事件，否则会选中很久以前才活跃的实例。
    """
    lines: list[str] = []
    for path in (mcp_log.with_name(mcp_log.name + ".1"), mcp_log):
        if path.exists():
            lines.extend(read_lines(path))

    parsed: list[tuple[datetime, str, str]] = []
    for line in lines:
        at = parse_line_time(line)
        match = MCP_INSTANCE_RE.match(line)
        if at is not None and match and since <= at < end:
            parsed.append((at, match.group(1), line))
    if not parsed:
        return None, Counter(), []

    counts = Counter(instance for _, instance, _ in parsed)
    chosen = next(
        (i for i in counts if project and i.endswith(f"/{project}")),
        counts.most_common(1)[0][0],
    )
    events: list[tuple[datetime, str]] = []
    for at, instance, line in parsed:
        if instance != chosen:
            continue
        if MCP_WAIT_MARK in line:
            events.append((at, "wait"))
        elif MCP_WORK_MARK in line:
            events.append((at, "work"))
    events.sort()
    return chosen, counts, events


# ===== 计算 =====
def active_hours(buckets: list[datetime], start: datetime, end: datetime) -> float:
    """区间内 Cursor 的有效运行小时数；没有可用日志时退回按区间长度计算"""
    if not buckets:
        return (end - start).total_seconds() / SECONDS_PER_HOUR
    width = timedelta(minutes=BUCKET_MINUTES)
    total = 0.0
    for bucket in buckets:
        overlap = (min(end, bucket + width) - max(start, bucket)).total_seconds()
        total += max(overlap, 0.0)
    return total / SECONDS_PER_HOUR


def agent_session_hours(data: LogData, start: datetime, end: datetime) -> float:
    """区间内 Agent 会话的暴露时长：从第一次 MCP 调用起、Cursor 开着的时间

    Agent 断线只会发生在和 agent 对话期间，Cursor 开着但没在对话的时间不该算进
    断线速率的分母。没有 MCP 记录时退回 Cursor 的有效运行时长。
    """
    if not data.phases:
        return active_hours(data.buckets, start, end)
    begin = max(start, data.phases[0][0])
    if begin >= end:
        return 0.0
    return active_hours(data.buckets, begin, end)


def phase_at(phases: list[tuple[datetime, str]], at: datetime) -> str | None:
    """某时刻所处阶段：wait / work；还没有任何 MCP 事件时返回 None"""
    phase = None
    for moment, name in phases:
        if moment > at:
            break
        phase = name
    return phase


def phase_minutes(
    phases: list[tuple[datetime, str]], start: datetime, end: datetime
) -> dict[str, float]:
    """区间内 agent 等待你回复 / 工作各占多少分钟"""
    totals = {"wait": 0.0, "work": 0.0}
    for index, (moment, name) in enumerate(phases):
        phase_end = phases[index + 1][0] if index + 1 < len(phases) else end
        overlap = (min(end, phase_end) - max(start, moment)).total_seconds()
        if overlap > 0:
            totals[name] += overlap / SECONDS_PER_MINUTE
    return totals


def interruption_starts(times: list[datetime]) -> list[datetime]:
    """合并连续重试，返回每次中断的起点

    同一次中断里 Cursor 可能连续重试几次（间隔不到 1 分钟），但只扣 1 次额度。
    """
    starts: list[datetime] = []
    previous: datetime | None = None
    for at in sorted(times):
        if previous is None or (at - previous).total_seconds() >= SECONDS_PER_MINUTE:
            starts.append(at)
        previous = at
    return starts


def is_network_reason(reason: str) -> bool:
    lowered = reason.lower()
    return any(hint in lowered for hint in NETWORK_HINTS)


def split_rejected_turns(
    drops: list[tuple[datetime, str, str]], turns: list[tuple[datetime, str]]
) -> tuple[
    list[tuple[datetime, str, str]],
    list[tuple[datetime, str]],
    list[tuple[datetime, str, str]],
]:
    """把「新一轮刚开始就被服务端拒绝」的记录从断线和新一轮里拆出来

    新一轮开始后 REJECT_WITHIN_SECONDS 秒内、同一窗口出现非网络类错误（如
    invalid_argument、not_found），说明请求没被受理。2026-12-08 实测这类新一轮
    和它的报错都不扣额度，所以不计入预计扣费。

    返回 (剩余的断线, 剩余的新一轮, 被拒绝的新一轮 (时间, 原因, 窗口))。
    """
    window = timedelta(seconds=REJECT_WITHIN_SECONDS)
    rejected_indexes: set[int] = set()
    kept_turns: list[tuple[datetime, str]] = []
    rejected: list[tuple[datetime, str, str]] = []
    for started, label in turns:
        hits = [
            index
            for index, (at, reason, drop_label) in enumerate(drops)
            if drop_label == label
            and timedelta(0) <= at - started <= window
            and not is_network_reason(reason)
        ]
        if hits:
            rejected_indexes.update(hits)
            rejected.append((started, drops[hits[0]][1], label))
        else:
            kept_turns.append((started, label))
    kept_drops = [
        drop for index, drop in enumerate(drops) if index not in rejected_indexes
    ]
    return kept_drops, kept_turns, rejected


# ===== 输出 =====
def shorten(text: str) -> str:
    if len(text) <= MAX_REASON_LENGTH:
        return text
    return text[: MAX_REASON_LENGTH - 1] + "…"


def display_width(text: str) -> int:
    """终端显示宽度：中文等全角字符占 2 列"""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))


def format_rate(count: int, hours: float) -> str:
    if hours <= 0:
        return f"{count} 次"
    return f"{count} 次（{count / hours:.1f} 次/小时）"


def print_agent_drops(data: LogData, hours: float) -> None:
    drops = data.drops
    print("\n[Agent 断线]（Cursor 自动重试；实测每次独立中断扣 1 次额度）")
    if not drops:
        print("  没有断线记录")
        return
    network = sum(1 for _, reason, _ in drops if is_network_reason(reason))
    starts = interruption_starts([at for at, _, _ in drops])
    print(
        f"  合计 {len(drops)} 条记录；"
        f"网络类 {network} 条，其他 {len(drops) - network} 条"
    )
    print(
        f"  折合扣费 {format_rate(len(starts), hours)}；"
        "速率按 Agent 会话时长算，同一分钟内的连续重试只计 1 次"
    )
    if data.decisions:
        decisions = "，".join(f"{k}={v}" for k, v in data.decisions.most_common())
        note = "（THROW 里含被服务端拒绝的新一轮）" if data.rejected else ""
        print(f"  重试决策: {decisions}{note}")

    gaps = [
        (later - earlier).total_seconds() / SECONDS_PER_MINUTE
        for earlier, later in pairwise(starts)
    ]
    if gaps:
        print(
            f"  中断间隔: 平均 {sum(gaps) / len(gaps):.0f} 分钟，"
            f"最短 {min(gaps):.0f}，最长 {max(gaps):.0f}"
        )

    print("  明细（时间 / 窗口 / 阶段 / 原因）:")
    for at, reason, label in drops[:MAX_DETAIL_ROWS]:
        phase = pad(PHASE_TEXT[phase_at(data.phases, at)], 10)
        print(f"    {at:%H:%M:%S}  {label}  {phase}  {shorten(reason)}")
    if len(drops) > MAX_DETAIL_ROWS:
        print(f"    …… 其余 {len(drops) - MAX_DETAIL_ROWS} 条省略")


def print_turns(data: LogData, hours: float) -> None:
    print("\n[新一轮对话]（你发消息，或上一轮被终止后重开；每次扣 1 次额度）")
    if data.turns:
        print(f"  合计 {format_rate(len(data.turns), hours)}")
        print("  明细（时间 / 窗口 / 开始时所处阶段）:")
        for at, label in data.turns[:MAX_DETAIL_ROWS]:
            print(
                f"    {at:%H:%M:%S}  {label}  {TURN_PHASE_HINT[phase_at(data.phases, at)]}"
            )
        if len(data.turns) > MAX_DETAIL_ROWS:
            print(f"    …… 其余 {len(data.turns) - MAX_DETAIL_ROWS} 条省略")
    else:
        print("  没有记录")

    # 新一轮对话 + 断线重试，就是 Dashboard 里 Usage 的条数
    retries = len(interruption_starts([at for at, _, _ in data.drops]))
    print(
        f"  预计扣费合计 {len(data.turns) + retries} 次"
        f"（新一轮对话 {len(data.turns)} + 断线重试 {retries}），可和 Usage 条数核对"
    )


def print_rejected(data: LogData) -> None:
    if not data.rejected:
        return
    print(
        f"\n[被服务端拒绝的新一轮]（新一轮开始 {REJECT_WITHIN_SECONDS} 秒内就报"
        "非网络错误，请求没被受理；实测不扣费，已从预计扣费里剔除）"
    )
    print(f"  合计 {len(data.rejected)} 次")
    print("  明细（时间 / 窗口 / 原因）:")
    for at, reason, label in data.rejected[:MAX_DETAIL_ROWS]:
        print(f"    {at:%H:%M:%S}  {label}  {shorten(reason)}")
    if len(data.rejected) > MAX_DETAIL_ROWS:
        print(f"    …… 其余 {len(data.rejected) - MAX_DETAIL_ROWS} 条省略")


def print_hourly(failures: list[tuple[datetime, str]]) -> None:
    per_hour = Counter(at.hour for at, _ in failures)
    print("  按小时分布:")
    for hour in sorted(per_hour):
        count = per_hour[hour]
        bar = "#" * min(count, BAR_MAX) + ("+" if count > BAR_MAX else "")
        print(f"    {hour:02d}点 {count:>4}  {bar}")


def print_failures(data: LogData, hours: float) -> None:
    failures = data.failures
    print("\n[普通请求握手失败]（Connect error in unary AI connect）")
    if not failures:
        print("  没有失败记录")
        return
    tls = sum(1 for _, reason in failures if TLS_BEFORE_HANDSHAKE in reason)
    print(f"  合计 {format_rate(len(failures), hours)}；其中 TLS 握手前被断开 {tls} 次")
    print("  原因分布:")
    reasons = Counter(shorten(reason) for _, reason in failures)
    for reason, count in reasons.most_common(5):
        print(f"    {count:>4} 次  {reason}")
    print_hourly(failures)


def print_phase_summary(data: LogData, start: datetime, end: datetime) -> None:
    if not data.phases:
        return
    totals = phase_minutes(data.phases, start, end)
    span = totals["wait"] + totals["work"]
    if span <= 0:
        return
    print(f"\n[阶段]（按 MCP 实例 {data.mcp_instance} 的调用事件推断）")
    if len(data.mcp_candidates) > 1:
        candidates = "，".join(
            f"{name}（{count} 条事件）"
            for name, count in data.mcp_candidates.most_common()
        )
        print(f"  统计区间内有多个 MCP 实例：{candidates}；如选错，用 --project 指定")
    print(
        f"  agent 等待你回复 {totals['wait']:.0f} 分钟（{totals['wait'] / span:.0%}），"
        f"agent 工作 {totals['work']:.0f} 分钟（{totals['work'] / span:.0%}）"
    )
    counts = Counter(phase_at(data.phases, at) for at, _, _ in data.drops)
    print(
        f"  Agent 断线落在: 等待期 {counts['wait']} 次，"
        f"工作期 {counts['work']} 次，未知 {counts[None]} 次"
    )
    print("  提示：断线占比明显高于时间占比的阶段，才说明断线和该阶段有关")
    print("  （阶段按上面这个 MCP 实例推断，其他窗口的断线仅供参考）")


def print_compare(
    data: LogData, start: datetime, compare: datetime, end: datetime
) -> None:
    periods = (("改动前", start, compare), ("改动后", compare, end))
    headers: list[str] = []
    columns: list[list[str]] = []
    short_cursor: list[str] = []  # 有效观察时长不足的时段
    short_agent: list[str] = []  # Agent 会话时长不足的时段
    for name, begin, finish in periods:
        hours = active_hours(data.buckets, begin, finish)
        session = agent_session_hours(data, begin, finish)
        drops = len(
            interruption_starts([at for at, _, _ in data.drops if begin <= at < finish])
        )
        turns = sum(1 for at, _ in data.turns if begin <= at < finish)
        failed = [r for at, r in data.failures if begin <= at < finish]
        tls = sum(1 for reason in failed if TLS_BEFORE_HANDSHAKE in reason)
        headers.append(f"{name} {begin:%H:%M}~{finish:%H:%M}")
        columns.append(
            [
                f"{hours:.1f} 小时",
                f"{session:.1f} 小时",
                format_rate(drops, session),
                format_rate(turns, hours),
                format_rate(len(failed), hours),
                format_rate(tls, hours),
            ]
        )
        if hours < MIN_RELIABLE_HOURS:
            short_cursor.append(name)
        if session < MIN_RELIABLE_HOURS:
            short_agent.append(name)

    labels = [
        "有效观察时长",
        "Agent 会话时长",
        "Agent 断线（折合扣费）",
        "新一轮对话（扣费）",
        "握手失败（全部原因）",
        "  其中握手前被断开",
    ]
    label_width, column_width = 24, 30
    print(f"\n== 改动前后对比（分界 {compare:%H:%M:%S}）==")
    print(pad("", label_width) + "".join(pad(h, column_width) for h in headers))
    for index, label in enumerate(labels):
        cells = "".join(pad(column[index], column_width) for column in columns)
        print(pad(label, label_width) + cells)
    for label, short in (
        ("有效观察时长", short_cursor),
        ("Agent 会话时长", short_agent),
    ):
        if short:
            names = "、".join(short)
            print(
                f"  提示：{names}的「{label}」不足 {MIN_RELIABLE_HOURS:.0f} 小时，"
                "相关速率仅供参考"
            )


# ===== 入口 =====
def parse_clock(day: datetime, text: str) -> datetime:
    """把 HH:MM 或 HH:MM:SS 解析为统计日当天的时间点"""
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.combine(day.date(), datetime.strptime(text, fmt).time())
        except ValueError:
            continue
    raise SystemExit(f"时间格式不对：{text}（应为 HH:MM 或 HH:MM:SS）")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Cursor 断线统计（只读）")
    parser.add_argument("--date", help="统计日期 YYYY-MM-DD，默认今天")
    parser.add_argument("--since", metavar="HH:MM", help="只统计该时间之后")
    parser.add_argument("--until", metavar="HH:MM", help="只统计该时间之前")
    parser.add_argument(
        "--compare", metavar="HH:MM", help="以该时间为界，对比改动前后的速率"
    )
    parser.add_argument(
        "--project",
        help="MCP 实例的项目目录名（用于判断断线阶段），默认取统计区间内事件最多的实例",
    )
    parser.add_argument(
        "--logs-dir", type=Path, default=default_logs_dir(), help="Cursor 日志目录"
    )
    parser.add_argument(
        "--mcp-log",
        type=Path,
        default=Path.home()
        / ".cache"
        / "interactive-feedback-mcp-web"
        / "call-events.log",
        help="MCP 调用事件日志",
    )
    return parser.parse_args()


def resolve_range(
    args: argparse.Namespace,
) -> tuple[datetime, datetime, datetime, datetime | None]:
    """返回 (统计日零点, 起点, 终点, 对比分界)"""
    now = datetime.now()
    if args.date:
        try:
            day = datetime.strptime(args.date, "%Y-%m-%d")
        except ValueError:
            raise SystemExit(f"日期格式不对：{args.date}（应为 YYYY-MM-DD）") from None
    else:
        day = datetime.combine(now.date(), time.min)

    start = parse_clock(day, args.since) if args.since else day
    end = parse_clock(day, args.until) if args.until else day + timedelta(days=1)
    end = min(end, now)
    if start >= end:
        raise SystemExit("统计区间为空：起点不早于终点（或日期在未来）")

    compare = parse_clock(day, args.compare) if args.compare else None
    if compare is not None and not start < compare < end:
        raise SystemExit("--compare 的分界时间必须落在统计区间内")
    return day, start, end, compare


def main() -> None:
    # 输出被重定向时，Windows 默认用 GBK 编码，统一改成 UTF-8
    if not sys.stdout.isatty() and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    args = parse_args()
    day, start, end, compare = resolve_range(args)
    if not args.logs_dir.is_dir():
        raise SystemExit(f"找不到 Cursor 日志目录：{args.logs_dir}")

    agent_files = iter_log_files(args.logs_dir, day, AGENT_LOG_PATTERN)
    structured_files = iter_log_files(args.logs_dir, day, STRUCTURED_LOG_PATTERN)
    drops, turns, decisions = collect_agent_events(agent_files, start, end)
    # 新一轮刚开始就被服务端拒绝的不扣额度，从断线和新一轮里单独拆出来
    drops, turns, rejected = split_rejected_turns(drops, turns)
    failures, buckets = scan_structured_logs(structured_files, start, end)
    # 阶段事件从统计日零点开始取，这样 --since 的起点也能知道所处阶段
    instance, candidates, phases = load_phase_events(
        args.mcp_log, args.project, day, end
    )
    data = LogData(
        drops,
        turns,
        decisions,
        failures,
        buckets,
        instance,
        candidates,
        phases,
        rejected,
    )

    hours = active_hours(buckets, start, end)
    session = agent_session_hours(data, start, end)
    # 统计整天时结束点是次日零点，带上日期，避免显示成 00:00:00 被误解
    end_format = "%Y-%m-%d %H:%M:%S" if end.date() != start.date() else "%H:%M:%S"
    print(f"Cursor 断线统计  {start:%Y-%m-%d %H:%M:%S} ~ {end.strftime(end_format)}")
    print(
        f"日志目录: {args.logs_dir}"
        f"（Agent Host 日志 {len(agent_files)} 个，Structured 日志 {len(structured_files)} 个）"
    )
    if not agent_files and not structured_files:
        print("没有找到这个时间段的 Cursor 日志（日期不对，或日志已被 Cursor 清理）")
        return
    # 只缺一类日志时，对应统计会是空的，必须明说，否则容易误读成"没有断线"
    for name, files in (("Agent Host", agent_files), ("Structured", structured_files)):
        if not files:
            print(f"警告：没有找到 {name} 日志，对应的统计为空、不可信")
    print(
        f"有效观察时长: {hours:.1f} 小时（按日志活跃度估算，已排除 Cursor 没开的时间）"
    )
    if hours < MIN_RELIABLE_HOURS:
        print(
            f"  提示：观察时长不足 {MIN_RELIABLE_HOURS:.0f} 小时，速率波动大，仅供参考"
        )
    print(
        f"Agent 会话时长: {session:.1f} 小时"
        "（从第一次 MCP 调用起、Cursor 开着的时间，Agent 断线速率按它计算）"
    )
    if session < MIN_RELIABLE_HOURS:
        print(
            f"  提示：会话时长不足 {MIN_RELIABLE_HOURS:.0f} 小时，"
            "Agent 断线速率波动大，仅供参考"
        )

    print_agent_drops(data, session)
    print_turns(data, hours)
    print_rejected(data)
    print_failures(data, hours)
    print_phase_summary(data, start, end)
    if compare is not None:
        print_compare(data, start, compare, end)


if __name__ == "__main__":
    main()
