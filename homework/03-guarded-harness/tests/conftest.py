"""pytest 夹具：与真实 .env 隔离的环境、工作区、Harness 工厂、handler 调用探针。"""

from __future__ import annotations

import contextlib
import inspect
from collections.abc import Callable
from unittest import mock

import pytest

from guarded_harness.fake_model import ScriptedModel
from guarded_harness.gate import FaultHooks
from guarded_harness.harness import GuardedHarness
from guarded_harness.tools import TOOL_CLASSES

from .support.helpers import APP_PATH, inspect_task, kill_tree, make_policy, make_task, write_workspace

TokensPerStep = tuple[int, int] | Callable[[int], tuple[int, int]]


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """测试进程不读取真实的 .env：模型配置一律指向一个空文件，provider 回到默认的 fake。"""
    env_file = tmp_path / "isolated.env"
    env_file.write_text("", encoding="utf-8")
    monkeypatch.setenv("GUARDED_HARNESS_ENV_FILE", str(env_file))
    monkeypatch.delenv("GUARDED_HARNESS_MODEL", raising=False)


@pytest.fixture
def workspace(tmp_path):
    """最小工作区：带缺陷的 src/app.py、检查脚本 tools/check.py、受保护的 .env。"""
    return write_workspace(tmp_path / "ws")


@pytest.fixture
def spawn_workspace(tmp_path):
    """同上，并放行进程树夹具脚本（S4 用）。测试结束时兜底清理残留进程。"""
    root = write_workspace(tmp_path / "ws", with_spawn_tree=True)
    try:
        yield root
    finally:
        kill_tree(root)


@pytest.fixture
def data_dir(tmp_path):
    return tmp_path / "data"


@pytest.fixture
def make_harness(workspace, data_dir):
    """构造 (Harness, ScriptedModel)。默认使用标准的"测试修复"任务与基础策略；剧本跨 start / resume 连续。"""

    def make(
        script=(),
        *,
        task=None,
        policy=None,
        model=None,
        fault_hooks: FaultHooks | None = None,
        tokens_per_step: TokensPerStep = (200, 60),
    ) -> tuple[GuardedHarness, ScriptedModel]:
        if model is None:
            model = ScriptedModel(list(script), tokens_per_step=tokens_per_step)
        harness = GuardedHarness(task=task or make_task(workspace), policy=policy or make_policy(), data_dir=data_dir, model=model, fault_hooks=fault_hooks)
        return harness, model

    return make


@pytest.fixture
def inspect_run(workspace, make_harness):
    """验收条件最少的合规任务（读源码、写阅读笔记）：给只关心循环与恢复行为的测试用。"""

    def build(script=(), **kwargs) -> tuple[GuardedHarness, ScriptedModel]:
        return make_harness(script, task=inspect_task(workspace), **kwargs)

    return build


@pytest.fixture
def fix_task(workspace):
    """只需要一次 src 写入作为验收条件的任务（不需要测试与报告）：交付物是修复后的源码文件本身。"""
    return make_task(
        workspace,
        deliverables=[APP_PATH],
        tests=None,
        plan=[{"id": "fix", "objective": "修复源码", "when": {"evidence": "write", "paths": ["src/*"]}}],
    )


@pytest.fixture
def handler_calls():
    """记录真正进入 handler（工具 forward）的调用。被 Gate 拦下的调用不会出现在这里。"""
    calls: list[tuple[str, tuple, dict]] = []
    originals = {name: tool.forward for name, tool in TOOL_CLASSES.items()}

    def spy(name: str, original: Callable) -> Callable:
        def forward(self, *args, **kwargs):
            calls.append((name, args, kwargs))
            return original(self, *args, **kwargs)

        # smolagents 在构造工具时校验 forward 的参数名必须与 inputs 一致：探针要保留原函数的签名
        forward.__signature__ = inspect.signature(original)
        return forward

    with contextlib.ExitStack() as stack:
        for name, tool in TOOL_CLASSES.items():
            stack.enter_context(mock.patch.object(tool, "forward", spy(name, originals[name])))
        yield calls
