#!/usr/bin/env python3
"""插话 hook 安装脚本（scripts/install_interrupt_hook.py）的回归测试

安装脚本要改的是用户项目里的 .cursor/hooks.json，里面可能已经有用户自己的 hook，
所以守住的约定几乎都是「不能伤到别人的配置」：只动我们自己的条目、重复运行结果一致、
解析不了就拒绝覆盖、改写前备份、dry-run 什么都不写；另外生成的命令必须在 Windows 的
cmd 与 PowerShell 下都能真正执行（Cursor 用哪个 shell 没有文档保证）。
"""

import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcp_feedback_enhanced.web.utils import interrupt_inbox as inbox


REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "install_interrupt_hook.py"
HOOK = REPO / "hooks" / "mcp_interrupt_hook.js"

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="需要 node")

OTHER_HOOK = {"command": ".cursor/hooks/format.sh", "matcher": "Write"}


@pytest.fixture(scope="module")
def installer():
    spec = importlib.util.spec_from_file_location("install_interrupt_hook", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "proj"
    path.mkdir()
    return path


def config_path(project: Path) -> Path:
    return project / ".cursor" / "hooks.json"


def read_config(project: Path) -> dict:
    return json.loads(config_path(project).read_text(encoding="utf-8"))


def write_config(project: Path, data) -> str:
    path = config_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = data if isinstance(data, str) else json.dumps(data, indent=2)
    path.write_text(text, encoding="utf-8")
    return text


def backups(project: Path) -> list[Path]:
    return sorted(config_path(project).parent.glob("hooks.json.bak-*"))


def install(installer, project, **kwargs):
    installer.run(project, check_node=False, **kwargs)


class TestInstall:
    def test_creates_config_with_both_events(self, installer, project):
        install(installer, project)

        config = read_config(project)
        assert config["version"] == 1
        assert set(config["hooks"]) == {"preToolUse", "postToolUse"}
        for event, mode in (("preToolUse", "pre"), ("postToolUse", "post")):
            (entry,) = config["hooks"][event]
            assert entry["command"].startswith("node ")
            assert entry["command"].endswith(f" {mode}")
            assert "mcp_interrupt_hook.js" in entry["command"]
            assert entry["timeout"] == installer.HOOK_TIMEOUT_SECONDS
            # 崩溃或超时必须放行：不能设置 failClosed
            assert "failClosed" not in entry

    def test_server_recognises_the_installed_hook(self, installer, project):
        assert inbox.is_hook_installed(str(project)) is False

        install(installer, project)

        assert inbox.is_hook_installed(str(project)) is True

    def test_marker_matches_the_server(self, installer):
        assert installer.HOOK_MARKER == inbox.HOOK_MARKER

    def test_keeps_other_hooks_including_ones_on_the_same_event(
        self, installer, project
    ):
        other_pre = {"command": "./audit.sh", "timeout": 3}
        write_config(
            project,
            {
                "version": 1,
                "hooks": {
                    "afterFileEdit": [OTHER_HOOK],
                    "preToolUse": [other_pre],
                },
                "futureKey": {"keep": True},
            },
        )

        install(installer, project)

        config = read_config(project)
        assert config["hooks"]["afterFileEdit"] == [OTHER_HOOK]
        assert config["hooks"]["preToolUse"][0] == other_pre
        assert len(config["hooks"]["preToolUse"]) == 2
        assert config["futureKey"] == {"keep": True}

    def test_is_idempotent(self, installer, project):
        install(installer, project)
        first = config_path(project).read_text(encoding="utf-8")

        install(installer, project)

        assert config_path(project).read_text(encoding="utf-8") == first
        assert backups(project) == []

    def test_reinstall_replaces_a_stale_path(self, installer, project, tmp_path):
        old = tmp_path / "old-location" / "mcp_interrupt_hook.js"
        old.parent.mkdir()
        old.write_text("", encoding="utf-8")
        install(installer, project, script=old)

        install(installer, project)

        for event in ("preToolUse", "postToolUse"):
            (entry,) = read_config(project)["hooks"][event]
            assert "old-location" not in entry["command"]

    def test_backs_up_an_existing_file_only_when_it_changes(self, installer, project):
        original = write_config(project, {"version": 1, "hooks": {}})

        install(installer, project)

        (backup,) = backups(project)
        assert backup.read_text(encoding="utf-8") == original

    def test_backups_in_the_same_second_never_overwrite_each_other(
        self, installer, project, monkeypatch
    ):
        monkeypatch.setattr(
            installer, "time", SimpleNamespace(strftime=lambda fmt: "20260101-000000")
        )
        first = write_config(project, {"version": 1, "hooks": {}})
        install(installer, project)
        installed = config_path(project).read_text(encoding="utf-8")
        write_config(project, {"version": 1, "hooks": {"stop": [OTHER_HOOK]}})
        second = config_path(project).read_text(encoding="utf-8")

        install(installer, project)

        contents = sorted(b.read_text(encoding="utf-8") for b in backups(project))
        assert len(contents) == 2
        assert contents == sorted([first, second])
        assert installed not in contents

    def test_dry_run_writes_nothing(self, installer, project, capsys):
        original = write_config(
            project, {"version": 1, "hooks": {"stop": [OTHER_HOOK]}}
        )

        install(installer, project, dry_run=True)

        assert config_path(project).read_text(encoding="utf-8") == original
        assert backups(project) == []
        assert "dry-run" in capsys.readouterr().out

    def test_dry_run_does_not_even_create_the_directory(self, installer, project):
        install(installer, project, dry_run=True)

        assert not (project / ".cursor").exists()

    def test_unparseable_config_is_never_overwritten(self, installer, project, capsys):
        broken = write_config(project, '{ "hooks": { oops')

        code = installer.main(["--project", str(project)])

        assert code == 1
        assert config_path(project).read_text(encoding="utf-8") == broken
        assert backups(project) == []
        assert "无法解析" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "data",
        [[], {"hooks": []}, {"hooks": {"preToolUse": {"command": "x"}}}],
    )
    def test_unexpected_structure_is_rejected(self, installer, project, data):
        original = write_config(project, data)

        with pytest.raises(installer.InstallError):
            install(installer, project)

        assert config_path(project).read_text(encoding="utf-8") == original

    def test_missing_project_is_an_error(self, installer, tmp_path):
        with pytest.raises(installer.InstallError, match="项目目录不存在"):
            install(installer, tmp_path / "nope")

    def test_missing_script_is_an_error(self, installer, project, tmp_path):
        with pytest.raises(installer.InstallError, match="找不到 hook 脚本"):
            install(installer, project, script=tmp_path / "nope.js")

    def test_missing_node_is_an_error(self, installer, project, monkeypatch):
        monkeypatch.setattr(installer.shutil, "which", lambda name: None)

        with pytest.raises(installer.InstallError, match="node"):
            installer.run(project)

        assert not config_path(project).exists()


