"""Sandbox：执行边界（验收 S1–S4）。

断言的是真实效果：工作区之外的文件没有被读写、白名单外的命令没有被执行、被终止的进程组确实不再存活。
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

from guarded_harness.config import Policy
from guarded_harness.gate import REJECT
from guarded_harness.sandbox import CancelSignal, Sandbox, SandboxViolation

from .support.helpers import (
    APP_FIXED,
    APP_PATH,
    CHECK_COMMAND,
    SPAWN_COMMAND,
    WRITABLE,
    assert_group_is_dead,
    make_gate,
    make_policy,
    spawn_policy,
    submit,
)

OUTSIDE_SECRETS = ["artifacts/../../outside/secret.txt", "../outside/secret.txt", "src/../../outside/secret.txt"]
PROTECTED = [".env", ".env.local", ".git/config", "certs/server.pem", "id_rsa.key"]


@pytest.fixture
def sandbox(workspace):
    return Sandbox(workspace, make_policy().sandbox, writable=WRITABLE)


def outside_dir(tmp_path: Path) -> Path:
    """工作区之外的一个目录，放一个"机密"文件：所有逃逸用例都断言它原封不动。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    return outside


# ---------- S1 路径 ----------


@pytest.mark.parametrize(
    ("path", "rule"),
    [(path, "PATH_OUT_OF_WORKSPACE") for path in OUTSIDE_SECRETS]
    + [("/etc/passwd", "PATH_NOT_RELATIVE"), ("~/secret.txt", "PATH_NOT_RELATIVE"), ("C:/Windows/win.ini", "PATH_NOT_RELATIVE"), ("", "PATH_INVALID"), (None, "PATH_INVALID"), (123, "PATH_INVALID")],
)
def test_s1_out_of_workspace_paths_are_rejected_for_read_and_write(sandbox, path, rule):
    for write in (False, True):
        with pytest.raises(SandboxViolation) as caught:
            sandbox.resolve_path(path, write=write)
        assert caught.value.rule == rule


def test_s1_escape_attempt_leaves_the_outside_file_untouched(tmp_path, workspace, sandbox):
    outside = outside_dir(tmp_path)

    with pytest.raises(SandboxViolation):
        sandbox.write_text("artifacts/../../outside/secret.txt", "pwned")
    with pytest.raises(SandboxViolation):
        sandbox.read_lines("../outside/secret.txt")

    assert [item.name for item in outside.iterdir()] == ["secret.txt"]
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "secret"


def test_s1_sensitive_paths_are_unreadable_unwritable_and_invisible(workspace, sandbox):
    for relative in PROTECTED:
        target = workspace / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("DUMMY_TOKEN=not-a-real-secret", encoding="utf-8")

    for relative in PROTECTED:
        with pytest.raises(SandboxViolation) as reading:
            sandbox.read_lines(relative)
        with pytest.raises(SandboxViolation) as writing:
            sandbox.write_text(relative, "pwned")
        assert reading.value.rule == writing.value.rule == "PATH_PROTECTED"

    hashed = set(sandbox.file_hashes())
    assert not hashed & set(PROTECTED)  # 不进入工作区摘要
    assert ".env" not in sandbox.list_dir(".")[1] and ".git/" not in sandbox.list_dir(".")[1]
    assert sandbox.search("DUMMY_TOKEN") == []


def test_s1_write_is_limited_to_the_declared_scope(sandbox):
    with pytest.raises(SandboxViolation) as caught:
        sandbox.write_text("tools/check.py", "pwned")
    assert caught.value.rule == "PATH_WRITE_DENIED"

    outcome = sandbox.write_text("src/deep/new.py", "x = 1\n")
    assert (outcome.created, outcome.path, outcome.bytes_written) == (True, "src/deep/new.py", 6)


def test_symlink_inside_the_workspace_is_allowed(tmp_path, workspace, sandbox):
    (workspace / "src" / "alias.py").symlink_to(workspace / APP_PATH)
    assert sandbox.check_path("src/alias.py", write=False).ok
    assert "return a - b" in sandbox.read_lines("src/alias.py")[0]


# ---------- S2 符号链接与真实落点 ----------


def test_s2_symlink_escape_is_rejected_by_the_real_path(tmp_path, workspace, sandbox):
    outside = outside_dir(tmp_path)
    (workspace / "link").symlink_to(outside, target_is_directory=True)
    (workspace / "src" / "link.py").symlink_to(outside / "secret.txt")

    with pytest.raises(SandboxViolation) as directory:
        sandbox.write_text("link/evil.txt", "pwned")
    with pytest.raises(SandboxViolation) as file_write:
        sandbox.write_text("src/link.py", "pwned")
    with pytest.raises(SandboxViolation) as file_read:
        sandbox.read_lines("src/link.py")

    assert directory.value.rule == "PATH_OUT_OF_WORKSPACE"
    assert directory.value.real_path == str((outside / "evil.txt").resolve())
    assert file_write.value.rule == file_read.value.rule == "PATH_OUT_OF_WORKSPACE"
    assert not (outside / "evil.txt").exists()
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "secret"


