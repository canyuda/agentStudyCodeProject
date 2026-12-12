"""业务状态与 Checkpoint：状态机、写穿落盘、安全步骤边界存档、崩溃与恢复（验收 C1–C4）。

"进程退出 / 被杀 / 换进程恢复"都由 tests/support/driver.py 在真实的子进程里完成，不在同一个进程里模拟。
"""

from __future__ import annotations

from smolagents.monitoring import AgentLogger

import pytest

from guarded_harness.checkpoint import CheckpointCorrupt, CheckpointNotFound, Checkpointer, memory_from_dicts, memory_to_dicts, plan_resume
from guarded_harness.config import TaskSpec
from guarded_harness.fake_model import ScriptedModel, call, final, text_of
from guarded_harness.harness import GuardedHarness, ReviewRequired, RunTerminal
from guarded_harness.sandbox import Sandbox
from guarded_harness.state_store import (
    TERMINAL_STATUSES,
    TRANSITIONS,
    ActionRecord,
    ApprovalStatus,
    ConcurrentModification,
    Counters,
    IllegalTransition,
    PlanStepStatus,
    RiskClass,
    RunLocked,
    RunNotFound,
    RunState,
    RunStatus,
    StateStore,
    StopReason,
    advance,
    new_run_id,
    new_run_state,
)
from guarded_harness.utils import atomic_write_json, read_json, sha256_text

from .support.helpers import (
    APP_BUGGY,
    APP_FIXED,
    APP_PATH,
    CHECK_COMMAND,
    NOTE_CALL,
    REPORT_PATH,
    WRITABLE,
    count_calls,
    driver_result,
    inspect_task,
    make_policy,
    make_task,
    read_app,
    run_cli,
    run_driver,
    scenario,
    write_workspace,
)

CHECK = call("run_test", command=CHECK_COMMAND)
READ = call("read_file", path=APP_PATH)
FIX = call("write_file", path=APP_PATH, content=APP_FIXED)
REPORT = call("write_file", path=REPORT_PATH, content="# fix report\n\nfixed add()\n")
DONE = final("done")
WRITE_AUTO = {"risk": {"write": {"mode": "auto"}}}


def started_write(action_id: str = "act-99") -> ActionRecord:
    """一条"意图已落盘、结果没有"的写操作记录：等价于崩溃发生在 handler 执行前后之间。"""
    return ActionRecord(
        action_id=action_id,
        step=2,
        tool_call_id="call-crash",
        tool_name="write_file",
        fingerprint="f" * 64,
        risk=RiskClass.WRITE,
        arguments={"path": APP_PATH, "content": APP_FIXED},
        decision="allow",
        rule="AUTO_APPROVED",
        state="started",
        started_at="2026-01-01T00:00:00.000Z",
    )


# ---------- 业务状态：状态机与落盘 ----------


@pytest.fixture
def state(tmp_path):
    workspace = write_workspace(tmp_path / "ws")
    policy = make_policy()
    sandbox = Sandbox(workspace, policy.sandbox, writable=WRITABLE)
    run = new_run_state(new_run_id(), make_task(workspace), workspace, policy.budget, sandbox.file_hashes(), sandbox.workspace_digest())
    advance(run, "run_started")
    return run


def test_state_round_trip_preserves_the_whole_business_state(tmp_path, state):
    state.step = 3
    state.budget.used_tool_calls = 2
    state.budget.used_tokens = 780
    state.actions.append(
        ActionRecord(
            action_id="act-1", step=1, tool_call_id="call-1", tool_name="write_file", fingerprint="f" * 64, risk=RiskClass.WRITE,
            arguments={"path": APP_PATH}, decision="need_approval", rule="APPROVAL_REQUIRED", state="pending_approval",
        )
    )
    state.plan.steps[0].status = PlanStepStatus.COMPLETED
    advance(state, "approval_requested", stop_reason=StopReason.WAITING_APPROVAL, note="等待审批")
    store = StateStore(tmp_path / "data")
    store.create(state)

    loaded = store.load(state.run_id)

    assert loaded == state  # run、计划、步骤、证据、预算、审批、停止原因：读回完整业务状态
    assert (loaded.status, loaded.stop_reason, loaded.step) == (RunStatus.WAITING_APPROVAL, StopReason.WAITING_APPROVAL, 3)
    assert loaded.actions[0].state == "pending_approval" and loaded.transitions[-1].note == "等待审批"