class TestUninstall:
    def test_removes_only_our_entries(self, installer, project):
        other_pre = {"command": "./audit.sh"}
        write_config(
            project,
            {"version": 1, "hooks": {"preToolUse": [other_pre], "stop": [OTHER_HOOK]}},
        )
        install(installer, project)

        install(installer, project, uninstall=True)

        config = read_config(project)
        assert config["hooks"] == {"preToolUse": [other_pre], "stop": [OTHER_HOOK]}
        assert inbox.is_hook_installed(str(project)) is False

    def test_deletes_a_config_that_would_be_left_empty(self, installer, project):
        install(installer, project)

        install(installer, project, uninstall=True)

        assert not config_path(project).exists()
        # 删除前备份过，用户能找回
        assert len(backups(project)) == 1

    def test_keeps_a_config_that_has_other_top_level_keys(self, installer, project):
        write_config(project, {"version": 1, "hooks": {}, "futureKey": 1})
        install(installer, project)

        install(installer, project, uninstall=True)

        assert read_config(project) == {"version": 1, "hooks": {}, "futureKey": 1}

    def test_not_installed_is_a_noop(self, installer, project, capsys):
        original = write_config(
            project, {"version": 1, "hooks": {"stop": [OTHER_HOOK]}}
        )

        install(installer, project, uninstall=True)

        assert config_path(project).read_text(encoding="utf-8") == original
        assert backups(project) == []
        assert "无需卸载" in capsys.readouterr().out

    def test_without_any_config_is_a_noop(self, installer, project):
        install(installer, project, uninstall=True)

        assert not (project / ".cursor").exists()

    def test_dry_run_writes_nothing(self, installer, project):
        install(installer, project)
        installed = config_path(project).read_text(encoding="utf-8")

        install(installer, project, uninstall=True, dry_run=True)

        assert config_path(project).read_text(encoding="utf-8") == installed

    def test_install_then_uninstall_restores_the_original_hooks(
        self, installer, project
    ):
        original = {"version": 1, "hooks": {"preToolUse": [OTHER_HOOK]}}
        write_config(project, original)

        install(installer, project)
        install(installer, project, uninstall=True)

        assert read_config(project) == original