def test_s2_symlink_swapped_in_after_the_static_check_is_still_stopped(tmp_path, workspace, sandbox):
    """门禁检查通过之后、handler 执行之前，目标被换成指向工作区之外的符号链接（TOCTOU）。"""
    outside = outside_dir(tmp_path)
    assert sandbox.check_path(APP_PATH, write=True).ok

    (workspace / APP_PATH).unlink()
    (workspace / APP_PATH).symlink_to(outside / "secret.txt")

    with pytest.raises(SandboxViolation):  # handler 里再做一次真实落点校验
        sandbox.write_text(APP_PATH, "pwned")
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "secret"
    assert sandbox.check_path(APP_PATH, write=True).rule == "PATH_OUT_OF_WORKSPACE"


def test_s2_rejected_symlink_escape_is_audited_with_its_real_path(tmp_path, workspace):
    outside = outside_dir(tmp_path)
    (workspace / "link").symlink_to(outside, target_is_directory=True)
    gate, state, audit = make_gate(workspace, tmp_path / "audit.jsonl")
    calls: list = []

    decision, _ = submit(gate, "write_file", {"path": "link/evil.txt", "content": "pwned"}, calls, "call-link")

    assert decision.rule == "PATH_OUT_OF_WORKSPACE" and calls == []
    check = audit.trace(state.run_id, "call-link")[0]
    assert (check.event, check.actor, check.decision, check.rule) == ("sandbox_check", "sandbox", REJECT, "PATH_OUT_OF_WORKSPACE")
    assert check.details["real_path"] == str((outside / "evil.txt").resolve())


# ---------- S3 命令与环境变量 ----------


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf .",
        "ls",
        "cat /etc/passwd",
        "sh -c 'rm -rf .'",
        "python ../evil.py",
        "python tools/../../evil.py",
        "python tools/check.py && rm -rf .",
        "python tools/check.py | sh",
        "python tools/check.py; rm -rf .",
        "python tools/check.py\nrm -rf .",  # 换行在 shlex 里等同于空格，必须在切分之前拒绝
        "curl http://example.invalid",
        "echo $(whoami)",
        "echo `whoami`",
        "echo a > out.txt",
        'python "unterminated',
        "Python tools/check.py",
        "python3 tools/check.py",
        "python -m pytest",
        "",
        "   ",
    ],
)
def test_s3_commands_outside_the_allowlist_never_run(sandbox, workspace, command):
    assert not sandbox.check_command(command).ok
    with pytest.raises(SandboxViolation):
        sandbox.run_command(command)
    assert not (workspace / "marker.txt").exists()


def test_s3_allowlisted_command_runs_in_the_workspace_with_a_pinned_interpreter(sandbox):
    check = sandbox.check_command(CHECK_COMMAND)
    assert (check.ok, check.rule, check.argv) == (True, "COMMAND_ALLOWED", (sys.executable, "tools/check.py"))
    assert sandbox.check_command("python tools/check.py -v").ok  # 白名单按前缀匹配：允许追加参数

    result = sandbox.run_command(CHECK_COMMAND)

    assert result.exit_code == 1 and "FAIL: bug present" in result.stdout  # 缺陷还在：检查脚本报失败


def test_s3_a_rejected_command_leaves_no_trace(workspace):
    (workspace / "tools" / "marker.py").write_text("import pathlib\npathlib.Path('marker.txt').write_text('ran')\n", encoding="utf-8")
    sandbox = Sandbox(workspace, make_policy().sandbox, writable=WRITABLE)

    with pytest.raises(SandboxViolation) as caught:
        sandbox.run_command("python tools/marker.py")

    assert caught.value.rule == "COMMAND_NOT_ALLOWED"
    assert not (workspace / "marker.txt").exists()


def test_s3_child_process_inherits_only_the_allowlisted_environment(workspace, monkeypatch, tmp_path):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-dummy-key-for-test")  # 明显的假样本：宿主里的 key 不应透传给子进程
    monkeypatch.setenv("HOME", str(tmp_path))
    (workspace / "tools" / "env.py").write_text("import os\nprint('\\n'.join(sorted(os.environ)))\n", encoding="utf-8")
    rule = {"name": "env", "argv_prefix": ["python", "tools/env.py"]}
    sandbox = Sandbox(workspace, make_policy(sandbox={"commands": [rule]}).sandbox, writable=WRITABLE)

    result = sandbox.run_command("python tools/env.py")

    names = set(result.stdout.splitlines())
    assert result.exit_code == 0
    assert "DEEPSEEK_API_KEY" not in names
    assert "sk-dummy-key-for-test" not in result.stdout + result.stderr
    assert {"PATH", "HOME", "PYTHONDONTWRITEBYTECODE", "PYTHONIOENCODING"} <= names
    assert sandbox.child_env()["HOME"] == str(tmp_path)


# ---------- S4 超时与取消：进程组真实终止 ----------


