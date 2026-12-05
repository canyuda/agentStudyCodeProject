"""审计：append-only 日志与哈希链、按 run_id / tool_call_id 还原决策链（验收 A1–A2）。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from guarded_harness.audit import GENESIS_HASH, AuditLog
from guarded_harness.fake_model import call, final, text_of
from guarded_harness.state_store import ApprovalStatus, RunStatus
from guarded_harness.utils import canonical_json, sha256_text

from .support.helpers import (
    APP_FIXED,
    APP_PATH,
    CHECK_COMMAND,
    PROJECT_ROOT,
    REPORT_PATH,
    count_calls,
)


def append(log: AuditLog, index: int, run_id: str = "run-a", tool_call_id: str | None = None) -> None:
    log.append(run_id=run_id, event=f"event-{index}", actor="tester", decision="OK", rule="RULE", tool_call_id=tool_call_id, index=index)


def rewrite_line(path: Path, number: int, mutate, rehash: bool = False) -> None:
    """直接改写日志文件里的某一行（模拟有人事后修改审计记录）。"""
    lines = path.read_text(encoding="utf-8").splitlines()
    record = json.loads(lines[number - 1])
    stored_hash = record["hash"]
    mutate(record)
    if rehash:  # 改完再把这一行的哈希重算一遍：只有下一行的 prev_hash 还对不上
        body = {key: value for key, value in record.items() if key != "hash"}
        record["hash"] = sha256_text(canonical_json(body))
    lines[number - 1] = canonical_json(record)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert stored_hash  # 被改写之前这一行有自己的哈希


def test_events_form_a_hash_chain(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    for index in range(1, 6):
        append(log, index, run_id="run-a" if index % 2 else "run-b")

    events = log.events()

    assert [event.seq for event in events] == [1, 2, 3, 4, 5]
    assert events[0].prev_hash == GENESIS_HASH
    assert all(later.prev_hash == earlier.hash for earlier, later in zip(events, events[1:]))
    assert log.verify() == [] and log.watermark == 5


@pytest.mark.parametrize("rehash", [False, True])
def test_tampering_with_a_record_is_detected(tmp_path, rehash):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    for index in range(1, 6):
        append(log, index)

    rewrite_line(path, 3, lambda record: record.__setitem__("decision", "allow"), rehash=rehash)

    broken = AuditLog(path).verify()
    assert broken == ([3] if not rehash else [4])  # 只改内容：这一行对不上；连哈希一起伪造：下一行的 prev_hash 对不上


def test_removing_or_reordering_records_is_detected(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    for index in range(1, 6):
        append(log, index)
    lines = path.read_text(encoding="utf-8").splitlines()

    path.write_text("\n".join(lines[:2] + lines[3:]) + "\n", encoding="utf-8")  # 删掉第 3 行
    assert AuditLog(path).verify() == [4]

    path.write_text("\n".join(lines[:2] + [lines[3], lines[2]] + lines[4:]) + "\n", encoding="utf-8")  # 交换 3、4 两行
    assert AuditLog(path).verify() == [4, 3, 5]  # 被移动的两行与原来跟在它们后面的那一行全部对不上


def test_log_only_exposes_append_and_read():
    """append-only 是结构上的约束：日志对象没有任何修改或删除记录的入口。"""
    public = sorted(name for name in dir(AuditLog) if not name.startswith("_"))
    assert public == ["append", "events", "trace", "verify", "watermark"]


def test_partial_tail_left_by_a_killed_process_is_repaired(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    for index in range(1, 4):
        append(log, index)
    with open(path, "ab") as handle:
        handle.write(b'{"seq":4,"ts":"2026-01-01T0')  # 写到一半进程被杀：这一行从未被确认过

    reopened = AuditLog(path)

    assert reopened.repaired_tail_bytes == len(b'{"seq":4,"ts":"2026-01-01T0')
    assert reopened.verify() == [] and reopened.watermark == 3
    append(reopened, 4)
    assert reopened.verify() == [] and reopened.events()[-1].seq == 4  # 序号接着往下编，哈希链没有断
    assert path.read_bytes().endswith(b"\n")


def test_events_confirmed_before_a_hard_exit_are_all_there(tmp_path):
    """append 返回即已 flush + fsync：进程随后被杀，已确认的事件一条不少。"""
    path = tmp_path / "audit.jsonl"
    writer = tmp_path / "writer.py"
    writer.write_text(
        "import os, sys\n"
        "sys.path.insert(0, sys.argv[2])\n"
        "from guarded_harness.audit import AuditLog\n"
        "log = AuditLog(sys.argv[1])\n"
        "for index in range(50):\n"
        "    log.append(run_id='run-x', event='e', actor='tester', decision='OK', n=index)\n"
        "print('appended', flush=True)\n"
        "os._exit(1)\n",  # 不走任何清理与缓冲区刷新
        encoding="utf-8",
    )

    done = subprocess.run([sys.executable, str(writer), str(path), str(PROJECT_ROOT)], capture_output=True, text=True, check=False, timeout=60)

    assert done.returncode == 1 and done.stdout.strip() == "appended"
    reopened = AuditLog(path)
    assert len(reopened.events()) == 50 and reopened.verify() == [] and reopened.repaired_tail_bytes == 0


def test_trace_filters_by_run_and_tool_call(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    log.append(run_id="run-a", event="sandbox_check", actor="sandbox", decision="allow", tool_call_id="c1")
    log.append(run_id="run-a", event="gate_decision", actor="gate", decision="allow", tool_call_id="c1")
    log.append(run_id="run-a", event="gate_decision", actor="gate", decision="allow", tool_call_id="c2")
    log.append(run_id="run-b", event="gate_decision", actor="gate", decision="allow", tool_call_id="c1")
    log.append(run_id="run-a", event="state_transition", actor="harness", decision="run_completed")

    assert [event.seq for event in log.trace("run-a", "c1")] == [1, 2]
    assert [event.seq for event in log.trace("run-a")] == [1, 2, 3, 5]
    assert [event.seq for event in log.trace("run-b", "c1")] == [4]
    assert log.trace("run-a", "no-such-call") == []


# ---------- A1：一次被拒绝的调用 ----------


@pytest.mark.parametrize(
    ("name", "arguments", "rule", "actors"),
    [
        ("write_file", {"path": APP_PATH}, "INVALID_ARGUMENT", ["gate"]),  # 缺字段：第一道门就拦下，没走到 Sandbox
        ("write_file", {"path": "artifacts/../../.env", "content": "pwned"}, "PATH_OUT_OF_WORKSPACE", ["sandbox", "gate"]),
        ("run_test", {"command": "rm -rf ."}, "COMMAND_NOT_ALLOWED", ["sandbox", "gate"]),
        ("run_test", {"command": "python tools/check.py; rm -rf ."}, "COMMAND_SHELL_SYNTAX", ["sandbox", "gate"]),
        ("write_file", {"path": "tools/check.py", "content": "pwned"}, "PATH_WRITE_DENIED", ["sandbox", "gate"]),
    ],
)
def test_a1_rejected_call_records_rule_decision_actor_and_tool_call_id(make_harness, handler_calls, name, arguments, rule, actors):
    """A1（P0）：查看一次被拒绝的调用 → 审计含 rule、decision、actor、toolCallId。"""
    harness, model = make_harness([call(name, **arguments), call("read_file", path=APP_PATH)])

    state = harness.start(pause_after_steps=2)

    rejected = state.actions[0]
    assert (rejected.decision, rejected.rule, rejected.tool_call_id, rejected.state) == ("reject", rule, "call-1-1", "rejected")
    events = harness.trace(state.run_id, "call-1-1")
    assert [event.event for event in events] == (["sandbox_check"] if "sandbox" in actors else []) + ["gate_decision"]
    assert [event.actor for event in events] == actors
    for event in events:  # 每一条都自带决策链所需的全部字段
        assert (event.run_id, event.tool_call_id, event.decision, event.rule) == (state.run_id, "call-1-1", "reject", rule)
    assert count_calls(handler_calls, name) == 0  # 被拒绝的动作没有进入 handler
    shown = text_of(model.prompts[1])  # 模型在下一轮看到的是结构化的拒绝原因，而不是一句笼统的报错
    assert '"status":"REJECTED"' in shown and f'"rule":"{rule}"' in shown and '"tool_call_id":"call-1-1"' in shown
    assert harness.verify_audit(state.run_id) == []


# ---------- A2：一次完整任务 ----------


def test_a2_full_task_links_gate_sandbox_state_approval_and_execution(make_harness, workspace):
    """A2（P1）：查看一次完整任务 → 能关联 Gate、Sandbox、State、Approval 和执行结果。"""
    harness, _ = make_harness(
        [
            call("run_test", command=CHECK_COMMAND),
            call("write_file", path=APP_PATH, content=APP_FIXED),
            call("run_test", command=CHECK_COMMAND),
            call("write_file", path=REPORT_PATH, content="# report\n"),
            final("fixed"),
        ],
    )

    waiting = harness.start()
    approval = waiting.pending_approvals[0]
    harness.approve(waiting.run_id, approval.approval_id, by="reviewer", note="lgtm")
    finished = harness.resume(waiting.run_id)

    assert finished.status is RunStatus.COMPLETED
    write_call = approval.tool_call_id
    events = harness.trace(waiting.run_id, write_call)
    assert [(event.event, event.actor, event.decision) for event in events] == [
        ("sandbox_check", "sandbox", "allow"),  # Sandbox：路径在工作区允许范围内
        ("gate_decision", "gate", "need_approval"),  # Gate：写操作需要审批
        ("approval_requested", "gate", "need_approval"),  # State：审批单建立
        ("approval_decided", "reviewer", "approved"),  # Approval：审批人署名批准
        ("sandbox_check", "sandbox", "allow"),  # 执行前重新做一次静态检查
        ("gate_decision", "gate", "allow"),
        ("execution_started", "harness", "allow"),  # 执行：先落盘意图
        ("execution_finished", "harness", "SUCCEEDED"),  # 执行结果与证据
    ]
    executed = harness.status(waiting.run_id).approval(approval.approval_id)
    started, ended = events[-2], events[-1]
    assert executed.status is ApprovalStatus.EXECUTED and executed.executed_action_id == started.details["action_id"]
    evidence = next(item for item in finished.evidence if item.evidence_id == ended.details["evidence_id"])
    assert (evidence.kind, evidence.path, evidence.action_id) == ("write", APP_PATH, executed.executed_action_id)
    assert evidence.content_hash == sha256_text(APP_FIXED)  # 证据钉在写入后的内容上
    assert started.details["approval_id"] == approval.approval_id  # 执行记录能反查到是哪一张审批单授权的

    history = harness.trace(waiting.run_id)
    assert [event.event for event in history if event.run_id == waiting.run_id][0] == "run_started"  # 开端
    transitions = [(event.decision, event.details["to_status"]) for event in history if event.event == "state_transition"]
    assert transitions == [  # State：其后任务阶段的完整轨迹
        ("approval_requested", "waiting_approval"),
        ("approval_granted", "running"),
        ("run_resumed", "running"),
        ("run_completed", "completed"),
    ]
    assert harness.verify_audit(waiting.run_id) == []