class TestCommand:
    def test_plain_path_is_not_quoted(self, installer):
        command = installer.hook_command(Path("D:/tools/mcp_interrupt_hook.js"), "pre")

        assert command == "node D:/tools/mcp_interrupt_hook.js pre"

    def test_windows_style_path_uses_forward_slashes(self, installer):
        command = installer.hook_command(Path(HOOK), "post")

        assert "\\" not in command

    def test_path_with_spaces_is_quoted(self, installer):
        command = installer.hook_command(
            Path("D:/my tools/mcp_interrupt_hook.js"), "pre"
        )

        assert command == 'node "D:/my tools/mcp_interrupt_hook.js" pre'

    @needs_node
    @pytest.mark.parametrize("shell", ["default", "powershell"])
    def test_command_runs_under_the_shell(self, installer, tmp_path, shell):
        """路径里带空格也要能在 cmd / PowerShell 下正常执行（Cursor 用哪个都不能出错）"""
        if shell == "powershell" and not shutil.which("powershell"):
            pytest.skip("没有 powershell")
        script_dir = tmp_path / "with space"
        script_dir.mkdir()
        script = script_dir / "mcp_interrupt_hook.js"
        shutil.copy2(HOOK, script)
        command = installer.hook_command(script, "pre")
        env = {**os.environ, inbox.INBOX_ENV: str(tmp_path / "empty-inbox")}
        payload = json.dumps({"tool_name": "Shell", "workspace_roots": ["/D:/x"]})

        if shell == "powershell":
            args = (
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            )
            kwargs = {}
        else:
            args = (command,)
            kwargs = {"shell": True}
        result = subprocess.run(
            *args,
            input=payload.encode("utf-8"),
            capture_output=True,
            env=env,
            timeout=25,
            check=False,
            **kwargs,
        )

        assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
        assert json.loads(result.stdout.decode("utf-8")) == {}


class TestMain:
    @needs_node
    def test_installs_and_reports(self, installer, project, capsys):
        code = installer.main(["--project", str(project)])

        assert code == 0
        out = capsys.readouterr().out
        assert "已安装插话 hook" in out
        assert read_config(project)["hooks"]["preToolUse"]

    def test_bad_project_exits_with_an_error(self, installer, tmp_path, capsys):
        code = installer.main(["--project", str(tmp_path / "nope")])

        assert code == 1
        assert "项目目录不存在" in capsys.readouterr().err

    @needs_node
    def test_uninstall_flag(self, installer, project, capsys):
        installer.main(["--project", str(project)])

        code = installer.main(["--project", str(project), "--uninstall"])

        assert code == 0
        assert not config_path(project).exists()
