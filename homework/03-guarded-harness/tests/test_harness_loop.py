"""主循环：Harness 驱动 smolagents 跑完一个任务，以及循环途中的各种停止路径（验收 G2–G4、S4）。

取消、暂停、Ctrl-C 都用真实进程与真实信号验证：命令行进程是独立启动的，被终止的进程组是真实存在的。
"""

from __future__ import annotations

import json
import re
import signal
import threading
import time
from pathlib import Path

import pytest
from smolagents.utils import AgentGenerationError

from guarded_harness import harness as harness_module
from guarded_harness.audit import AuditLog
from guarded_harness.config import Policy, TaskSpec
from guarded_harness.fake_model import ScriptedModel, call, plain, text_of
from guarded_harness.gate import ALREADY_APPLIED, FAILED, REPEATED_ACTION
from guarded_harness.harness import ApprovalNotPending, GuardedHarness, RunTerminal
from guarded_harness.state_store import ApprovalStatus, IllegalTransition, RunLocked, RunStatus, StateStore, StopReason

from .support.helpers import (
    APP_BUGGY,
    APP_FIXED,
    APP_PATH,
    CHECK,
    CHECK_COMMAND,
    DONE,
    FIX,
    GOLDEN_SCRIPT,
    NOTE,
    NOTE_CALL,
    NOTE_PATH,
    READ,
    REPORT,
    REPORT_CALL,
    REPORT_PATH,
    SPAWN_COMMAND,
    assert_group_is_dead,
    count_calls,
    inspect_task,
    kill_tree,
    make_policy,
    make_task,
    offline_env,
    read_app,
    run_cli,
    scenario,
    spawn_policy,
    start_cli,
    start_driver,
    tree_started,
    wait_for_run,
    wait_until,
    write_cli_config,
    write_json_script,
)

# 跑 2 秒才结束的命令：给"执行途中从外部介入"留出确定的时间窗口
SLEEPY = """\
import pathlib
import time

out = pathlib.Path("out")
out.mkdir(exist_ok=True)
(out / "started").write_text("started", encoding="utf-8")
time.sleep(2)
print("PASS: sleepy")
"""
IGNORED_WITH_OUT = [".git/*", "__pycache__/*", "*.pyc", ".pytest_cache/*", ".DS_Store", "out/*"]  # 命令在 out/ 下写的运行噪声不参与工作区摘要
CHECK_RULE = {"name": "check", "argv_prefix": ["python", "tools/check.py"]}


def tool(name: str, **arguments) -> dict:
    """JSON 剧本里的一轮单个工具调用。"""
    return {"tool": name, "arguments": arguments}


def reborn(harness: GuardedHarness, model: ScriptedModel, data_dir: Path) -> tuple[GuardedHarness, ScriptedModel]:
    """换一个新的 Harness 实例和新的模型对象接着驱动（相当于换了一个进程）：状态只可能来自磁盘上的存档。"""
    successor = ScriptedModel(list(model.script[model.cursor :]), tokens_per_step=model.tokens_per_step)
    return GuardedHarness(task=harness.task, policy=harness.policy, data_dir=data_dir, model=successor), successor


def known_run(run_id: str, monkeypatch, *, data_dir: Path, task: TaskSpec, policy: Policy, script: list) -> GuardedHarness:
    """构造一个 run_id 可以预先知道的 Harness：另一个线程要发起取消或暂停，必须先知道操作哪个 run。"""
    monkeypatch.setattr(harness_module, "new_run_id", lambda: run_id)
    return GuardedHarness(task=task, policy=policy, data_dir=data_dir, model=ScriptedModel(list(script)))


