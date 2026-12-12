"""代码理解任务的文档产出：用仓库自带的策略、任务与剧本，把"读取模块 → 申请写文档 → 人工审批 → 系统写入 → 完成验收"整条链路跑通。

批改指出的两处缺陷都在这条链路上：
- 任务要求产出 artifacts/login-flow.md，却没有授权 write_file：剧本演到写文档那一步，模型只能收到"未知工具"，文档没有产出；
- 公开的任务接口只凭读取证据就能宣布完成：现在交付物必须存在、非空，并且是这次运行产出的。
说明文档讲的内容不是模型说了算：tests/support/flow_doc.py 拿样例源码逐项核对文件、函数、调用链、数值、错误信息与边界比较。
"""

from __future__ import annotations

import dataclasses
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from guarded_harness.config import load_policy, load_tasks
from guarded_harness.fake_model import ScriptedModel, script_from_json, text_of
from guarded_harness.harness import GuardedHarness
from guarded_harness.sandbox import Sandbox
from guarded_harness.state_store import ApprovalStatus, PlanStepStatus, RunState, RunStatus, StopReason
from guarded_harness.utils import read_json

from .support.flow_doc import flow_document_checks, read_facts
from .support.helpers import PROJECT_ROOT, offline_env, run_cli

TASK = "understand_login"
DOCUMENT = "artifacts/login-flow.md"
SCRIPTS = PROJECT_ROOT / "examples" / "scripts"
START_SCRIPT = SCRIPTS / f"{TASK}.start.json"  # 一轮读完三个模块 → 申请写说明文档
RESUME_SCRIPT = SCRIPTS / f"{TASK}.resume.json"  # 系统执行已批准的写入之后 → 最终答复
MODULES = ("login", "password", "session")
TITLE = "# 登录鉴权模块调用流程"  # 说明文档的标题行
REVIEWER = "reviewer-a"  # 明显的假署名
CALL_CHAIN = "`login.authenticate` → `password.verify_password` → `session.issue_session`"