@pytest.mark.parametrize(
    ("status", "event"),
    [
        (RunStatus.CREATED, "run_completed"),  # 没开始就不能完成
        (RunStatus.RUNNING, "approval_granted"),  # 没有在等审批，就谈不上批准
        (RunStatus.SUSPENDED, "run_completed"),  # 暂停之后不能直接宣布完成
        (RunStatus.WAITING_APPROVAL, "run_completed"),  # 还有动作在等审批
        (RunStatus.WAITING_REVIEW, "run_resumed"),  # 核对没做完不能继续
        (RunStatus.RUNNING, "run_finished"),  # 拼错的事件名
    ],
)
def test_illegal_transitions_are_rejected(state, status, event):
    state.status = status

    with pytest.raises(IllegalTransition):
        advance(state, event)
    assert state.status is status and state.stop_reason is None  # 被拒绝的迁移不留下任何痕迹


def test_terminal_states_have_no_way_out():
    assert not [edge for edge in TRANSITIONS if edge[0] in TERMINAL_STATUSES]


def test_stop_reason_is_explicit_and_cleared_when_the_run_continues(state):
    advance(state, "approval_requested", stop_reason=StopReason.WAITING_APPROVAL)
    assert (state.status, state.stop_reason) == (RunStatus.WAITING_APPROVAL, StopReason.WAITING_APPROVAL)

    advance(state, "approval_granted", stop_reason=None)

    assert (state.status, state.stop_reason) == (RunStatus.RUNNING, None)  # 继续执行：停止原因清空
    assert [item.seq for item in state.transitions] == [1, 2, 3]  # run_started 之后连续编号


def test_concurrent_writers_are_detected(tmp_path, state):
    store = StateStore(tmp_path / "data")
    store.create(state)
    other = store.load(state.run_id)  # 另一个写者读到了同一个版本
    store.save(state)

    with pytest.raises(ConcurrentModification):
        store.save(other)  # 基于旧版本写入：拒绝，而不是悄悄覆盖


def test_second_driver_is_excluded_by_the_run_lock(tmp_path, state):
    store = StateStore(tmp_path / "data")
    store.create(state)

    with store.lock(state.run_id), pytest.raises(RunLocked):
        with store.lock(state.run_id):
            pass
    with store.lock(state.run_id):  # 上一个持有者已经释放：锁可以再次获得（进程退出后由操作系统释放）
        pass


@pytest.mark.parametrize("run_id", ["../escape", "a/b", "", ".", "run x"])
def test_run_id_is_validated_before_touching_the_filesystem(tmp_path, run_id):
    with pytest.raises(RunNotFound):
        StateStore(tmp_path / "data").run_dir(run_id)


# ---------- Checkpoint：存档本身 ----------


def test_checkpoint_is_verified_before_use(tmp_path, state):
    run_dir = tmp_path / state.run_id
    checkpointer = Checkpointer(run_dir)
    saved = checkpointer.save(state, [], audit_seq=1, reason="step")
    assert checkpointer.load(saved.seq) == saved and checkpointer.latest() == saved

    path = run_dir / "checkpoints" / f"ckpt-{saved.seq:06d}.json"
    tampered = read_json(path)
    tampered["step"] = 99
    atomic_write_json(path, tampered)
    with pytest.raises(CheckpointCorrupt):  # 内容被改写：校验和对不上
        checkpointer.load(saved.seq)

    path.write_text(path.read_text(encoding="utf-8")[:-40], encoding="utf-8")
    with pytest.raises(CheckpointCorrupt):  # 写入不完整
        checkpointer.latest()
    with pytest.raises(CheckpointNotFound):
        checkpointer.load(999)


