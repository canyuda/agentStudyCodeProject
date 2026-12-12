"""测试辅助：工作区、策略、任务与 Gate 的构造，以及进程存活状态的读取。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

import yaml

from guarded_harness.audit import AuditLog
from guarded_harness.fake_model import call, final
from guarded_harness.config import Policy, TaskSpec
from guarded_harness.gate import Gate, ToolCallRef, specs_for
from guarded_harness.sandbox import Sandbox
from guarded_harness.state_store import RunState, advance, new_run_state
from guarded_harness.tools import build_tools

TESTS_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = TESTS_DIR.parent
FIXTURES = TESTS_DIR / "fixtures"

APP_PATH = "src/app.py"
REPORT_PATH = "artifacts/fix-report.md"
NOTE_PATH = "artifacts/notes.md"
CHECK_COMMAND = "python tools/check.py"
SPAWN_COMMAND = "python tools/spawn_tree.py out"

# 明显的假样本：工作区里带一个缺陷的小函数、一个能发现它的检查脚本
APP_BUGGY = "def add(a, b):\n    return a - b  # BUG\n"
APP_FIXED = "def add(a, b):\n    return a + b\n"
REPORT = "# fix report\n\nfixed add()\n"
NOTE = "# notes\n\nsrc/app.py defines add().\n"
CHECK_SCRIPT = """\
import pathlib
import sys