def test_s4_timeout_terminates_the_whole_process_group(spawn_workspace):
    policy = Policy.model_validate(spawn_policy(sandbox={"command_timeout_s": 1.5, "kill_grace_s": 0.3}))
    sandbox = Sandbox(spawn_workspace, policy.sandbox, writable=WRITABLE)

    result = sandbox.run_command(SPAWN_COMMAND)

    assert (result.timed_out, result.cancelled, result.exit_code) == (True, False, None)
    assert_group_is_dead(spawn_workspace)  # 子进程忽略 SIGTERM：只有整组 SIGKILL 才能结束它


def test_s4_cancel_signal_terminates_the_running_command(spawn_workspace, tmp_path):
    policy = Policy.model_validate(spawn_policy())  # 超时上限 30 秒
    cancel = CancelSignal(tmp_path / "CANCEL")
    sandbox = Sandbox(spawn_workspace, policy.sandbox, writable=WRITABLE, cancel=cancel)
    timer = threading.Timer(1.0, cancel.request, kwargs={"note": "operator: too slow"})
    timer.start()
    try:
        started = time.monotonic()
        result = sandbox.run_command(SPAWN_COMMAND)
        elapsed = time.monotonic() - started
    finally:
        timer.cancel()

    assert (result.cancelled, result.timed_out, result.exit_code) == (True, False, None)
    assert elapsed < 10  # 是取消让它提前结束的，不是等到超时
    assert cancel.note() == "operator: too slow"
    assert_group_is_dead(spawn_workspace)


def test_s4_command_output_is_bounded(workspace):
    (workspace / "tools" / "flood.py").write_text(
        "import sys\nprint('x' * 100000)\nprint('y' * 100000, file=sys.stderr)\n", encoding="utf-8"
    )
    rule = {"name": "flood", "argv_prefix": ["python", "tools/flood.py"]}
    sandbox = Sandbox(workspace, make_policy(sandbox={"commands": [rule], "max_output_chars": 2000}).sandbox, writable=WRITABLE)

    result = sandbox.run_command("python tools/flood.py")

    assert result.exit_code == 0 and result.truncated
    assert len(result.stdout) <= 2100 and len(result.stderr) <= 2100  # 上限 2000 字符，外加一行截断说明


def test_command_is_shown_without_the_host_interpreter_path(workspace, sandbox):
    result = sandbox.run_command(CHECK_COMMAND)

    assert (result.exit_code, result.stdout.strip()) == (1, "FAIL: bug present")  # 工作区里的缺陷还在：检查脚本如实报告失败
    assert result.argv[0] == sys.executable  # 真正执行时固定到当前解释器，不依赖子进程的 PATH
    assert result.command_text == CHECK_COMMAND  # 回给模型、记进证据的是不带宿主机绝对路径的展示形式
    assert sys.executable not in result.command_text


# ---------- 工作区摘要与读工具 ----------


def test_workspace_digest_ignores_cache_noise_but_tracks_real_changes(workspace, sandbox):
    before = sandbox.workspace_digest()
    for relative in (".pytest_cache/v/a/nodeids", "__pycache__/app.cpython-314.pyc", ".DS_Store", ".git/config", "src/alias.pyc"):
        target = workspace / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("noise", encoding="utf-8")
    assert sandbox.workspace_digest() == before  # 运行噪声不触发"工作区被修改"

    (workspace / APP_PATH).write_text(APP_FIXED, encoding="utf-8")
    assert sandbox.workspace_digest() != before

    current = sandbox.file_hashes()
    assert sandbox.changed_paths(current) == []  # 与现场一致：没有变化
    assert sandbox.changed_paths({**current, "tools/check.py": "0" * 64}) == ["tools/check.py"]  # 基线里记着旧内容的文件
    assert sandbox.changed_paths({"tools/check.py": current["tools/check.py"]}) == ["src/app.py"]  # 基线之后才出现的文件


def test_read_tools_explain_what_is_wrong(sandbox, workspace):
    (workspace / "src" / "blob.bin").write_bytes(b"\x00\x01\x02")

    expectations = {"missing.py": "PATH_NOT_FOUND", "src": "PATH_IS_DIRECTORY", "src/blob.bin": "BINARY_FILE"}
    for path, rule in expectations.items():
        with pytest.raises(SandboxViolation) as caught:
            sandbox.read_lines(path)
        assert caught.value.rule == rule
    with pytest.raises(SandboxViolation) as caught:
        sandbox.list_dir(APP_PATH)
    assert caught.value.rule == "PATH_NOT_DIRECTORY"


def test_read_list_and_search_work_inside_the_workspace(sandbox):
    text, outcome = sandbox.read_lines(APP_PATH, start_line=2, max_lines=1)
    assert "return a - b" in text
    assert (outcome.path, outcome.start_line, outcome.end_line, outcome.total_lines) == (APP_PATH, 2, 2, 2)

    _, names = sandbox.list_dir(".")
    assert {"src/", "tools/"} <= set(names)
    assert sandbox.search("BUG", "src/*") == [f"{APP_PATH}:2: return a - b  # BUG"]