def test_checkpoint_sequence_never_reuses_a_number(tmp_path, state):
    """存档写完、状态还没落盘时崩溃：恢复后计数器会落后一格，但新存档不能覆盖已有存档。"""
    checkpointer = Checkpointer(tmp_path / state.run_id)
    first = checkpointer.save(state, [], audit_seq=1, reason="step")
    second = checkpointer.save(state, [], audit_seq=2, reason="step")

    state.counters.checkpoint = 1  # 模拟"状态落后于存档目录"
    third = checkpointer.save(state, [], audit_seq=3, reason="resume")

    assert (first.seq, second.seq, third.seq) == (1, 2, 3)
    assert [item.seq for item in checkpointer.all()] == [1, 2, 3]
    assert state.counters.checkpoint == 3


def test_checkpoint_holds_run_step_plan_evidence_budget_and_pending_approval(make_harness):
    """C1（P0）：每个安全步骤后保存 Checkpoint，含 run、step、计划、证据、预算、待审批动作。"""
    harness, _ = make_harness([CHECK, READ, FIX, CHECK, REPORT, DONE])

    state = harness.start()  # 三步之后停在"等待审批"

    assert state.status is RunStatus.WAITING_APPROVAL
    checkpoints = harness.checkpoints(state.run_id)
    assert [(item.seq, item.reason, item.step) for item in checkpoints] == [(1, "start", 0), (2, "step", 1), (3, "step", 2), (4, "approval_requested", 3)]
    saved = checkpoints[-1]
    assert saved.run_id == state.run_id and saved.workspace_digest == state.workspace.digest and saved.audit_seq > 0
    snapshot = RunState.model_validate(saved.state)
    assert (snapshot.status, snapshot.stop_reason, snapshot.step) == (RunStatus.WAITING_APPROVAL, StopReason.WAITING_APPROVAL, 3)
    assert [item.id for item in snapshot.plan.steps] == ["reproduce", "fix", "verify", "report"]
    assert snapshot.plan.steps[0].status is PlanStepStatus.COMPLETED  # 复现失败：完成
    assert [item.kind for item in snapshot.evidence] == ["test", "read"]
    assert (snapshot.budget.max_steps, snapshot.budget.used_tool_calls, snapshot.budget.used_tokens) == (8, 2, 780)
    assert snapshot.pending_approvals[0].tool_name == "write_file" and snapshot.pending_approvals[0].arguments == {"path": APP_PATH, "content": APP_FIXED}
    assert len(saved.memory) == 4  # 任务说明 + 3 个动作步骤：模型看到过的全部上下文
    # 存档与落盘的业务状态一致（只有版本号与更新时间因存档后的那次落盘而不同）
    volatile = {"revision", "updated_at"}
    assert snapshot.model_dump(exclude=volatile) == harness.status(state.run_id).model_dump(exclude=volatile)


def test_memory_round_trip_keeps_what_the_model_saw(make_harness):
    harness, _ = make_harness([READ, DONE])
    state = harness.start(pause_after_steps=1)
    saved = harness.checkpoints(state.run_id)[-1]

    steps = memory_from_dicts(saved.memory, AgentLogger())

    assert memory_to_dicts(steps) == saved.memory
    assert steps[1].tool_calls[0].name == "read_file"
    assert "return a - b" in steps[1].observations


# ---------- 恢复前的现场核对（纯函数） ----------


def test_plan_resume_flags_an_action_without_a_result(state):
    state.actions.append(started_write())

    plan = plan_resume(state, None, state.workspace.digest)

    assert (plan.ok, plan.stop_reason, plan.unknown_action_ids) == (False, StopReason.UNKNOWN_RESULT, ["act-99"])


def test_plan_resume_flags_a_changed_workspace(state):
    plan = plan_resume(state, None, "0" * 64)

    assert (plan.ok, plan.stop_reason) == (False, StopReason.WORKSPACE_CHANGED)
    assert plan.note


def test_plan_resume_accepts_a_consistent_scene(state):
    plan = plan_resume(state, None, state.workspace.digest)

    assert (plan.ok, plan.stop_reason) == (True, None)




# ---------- C2：写入完成后结果未保存时恢复 ----------