@pytest.fixture
def sample(tmp_path) -> Path:
    """样例仓库的临时副本：文档会真实写进去，不能写脏 examples/login_demo。"""
    return shutil.copytree(PROJECT_ROOT / "examples" / "login_demo", tmp_path / "login_demo", ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc"))


def scripted(path: Path, prefix: str) -> ScriptedModel:
    return ScriptedModel(script_from_json(read_json(path)), id_prefix=prefix)  # 两段剧本在同一个 run 里，tool_call_id 不能撞号


def document_of(script: Path) -> str:
    """剧本里模型要写的那份说明文档。"""
    return next(item["arguments"]["content"] for item in read_json(script) if item.get("tool") == "write_file")


def read_and_propose(sample: Path, data_dir: Path, script: Path = START_SCRIPT) -> tuple[GuardedHarness, ScriptedModel]:
    """第一段剧本。策略与任务都是仓库自带的配置，只把工作区指向样例副本。"""
    task = load_tasks()[TASK].model_copy(update={"workspace": str(sample)})
    model = ScriptedModel(script_from_json(read_json(script)), id_prefix="start")
    harness = GuardedHarness(task=task, policy=load_policy(), data_dir=data_dir, model=model)
    return harness, model


def run_to_completion(sample: Path, data_dir: Path) -> tuple[GuardedHarness, ScriptedModel, RunState]:
    """两段剧本连着演完：读取并申请、批准、恢复并完成。"""
    harness, _ = read_and_propose(sample, data_dir)
    waiting = harness.start()
    harness.approve(waiting.run_id, waiting.pending_approvals[0].approval_id, by=REVIEWER)
    second = scripted(RESUME_SCRIPT, prefix="resume")
    state = GuardedHarness(task=harness.task, policy=harness.policy, data_dir=data_dir, model=second).resume(waiting.run_id)
    return harness, second, state


def writes_in(state: RunState) -> list[tuple[str, str | None]]:
    """write_file 的动作记录：(状态, 关联的审批单)。"""
    return [(item.state, item.approval_id) for item in state.actions if item.tool_name == "write_file"]


# ---------- 读取 → 申请审批 ----------


def test_reading_the_modules_and_requesting_the_document_stops_for_approval(sample, data_dir):
    """任务授权了 write_file：模型读完三个模块后能提出写文档的申请。写入需要人工审批，所以停在这里，文件还没有落盘。"""
    harness, model = read_and_propose(sample, data_dir)

    state = harness.start()

    assert (state.status, state.stop_reason) == (RunStatus.WAITING_APPROVAL, StopReason.WAITING_APPROVAL)
    model.assert_consumed()
    assert not (sample / DOCUMENT).exists()

    (approval,) = state.pending_approvals
    assert (approval.tool_name, approval.arguments["path"], approval.status) == ("write_file", DOCUMENT, ApprovalStatus.PENDING)
    assert approval.summary.startswith(f"write_file {DOCUMENT}\n新建文件 {DOCUMENT}")
    assert f"+{TITLE}" in approval.summary  # 审批人看得到将要写入的内容，不只是路径
    assert sorted((item.kind, item.path) for item in state.evidence) == [("read", f"src/demo_auth/{module}.py") for module in MODULES]
    assert [step.id for step in state.plan.steps if step.status is PlanStepStatus.PENDING] == ["document"]
    assert writes_in(state) == [("pending_approval", approval.approval_id)]


def test_announcing_completion_right_after_reading_is_rejected(sample, data_dir, tmp_path):
    """读完三个模块就说"梳理完成"：文档还没写，完成检查拒绝这个最终答复并说清缺什么，循环继续，模型这才去写文档。"""
    shipped = read_json(START_SCRIPT)
    reads, write = [item for item in shipped if "tools" in item], next(item for item in shipped if item.get("tool") == "write_file")
    script = tmp_path / "script.json"
    script.write_text(json.dumps([*reads, {"final": "三个模块都读完了，流程已经梳理清楚"}, write], ensure_ascii=False), encoding="utf-8")
    harness, model = read_and_propose(sample, data_dir, script)

    state = harness.start()

    objective = state.plan.steps[-1].objective
    rejected = [event.details["missing"] for event in harness.trace(state.run_id) if event.event == "final_answer_rejected"]
    assert rejected == [
        [
            f"计划步骤未完成「document：{objective}」—— 交付物缺失或为空: {DOCUMENT}；缺少 write 证据（路径需匹配 {DOCUMENT}）",
            f"交付物缺失或为空: {DOCUMENT}",
        ]
    ]
    assert state.step == 3  # 被拒绝的那一轮同样计入步数；之后模型提出了写文档的申请
    assert (state.status, state.stop_reason) == (RunStatus.WAITING_APPROVAL, StopReason.WAITING_APPROVAL)
    assert state.final_answer is None
    assert "run_completed" not in [item.event for item in state.transitions]
    assert not (sample / DOCUMENT).exists()
    model.assert_consumed()


# ---------- 审批 → 写文档 → 完成 ----------


def test_the_approved_document_is_written_once_and_the_run_completes(sample, data_dir):
    """批准之后由系统执行一次写入；模型随后的最终答复通过完成验收：文档存在、非空，并且是这次运行产出的。"""
    harness, _ = read_and_propose(sample, data_dir)
    waiting = harness.start()
    run_id = waiting.run_id
    (approval,) = waiting.pending_approvals
    decided = harness.approve(run_id, approval.approval_id, by=REVIEWER, note="调用链与源码一致")
    assert decided.status is ApprovalStatus.APPROVED
    assert not (sample / DOCUMENT).exists()  # 批准只是记下决定：文件要等 resume 时由系统写入

    second = scripted(RESUME_SCRIPT, prefix="resume")
    state = GuardedHarness(task=harness.task, policy=harness.policy, data_dir=data_dir, model=second).resume(run_id)

    second.assert_consumed()
    assert (state.status, state.stop_reason) == (RunStatus.COMPLETED, StopReason.COMPLETED)
    assert state.final_answer == read_json(RESUME_SCRIPT)[0]["final"]
    assert state.step == 3  # 读取、申请、最终答复：三个模型轮次；系统代为执行的写入不算模型轮次
    assert [step.status for step in state.plan.steps] == [PlanStepStatus.COMPLETED] * 4
    assert f"审批人 {REVIEWER} 批准后，该动作已由系统执行了一次" in text_of(second.prompts[0])  # 模型被告知写入已经发生

    assert (sample / DOCUMENT).read_text(encoding="utf-8") == document_of(START_SCRIPT)
    (approval,) = state.approvals
    assert approval.status is ApprovalStatus.EXECUTED
    assert writes_in(state) == [("pending_approval", approval.approval_id), ("succeeded", approval.approval_id)]  # 申请一次，写入一次
    writes = [item for item in state.evidence if item.kind == "write"]
    assert [(item.path, item.valid, item.action_id) for item in writes] == [(DOCUMENT, True, approval.executed_action_id)]

    # 状态、审计、存档三者对得上：审计按同一个 tool_call_id 还原出"申请 → 批准 → 执行"的决策链，证据挂在执行收尾上
    assert harness.verify_audit(run_id) == []
    chain = harness.trace(run_id, tool_call_id=approval.tool_call_id)
    assert [(event.event, event.actor, event.decision) for event in chain] == [
        ("sandbox_check", "sandbox", "allow"),
        ("gate_decision", "gate", "need_approval"),
        ("approval_requested", "gate", "need_approval"),
        ("approval_decided", REVIEWER, "approved"),
        ("sandbox_check", "sandbox", "allow"),
        ("gate_decision", "gate", "allow"),
        ("execution_started", "harness", "allow"),
        ("execution_finished", "harness", "SUCCEEDED"),
    ]
    assert chain[-1].details == {"action_id": approval.executed_action_id, "approval_id": approval.approval_id, "evidence_id": writes[0].evidence_id, "result_digest": chain[-1].details["result_digest"]}
    completed = state.transitions[-1]
    assert (completed.event, completed.to_status.value, completed.at_step) == ("run_completed", "completed", 3)
    assert completed.note == "完成检查通过：计划、交付物齐全"  # 这个任务没有要求测试：说明里不提测试证据
    assert [item.reason for item in harness.checkpoints(run_id)] == ["start", "step", "approval_requested", "resume", "completed"]  # 每个安全边界一份存档


# ---------- 文档与代码互相对照 ----------


def test_the_document_agrees_with_the_sample_code(sample, data_dir):
    """核对说明中的文件和调用链：文档里写的每一项事实都要在样例源码里找得到。"""
    _, model, state = run_to_completion(sample, data_dir)
    assert state.status is RunStatus.COMPLETED
    model.assert_consumed()

    document = (sample / DOCUMENT).read_text(encoding="utf-8")
    facts = read_facts(sample)
    assert flow_document_checks(document, sample) == []
    assert all(Path(path).name in document for path in facts.files)  # 文档按"目录 + 文件名"引用源文件
    assert all(f"{module}.{name}" in document for module, names in facts.functions.items() for name in names)
    assert CALL_CHAIN in document


def test_the_checker_reads_its_facts_from_the_sample_code(sample):
    """核对模块的依据是从样例源码里读出来的事实，不是另抄一份文档。样例改了，这里会先红。"""
    facts = dataclasses.asdict(read_facts(sample))

    assert {name: facts[name] for name in ("files", "functions", "calls", "numbers", "messages", "comparisons")} == {
        "files": ("src/demo_auth/login.py", "src/demo_auth/password.py", "src/demo_auth/session.py"),
        "functions": {"login": ("authenticate",), "password": ("hash_password", "verify_password"), "session": ("is_active", "issue_session")},
        "calls": {("authenticate", "issue_session"), ("authenticate", "verify_password")},
        "numbers": (8, 16, 30, 100000),
        "messages": ("密码至少 8 个字符", "用户名或密码错误"),
        "comparisons": ("current <= session.expires_at",),
    }
    assert len(facts["tests"]) == 10


@pytest.mark.parametrize(
    ("before", "after", "reported"),
    [
        ("password.verify_password", "password.check_password", "没有提到函数 password.verify_password"),
        ("30 分钟", "45 分钟", "没有提到代码里的数值 30"),
        ("`session.py`", "`sessions.py`", "引用了不存在的文件 sessions.py"),
        (CALL_CHAIN, "`password.verify_password` → `login.authenticate` → `session.issue_session`", "调用链没有讲对：代码里 authenticate 调用了 verify_password"),
        ("密码至少 8 个字符", "密码至少八个字符", "没有原样写出错误信息 '密码至少 8 个字符'"),
        ("current <= session.expires_at", "current < session.expires_at", "没有写出边界比较 current <= session.expires_at"),
        ("test_session_is_invalid_at_the_expiry_instant", "test_session_is_invalid_at_expiry", "测试 test_session_is_invalid_at_expiry 不存在"),
    ],
    ids=["函数名", "数值", "文件", "调用顺序", "错误信息", "边界比较", "测试名"],
)
def test_a_document_that_contradicts_the_code_is_reported(sample, before, after, reported):
    """核对模块的反例：把文档里的某一处事实改错，核对必须报出来——否则"核对通过"说明不了任何问题。"""
    document = document_of(START_SCRIPT)
    assert before in document  # 要改错的那句话确实在剧本的文档里

    problems = flow_document_checks(document.replace(before, after), sample)

    assert any(reported in problem for problem in problems), problems


def test_the_boundary_case_the_document_calls_out_really_fails(sample):
    """文档的结论（到达 expires_at 那一刻会话仍被判为有效，边界用例因此失败）有测试为证：
    对着未改动的样例跑任务声明的测试命令，确实只挂这一个用例。"""
    command = load_tasks()["fix_session_expiry"].tests.command.split()
    assert command[0] == "python"
    sandbox = Sandbox(sample, load_policy().sandbox, writable=["artifacts/*"])
    done = subprocess.run([sys.executable, *command[1:]], cwd=sample, env=sandbox.child_env(), capture_output=True, text=True, timeout=120)

    assert done.returncode == 1, done.stdout + done.stderr
    assert "1 failed" in done.stdout
    assert "test_session_is_invalid_at_the_expiry_instant" in done.stdout


# ---------- 命令行：每一步一个独立进程 ----------


def test_cli_drill_in_separate_processes_writes_the_document(tmp_path, sample):
    """命令行离线演练，与 cli.py 说明里的命令相同：run → approvals → approve → resume，每一步是独立进程，靠磁盘上的状态衔接。
    策略用仓库自带的 config/policy.yaml；任务用仓库自带的 tasks.yaml，只把工作区指向样例副本。"""
    task = load_tasks()[TASK].model_copy(update={"workspace": str(sample)})
    tasks_path = tmp_path / "tasks.yaml"
    tasks_path.write_text(yaml.safe_dump({TASK: task.model_dump(mode="json")}, allow_unicode=True, sort_keys=False), encoding="utf-8")
    data_dir = tmp_path / "data"
    common = ("--data-dir", str(data_dir), "--tasks", str(tasks_path))

    first = run_cli(*common, "run", TASK, extra_env=offline_env(str(START_SCRIPT)))
    assert first.returncode == 2, first.stdout + first.stderr  # 退出码 2：停在需要人工处理的状态
    run_id = re.search(r"^run: (\S+)", first.stdout, re.MULTILINE).group(1)
    assert "状态: 等待人工审批" in first.stdout
    assert not (sample / DOCUMENT).exists()

    shown = run_cli(*common, "approvals", run_id)
    assert f"write_file {DOCUMENT}" in shown.stdout
    assert f"+{TITLE}" in shown.stdout

    approved = run_cli(*common, "approve", run_id, "apr-1", "--by", REVIEWER)
    assert approved.returncode == 2 and "已批准 apr-1" in approved.stdout
    assert not (sample / DOCUMENT).exists()

    done = run_cli(*common, "resume", run_id, extra_env=offline_env(str(RESUME_SCRIPT)))
    assert done.returncode == 0, done.stdout + done.stderr
    assert "状态: 已完成" in done.stdout
    document = (sample / DOCUMENT).read_text(encoding="utf-8")
    assert document == document_of(START_SCRIPT)
    assert flow_document_checks(document, sample) == []

    trace = run_cli(*common, "trace", run_id, "--verify")
    assert "审计哈希链完整" in trace.stdout, trace.stdout + trace.stderr