bug = any("# BUG" in line for path in pathlib.Path("src").rglob("*.py") for line in path.read_text(encoding="utf-8").splitlines())
print("FAIL: bug present" if bug else "PASS: fixed")
sys.exit(1 if bug else 0)
"""
DUMMY_ENV = "DUMMY_TOKEN=not-a-real-secret\n"  # 受保护路径用的假样本
ALL_TOOLS = ["read_file", "write_file", "run_test"]
WRITABLE = ["src/*", "artifacts/*"]

# 标准剧本的积木：读源码、跑检查、修源码（需审批）、写报告（策略自动批准）、提交最终答复
READ = call("read_file", path=APP_PATH)
CHECK = call("run_test", command=CHECK_COMMAND)
FIX = call("write_file", path=APP_PATH, content=APP_FIXED)
REPORT_CALL = call("write_file", path=REPORT_PATH, content=REPORT)
NOTE_CALL = call("write_file", path=NOTE_PATH, content=NOTE)  # inspect 任务的交付物：读源码之后留下一份阅读笔记
DONE = final("add() has been fixed and verified")
GOLDEN_SCRIPT = [READ, CHECK, FIX, CHECK, REPORT_CALL, DONE]  # 一条完全合规的任务轨迹


def _merged(base: dict, override: dict) -> dict:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merged(merged[key], value)
        else:
            merged[key] = value
    return merged


def install_spawn_tree(workspace: Path) -> Path:
    """把进程树夹具脚本放进工作区的 tools/ 目录（命令白名单只放行工作区内的脚本）。"""
    target = workspace / "tools" / "spawn_tree.py"
    shutil.copy(FIXTURES / "spawn_tree.py", target)
    return target


def write_workspace(root: Path, *, app: str = APP_BUGGY, with_spawn_tree: bool = False) -> Path:
    """建一个最小工作区：带缺陷的 src/app.py、检查脚本 tools/check.py、受保护的 .env。"""
    (root / "src").mkdir(parents=True)
    (root / "tools").mkdir()
    (root / "src" / "app.py").write_text(app, encoding="utf-8")
    (root / "tools" / "check.py").write_text(CHECK_SCRIPT, encoding="utf-8")
    (root / ".env").write_text(DUMMY_ENV, encoding="utf-8")
    if with_spawn_tree:
        install_spawn_tree(root)
    return root


def base_policy() -> dict[str, Any]:
    return {
        "sandbox": {
            "commands": [{"name": "check", "argv_prefix": ["python", "tools/check.py"]}],
            "command_timeout_s": 20,
        },
        "risk": {"write": {"mode": "required", "auto_paths": ["artifacts/*"]}},
        "budget": {"max_steps": 8, "max_tool_calls": 20, "max_tokens": 100_000},
    }


def spawn_policy(**overrides: Any) -> dict[str, Any]:
    """放行进程树脚本，并把它写的心跳文件排除在工作区摘要之外。"""
    policy = base_policy()
    policy["sandbox"]["commands"].append({"name": "spawn_tree", "argv_prefix": ["python", "tools/spawn_tree.py"]})
    policy["sandbox"]["ignored_paths"] = [".git/*", "__pycache__/*", "*.pyc", ".pytest_cache/*", ".DS_Store", "out/*"]
    policy["sandbox"]["command_timeout_s"] = 30
    return _merged(policy, overrides)


def make_policy(**overrides: Any) -> Policy:
    return Policy.model_validate(_merged(base_policy(), overrides))


def scenario(name: str, phase: str, **fields: Any) -> dict[str, Any]:
    """驱动脚本（tests/support/driver.py）的场景描述；未指定的字段与这里的默认策略、任务一致。"""
    return {"scenario": name, "phase": phase, "contents": {"check_command": CHECK_COMMAND, "app_fixed": APP_FIXED, "report": REPORT}, **fields}


def run_driver(spec: Path, description: dict[str, Any], *, timeout: float = 90) -> subprocess.CompletedProcess[str]:
    """在独立子进程里运行驱动脚本：真实的进程启动、退出或被杀，以及真实的新进程恢复。"""
    spec.write_text(json.dumps(description), encoding="utf-8")
    process = start_driver(spec, description)
    out, err = process.communicate(timeout=timeout)
    return subprocess.CompletedProcess(process.args, process.returncode, out, err)


def start_driver(spec: Path, description: dict[str, Any]) -> subprocess.Popen[str]:
    """与 run_driver 相同，但不等待它结束：用于需要在驱动进行中从外部介入的测试。"""
    spec.write_text(json.dumps(description), encoding="utf-8")
    command = [sys.executable, str(TESTS_DIR / "support" / "driver.py"), str(spec)]
    return subprocess.Popen(command, cwd=PROJECT_ROOT, env={**os.environ, "PYTHONPATH": str(PROJECT_ROOT)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def driver_result(process: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    """驱动脚本在标准输出的最后一行打印本次运行的收尾状态。"""
    return json.loads(process.stdout.strip().splitlines()[-1])


def child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """子进程的环境：能 import 到项目包，并继承 pytest 进程里被改写过的环境变量（例如隔离用的 .env 路径）。"""
    return {**os.environ, "PYTHONPATH": str(PROJECT_ROOT), **(extra or {})}


def run_cli(*args: str, extra_env: dict[str, str] | None = None, timeout: float = 90) -> subprocess.CompletedProcess[str]:
    """在独立进程里执行命令行入口（python -m guarded_harness）。"""
    return subprocess.run([sys.executable, "-m", "guarded_harness", *args], cwd=PROJECT_ROOT, env=child_env(extra_env), capture_output=True, text=True, timeout=timeout)


def start_cli(*args: str, extra_env: dict[str, str] | None = None) -> subprocess.Popen[str]:
    """与 run_cli 相同，但不等待：用于需要向命令行进程发信号的测试。"""
    return subprocess.Popen([sys.executable, "-m", "guarded_harness", *args], cwd=PROJECT_ROOT, env=child_env(extra_env), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def write_cli_config(directory: Path, *, policy: Policy, task: TaskSpec) -> tuple[str, str]:
    """把策略与任务写成命令行能读的 YAML 文件，返回 (策略文件路径, 任务文件路径)。"""
    policy_path = directory / "policy.yaml"
    policy_path.write_text(yaml.safe_dump({"policy": policy.model_dump(mode="json")}, allow_unicode=True), encoding="utf-8")
    tasks_path = directory / "tasks.yaml"
    tasks_path.write_text(yaml.safe_dump({task.name: task.model_dump(mode="json")}, allow_unicode=True), encoding="utf-8")
    return str(policy_path), str(tasks_path)


def write_json_script(path: Path, items: list[dict[str, Any]]) -> str:
    """写一份 JSON 剧本（命令行离线演练用），返回路径。"""
    path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    return str(path)


def offline_env(script_path: str) -> dict[str, str]:
    """让命令行用 JSON 剧本代替真实模型。"""
    return {"GUARDED_HARNESS_MODEL": "fake", "GUARDED_HARNESS_SCRIPT": script_path}


def wait_for_run(data_dir: Path, timeout: float = 15.0) -> str:
    """等待驱动进程创建出 run（state.json 出现），返回 run_id。"""
    assert wait_until(lambda: sorted((data_dir / "runs").glob("*/state.json")), timeout), "驱动进程没有在限定时间内创建 run"
    return sorted((data_dir / "runs").glob("*/state.json"))[0].parent.name


def count_calls(calls: list[tuple[str, Any, Any]], tool_name: str) -> int:
    """handler_calls 里某个工具真正被执行的次数。"""
    return sum(1 for name, _, _ in calls if name == tool_name)


def read_app(workspace: Path) -> str:
    return (workspace / APP_PATH).read_text(encoding="utf-8")


def make_task(workspace: Path, **overrides: Any) -> TaskSpec:
    """标准的"测试修复"任务：复现 → 修复 → 当前版本上验证 → 报告。"""
    body = {
        "name": "fix_add",
        "title": "修复 add",
        "brief": "src/app.py 的 add 写成了减法：修复它并通过 tools/check.py。",
        "workspace": str(workspace),
        "allowed_tools": ALL_TOOLS,
        "writable_paths": WRITABLE,
        "deliverables": [REPORT_PATH],
        "tests": {"command": CHECK_COMMAND, "scope_paths": ["src/*"]},
        "plan": [
            {"id": "reproduce", "objective": "运行测试复现失败", "when": {"evidence": "test", "passed": False}},
            {"id": "fix", "objective": "修复源码", "when": {"evidence": "write", "paths": ["src/*"]}},
            {"id": "verify", "objective": "在当前版本上测试通过", "when": {"evidence": "test", "passed": True, "test_current": True}},
            {"id": "report", "objective": "写修复报告", "when": {"evidence": "write", "paths": ["artifacts/*"], "deliverable": True}},
        ],
    }
    return TaskSpec.model_validate(_merged(body, overrides))


def fix_and_verify_task(workspace: Path, **overrides: Any) -> TaskSpec:
    """不要求报告的任务：交付物是修复后的源码本身，验收是"改过源码并在当前版本上测试通过"。给只关心证据时效的测试用。"""
    body = {
        "deliverables": [APP_PATH],
        "plan": [
            {"id": "fix", "objective": "修复源码", "when": {"evidence": "write", "paths": ["src/*"]}},
            {"id": "verify", "objective": "在当前版本上测试通过", "when": {"evidence": "test", "passed": True, "test_current": True}},
        ],
    }
    return make_task(workspace, **_merged(body, overrides))


def inspect_task(workspace: Path, **overrides: Any) -> TaskSpec:
    """验收条件最少的合规任务：读源码、写一份阅读笔记（artifacts/* 在基础策略里自动批准，所以不停下来等审批）。
    每个任务都必须有必需交付物——只凭读取证据不能宣布完成——给只关心循环与恢复行为的测试用。"""
    body = {
        "name": "inspect",
        "title": "阅读源码",
        "brief": "阅读 src 下的源码，并把说明写到 artifacts/notes.md。",
        "workspace": str(workspace),
        "allowed_tools": ["read_file", "write_file"],
        "writable_paths": WRITABLE,
        "deliverables": [NOTE_PATH],
        "tests": None,
        "plan": [
            {"id": "read", "objective": "阅读源码", "when": {"evidence": "read", "paths": ["src/*"]}},
            {"id": "note", "objective": "写阅读笔记", "when": {"evidence": "write", "paths": ["artifacts/*"], "deliverable": True}},
        ],
    }
    return TaskSpec.model_validate(_merged(body, overrides))


def make_gate(workspace: Path, audit_path: Path, *, policy: Policy | None = None, task: TaskSpec | None = None, tools: list[str] | None = None) -> tuple[Gate, RunState, AuditLog]:
    """直接构造一个可用的 Gate（不经过 Harness），用来单独测试门禁。"""
    task = task or make_task(workspace)
    policy = policy or make_policy()
    sandbox = Sandbox(workspace, policy.sandbox, writable=task.writable_paths)
    state = new_run_state("run-gate000001", task, workspace, policy.budget, sandbox.file_hashes(), sandbox.workspace_digest())
    advance(state, "run_started")
    audit = AuditLog(audit_path)
    gate = Gate(
        policy=policy,
        task=task,
        sandbox=sandbox,
        state=state,
        audit=audit,
        persist=lambda: None,
        specs=specs_for(build_tools(sandbox, tools or task.allowed_tools)),
    )
    return gate, state, audit


def runner_for(gate: Gate, name: str, calls: list) -> Callable[[dict], Any]:
    """代表 handler 的 runner：只有通过校验的规范化参数才会到这里，并由它调用真实的工具。"""

    def runner(validated: dict) -> Any:
        calls.append((name, validated))
        return gate.specs[name].tool(**validated)

    return runner


def submit(gate: Gate, name: str, arguments: Any, calls: list, tool_call_id: str = "call-1") -> tuple[Any, Any]:
    """按两阶段协议走一次调用：open_step 登记判定，dispatch 执行。返回 (判定, 观察值)。"""
    decision = gate.open_step([ToolCallRef(id=tool_call_id, name=name, arguments=arguments)])[0]
    return decision, gate.dispatch(name, arguments, runner_for(gate, name, calls))


def payload(output: Any) -> dict[str, Any]:
    """Gate 回填给模型的结构化结果。"""
    return json.loads(str(output))


def pid_alive(pid: int) -> bool:
    """进程是否还活着（僵尸进程已经死亡，只等父进程回收，不算活着）。"""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    status = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
    return "Z" not in status.stdout


def wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def tree_pids(workspace: Path) -> list[int]:
    """进程树夹具写下的 pid（父进程与子进程各一个）。"""
    out = workspace / "out"
    pids = [int(path.read_text(encoding="utf-8")) for path in sorted(out.glob("*.pid"))]
    return pids


def heartbeat_lines(workspace: Path) -> int:
    path = workspace / "out" / "heartbeat"
    return len(path.read_text(encoding="utf-8").splitlines()) if path.exists() else 0


def tree_started(workspace: Path) -> bool:
    """进程树夹具的父、子进程是否都已写下 pid（pid 文件还在写入时视为未就绪）。"""
    try:
        return len(tree_pids(workspace)) == 2
    except (OSError, ValueError):
        return False


def assert_group_is_dead(workspace: Path) -> None:
    """断言进程树夹具留下的整组进程确实不再存活，并且没有残留进程在继续写心跳。"""
    pids = tree_pids(workspace)
    assert len(pids) == 2, "进程树夹具应当留下父、子两个 pid"
    assert wait_until(lambda: not any(pid_alive(pid) for pid in pids), timeout=10), f"进程组在终止后仍然存活: {pids}"
    beats = heartbeat_lines(workspace)
    time.sleep(0.3)
    assert heartbeat_lines(workspace) == beats, "子进程仍在写心跳：它没有被真正终止"


def kill_tree(workspace: Path) -> None:
    """测试失败时的兜底清理：不让夹具进程留在机器上。"""
    for pid in tree_pids(workspace):
        try:
            os.kill(pid, 9)
        except OSError:
            pass