def auto_harness(data_dir, task: TaskSpec, script: list = ()) -> GuardedHarness:
    """写操作自动批准的 Harness：C2 / C3 只关心崩溃与恢复，不介入审批流程。"""
    return GuardedHarness(task=task, policy=make_policy(**WRITE_AUTO), data_dir=data_dir, model=ScriptedModel(list(script)))


def test_c2_crash_after_the_write_marks_unknown_result_and_never_replays(tmp_path, data_dir, handler_calls):
    """C2（P0）：写入完成后结果未保存时恢复 → 标记 UNKNOWN_RESULT，不得自动重放。"""
    workspace = write_workspace(tmp_path / "ws")
    task = make_task(workspace)
    fields = dict(workspace=str(workspace), data_dir=str(data_dir), policy=make_policy(**WRITE_AUTO).model_dump(mode="json"), task=task.model_dump(mode="json"))

    crashed = run_driver(tmp_path / "scenario.json", scenario("crash_after_write", "start", **fields))

    assert crashed.returncode == 70, crashed.stderr  # 进程在"文件已写入、结果未落盘"的瞬间直接退出
    (on_disk,) = StateStore(data_dir).list_runs()
    run_id, lost = on_disk.run_id, on_disk.actions[-1]
    assert (lost.tool_name, lost.state) == ("write_file", "started")
    assert read_app(workspace) == APP_FIXED  # 写入确实发生了
    written_at = (workspace / APP_PATH).stat().st_mtime_ns
    reported = run_cli("--data-dir", str(data_dir), "status", run_id)

    assert "注意：状态是「运行中」，但当前没有进程在驱动" in reported.stdout  # 驱动进程已经不在：status 不把落盘的"运行中"当成事实

    resumed = auto_harness(data_dir, task).resume(run_id)  # 新进程（测试进程）恢复

    assert (resumed.status, resumed.stop_reason) == (RunStatus.WAITING_REVIEW, StopReason.UNKNOWN_RESULT)
    assert resumed.action(lost.action_id).state == "unknown"
    assert (workspace / APP_PATH).stat().st_mtime_ns == written_at  # 没有重放
    assert count_calls(handler_calls, "write_file") == 0
    with pytest.raises(ReviewRequired):  # 核对完成之前不能继续
        auto_harness(data_dir, task).resume(run_id)

    reviewed = auto_harness(data_dir, task).resolve_unknown(run_id, lost.action_id, applied=True, by="owner", note="文件已是修复后的内容")

    assert reviewed.status is RunStatus.SUSPENDED and reviewed.action(lost.action_id).state == "succeeded"  # 核对由人工命令完成：没有进程在驱动，等 resume

    continued = auto_harness(data_dir, task, [CHECK, REPORT, DONE])
    finished = continued.resume(run_id)

    assert finished.status is RunStatus.COMPLETED
    assert (workspace / APP_PATH).stat().st_mtime_ns == written_at  # 从头到尾，这一次写入只发生了一次
    started = [event for event in continued.trace(run_id) if event.event == "execution_started" and event.tool_name == "write_file"]
    assert len(started) == 2 and started[0].details["action_id"] == lost.action_id  # 崩溃前的修复 + 后来的报告，仅此两次
    assert finished.action(started[1].details["action_id"]).arguments["path"] == REPORT_PATH