def in_thread(action) -> dict:
    """在后台线程里执行一次人工介入。线程里的异常不会自己传到主线程：收集起来，由调用方断言。"""
    outcome: dict = {"error": None}

    def run() -> None:
        try:
            action()
        except BaseException as exc:  # noqa: BLE001 - 这里只负责把异常带回去，由调用方断言
            outcome["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    return outcome


def run_id_of(output: str) -> str:
    """命令行打印的状态首行：run: <run_id>   任务: ..."""
    return re.search(r"^run: (run-\S+)", output, re.MULTILINE).group(1)


def install_sleepy(workspace: Path) -> Policy:
    (workspace / "tools" / "sleepy.py").write_text(SLEEPY, encoding="utf-8")
    sleepy_rule = {"name": "sleepy", "argv_prefix": ["python", "tools/sleepy.py"]}
    return make_policy(sandbox={"commands": [CHECK_RULE, sleepy_rule], "command_timeout_s": 20, "ignored_paths": IGNORED_WITH_OUT})


# ---------- 主循环跑通一个任务 ----------


def test_a_task_runs_to_completion_across_an_approval_and_a_fresh_harness(make_harness, data_dir, handler_calls, workspace):
    """合规轨迹：读到缺陷 → 复现 → 申请修复（停下等审批）→ 批准后由系统执行 → 验证 → 写报告 → 完成检查通过。"""
    harness, model = make_harness(GOLDEN_SCRIPT)

    waiting = harness.start()

    assert (waiting.status, waiting.stop_reason, waiting.step) == (RunStatus.WAITING_APPROVAL, StopReason.WAITING_APPROVAL, 3)
    assert len(model.prompts) == 3  # 停下之后不再有任何模型调用
    harness.approve(waiting.run_id, waiting.pending_approvals[0].approval_id, by="reviewer", note="lgtm")

    fresh, successor = reborn(harness, model, data_dir)
    state = fresh.resume(waiting.run_id)

    assert state.status is RunStatus.COMPLETED and state.final_answer == DONE[1]["answer"]
    assert read_app(workspace) == APP_FIXED and (workspace / REPORT_PATH).read_text(encoding="utf-8") == REPORT
    assert [keywords["path"] for name, _, keywords in handler_calls if name == "write_file"] == [APP_PATH, REPORT_PATH]  # 每个写入只发生一次
    assert state.budget.used_tool_calls == 5 and state.step == 6  # 6 轮模型调用、5 次真实工具执行
    assert [step.status.value for step in state.plan.steps] == ["completed"] * 4
    assert fresh.verify_audit(state.run_id) == []
    successor.assert_consumed()


def test_g2_third_identical_call_in_a_row_is_intercepted_before_execution(inspect_run, handler_calls):
    """G2（P0）：连续三次相同工具和参数 → 第三次执行前拦截，handler 只执行两次。"""
    harness, model = inspect_run([READ, READ, READ, NOTE_CALL, DONE])

    state = harness.start()

    assert state.status is RunStatus.COMPLETED
    assert count_calls(handler_calls, "read_file") == 2
    assert (state.actions[2].state, state.actions[2].rule) == ("rejected", REPEATED_ACTION)
    shown = text_of(model.prompts[3])
    assert '"status":"REJECTED"' in shown and f'"rule":"{REPEATED_ACTION}"' in shown and "请换一种做法" in shown


# ---------- G3 / G4：审批 ----------


def test_g3_unapproved_write_pauses_the_run_and_leaves_the_file_untouched(make_harness, workspace, handler_calls):
    """G3（P0）：未审批的写操作 → WAITING_APPROVAL，目标文件不变。"""
    harness, model = make_harness(GOLDEN_SCRIPT)

    state = harness.start()

    assert (state.status, state.stop_reason) == (RunStatus.WAITING_APPROVAL, StopReason.WAITING_APPROVAL)
    assert read_app(workspace) == APP_BUGGY and count_calls(handler_calls, "write_file") == 0
    (approval,) = state.pending_approvals
    assert (approval.tool_name, approval.status) == ("write_file", ApprovalStatus.PENDING)
    assert approval.summary.splitlines()[0] == f"write_file {APP_PATH}"
    assert "-    return a - b  # BUG" in approval.summary and "+    return a + b" in approval.summary  # 审批人看到的是 diff
    request = state.actions[-1]
    assert (request.state, request.approval_id) == ("pending_approval", approval.approval_id)  # 申请记录能对上审批单
    assert count_calls(handler_calls, "run_test") == 1 and len(model.prompts) == 3


def test_g4_approved_write_executes_exactly_once_and_any_replay_is_refused(make_harness, workspace, handler_calls):
    """G4（P0）：审批后重复执行同一调用 → 第一次只执行一次，第二次拒绝，不重复写入。"""
    harness, model = make_harness([CHECK, FIX, FIX, CHECK, REPORT_CALL, DONE])  # 恢复之后，模型把同一个写操作又提了一遍

    waiting = harness.start()
    approval = waiting.pending_approvals[0]
    harness.approve(waiting.run_id, approval.approval_id, by="reviewer", note="lgtm")
    with pytest.raises(ApprovalNotPending):  # 同一张审批单不能批准两次
        harness.approve(waiting.run_id, approval.approval_id, by="reviewer")
    state = harness.resume(waiting.run_id)

    assert state.status is RunStatus.COMPLETED
    assert [keywords["path"] for name, _, keywords in handler_calls if name == "write_file"] == [APP_PATH, REPORT_PATH]  # 修复只执行了一次
    replay = next(item for item in state.actions if item.rule == ALREADY_APPLIED)
    assert (replay.tool_call_id, replay.state, replay.rule) == ("call-3-1", "rejected", ALREADY_APPLIED)
    assert "批准后，该动作已由系统执行了一次" in text_of(model.prompts[2])  # 模型先知道系统已经替它执行
    assert f'"rule":"{ALREADY_APPLIED}"' in text_of(model.prompts[3])  # 再知道自己的重复提交被拒绝
    executed = state.approval(approval.approval_id)
    assert executed.status is ApprovalStatus.EXECUTED and state.action(executed.executed_action_id).state == "succeeded"
    events = [(event.event, event.actor, event.decision) for event in harness.trace(state.run_id, approval.tool_call_id)]
    assert events == [
        ("sandbox_check", "sandbox", "allow"),
        ("gate_decision", "gate", "need_approval"),
        ("approval_requested", "gate", "need_approval"),
        ("approval_decided", "reviewer", "approved"),
        ("sandbox_check", "sandbox", "allow"),
        ("gate_decision", "gate", "allow"),
        ("execution_started", "harness", "allow"),
        ("execution_finished", "harness", "SUCCEEDED"),
    ]
    model.assert_consumed()


def test_rejected_approval_stops_the_run_and_tells_the_model_who_refused(make_harness, workspace, handler_calls):
    other_fix = APP_FIXED + "# second attempt\n"

    harness, model = make_harness([CHECK, FIX, call("write_file", path=APP_PATH, content=other_fix), CHECK, REPORT_CALL, DONE])

    waiting = harness.start()
    approval = waiting.pending_approvals[0]
    harness.reject(waiting.run_id, approval.approval_id, by="reviewer", note="不要改这一行，换种写法")

    state = harness.status(waiting.run_id)

    assert (state.status, state.stop_reason) == (RunStatus.SUSPENDED, StopReason.APPROVAL_REJECTED)  # 不驱动模型，以明确原因停下
    assert read_app(workspace) == APP_BUGGY and count_calls(handler_calls, "write_file") == 0  # 被拒绝的动作从未发生
    assert state.approval(approval.approval_id).decided_by == "reviewer"

    retrying = harness.resume(state.run_id)  # 再次恢复：模型得知是谁、为什么拒绝，换了一种写法重新申请

    assert retrying.status is RunStatus.WAITING_APPROVAL and read_app(workspace) == APP_BUGGY
    shown = text_of(model.prompts[2])  # 恢复后的第一轮：系统把审批决定转达给模型
    assert "审批人 reviewer 拒绝了这个动作，它从未被执行" in shown and "不要改这一行，换种写法" in shown
    harness.approve(state.run_id, retrying.pending_approvals[0].approval_id, by="reviewer", note="this one is fine")

    finished = harness.resume(state.run_id)

    assert finished.status is RunStatus.COMPLETED and read_app(workspace) == other_fix
    model.assert_consumed()


def test_resume_after_a_rejected_final_answer_restores_what_the_model_saw(make_harness, data_dir):
    """被拒绝的最终答复留在对话记忆里：恢复之后模型仍然看得到当时的缺失清单（存档里的错误要能原样还原）。"""
    harness, model = make_harness([call("final_answer", answer="done"), *GOLDEN_SCRIPT])

    state = harness.start(pause_after_steps=1)
    assert state.status is RunStatus.SUSPENDED and state.final_answer is None

    fresh, successor = reborn(harness, model, data_dir)
    state = fresh.resume(state.run_id)

    assert state.status is RunStatus.WAITING_APPROVAL and state.step == 4
    shown = text_of(successor.prompts[0])
    assert "FINAL_REJECTED" in shown and "交付物缺失或为空: artifacts/fix-report.md" in shown
    assert not [event for event in fresh.trace(state.run_id) if event.event == "model_turn_failed"]  # 被拒绝的最终答复只记 final_answer_rejected，不重复记


def test_a_model_turn_with_no_valid_tool_call_is_audited_and_the_loop_continues(make_harness):
    """模型某一轮只回了文字、没有工具调用：错误回给模型、循环继续。这是 Harness 的一次决定，审计里要留痕。"""
    harness, model = make_harness([plain("I'll fix it now."), *GOLDEN_SCRIPT])
    waiting = harness.start()
    harness.approve(waiting.run_id, waiting.pending_approvals[0].approval_id, by="reviewer")
    state = harness.resume(waiting.run_id)

    failed = [event for event in harness.trace(state.run_id) if event.event == "model_turn_failed"]
    assert [(event.step, event.actor, event.decision, event.rule) for event in failed] == [(1, "harness", FAILED, "AgentParsingError")]
    assert "does not contain any JSON blob" in failed[0].details["message"]
    assert (state.status, state.step) == (RunStatus.COMPLETED, 7)  # 那一轮没有被当成最终答复，也没有让运行失败
    model.assert_consumed()


# ---------- S4：取消与暂停作用到真实进程 ----------


def test_s4_cancel_terminates_the_running_process_group_and_stops_at_the_boundary(spawn_workspace, data_dir, monkeypatch, handler_calls):
    run_id = "run-cancel0001"
    harness = known_run(
        run_id,
        monkeypatch,
        data_dir=data_dir,
        task=make_task(spawn_workspace),
        policy=Policy.model_validate(spawn_policy()),
        script=[call("run_test", command=SPAWN_COMMAND), CHECK, FIX, REPORT_CALL, DONE],
    )
    seen: dict = {}

    def cancel_once_running() -> None:
        assert wait_until(lambda: tree_started(spawn_workspace), timeout=10), "进程树没有启动"
        seen["state"] = harness.cancel(run_id, by="operator", reason="taking too long")

    outcome = in_thread(cancel_once_running)
    state = harness.start()

    assert outcome["error"] is None, outcome["error"]
    assert seen["state"].status is RunStatus.RUNNING  # 另一个执行流只能发信号：状态迁移由驱动进程在安全边界完成
    assert (state.status, state.stop_reason) == (RunStatus.CANCELLED, StopReason.CANCELLED)
    assert state.transitions[-1].note == "用户取消（operator（taking too long））"
    assert state.evidence[-1].passed is None and "被取消" in state.evidence[-1].summary  # 没跑完的命令不算通过
    assert len(harness.model.prompts) == 1 and count_calls(handler_calls, "write_file") == 0  # 取消之后模型没有被再次调用，后续动作都没发生
    assert read_app(spawn_workspace) == APP_BUGGY
    assert_group_is_dead(spawn_workspace)
    assert harness.verify_audit(run_id) == []
    assert harness.checkpoints(run_id)[-1].reason == "cancelled"


def test_s4_cancel_from_another_process_stops_the_driver_and_kills_the_process_group(tmp_path, data_dir, spawn_workspace):
    driver = start_driver(
        tmp_path / "cancel.json",
        scenario("cancel", "start", workspace=str(spawn_workspace), data_dir=str(data_dir), policy=spawn_policy(), task=make_task(spawn_workspace).model_dump(mode="json")),
    )
    try:
        run_id = wait_for_run(data_dir)
        assert wait_until(lambda: tree_started(spawn_workspace), timeout=15), "驱动进程没有启动进程树"

        signalled = run_cli("--data-dir", str(data_dir), "cancel", run_id, "--by", "operator", "--reason", "too slow")

        assert signalled.returncode == 2 and "已发出取消信号" in signalled.stdout, signalled.stdout + signalled.stderr
        out, err = driver.communicate(timeout=30)
    finally:
        if driver.poll() is None:
            driver.kill()
        kill_tree(spawn_workspace)

    assert driver.returncode == 1, err  # 取消：与命令行的退出码约定一致
    result = json.loads(out.strip().splitlines()[-1])
    assert (result["run_id"], result["status"], result["stop_reason"]) == (run_id, "cancelled", "cancelled")
    state = StateStore(data_dir).load(run_id)
    assert state.transitions[-1].note == "用户取消（operator（too slow））"  # 谁取消了它，记在状态里
    assert_group_is_dead(spawn_workspace)


def test_pause_request_takes_effect_at_the_next_safe_boundary(workspace, data_dir, monkeypatch):
    policy = install_sleepy(workspace)
    run_id = "run-pause00001"
    harness = known_run(
        run_id,
        monkeypatch,
        data_dir=data_dir,
        task=inspect_task(workspace, allowed_tools=["read_file", "write_file", "run_test"]),
        policy=policy,
        script=[call("run_test", command="python tools/sleepy.py"), READ, NOTE_CALL, DONE],
    )
    seen: dict = {}

    def pause_once_running() -> None:
        assert wait_until(lambda: (workspace / "out" / "started").exists(), timeout=10), "命令没有开始执行"
        seen["state"] = harness.pause(run_id, by="operator", reason="checking something")

    outcome = in_thread(pause_once_running)
    state = harness.start()

    assert outcome["error"] is None, outcome["error"]
    assert seen["state"].status is RunStatus.RUNNING
    assert (state.status, state.stop_reason, state.step) == (RunStatus.SUSPENDED, StopReason.PAUSED, 1)
    assert state.transitions[-1].note == "在安全边界暂停（operator（checking something））"
    assert len(harness.model.prompts) == 1

    state = harness.resume(run_id)  # 暂停是可恢复的：从存档接着跑

    assert state.status is RunStatus.COMPLETED and state.step == 4
    harness.model.assert_consumed()


# ---------- 停止，但不伪装成功 ----------


def test_model_failure_ends_the_run_with_model_error_and_keeps_the_evidence(make_harness):
    harness, _ = make_harness([CHECK, RuntimeError("provider is down"), FIX])

    with pytest.raises(AgentGenerationError):
        harness.start()
    state = harness.list_runs()[0]

    assert (state.status, state.stop_reason) == (RunStatus.FAILED, StopReason.MODEL_ERROR)
    assert "模型调用失败" in state.transitions[-1].note and "provider is down" in state.transitions[-1].note
    assert state.step == 1 and len(state.evidence) == 1  # 失败之前已经落盘的进度都还在
    assert state.final_answer is None
    assert harness.checkpoints(state.run_id)[-1].reason == "run_failed"


def test_unexpected_internal_error_fails_the_run_and_is_not_swallowed(make_harness, monkeypatch):
    def explode(*args, **kwargs):
        raise RuntimeError("bug in harness")

    monkeypatch.setattr(harness_module, "collect_facts", explode)
    harness, _ = make_harness([CHECK])

    with pytest.raises(RuntimeError, match="bug in harness"):
        harness.start()
    state = harness.list_runs()[0]

    assert (state.status, state.stop_reason) == (RunStatus.FAILED, StopReason.INTERNAL_ERROR)
    assert "RuntimeError: bug in harness" in state.transitions[-1].note
    assert state.final_answer is None


def test_hard_interrupt_cancels_the_run_instead_of_leaving_it_running(inspect_run, monkeypatch):
    monkeypatch.setattr(harness_module, "new_run_id", lambda: "run-hard000001")
    harness, _ = inspect_run([KeyboardInterrupt("second Ctrl-C"), READ, DONE])

    with pytest.raises(KeyboardInterrupt):
        harness.start()
    state = harness.status("run-hard000001")

    assert (state.status, state.stop_reason) == (RunStatus.CANCELLED, StopReason.CANCELLED)
    assert state.transitions[-1].note == "用户硬中断" and state.final_answer is None
    assert harness.checkpoints(state.run_id)[-1].reason == "cancelled"
    with pytest.raises(RunTerminal):
        harness.resume(state.run_id)


def test_a_terminal_run_refuses_to_be_driven_again(make_harness):
    harness, _ = make_harness(GOLDEN_SCRIPT)
    waiting = harness.start()
    harness.approve(waiting.run_id, waiting.pending_approvals[0].approval_id, by="reviewer")
    run_id = waiting.run_id
    assert harness.resume(run_id).status is RunStatus.COMPLETED

    with pytest.raises(RunTerminal):
        harness.resume(run_id)
    with pytest.raises(RunTerminal):
        harness.cancel(run_id)
    with pytest.raises(RunTerminal):
        harness.adjust_budget(run_id, by="owner", max_steps=20)
    with pytest.raises(IllegalTransition):
        harness.approve(run_id, "apr-1", by="reviewer")
    assert harness.status(run_id).status is RunStatus.COMPLETED  # 以上操作都没有改变已经结束的 run


def test_a_run_is_driven_by_only_one_process_at_a_time(inspect_run, data_dir):
    attempts: dict = {"error": None}
    harness: GuardedHarness | None = None

    def intrude(messages):
        try:
            intruder, intruder_model = reborn(harness, harness.model, data_dir)
            with pytest.raises(RunLocked):
                intruder.resume(harness.list_runs()[0].run_id)
            attempts["intruder_prompts"] = len(intruder_model.prompts)
        except BaseException as exc:  # noqa: BLE001 - 原样带回主流程，由下面的断言报告
            attempts["error"] = exc
        return READ

    harness, _ = inspect_run([intrude, NOTE_CALL, DONE])
    state = harness.start()

    assert attempts["error"] is None, attempts["error"]
    assert attempts["intruder_prompts"] == 0  # 第二个驱动者被锁挡在门外，连模型都没有调用
    assert state.status is RunStatus.COMPLETED and len(harness.list_runs()) == 1


# ---------- 命令行：Ctrl-C 分级处理与多进程接力 ----------


def test_cli_first_ctrl_c_pauses_at_a_safe_boundary_and_the_run_can_resume(tmp_path, workspace):
    policy = install_sleepy(workspace)
    task = inspect_task(workspace, allowed_tools=["read_file", "write_file", "run_test"])
    policy_path, tasks_path = write_cli_config(tmp_path, policy=policy, task=task)
    data_dir = tmp_path / "cli-data"
    common = ["--data-dir", str(data_dir), "--policy", policy_path, "--tasks", tasks_path]
    note = tool("write_file", path=NOTE_PATH, content=NOTE)  # 交付物：阅读笔记
    script = write_json_script(tmp_path / "start.json", [tool("run_test", command="python tools/sleepy.py"), tool("read_file", path=APP_PATH), note, {"final": "done"}])

    process = start_cli(*common, "run", task.name, extra_env=offline_env(script))
    try:
        run_id = wait_for_run(data_dir)
        assert wait_until(lambda: (workspace / "out" / "started").exists(), timeout=15), "命令没有开始执行"
        process.send_signal(signal.SIGINT)
        out, err = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()

    assert process.returncode == 2, out + err  # 停在需要人工处理的状态
    assert "再按一次 Ctrl-C 立即硬中断" in err
    state = StateStore(data_dir).load(run_id)
    assert (state.status, state.stop_reason, state.step) == (RunStatus.SUSPENDED, StopReason.PAUSED, 1)
    assert "已暂停（可恢复）" in out and "resume <run_id>" in out

    resume_script = write_json_script(tmp_path / "resume.json", [tool("read_file", path=APP_PATH), note, {"final": "done"}])
    done = run_cli(*common, "resume", run_id, extra_env=offline_env(resume_script))

    assert done.returncode == 0, done.stdout + done.stderr
    assert StateStore(data_dir).load(run_id).status is RunStatus.COMPLETED


@pytest.mark.parametrize("mode", ["second_ctrl_c", "sigterm"])
def test_cli_hard_interrupt_kills_the_running_process_group(tmp_path, spawn_workspace, mode):
    task = inspect_task(spawn_workspace, allowed_tools=["read_file", "write_file", "run_test"])
    policy_path, tasks_path = write_cli_config(tmp_path, policy=Policy.model_validate(spawn_policy()), task=task)
    data_dir = tmp_path / "cli-data"
    script = write_json_script(tmp_path / "script.json", [tool("run_test", command=SPAWN_COMMAND), {"final": "done"}])

    process = start_cli("--data-dir", str(data_dir), "--policy", policy_path, "--tasks", tasks_path, "run", task.name, extra_env=offline_env(script))
    try:
        run_id = wait_for_run(data_dir)
        assert wait_until(lambda: tree_started(spawn_workspace), timeout=15), "命令行进程没有启动进程树"
        if mode == "sigterm":
            process.terminate()
        else:
            process.send_signal(signal.SIGINT)
            time.sleep(0.3)  # 第一次只是请求暂停；隔一小会儿再按一次才是硬中断
            process.send_signal(signal.SIGINT)
        out, err = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
        kill_tree(spawn_workspace)

    assert process.returncode == 130, out + err
    assert "已硬中断" in err
    state = StateStore(data_dir).load(run_id)
    assert (state.status, state.stop_reason) == (RunStatus.CANCELLED, StopReason.CANCELLED) and state.final_answer is None
    assert state.transitions[-1].note == "用户硬中断"
    assert_group_is_dead(spawn_workspace)  # 硬中断没有把正在执行的进程组留在机器上


def test_cli_three_processes_hand_the_task_over_through_state_on_disk(tmp_path, workspace):
    """run → approve → resume → approve → resume：五个进程接力，全部靠磁盘上的状态衔接。"""
    policy = make_policy(risk={"write": {"auto_paths": []}})  # 每一次写入都要人工审批：流程里会停两次
    task = make_task(workspace)
    policy_path, tasks_path = write_cli_config(tmp_path, policy=policy, task=task)
    data_dir = tmp_path / "cli-data"
    common = ["--data-dir", str(data_dir), "--policy", policy_path, "--tasks", tasks_path]

    def cli(*args: str, items: list[dict] | None = None):
        return run_cli(*common, *args, extra_env=offline_env(write_json_script(tmp_path / f"{args[0]}-{len(args)}.json", items)) if items is not None else None)

    started = cli("run", "fix_add", items=[tool("run_test", command=CHECK_COMMAND), tool("write_file", path=APP_PATH, content=APP_FIXED)])
    assert started.returncode == 2, started.stdout + started.stderr
    run_id = run_id_of(started.stdout)
    assert "等待人工审批" in started.stdout and "-    return a - b  # BUG" in started.stdout

    listed = cli("approvals", run_id)
    assert listed.returncode == 0 and listed.stdout.startswith(f"apr-1  write_file {APP_PATH}")
    approved = cli("approve", run_id, "apr-1", "--by", "reviewer-a", "--note", "lgtm")
    assert approved.returncode == 2 and "下一步: 已批准的动作由系统在 resume 时各执行一次：resume" in approved.stdout

    resumed = cli("resume", run_id, items=[tool("run_test", command=CHECK_COMMAND), tool("write_file", path=REPORT_PATH, content=REPORT)])
    assert resumed.returncode == 2 and "apr-2  write_file artifacts/fix-report.md" in resumed.stdout, resumed.stdout + resumed.stderr
    assert read_app(workspace) == APP_FIXED  # 已批准的修复由第二个进程执行了一次

    cli("approve", run_id, "apr-2", "--by", "reviewer-b")
    finished = cli("resume", run_id, items=[{"final": "fixed and verified"}])
    assert finished.returncode == 0 and "已完成" in finished.stdout and "fixed and verified" in finished.stdout, finished.stdout + finished.stderr

    state = StateStore(data_dir).load(run_id)
    assert state.status is RunStatus.COMPLETED and (workspace / REPORT_PATH).read_text(encoding="utf-8") == REPORT
    ids = {item.tool_call_id for item in state.actions}
    assert len(ids) == 5 and all(re.fullmatch(r"call-[0-9a-f]{8}-\d+-\d+", item) for item in ids)  # 各进程发出的调用编号互不重复
    decided = [event.actor for event in AuditLog(data_dir / "runs" / run_id / "audit.jsonl").events() if event.event == "approval_decided"]
    assert decided == ["reviewer-a", "reviewer-b"]

    verified = cli("trace", run_id, "--verify")
    assert verified.returncode == 0 and "审计哈希链完整。" in verified.stdout
    chain = cli("trace", run_id, "--tool-call", state.approval("apr-1").tool_call_id)
    assert chain.returncode == 0 and "approval_decided" in chain.stdout and "SUCCEEDED" in chain.stdout
    assert "原因: completed" in cli("checkpoints", run_id).stdout
    assert run_id in cli("list").stdout and "已完成" in cli("status", run_id).stdout


def test_cli_after_manual_review_the_run_waits_to_be_resumed_instead_of_showing_running(tmp_path, workspace):
    """人工核对由命令完成：核对之后没有进程在驱动，状态必须是「可恢复的暂停」并提示 resume，不能显示成运行中。"""
    policy = make_policy()
    task = make_task(workspace)
    policy_path, tasks_path = write_cli_config(tmp_path, policy=policy, task=task)
    data_dir = tmp_path / "cli-data"
    common = ["--data-dir", str(data_dir), "--policy", policy_path, "--tasks", tasks_path]

    def cli(*args: str, items: list[dict] | None = None):
        return run_cli(*common, *args, extra_env=offline_env(write_json_script(tmp_path / f"{args[0]}-{len(args)}.json", items)) if items is not None else None)

    started = cli("run", "fix_add", "--pause-after", "1", items=[tool("run_test", command=CHECK_COMMAND)])
    assert started.returncode == 2, started.stdout + started.stderr
    run_id = run_id_of(started.stdout)
    (workspace / APP_PATH).write_text(APP_FIXED, encoding="utf-8")  # 暂停期间有人直接改了源码
    halted = cli("resume", run_id, items=[{"final": "should not be reached"}])
    assert halted.returncode == 2 and "等待人工核对" in halted.stdout, halted.stdout + halted.stderr

    accepted = cli("accept-workspace", run_id, "--by", "reviewer-a")

    assert accepted.returncode == 2, accepted.stdout + accepted.stderr
    assert "状态: 已暂停（可恢复）" in accepted.stdout and "运行中" not in accepted.stdout
    assert "下一步: resume <run_id> 继续运行" in accepted.stdout
    assert StateStore(data_dir).load(run_id).status is RunStatus.SUSPENDED

    finished = cli("resume", run_id, items=[tool("run_test", command=CHECK_COMMAND), tool("write_file", path=REPORT_PATH, content=REPORT), {"final": "fixed and verified"}])
    assert finished.returncode == 0, finished.stdout + finished.stderr
    assert StateStore(data_dir).load(run_id).status is RunStatus.COMPLETED


def test_cli_status_points_out_when_nobody_is_driving_a_run_that_says_running(tmp_path, data_dir, spawn_workspace):
    """状态文件是驱动进程写的，进程被杀掉就来不及改：status 要能看出「运行中」其实已经没有人在驱动。"""
    driver = start_driver(
        tmp_path / "cancel.json",
        scenario("cancel", "start", workspace=str(spawn_workspace), data_dir=str(data_dir), policy=spawn_policy(), task=make_task(spawn_workspace).model_dump(mode="json")),
    )
    try:
        run_id = wait_for_run(data_dir)
        assert wait_until(lambda: tree_started(spawn_workspace), timeout=15), "驱动进程没有启动进程树"
        alive = run_cli("--data-dir", str(data_dir), "status", run_id)
        driver.kill()  # SIGKILL：驱动进程没有任何机会去改状态文件
        kill_tree(spawn_workspace)
        driver.communicate(timeout=30)
    finally:
        if driver.poll() is None:
            driver.kill()
        kill_tree(spawn_workspace)

    dead = run_cli("--data-dir", str(data_dir), "status", run_id)

    assert "状态: 运行中" in alive.stdout and "注意" not in alive.stdout  # 驱动进程还在：运行中是事实
    assert "注意：状态是「运行中」，但当前没有进程在驱动" in dead.stdout and "resume" in dead.stdout
    assert dead.returncode == 2
    assert StateStore(data_dir).load(run_id).status is RunStatus.RUNNING  # 查询不改状态：如实显示落盘的状态，外加一句提示
    assert_group_is_dead(spawn_workspace)


def test_cli_approvals_full_shows_everything_that_will_be_written(tmp_path, workspace):
    """审批人必须看得到将要写入的完整内容：默认预览只显示前面一部分并指路，--full 给出全文。"""
    report = "# report\n" + "\n".join(f"line {number} " + "x" * 40 for number in range(1, 80)) + "\nLAST LINE\n"
    task = make_task(workspace)
    policy_path, tasks_path = write_cli_config(tmp_path, policy=make_policy(risk={"write": {"auto_paths": []}}), task=task)
    data_dir = tmp_path / "cli-data"
    common = ["--data-dir", str(data_dir), "--policy", policy_path, "--tasks", tasks_path]
    started = run_cli(*common, "run", "fix_add", extra_env=offline_env(write_json_script(tmp_path / "start.json", [tool("write_file", path=REPORT_PATH, content=report)])))
    assert started.returncode == 2, started.stdout + started.stderr
    run_id = run_id_of(started.stdout)

    brief = run_cli(*common, "approvals", run_id)
    full = run_cli(*common, "approvals", run_id, "--full")

    assert "查看将要写入的完整内容：approvals <run_id> --full" in brief.stdout and "LAST LINE" not in brief.stdout
    assert full.returncode == 0 and f"apr-1  write_file {REPORT_PATH}" in full.stdout
    assert all(f"+line {number} " in full.stdout for number in range(1, 80)) and "+LAST LINE" in full.stdout and "截断" not in full.stdout
    assert not (workspace / REPORT_PATH).exists()  # 查看预览不会写入任何东西
