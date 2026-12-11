#!/usr/bin/env python3
"""安装 / 卸载「AI 工作期间插话」的 Cursor hook（项目级）

用户在回馈页面发出的插话，靠 Cursor 的 hook 在 AI 下一次调用工具时送到它面前。
本脚本把 hooks/mcp_interrupt_hook.js 登记到项目的 .cursor/hooks.json::

    python scripts/install_interrupt_hook.py --project D:/code/my-project
    python scripts/install_interrupt_hook.py --project D:/code/my-project --dry-run
    python scripts/install_interrupt_hook.py --project D:/code/my-project --uninstall

约定：

- 只动我们自己的条目（命令里含 mcp_interrupt_hook），hooks.json 里其他 hook 原样保留；
- 重复运行结果一致（幂等）；MCP 项目挪了位置后重新运行即可更新路径；
- 改写已有文件之前先备份成 hooks.json.bak-<时间>，内容没有变化则不备份；
- hooks.json 无法解析时拒绝覆盖，请先手工修复；
- 不设置 failClosed：hook 崩溃或超时时 Cursor 放行，绝不会卡住 AI。

Cursor 保存 hooks.json 后会热加载；没有生效的话请重启 Cursor。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path


HOOK_SCRIPT = Path(__file__).resolve().parent.parent / "hooks" / "mcp_interrupt_hook.js"
# 识别「我们的条目」的标记；必须与 web/utils/interrupt_inbox.py 的 HOOK_MARKER 一致
HOOK_MARKER = "mcp_interrupt_hook"
# hook 只读写几个小文件，正常几十毫秒；超过这个时间说明出了问题，Cursor 会放行
HOOK_TIMEOUT_SECONDS = 5
# Cursor 的事件名 -> hook 脚本的模式参数
EVENTS = {"preToolUse": "pre", "postToolUse": "post"}


class InstallError(Exception):
    """安装 / 卸载无法继续；消息直接显示给用户"""


def hook_command(script: Path, mode: str) -> str:
    """生成登记到 hooks.json 的命令

    Cursor 在 Windows 上用 cmd 还是 PowerShell 执行命令没有文档保证，所以命令要在两者
    下都成立：命令名只用裸 node（带引号的命令名在 PowerShell 里要加 & 才能执行）；
    脚本路径写成正斜杠（node 两种写法都认，也省去 JSON 里的反斜杠转义），含空格等
    特殊字符时加双引号（cmd 与 PowerShell 都把双引号包起来的参数当作一个整体）。
    """
    path = script.as_posix()
    if re.search(r"[\s&()^%!;,'\"`$]", path):
        path = f'"{path}"'
    return f"node {path} {mode}"


def is_ours(entry: object) -> bool:
    return isinstance(entry, dict) and HOOK_MARKER in str(entry.get("command", ""))


def load_config(path: Path) -> dict:
    """读取 hooks.json；不存在时给出空配置，无法解析时拒绝继续（不覆盖用户的配置）"""
    if not path.exists():
        return {"version": 1, "hooks": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise InstallError(
            f"无法解析 {path}（{e}）。为避免覆盖你的配置，已停止；请先手工修复这个文件"
        ) from e
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        raise InstallError(
            f"{path} 的结构不符合预期（顶层和 hooks 都应是对象），已停止"
        )
    data.setdefault("version", 1)
    data.setdefault("hooks", {})
    return data


def apply_install(data: dict, script: Path) -> None:
    """把我们的条目写进配置：先去掉旧的，再追加新的，其他 hook 原样保留"""
    hooks = data["hooks"]
    for event, mode in EVENTS.items():
        entries = hooks.get(event, [])
        if not isinstance(entries, list):
            raise InstallError(f"hooks.{event} 不是数组，已停止")
        kept = [entry for entry in entries if not is_ours(entry)]
        kept.append(
            {
                "command": hook_command(script, mode),
                "timeout": HOOK_TIMEOUT_SECONDS,
            }
        )
        hooks[event] = kept


def apply_uninstall(data: dict) -> bool:
    """从配置里去掉我们的条目；返回是否有改动"""
    hooks = data["hooks"]
    changed = False
    for event in list(hooks):
        entries = hooks[event]
        if not isinstance(entries, list):
            continue
        kept = [entry for entry in entries if not is_ours(entry)]
        if len(kept) == len(entries):
            continue
        changed = True
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    return changed


def render(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def backup_file(path: Path) -> Path:
    """备份成 <文件名>.bak-<时间>；同一秒内再次备份时追加序号，绝不覆盖已有备份"""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.bak-{stamp}")
    n = 1
    while backup.exists():
        backup = path.with_name(f"{path.name}.bak-{stamp}-{n}")
        n += 1
    shutil.copy2(path, backup)
    return backup


def write_config(path: Path, text: str) -> Path | None:
    """原子写入；已有文件且内容有变化时先备份，返回备份路径"""
    backup = None
    if path.exists():
        if path.read_text(encoding="utf-8") == text:
            return None
        backup = backup_file(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return backup


def run(
    project: Path,
    *,
    uninstall: bool = False,
    dry_run: bool = False,
    script: Path = HOOK_SCRIPT,
    check_node: bool = True,
) -> None:
    project = project.expanduser().resolve()
    if not project.is_dir():
        raise InstallError(f"项目目录不存在：{project}")
    config = project / ".cursor" / "hooks.json"
    data = load_config(config)

    if uninstall:
        if not apply_uninstall(data):
            print(f"{config} 里没有插话 hook，无需卸载。")
            return
        # 配置里只剩空壳时直接删文件，不留一个空的 hooks.json
        empty = not data["hooks"] and set(data) <= {"version", "hooks"}
        if dry_run:
            suffix = "（并删除空文件）" if empty else ""
            print(f"[dry-run] 将从 {config} 移除插话 hook{suffix}")
            return
        if empty:
            backup = backup_file(config)
            config.unlink()
        else:
            backup = write_config(config, render(data))
        print(f"已从 {config} 移除插话 hook。")
        if backup:
            print(f"原文件已备份为 {backup}")
        return

    if not script.is_file():
        raise InstallError(f"找不到 hook 脚本：{script}")
    if check_node and shutil.which("node") is None:
        raise InstallError(
            "找不到 node：hook 脚本需要 Node.js（并且要在 PATH 里，Cursor 才能执行）。"
            "没有 node 时 hook 不会生效，插话只能在 AI 下一次调用 interactive_feedback 时补发"
        )
    apply_install(data, script)
    text = render(data)
    if dry_run:
        print(f"[dry-run] 将写入 {config}：\n{text}")
        return
    backup = write_config(config, text)
    print(f"已安装插话 hook：{config}")
    for event, mode in EVENTS.items():
        print(f"  {event:<12} {hook_command(script, mode)}")
    if backup:
        print(f"原文件已备份为 {backup}")
    print("Cursor 保存 hooks.json 后会自动加载；没有生效的话请重启 Cursor。")
    print(
        "说明：hook 只能在 AI 下一次调用工具时送达插话；没有装 hook（或 AI 一直没有"
        "调用工具）时，插话会在 AI 下一次调用 interactive_feedback 时补发。"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="安装 / 卸载 AI 工作期间插话的 Cursor hook（项目级）"
    )
    parser.add_argument("--project", required=True, help="要安装 hook 的项目目录")
    parser.add_argument(
        "--uninstall", action="store_true", help="卸载（只移除我们的条目）"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="只显示将要做什么，不写任何文件"
    )
    args = parser.parse_args(argv)
    try:
        run(Path(args.project), uninstall=args.uninstall, dry_run=args.dry_run)
    except InstallError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    if not sys.stdout.isatty() and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