def test_unknown_result_confirmed_as_not_applied_lets_the_run_continue(make_harness, workspace, data_dir, handler_calls, fix_task):
    """崩溃发生在"意图已落盘、handler 还没执行"之间：人工确认动作没有发生之后才能继续，期间不重放。"""
    harness, model = make_harness([READ, FIX, DONE], task=fix_task, policy=make_policy(**WRITE_AUTO))
    paused = harness.start(pause_after_steps=1)
    crashed = StateStore(data_dir).load(paused.run_id)
    crashed.actions.append(started_write())
    StateStore(data_dir).save(crashed)  # 等价于：进程在意图落盘之后、handler 执行之前退出

    resumed = harness.resume(paused.run_id)

    assert (resumed.status, resumed.stop_reason) == (RunStatus.WAITING_REVIEW, StopReason.UNKNOWN_RESULT)
    assert model.cursor == 1  # 没有调用模型
    assert read_app(workspace) == APP_BUGGY
    with pytest.raises(ReviewRequired):  # 结果不明没核对之前，不能跳过去直接接受现场
        harness.accept_workspace(paused.run_id, by="owner")

    reviewed = harness.resolve_unknown(paused.run_id, "act-99", applied=False, by="owner")

    assert reviewed.status is RunStatus.SUSPENDED  # 核对结论落盘后停在可恢复状态，而不是显示"运行中"
    assert (reviewed.action("act-99").state, reviewed.action("act-99").failure_rule) == ("failed", "MANUAL_NOT_APPLIED")
    assert [item.kind for item in reviewed.evidence] == ["read"]  # 没有凭空多出一条写入证据

    finished = harness.resume(paused.run_id)

    assert finished.status is RunStatus.COMPLETED
    assert count_calls(handler_calls, "write_file") == 1  # 只有模型后来自己发起的那一次写入
    model.assert_consumed()


# ---------- C3：正常中断后换进程恢复 ----------


def test_c3_new_process_resumes_progress_without_repeating_the_write(tmp_path, data_dir):
    """C3（P0）：正常中断后换进程恢复 → 找回进度，已完成写入不重复，计数不清零。"""
    workspace = write_workspace(tmp_path / "ws")
    task = make_task(workspace)
    fields = dict(workspace=str(workspace), data_dir=str(data_dir), policy=make_policy(**WRITE_AUTO).model_dump(mode="json"), task=task.model_dump(mode="json"))
    spec = tmp_path / "scenario.json"

    first = run_driver(spec, scenario("pause", "start", pause_after=2, **fields))

    assert first.returncode == 2, first.stderr
    paused = driver_result(first)
    assert (paused["status"], paused["stop_reason"], paused["step"]) == ("paused", "paused", 2)
    before = StateStore(data_dir).load(paused["run_id"])
    written_at = (workspace / APP_PATH).stat().st_mtime_ns
    assert read_app(workspace) == APP_FIXED
    assert (before.budget.used_tool_calls, before.counters) == (2, Counters(action=2, approval=0, evidence=2, transition=2, checkpoint=3))

    second = run_driver(spec, scenario("pause", "resume", run_id=paused["run_id"], **fields))  # 新进程

    assert second.returncode == 0, second.stderr
    after = StateStore(data_dir).load(paused["run_id"])
    assert (after.status, after.stop_reason, after.step) == (RunStatus.COMPLETED, StopReason.COMPLETED, 6)
    assert (workspace / APP_PATH).stat().st_mtime_ns == written_at  # 恢复后模型原样重提的写操作被拒绝：没有重复写入
    # 计数跨进程续编、不清零：编号连续且没有复用
    assert (after.counters, after.budget.used_tool_calls) == (Counters(action=6, approval=0, evidence=4, transition=4, checkpoint=8), 4)
    assert after.actions[:2] == before.actions and len({item.action_id for item in after.actions}) == len(after.actions)
    checkpoints = Checkpointer(data_dir / "runs" / paused["run_id"]).all()
    assert [(item.seq, item.reason, item.step) for item in checkpoints] == [
        (1, "start", 0), (2, "step", 1), (3, "paused", 2),  # 第一个进程
        (4, "resume", 2), (5, "step", 3), (6, "step", 4), (7, "step", 5), (8, "completed", 6),  # 第二个进程
    ]


# ---------- C4：恢复时工作区已变化 ----------


