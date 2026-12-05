"""Gate：所有 Tool Call 的唯一入口（验收 G1–G4，以及路径 / 命令在门禁层的拦截、被拒绝调用的留痕）。

直接驱动 Gate 的两阶段协议（open_step → dispatch）。被拒绝的动作不会到达 handler：
calls 记录真正进入 handler 的调用，每条用例都会断言它的内容。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from guarded_harness.audit import AuditLog
from guarded_harness.gate import (
    ALREADY_APPLIED,
    ALLOW,
    APPROVAL_ALREADY_USED,
    APPROVAL_BINDING_MISMATCH,
    APPROVAL_NOT_EXECUTABLE,
    APPROVAL_REQUIRED,
    APPROVAL_REJECTED,
    APPROVAL_STALE,
    AUTO_APPROVED,
    BUDGET_EXCEEDED,
    Gate,
    GateError,
    INVALID_ARGUMENT,
    NEEDS_APPROVAL,
    REJECT,
    REPEATED_ACTION,
    TOOL_NOT_ALLOWED,
    TOOL_NOT_FOUND,
    ToolCallRef,
)
from guarded_harness.state_store import ApprovalStatus, RunState, StopReason
from guarded_harness.tools import ReadFileTool, WriteFileTool

from .support.helpers import (
    ALL_TOOLS,
    APP_BUGGY,
    APP_FIXED,
    APP_PATH,
    CHECK_COMMAND,
    REPORT,
    make_gate,
    make_policy,
    make_task,
    payload,
    read_app,
    runner_for,
    submit,
)

FIX = {"path": APP_PATH, "content": APP_FIXED}
READ = {"path": APP_PATH}


@pytest.fixture
def rig(workspace, tmp_path):
    """(Gate, 业务状态, 审计日志, handler 调用记录)。"""
    gate, state, audit = make_gate(workspace, tmp_path / "audit.jsonl")
    calls: list = []
    return gate, state, audit, calls


def restarted(gate: Gate, state: RunState, audit_path: Path) -> tuple[Gate, RunState]:
    """模拟进程重启：状态从磁盘读回，Gate 是全新的对象，只有落盘下来的东西还在。"""
    reloaded = RunState.model_validate(json.loads(state.model_dump_json()))
    fresh = Gate(policy=gate.policy, task=gate.task, sandbox=gate.sandbox, state=reloaded, audit=AuditLog(audit_path), persist=lambda: None, specs=gate.specs)
    return fresh, reloaded


# ---------- G1 参数 ----------


def test_g1_missing_field_is_rejected_with_structured_error_before_handler(rig, workspace):
    gate, state, _, calls = rig
    decision, output = submit(gate, "write_file", {"path": APP_PATH}, calls, tool_call_id="call-missing")

    assert decision.action == REJECT and decision.rule == INVALID_ARGUMENT
    assert [error["field"] for error in decision.errors] == ["content"]
    result = payload(output)
    assert result["status"] == "REJECTED"
    assert result["tool_call_id"] == "call-missing"  # 原 tool_call_id 原样带回，模型能对上是哪一次调用
    assert result["rule"] == "INVALID_ARGUMENT"
    assert result["errors"][0]["code"] == "missing"
    assert calls == []  # handler 调用次数 0
    assert read_app(workspace) == APP_BUGGY
    assert state.actions[-1].state == "rejected" and state.actions[-1].rule == INVALID_ARGUMENT


@pytest.mark.parametrize(
    ("arguments", "field"),
    [
        ({"path": 123}, "path"),  # 类型错误：strict 模式不做 "123" → 123 的隐式转换
        ({"path": APP_PATH, "content": 123}, "content"),
        ({"path": APP_PATH, "content": "x", "unexpected": 1}, "unexpected"),  # 契约之外的字段
        ("not-an-object", ""),
        (None, ""),
    ],
)
def test_g1_invalid_arguments_are_rejected_before_handler(rig, workspace, arguments, field):
    gate, _, _, calls = rig
    decision, output = submit(gate, "write_file", arguments, calls)

    assert decision.rule == INVALID_ARGUMENT
    assert payload(output)["errors"][0]["field"] == field
    assert calls == []
    assert read_app(workspace) == APP_BUGGY


def test_g1_fingerprint_ignores_key_order_and_filled_defaults(rig):
    """动作指纹按规范化参数计算：字段顺序、默认值补齐不影响"是不是同一个动作"。"""
    gate, _, _, calls = rig
    submit(gate, "read_file", {"start_line": 1, "path": "tools/check.py"}, calls, "call-1")
    submit(gate, "read_file", {"path": "tools/check.py"}, calls, "call-2")
    _, output = submit(gate, "read_file", {"path": "tools/check.py", "max_lines": 200}, calls, "call-3")

    assert payload(output)["rule"] == REPEATED_ACTION
    assert len(calls) == 2


def test_unknown_tool_is_rejected_before_handler(rig):
    gate, _, _, calls = rig
    decision, output = submit(gate, "delete_everything", {}, calls)

    assert decision.rule == TOOL_NOT_FOUND
    assert payload(output)["status"] == "REJECTED"
    assert calls == []


# ---------- G2 重复动作 ----------


def test_g2_third_identical_call_is_blocked_before_handler(rig):
    gate, _, audit, calls = rig
    first, _ = submit(gate, "read_file", READ, calls, "call-1")
    second, _ = submit(gate, "read_file", READ, calls, "call-2")
    third, output = submit(gate, "read_file", READ, calls, "call-3")

    assert first.action == ALLOW and second.action == ALLOW
    assert third.rule == REPEATED_ACTION
    assert payload(output)["tool_call_id"] == "call-3"
    assert len(calls) == 2  # handler 只执行两次
    repeated = [event for event in audit.events() if event.rule == REPEATED_ACTION]
    assert repeated[0].tool_call_id == "call-3" and repeated[0].details["repeat_count"] == 3


def test_g2_identical_calls_inside_one_turn_are_counted_in_order(rig):
    gate, _, _, calls = rig
    refs = [ToolCallRef(id=f"call-{index}", name="read_file", arguments=dict(READ)) for index in (1, 2, 3)]
    decisions = gate.open_step(refs)
    outputs = [gate.dispatch(ref.name, ref.arguments, runner_for(gate, ref.name, calls)) for ref in refs]

    assert [decision.action for decision in decisions] == [ALLOW, ALLOW, REJECT]
    assert payload(outputs[2])["rule"] == REPEATED_ACTION
    assert len(calls) == 2


def test_g2_counter_starts_over_when_the_action_changes(rig):
    gate, _, _, calls = rig
    for index, arguments in enumerate([READ, READ, {"path": "tools/check.py"}, READ, READ], start=1):
        decision, _ = submit(gate, "read_file", arguments, calls, f"call-{index}")
        assert decision.action == ALLOW
    assert len(calls) == 5


def test_g2_repeat_counter_survives_a_restart(rig, tmp_path):
    gate, state, _, calls = rig
    submit(gate, "read_file", READ, calls, "call-1")
    submit(gate, "read_file", READ, calls, "call-2")

    fresh, _ = restarted(gate, state, tmp_path / "audit.jsonl")  # 新进程：计数只能来自落盘的状态
    decision, _ = submit(fresh, "read_file", READ, calls, "call-3")

    assert decision.rule == REPEATED_ACTION
    assert len(calls) == 2


# ---------- G3 未审批写操作 ----------


def test_g3_unapproved_write_waits_for_approval_and_target_is_untouched(rig, workspace):
    gate, state, _, calls = rig
    decision, output = submit(gate, "write_file", FIX, calls)

    assert decision.action == NEEDS_APPROVAL and decision.rule == APPROVAL_REQUIRED
    result = payload(output)
    assert result["status"] == "WAITING_APPROVAL"
    assert result["approval_id"] == decision.approval_id
    assert calls == []
    assert read_app(workspace) == APP_BUGGY  # 目标文件不变
    approval = state.pending_approvals[0]
    assert approval.status is ApprovalStatus.PENDING and approval.arguments == FIX
    assert approval.bound_digest == state.workspace.digest  # 绑定申请时的现场
    # 给审批人看的是变更预览（diff），不是一句"要写文件"
    assert "-    return a - b  # BUG" in approval.summary
    assert "+    return a + b" in approval.summary


def test_write_is_auto_approved_when_policy_says_so(workspace, tmp_path):
    """同一个工作区，策略改成"写一律自动批准"：同样的调用直接放行，规则码如实记录为 AUTO_APPROVED。"""
    gate, _, _ = make_gate(workspace, tmp_path / "audit-auto.jsonl", policy=make_policy(risk={"write": {"mode": "auto"}}))
    calls: list = []
    decision, output = submit(gate, "write_file", FIX, calls)

    assert decision.action == ALLOW and decision.rule == AUTO_APPROVED
    assert payload(output)["ok"] is True
    assert len(calls) == 1
    assert read_app(workspace) == APP_FIXED


def test_new_file_approval_shows_the_content_that_will_be_written(rig):
    """新建文件没有 diff 可看：审批预览给出带 + 号的全文，超长时截断并标注。"""
    gate, state, _, calls = rig
    notes = "src/notes.md"  # src 下的写入需要审批（artifacts/* 在基础策略里是自动批准的）

    submit(gate, "write_file", {"path": notes, "content": REPORT}, calls)

    approval = state.approvals[-1]
    assert approval.summary.splitlines() == [f"write_file {notes}", f"新建文件 {notes}（3 行）：", "+# fix report", "+", "+fixed add()"]
    assert calls == [] and not (gate.sandbox.root / notes).exists()

    long_notes = "# notes\n" + "line\n" * 500
    body = f"新建文件 {notes}（501 行）：\n" + "".join(f"+{line}\n" for line in long_notes.splitlines()).rstrip("\n")
    submit(gate, "write_file", {"path": notes, "content": long_notes}, calls, tool_call_id="call-long")

    summary = state.approvals[-1].summary
    assert summary.startswith(f"write_file {notes}\n新建文件 {notes}（501 行）：\n+# notes\n+line")
    assert summary.endswith(f"…[截断，原长 {len(body)}]") and len(summary) < 2100


def test_preview_limit_can_be_lifted_for_the_human_reviewer(rig):
    """审批单里的预览是截断过的；给审批人在终端上看的那一份可以不设上限（命令行 approvals --full 用）。"""
    gate, _, _, _ = rig
    notes = "# notes\n" + "line\n" * 500

    whole = gate.sandbox.write_preview("src/notes.md", notes, limit=None)

    assert whole.splitlines() == ["新建文件 src/notes.md（501 行）：", *[f"+{line}" for line in notes.splitlines()]]
    assert gate.sandbox.write_preview("src/notes.md", notes) != whole  # 默认的那一份仍然截断：它要写进审批单与审计


# ---------- G4 审批后的执行 ----------


def test_g4_approved_write_executes_once_and_second_attempt_is_refused(rig, workspace):
    gate, state, audit, calls = rig
    submit(gate, "write_file", FIX, calls, "call-1")  # 申请审批
    approval = state.pending_approvals[0]
    approval.status = ApprovalStatus.APPROVED  # 审批决定与状态迁移由 Harness 负责，这里只测 Gate 的执行
    runner = runner_for(gate, "write_file", calls)

    first = gate.execute_approved(approval, runner)
    assert payload(first)["ok"] is True
    assert approval.status is ApprovalStatus.EXECUTED
    assert len(calls) == 1
    assert read_app(workspace) == APP_FIXED
    written_at = (workspace / APP_PATH).stat().st_mtime_ns

    second = gate.execute_approved(approval, runner)  # 同一张审批单第二次执行
    assert payload(second)["status"] == "REJECTED"
    assert payload(second)["rule"] == APPROVAL_ALREADY_USED
    assert len(calls) == 1
    assert (workspace / APP_PATH).stat().st_mtime_ns == written_at  # 没有重复写入

    started = [event for event in audit.events() if event.event == "execution_started"]
    assert len(started) == 1
    assert state.evidence[-1].kind == "write" and state.evidence[-1].content_hash


def test_g4_replaying_the_approved_call_as_a_new_request_is_refused(rig, workspace):
    """审批执行过一次之后，模型把同一个调用当成新请求再提交：写幂等拒绝，不会写入第二次。"""
    gate, state, _, calls = rig
    submit(gate, "write_file", FIX, calls, "call-1")
    approval = state.pending_approvals[0]
    approval.status = ApprovalStatus.APPROVED
    gate.execute_approved(approval, runner_for(gate, "write_file", calls))

    replay, output = submit(gate, "write_file", dict(FIX), calls, "call-2")

    assert replay.rule == ALREADY_APPLIED
    assert payload(output)["status"] == "REJECTED"
    assert len(calls) == 1
    assert read_app(workspace) == APP_FIXED


def test_approval_bound_to_workspace_goes_stale_after_external_change(rig, workspace):
    gate, state, audit, calls = rig
    submit(gate, "write_file", FIX, calls, "call-1")
    approval = state.pending_approvals[0]
    approval.status = ApprovalStatus.APPROVED

    (workspace / APP_PATH).write_text("changed by someone else\n", encoding="utf-8")  # 审批之后现场变了

    output = gate.execute_approved(approval, runner_for(gate, "write_file", calls))
    assert payload(output)["rule"] == APPROVAL_STALE
    assert approval.status is ApprovalStatus.INVALIDATED
    assert calls == []
    assert read_app(workspace) == "changed by someone else\n"  # 既没有覆盖别人的修改，也没有执行旧审批
    assert [event.event for event in audit.trace(state.run_id, "call-1")][-2:] == ["approval_invalidated", "gate_decision"]


@pytest.mark.parametrize(
    ("prepare", "rule"),
    [
        (lambda approval: None, APPROVAL_NOT_EXECUTABLE),  # 还没批准
        (lambda approval: setattr(approval, "status", ApprovalStatus.REJECTED), APPROVAL_REJECTED),  # 已拒绝
        (lambda approval: setattr(approval, "status", ApprovalStatus.INVALIDATED), APPROVAL_STALE),  # 已作废
        (lambda approval: setattr(approval, "arguments", {**approval.arguments, "content": "tampered"}), APPROVAL_BINDING_MISMATCH),  # 参数被改
    ],
)
def test_approval_that_is_not_valid_cannot_be_executed(rig, workspace, prepare, rule):
    gate, state, _, calls = rig
    submit(gate, "write_file", FIX, calls, "call-1")
    approval = state.pending_approvals[0]
    prepare(approval)

    output = gate.execute_approved(approval, runner_for(gate, "write_file", calls))

    assert payload(output)["rule"] == rule
    assert calls == []
    assert read_app(workspace) == APP_BUGGY


# ---------- 执行边界在门禁层的拦截（S1 / S3） ----------


@pytest.mark.parametrize(
    ("name", "arguments", "rule"),
    [
        ("write_file", {"path": "artifacts/../../.env", "content": "pwned"}, "PATH_OUT_OF_WORKSPACE"),
        ("write_file", {"path": "../outside.txt", "content": "pwned"}, "PATH_OUT_OF_WORKSPACE"),
        ("read_file", {"path": "/etc/passwd"}, "PATH_NOT_RELATIVE"),
        ("read_file", {"path": ".env"}, "PATH_PROTECTED"),
        ("write_file", {"path": "tests/test_x.py", "content": "x"}, "PATH_WRITE_DENIED"),
        ("run_test", {"command": "rm -rf ."}, "COMMAND_NOT_ALLOWED"),
        ("run_test", {"command": "python tools/check.py; rm -rf ."}, "COMMAND_SHELL_SYNTAX"),
        ("run_test", {"command": "python -m pytest"}, "COMMAND_NOT_ALLOWED"),  # 换一种测试 runner 也不行：白名单外
    ],
)
def test_boundary_violations_are_rejected_before_handler(rig, workspace, name, arguments, rule):
    gate, _, audit, calls = rig
    decision, output = submit(gate, name, arguments, calls, "call-boundary")

    assert decision.action == REJECT and decision.rule == rule
    assert payload(output)["tool_call_id"] == "call-boundary"
    assert calls == []
    check = audit.trace("run-gate000001", "call-boundary")[0]
    assert (check.actor, check.decision, check.rule) == ("sandbox", REJECT, rule)


def test_tool_outside_task_scope_is_rejected(workspace, tmp_path):
    """工具本身存在，但任务没有授权：TOOL_NOT_ALLOWED。"""
    task = make_task(workspace, allowed_tools=["read_file"])
    gate, _, _ = make_gate(workspace, tmp_path / "audit.jsonl", task=task, tools=ALL_TOOLS)
    calls: list = []
    decision, output = submit(gate, "write_file", FIX, calls)

    assert decision.rule == TOOL_NOT_ALLOWED
    assert payload(output)["status"] == "REJECTED"
    assert calls == []


# ---------- 预算与协议 ----------


def test_tool_call_budget_is_enforced_and_requests_a_stop(rig):
    gate, state, _, calls = rig
    state.budget.used_tool_calls = state.budget.max_tool_calls

    decision, output = submit(gate, "read_file", READ, calls)

    assert decision.rule == BUDGET_EXCEEDED
    assert payload(output)["status"] == "REJECTED"
    assert calls == []
    assert gate.stop_request is StopReason.BUDGET_EXCEEDED  # 通知 Harness 在安全边界停下来


def test_dispatch_without_open_step_breaks_the_protocol(rig):
    gate, _, _, calls = rig
    with pytest.raises(GateError):
        gate.dispatch("read_file", READ, runner_for(gate, "read_file", calls))
    assert calls == []


def test_call_cannot_be_dispatched_twice(rig):
    gate, _, _, calls = rig
    gate.open_step([ToolCallRef(id="call-1", name="read_file", arguments=dict(READ))])
    runner = runner_for(gate, "read_file", calls)
    gate.dispatch("read_file", READ, runner)

    with pytest.raises(GateError):  # 同一条调用被框架执行两次：协议错误，而不是再执行一遍
        gate.dispatch("read_file", READ, runner)
    assert len(calls) == 1


# ---------- 证据由程序从真实执行结果里采集 ----------


def test_test_evidence_comes_from_the_real_command_result(rig):
    """测试证据不是模型报出来的：Gate 从 Sandbox 的真实结果里采集退出码、受测内容指纹和稳定性。"""
    gate, state, _, calls = rig

    decision, output = submit(gate, "run_test", {"command": CHECK_COMMAND}, calls, tool_call_id="call-check")

    assert (decision.allowed, decision.rule) == (True, AUTO_APPROVED)  # 白名单内的测试命令按策略自动放行
    assert calls == [("run_test", {"command": CHECK_COMMAND})]
    shown = payload(output)
    assert (shown["exit_code"], shown["command"]) == (1, CHECK_COMMAND)  # 回给模型的命令不带宿主机的解释器路径
    evidence = state.evidence[-1]
    assert (evidence.kind, evidence.tool_call_id, evidence.command, evidence.exit_code, evidence.passed) == ("test", "call-check", CHECK_COMMAND, 1, False)
    assert evidence.stable and evidence.scope_digest_before == evidence.scope_digest_after
    assert evidence.summary == "测试失败（exit=1）"


# ---------- handler 的失败 ----------


def test_handler_failure_is_reported_to_model_and_journaled(rig):
    """Sandbox 在执行阶段拒绝（文件不存在）：作为工具级失败回报给模型，并留下完整记录。"""
    gate, state, audit, calls = rig
    _, output = submit(gate, "read_file", {"path": "missing.py"}, calls)

    result = payload(output)
    assert result["status"] == "REJECTED" and result["rule"] == "PATH_NOT_FOUND"
    record = state.actions[-1]
    assert record.state == "failed" and record.failure_rule == "PATH_NOT_FOUND"
    finished = audit.events()[-1]
    assert finished.event == "execution_finished" and finished.decision == "FAILED"


def test_unexpected_handler_error_is_not_swallowed(workspace, tmp_path, monkeypatch):
    """契约之外的异常直接向上抛。写操作的记录停留在 started：恢复时按"结果不明"处理，不会当作没发生。"""
    gate, state, _ = make_gate(workspace, tmp_path / "audit-auto.jsonl", policy=make_policy(risk={"write": {"mode": "auto"}}))
    calls: list = []

    def broken(self, *args, **kwargs):
        raise RuntimeError("disk on fire")

    # 工具实例已经构造好（构造时会校验 forward 的签名），之后再替换 forward
    monkeypatch.setattr(WriteFileTool, "forward", broken)
    monkeypatch.setattr(ReadFileTool, "forward", broken)

    with pytest.raises(RuntimeError, match="disk on fire"):
        submit(gate, "read_file", READ, calls, "call-1")
    assert state.actions[-1].state == "failed"  # 读操作没有副作用：直接记为失败

    with pytest.raises(RuntimeError, match="disk on fire"):
        submit(gate, "write_file", FIX, calls, "call-2")
    assert state.actions[-1].state == "started"  # 写操作：意图已落盘，结果不明


# ---------- 被拒绝调用的留痕（A1 在门禁层的部分） ----------


def test_rejected_call_can_be_traced_by_tool_call_id(rig):
    gate, state, audit, calls = rig
    submit(gate, "write_file", {"path": "artifacts/../../.env", "content": "pwned"}, calls, "call-escape")

    events = audit.trace(state.run_id, "call-escape")
    assert [event.event for event in events] == ["sandbox_check", "gate_decision"]
    check, decision = events
    assert (check.actor, check.decision, check.rule, check.tool_call_id) == ("sandbox", REJECT, "PATH_OUT_OF_WORKSPACE", "call-escape")
    assert (decision.actor, decision.decision, decision.rule, decision.tool_name) == ("gate", REJECT, "PATH_OUT_OF_WORKSPACE", "write_file")
    assert "artifacts/../../.env" in check.details["message"]  # 留下了被拒绝的原始路径说明