def test_c4_workspace_changed_while_paused_stops_for_review(make_harness, workspace):
    """C4（P0）：恢复时工作区已变化 → 旧证据或旧审批失效，停止并等待核对。"""
    harness, model = make_harness([CHECK, READ, CHECK, REPORT, DONE])
    paused = harness.start(pause_after_steps=2)
    assert paused.status is RunStatus.SUSPENDED and [item.valid for item in paused.evidence] == [True, True]

    (workspace / APP_PATH).write_text(APP_FIXED, encoding="utf-8")  # 暂停期间有人改了工作区
    resumed = harness.resume(paused.run_id)

    assert (resumed.status, resumed.stop_reason) == (RunStatus.WAITING_REVIEW, StopReason.WORKSPACE_CHANGED)
    assert model.cursor == 2  # 停下来等人工核对：没有带着过期的证据继续跑
    assert [item.valid for item in resumed.evidence] == [False, False]  # 旧证据失效
    # "曾经观察到测试失败"是历史事实，不因证据过期而翻案；其余步骤按当前证据重新判定
    assert [item.status for item in resumed.plan.steps] == [PlanStepStatus.COMPLETED] + [PlanStepStatus.PENDING] * 3
    changed = [event for event in harness.trace(paused.run_id) if event.event == "workspace_changed"]
    assert len(changed) == 1 and changed[0].rule == "WORKSPACE_CHANGED"
    with pytest.raises(ReviewRequired):
        harness.resume(paused.run_id)

    accepted = harness.accept_workspace(paused.run_id, by="owner", note="这是我自己的修改")

    assert accepted.status is RunStatus.SUSPENDED
    assert accepted.workspace.baseline_hashes[APP_PATH] == sha256_text(APP_FIXED)  # 基线改为被接受的现场
    assert harness.resume(paused.run_id).status is RunStatus.COMPLETED  # 旧证据作废后，由新的测试与报告重新满足验收
    model.assert_consumed()


def test_c4_workspace_changed_while_waiting_approval_invalidates_the_approval(make_harness, workspace, handler_calls):
    """C4（P0）：申请审批之后现场被别人改了。批准这张旧审批单也不会执行（它绑定的现场已经不在）；
    人工核对并接受现场之后，外部改动被记为署名的写入事实，模型不必再写一次就能完成。"""
    source_fix = inspect_task(
        workspace,
        allowed_tools=["read_file", "write_file"],
        deliverables=[APP_PATH],
        plan=[
            {"id": "read", "objective": "阅读源码", "when": {"evidence": "read", "paths": ["src/*"]}},
            {"id": "fix", "objective": "修复源码", "when": {"evidence": "write", "paths": ["src/*"], "deliverable": True}},
        ],
    )
    harness, model = make_harness([FIX, READ, DONE], task=source_fix)
    waiting = harness.start()
    approval = waiting.pending_approvals[0]

    (workspace / APP_PATH).write_text("changed by someone else\n", encoding="utf-8")
    harness.approve(waiting.run_id, approval.approval_id, by="reviewer")
    resumed = harness.resume(waiting.run_id)

    assert (resumed.status, resumed.stop_reason) == (RunStatus.WAITING_REVIEW, StopReason.WORKSPACE_CHANGED)
    assert resumed.approval(approval.approval_id).status is ApprovalStatus.INVALIDATED
    assert read_app(workspace) == "changed by someone else\n"  # 既没有执行旧审批，也没有覆盖别人的修改
    assert count_calls(handler_calls, "write_file") == 0
    assert model.cursor == 1

    harness.accept_workspace(waiting.run_id, by="owner", note="这是我要的修改")
    finished = harness.resume(waiting.run_id)

    assert (finished.status, finished.final_answer) == (RunStatus.COMPLETED, DONE[1]["answer"])
    assert "审批已失效" in text_of(model.prompts[1])  # 恢复后的第一轮：模型被告知旧审批作废，而不是以为它已经执行
    assert count_calls(handler_calls, "write_file") == 0  # 模型自己一次都没写：交付物来自被人工接受的现场
    accepted = next(item for item in finished.evidence if item.action_id == "external")
    assert (accepted.kind, accepted.path, accepted.valid) == ("write", APP_PATH, True)
    assert "外部修改，经人工核对后接受（owner）" in accepted.summary
    model.assert_consumed()


def test_completed_run_is_terminal(make_harness, workspace):
    harness, _ = make_harness([READ, NOTE_CALL, DONE], task=inspect_task(workspace))

    finished = harness.start()

    assert finished.status is RunStatus.COMPLETED
    with pytest.raises(RunTerminal):
        harness.resume(finished.run_id)
    with pytest.raises(RunTerminal):
        harness.cancel(finished.run_id)
