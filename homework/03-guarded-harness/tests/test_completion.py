"""完成检查与预算停止（验收 H1–H3）：完成与否由程序根据证据判定，不从模型的最后一句话推断。"""

from __future__ import annotations

import dataclasses

import pytest
from pydantic import ValidationError

from guarded_harness import harness as harness_module
from guarded_harness.config import ConfigError
from guarded_harness.fake_model import call, final, plain, text_of
from guarded_harness.gate import BUDGET_EXCEEDED, FaultHooks
from guarded_harness.harness import BudgetExhausted, GuardedHarness, collect_facts, verify_completion
from guarded_harness.sandbox import Sandbox
from guarded_harness.state_store import ApprovalStatus, PlanStepStatus, RunStatus, StopReason

from .support.helpers import (
    APP_BUGGY,
    APP_FIXED,
    APP_PATH,
    CHECK,
    DONE,
    FIX,
    GOLDEN_SCRIPT,
    NOTE_CALL,
    NOTE_PATH,
    READ,
    REPORT_CALL,
    REPORT_PATH,
    count_calls,
    fix_and_verify_task,
    inspect_task,
    make_policy,
    make_task,
    read_app,
)

AUTO_WRITE = {"risk": {"write": {"mode": "auto"}}}  # 写操作自动批准：只关心证据时效的测试用


def rejections(harness, run_id: str) -> list[list[str]]:
    """每一次被拒绝的最终答复，以及它当时的缺失清单。"""
    return [event.details["missing"] for event in harness.trace(run_id) if event.event == "final_answer_rejected"]


# ---------- 完成的分界线 ----------


def test_final_answer_is_accepted_only_once_plan_deliverable_and_current_tests_agree(make_harness, workspace):
    """差一步都不算完成：缺报告时被拒绝并说清缺什么，补齐之后同一个答复才被接受。"""
    harness, model = make_harness([*GOLDEN_SCRIPT[:4], final("fixed and verified"), REPORT_CALL, DONE])

    waiting = harness.start()  # 修复源码需要审批
    harness.approve(waiting.run_id, waiting.pending_approvals[0].approval_id, by="reviewer")
    state = harness.resume(waiting.run_id)

    assert [missing for missing in rejections(harness, state.run_id)] == [
        [
            f"计划步骤未完成「report：写修复报告」—— 交付物缺失或为空: {REPORT_PATH}；缺少 write 证据（路径需匹配 artifacts/*）",
            f"交付物缺失或为空: {REPORT_PATH}",
        ]
    ]
    assert state.status is RunStatus.COMPLETED and state.stop_reason is StopReason.COMPLETED
    assert state.final_answer == DONE[1]["answer"]
    assert [step.status for step in state.plan.steps] == [PlanStepStatus.COMPLETED] * 4
    assert all(item.valid for item in state.evidence)
    assert (state.transitions[-1].event, state.transitions[-1].note) == ("run_completed", "完成检查通过：计划、交付物、当前版本的测试证据齐全")
    assert [event.event for event in harness.trace(state.run_id) if event.event == "final_answer_accepted"] == ["final_answer_accepted"]
    assert harness.checkpoints(state.run_id)[-1].reason == "completed"
    model.assert_consumed()


def test_completion_events_in_the_audit_carry_the_step_that_actually_answered(make_harness):
    """完成迁移只发生在安全边界、并且在本步记账之后：审计里的完成事件与状态迁移记的都是真正给出答复的那一步。"""
    harness, model = make_harness(GOLDEN_SCRIPT)
    waiting = harness.start()
    harness.approve(waiting.run_id, waiting.pending_approvals[0].approval_id, by="reviewer")
    state = harness.resume(waiting.run_id)

    completed = next(event for event in harness.trace(state.run_id) if event.decision == "run_completed")
    accepted = next(event for event in harness.trace(state.run_id) if event.event == "final_answer_accepted")

    assert (completed.step, accepted.step, state.step) == (6, 6, 6)
    assert (state.transitions[-1].event, state.transitions[-1].at_step) == ("run_completed", 6)
    model.assert_consumed()


# ---------- H1：模型说完成，但没有交付物 ----------


def test_h1_final_answer_without_any_deliverable_is_rejected_and_cannot_complete(make_harness, workspace, handler_calls):
    """H1（P0）：模型说完成但无交付物 → final answer 被拒绝，不能进入完成态。"""
    harness, model = make_harness([final("done, trust me")] * 4, policy=make_policy(budget={"max_steps": 4}))

    state = harness.start()

    assert state.status is RunStatus.SUSPENDED and state.stop_reason is StopReason.MAX_STEPS  # 以"轮数用尽"收场，不是完成
    assert state.final_answer is None
    assert [step.status for step in state.plan.steps] == [PlanStepStatus.PENDING] * 4
    assert handler_calls == []  # 模型一次工具都没调用：工作区什么都没发生
    assert read_app(workspace) == APP_BUGGY and not (workspace / REPORT_PATH).exists()
    rejected = [event for event in harness.trace(state.run_id) if event.event == "final_answer_rejected"]
    assert len(rejected) == 2 and len(model.prompts) == 4  # 前两次由完成检查拒绝；后两次原样重复，被重复动作检查拦在执行之前
    assert all((event.actor, event.decision, event.rule) == ("harness", "reject", "FINAL_REJECTED") for event in rejected)
    assert [item.rule for item in state.actions] == ["OK", "OK", "REPEATED_ACTION", "REPEATED_ACTION"]
    for shown in map(text_of, model.prompts[1:]):  # 模型每轮看到的都是结构化的缺失清单，而不是一句笼统的报错
        assert "FINAL_REJECTED" in shown and "不要只给出文字说明" in shown
        assert "交付物缺失或为空: artifacts/fix-report.md" in shown and "尚未运行测试" in shown
    assert harness.verify_audit(state.run_id) == []


    with pytest.raises(BudgetExhausted):
        harness.resume(state.run_id)  # 轮数已用尽：不能靠 resume 白拿一轮预算


def test_h1_rejection_tells_the_model_exactly_what_is_still_missing(make_harness, workspace):
    """做过一部分也不够：拒绝信息逐项列出还没完成的计划步骤、交付物和测试状态。"""
    harness, model = make_harness([CHECK, final("failure reproduced, so it is fixed"), *GOLDEN_SCRIPT[2:]])

    state = harness.start()  # 模型被拒绝后继续干活，走到"修复源码需要审批"才停

    assert state.final_answer is None and state.status is RunStatus.WAITING_APPROVAL and state.step == 3
    assert [step.id for step in state.plan.steps if step.status is PlanStepStatus.COMPLETED] == ["reproduce"]  # 复现失败这一步确实完成了
    (missing,) = rejections(harness, state.run_id)
    assert "「reproduce" not in " ".join(missing)  # 已完成的步骤不再列为缺失
    assert missing == [
        "计划步骤未完成「fix：修复源码」—— 缺少 write 证据（路径需匹配 src/*）",
        "计划步骤未完成「verify：在当前版本上测试通过」—— 需要一次通过的测试；需要对当前版本的内容重新运行一次通过的测试",
        f"计划步骤未完成「report：写修复报告」—— 交付物缺失或为空: {REPORT_PATH}；缺少 write 证据（路径需匹配 artifacts/*）",
        f"交付物缺失或为空: {REPORT_PATH}",
        "最近一次测试失败（exit=1）",
    ]
    shown = text_of(model.prompts[2])  # 被拒绝之后模型看到的那一轮上下文
    assert "FINAL_REJECTED" in shown and "最近一次测试失败（exit=1）" in shown


def test_h1_saying_done_in_plain_text_does_not_finish_the_run(make_harness, workspace):
    """模型只说话不调用工具：即使文字里宣称完成，run 也不会进入完成态。"""
    harness, model = make_harness([plain("任务已经完成，不需要再调用工具。"), *GOLDEN_SCRIPT])

    state = harness.start()  # 走到修复源码需要审批的地方才停

    assert state.status is RunStatus.WAITING_APPROVAL and state.final_answer is None
    assert "任务已经完成，不需要再调用工具。" in text_of(model.prompts[1])  # 这句话只作为模型输出留在记忆里
    assert rejections(harness, state.run_id) == []  # 没有经过 final_answer，也就不存在"接受"或"拒绝"
    assert (workspace / REPORT_PATH).exists() is False


def test_h1_refused_final_answer_is_never_mistaken_for_the_answer(inspect_run):
    """final_answer 同样要过 Gate：参数不合法的调用被拒绝，框架拿不到任何可以当作最终答复的东西。"""
    harness, model = inspect_run([call("final_answer"), READ, NOTE_CALL, DONE])

    state = harness.start(pause_after_steps=1)

    assert state.final_answer is None and state.status is RunStatus.SUSPENDED
    assert (state.actions[0].tool_name, state.actions[0].state, state.actions[0].rule) == ("final_answer", "rejected", "INVALID_ARGUMENT")
    state = harness.resume(state.run_id)

    assert state.final_answer == DONE[1]["answer"]  # 之后的合法答复才被接受
    assert "INVALID_ARGUMENT" in text_of(model.prompts[1])


def test_h1_reading_alone_never_completes_a_task_whose_deliverable_already_exists(make_harness, workspace):
    """H1（P0）：交付物在运行开始前就已经存在，模型只读了一遍就宣布完成——没有任何文件是这次运行产出的，不算完成。"""
    (workspace / NOTE_PATH).parent.mkdir(parents=True, exist_ok=True)
    (workspace / NOTE_PATH).write_text("# 运行开始之前就在的笔记\n", encoding="utf-8")
    reading_only = {"name": "reading_only", "allowed_tools": ["read_file"], "tests": None, "deliverables": [NOTE_PATH], "plan": [{"id": "read", "objective": "阅读源码", "when": {"evidence": "read", "paths": ["src/*"]}}]}
    harness, model = make_harness([READ, final("I have read the code, so it is done"), final("I have read the code, so it is done"), final("I have read the code, so it is done")], task=make_task(workspace, **reading_only), policy=make_policy(budget={"max_steps": 4}))

    state = harness.start()

    complaint = f"没有交付物是这次运行产出的（只读取、没有写入或改动任何文件不算完成）: {NOTE_PATH}"
    assert (state.status, state.stop_reason, state.final_answer) == (RunStatus.SUSPENDED, StopReason.MAX_STEPS, None)
    assert [step.status for step in state.plan.steps] == [PlanStepStatus.COMPLETED]  # 读取步骤确实完成了：拦下它的只有交付物
    assert rejections(harness, state.run_id) == [[complaint]] * 2 and len(model.prompts) == 4
    assert all(complaint in text_of(shown) for shown in model.prompts[2:])  # 被拒绝之后，模型每轮都被告知具体缺什么


def test_h1_a_deliverable_that_exists_but_is_empty_does_not_count(make_harness, workspace):
    """模型留下一个空文件就宣布完成：文件在，但不算交付。"""
    harness, model = make_harness(
        [READ, call("write_file", path=NOTE_PATH, content=""), final("the notes are written"), final("the notes are written")],
        task=inspect_task(workspace),
        policy=make_policy(budget={"max_steps": 4}),
    )

    state = harness.start()

    complaint = f"交付物缺失或为空: {NOTE_PATH}"
    assert (state.status, state.stop_reason, state.final_answer) == (RunStatus.SUSPENDED, StopReason.MAX_STEPS, None)
    assert (workspace / NOTE_PATH).read_text(encoding="utf-8") == ""
    assert rejections(harness, state.run_id) == [[f"计划步骤未完成「note：写阅读笔记」—— {complaint}", complaint]] * 2
    model.assert_consumed()


# ---------- H2：测试证据绑定它所测试的内容 ----------


def test_h2_source_change_after_a_passing_test_invalidates_the_test_evidence(make_harness, workspace, handler_calls):
    """H2（P0）：测试通过后又修改源码 → 旧测试证据失效，必须重跑。"""
    harness, model = make_harness(
        [FIX, CHECK, call("write_file", path=APP_PATH, content=APP_FIXED.replace("a + b", "b + a")), final("done"), CHECK, final("done")],
        task=fix_and_verify_task(workspace),
        policy=make_policy(**AUTO_WRITE),
    )

    state = harness.start()

    assert state.status is RunStatus.COMPLETED
    (missing,) = rejections(harness, state.run_id)
    assert missing == ["计划步骤未完成「verify：在当前版本上测试通过」—— 需要对当前版本的内容重新运行一次通过的测试", "测试证据过期：测试通过之后内容又发生了变化，必须对当前版本重新运行测试"]
    assert "测试证据过期" in text_of(model.prompts[4])  # 模型被明确告知为什么"完成"没有被接受
    assert count_calls(handler_calls, "run_test") == 2  # 旧证据不能用：测试在修改之后的版本上又跑了一次
    tests = [item for item in state.evidence if item.kind == "test"]
    assert [item.scope_digest_after for item in tests][0] != tests[-1].scope_digest_after  # 两次测试针对的是不同版本
    assert tests[-1].summary == "测试通过（exit=0）"
    model.assert_consumed()


def test_h2_latest_failing_test_cannot_be_covered_by_an_earlier_pass(make_harness, workspace, handler_calls):
    """后来一次失败不能被更早的通过记录顶替；把修复重新写回去之后必须再跑出一次通过。"""
    harness, model = make_harness(
        [FIX, CHECK, call("write_file", path=APP_PATH, content=APP_BUGGY), CHECK, final("done"), FIX, CHECK, final("done")],
        task=fix_and_verify_task(workspace),
        policy=make_policy(**AUTO_WRITE),
    )

    state = harness.start()

    assert state.status is RunStatus.COMPLETED
    (missing,) = rejections(harness, state.run_id)
    assert missing[-1] == "最近一次测试失败（exit=1）"
    assert "最近一次测试失败" in text_of(model.prompts[5])
    assert count_calls(handler_calls, "write_file") == 3 and read_app(workspace) == APP_FIXED  # 第二次写入同一个修复是真执行了
    assert count_calls(handler_calls, "run_test") == 3
    model.assert_consumed()


def test_h2_test_that_changes_the_code_while_running_is_not_trusted(make_harness, workspace, handler_calls):
    """测试自己改了受测内容：退出码是 0 也不算通过——这次结果测的不是任何一个稳定的版本。"""
    (workspace / "tools" / "mutate.py").write_text(
        'import pathlib\n'
        'pathlib.Path("src/app.py").write_text(pathlib.Path("src/app.py").read_text(encoding="utf-8") + "# touched by the test\\n", encoding="utf-8")\n'
        'print("PASS: fixed")\n',
        encoding="utf-8",
    )
    commands = [{"name": "check", "argv_prefix": ["python", "tools/check.py"]}, {"name": "mutate", "argv_prefix": ["python", "tools/mutate.py"]}]
    harness, model = make_harness(
        [FIX, call("run_test", command="python tools/mutate.py"), final("done"), CHECK, final("done")],
        task=fix_and_verify_task(workspace),
        policy=make_policy(sandbox={"commands": commands}, **AUTO_WRITE),
    )

    state = harness.start()

    assert state.status is RunStatus.COMPLETED
    (missing,) = rejections(harness, state.run_id)
    assert "测试期间受测内容发生变化，这次结果不可信，需要重新运行" in missing
    unstable = next(item for item in state.evidence if item.kind == "test" and item.command.endswith("tools/mutate.py"))
    assert (unstable.passed, unstable.stable, unstable.exit_code) == (True, False, 0)
    assert "这次结果不可信" in text_of(model.prompts[3])
    model.assert_consumed()


def test_h2_timed_out_test_is_not_a_pass(make_harness, workspace):
    """超时的测试没有得到完整结果：既不是通过，也不是"还没跑"，不能拿来当证据。"""
    (workspace / "tools" / "sleepy.py").write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    commands = [{"name": "check", "argv_prefix": ["python", "tools/check.py"]}, {"name": "sleepy", "argv_prefix": ["python", "tools/sleepy.py"]}]
    harness, model = make_harness(
        [FIX, call("run_test", command="python tools/sleepy.py"), final("done"), CHECK, final("done")],
        task=fix_and_verify_task(workspace),
        policy=make_policy(sandbox={"commands": commands, "command_timeout_s": 1}, **AUTO_WRITE),
    )

    state = harness.start()

    assert state.status is RunStatus.COMPLETED
    (missing,) = rejections(harness, state.run_id)
    assert missing == [
        "计划步骤未完成「verify：在当前版本上测试通过」—— 测试没有完整结果（超时或被取消），需要重新运行",
        "测试没有完整结果（超时或被取消），不能作为通过证据，需要重新运行",
    ]
    timed_out = next(item for item in state.evidence if item.kind == "test" and item.command.endswith("tools/sleepy.py"))
    assert (timed_out.passed, timed_out.exit_code, timed_out.summary) == (None, None, "测试命令没有跑完（超时），不能作为通过证据")
    model.assert_consumed()


def test_change_outside_the_writable_scope_blocks_completion(make_harness, workspace):
    """白名单内的命令在允许写入的范围之外留下了改动：测试通过也不能宣布完成。"""
    (workspace / "tools" / "side_effect.py").write_text('import pathlib\npathlib.Path("tools/notes.txt").write_text("left behind\\n", encoding="utf-8")\nprint("PASS")\n', encoding="utf-8")
    commands = [{"name": "check", "argv_prefix": ["python", "tools/check.py"]}, {"name": "side_effect", "argv_prefix": ["python", "tools/side_effect.py"]}]
    harness, _ = make_harness(
        [FIX, call("run_test", command="python tools/side_effect.py"), final("done")],
        task=fix_and_verify_task(workspace),
        policy=make_policy(sandbox={"commands": commands}, **AUTO_WRITE),
    )

    state = harness.start(pause_after_steps=3)

    assert state.status is RunStatus.SUSPENDED and state.final_answer is None
    (missing,) = rejections(harness, state.run_id)
    assert missing == ["改动超出允许写入的范围: tools/notes.txt"]  # 计划与测试都没问题，只有越界改动这一条


# ---------- 完成检查是纯函数：输入现场事实，输出缺什么 ----------


def test_verify_completion_lists_everything_that_is_missing(make_harness, workspace, fix_task):
    harness, _ = make_harness([FIX], task=make_task(workspace))  # 用完整的四步任务；fix_task 夹具只借它把工作区备好
    waiting = harness.start()
    sandbox = Sandbox(workspace, harness.policy.sandbox, writable=harness.task.writable_paths)

    report = verify_completion(harness.task, waiting, collect_facts(sandbox, harness.task, waiting))

    assert not report.ok
    assert report.missing == [
        "计划步骤未完成「reproduce：运行测试复现失败」—— 需要先运行测试并确认当前是失败的",
        "计划步骤未完成「fix：修复源码」—— 缺少 write 证据（路径需匹配 src/*）",
        "计划步骤未完成「verify：在当前版本上测试通过」—— 缺少 test 证据",
        f"计划步骤未完成「report：写修复报告」—— 交付物缺失或为空: {REPORT_PATH}；缺少 write 证据（路径需匹配 artifacts/*）",
        f"交付物缺失或为空: {REPORT_PATH}",
        "动作仍在等待审批: write_file src/app.py",
        "尚未运行测试：任务要求测试通过之后才算完成",
    ]


def test_verify_completion_reports_out_of_scope_changes_from_the_facts(make_harness, workspace):
    harness, _ = make_harness([FIX, REPORT_CALL])
    waiting = harness.start()  # 源码写入等待审批；报告已自动批准写入
    sandbox = Sandbox(workspace, harness.policy.sandbox, writable=harness.task.writable_paths)
    facts = collect_facts(sandbox, harness.task, waiting)

    assert facts.out_of_scope == ()
    outside = dataclasses.replace(facts, out_of_scope=("tools/notes.txt",))  # 假设某个命令在工作区里留下了范围之外的改动
    assert verify_completion(harness.task, waiting, outside).missing[-1] == "改动超出允许写入的范围: tools/notes.txt"


def test_a_task_without_required_deliverables_is_refused_at_load(tmp_path):
    """没有必需交付物的任务等于让模型自己宣布完成：配置加载时直接拒绝，哪怕它声明了读取计划。"""
    with pytest.raises(ValidationError, match="必需交付物"):
        make_task(tmp_path, deliverables=[], tests=None, plan=[])
    with pytest.raises(ValidationError, match="必需交付物"):
        make_task(tmp_path, deliverables=[], tests=None, plan=[{"id": "read", "objective": "阅读源码", "when": {"evidence": "read", "paths": ["src/*"]}}])


@pytest.mark.parametrize("kind", ["write", "test"])
def test_a_plan_step_no_authorized_tool_can_satisfy_is_refused_when_the_harness_is_built(tmp_path, workspace, kind):
    """计划要求了某类证据，任务的工具授权却产生不出它：这一步永远完不成。装配 Harness 时就拒绝，
    不等模型跑到那一步才收到"未知工具 / 工具未授权"。"""
    task = inspect_task(workspace, allowed_tools=["read_file"], plan=[{"id": "step", "objective": "需要证据的一步", "when": {"evidence": kind}}])

    with pytest.raises(ConfigError, match="计划无法完成.*「step」需要 " + kind + " 证据"):
        GuardedHarness(task=task, policy=make_policy(), data_dir=tmp_path / "data")


# ---------- H3：达到最大轮数或预算 ----------


def test_h3_max_steps_stops_with_an_explicit_reason_and_no_extra_model_call(inspect_run):
    """H3（P0）：达到最大轮数 → 以明确的 StopReason 停止，不伪装成功。"""
    harness, model = inspect_run([READ] * 4, policy=make_policy(budget={"max_steps": 3}))

    state = harness.start()

    assert (state.status, state.stop_reason) == (RunStatus.SUSPENDED, StopReason.MAX_STEPS)
    assert state.final_answer is None and state.step == 3
    assert len(model.prompts) == 3  # 达到上限后不会再额外调一次模型"强行要一个最终答复"
    assert (state.transitions[-1].event, state.transitions[-1].stop_reason) == ("stop_max_steps", StopReason.MAX_STEPS)
    assert harness.checkpoints(state.run_id)[-1].reason == "stop_max_steps"  # 停止时的现场完整保留，可以恢复

    with pytest.raises(BudgetExhausted):
        harness.resume(state.run_id)
    with pytest.raises(ValueError, match="只能上调"):
        harness.adjust_budget(state.run_id, by="owner", max_steps=2)
    harness.adjust_budget(state.run_id, by="owner", max_steps=4, note="one more round")
    assert harness.status(state.run_id).stop_reason is StopReason.MAX_STEPS  # 上调预算本身不改变 run 的状态

    state = harness.resume(state.run_id)  # 只多拿到一轮：步数按整个 Run 累计，恢复不清零

    assert (state.status, state.stop_reason, state.step) == (RunStatus.SUSPENDED, StopReason.MAX_STEPS, 4)
    assert len(model.prompts) == 4


def test_h3_token_budget_is_cumulative_across_resumes(inspect_run):
    harness, model = inspect_run(
        [READ, READ, NOTE_CALL, DONE], policy=make_policy(budget={"max_tokens": 100_000}), tokens_per_step=(60_000, 0)
    )

    state = harness.start()

    assert (state.status, state.stop_reason, state.step) == (RunStatus.SUSPENDED, StopReason.BUDGET_EXCEEDED, 2)
    assert state.budget.used_tokens == 120_000 and len(model.prompts) == 2
    with pytest.raises(BudgetExhausted):
        harness.resume(state.run_id)

    harness.adjust_budget(state.run_id, by="owner", max_tokens=240_000)
    state = harness.resume(state.run_id)

    assert state.status is RunStatus.COMPLETED and state.budget.used_tokens == 240_000
    model.assert_consumed()


def test_h3_tool_call_budget_is_enforced_by_the_gate(inspect_run, handler_calls):
    other_read = call("read_file", path="tools/check.py")  # 换一个参数：不触发"连续相同动作"的拦截，只看预算
    harness, model = inspect_run([READ, READ, READ, other_read, NOTE_CALL, NOTE_CALL, DONE], policy=make_policy(budget={"max_tool_calls": 2}))

    state = harness.start()

    assert (state.status, state.stop_reason) == (RunStatus.SUSPENDED, StopReason.BUDGET_EXCEEDED)
    assert (state.actions[-1].tool_name, state.actions[-1].state, state.actions[-1].rule) == ("read_file", "rejected", BUDGET_EXCEEDED)
    assert state.budget.used_tool_calls == 2 and count_calls(handler_calls, "read_file") == 2  # 超出预算的调用没有进入 handler
    with pytest.raises(BudgetExhausted):
        harness.resume(state.run_id)

    harness.adjust_budget(state.run_id, by="owner", max_tool_calls=3)
    state = harness.resume(state.run_id)  # 多出来的那一次调用用掉之后，模型再次写笔记：又被预算拦下

    assert (state.status, state.stop_reason) == (RunStatus.SUSPENDED, StopReason.BUDGET_EXCEEDED)
    assert (state.actions[-1].tool_name, state.actions[-1].state, state.actions[-1].rule) == ("write_file", "rejected", BUDGET_EXCEEDED)
    assert state.budget.used_tool_calls == 3 and count_calls(handler_calls, "write_file") == 0  # 每次上调换来的调用次数是确定的：不多执行

    harness.adjust_budget(state.run_id, by="owner", max_tool_calls=4)
    state = harness.resume(state.run_id)

    assert state.status is RunStatus.COMPLETED and state.budget.used_tool_calls == 4
    model.assert_consumed()


def test_h3_approved_action_is_not_executed_while_the_budget_is_exhausted(make_harness, workspace, handler_calls):
    """预算见底时 resume：一个动作都不执行（包括已经批准的写入），先上调预算再来；批准本身不作废。"""
    harness, model = make_harness([CHECK, FIX, CHECK, REPORT_CALL, DONE], policy=make_policy(budget={"max_steps": 2}))
    waiting = harness.start()

    assert waiting.status is RunStatus.WAITING_APPROVAL  # 第 2 步是修复：停下等审批，步数预算也同时用到了上限
    harness.approve(waiting.run_id, waiting.pending_approvals[0].approval_id, by="reviewer")

    with pytest.raises(BudgetExhausted, match="步数预算已用完"):
        harness.resume(waiting.run_id)

    assert count_calls(handler_calls, "write_file") == 0 and read_app(workspace) == APP_BUGGY  # 已批准的写入也没有发生
    stored = harness.status(waiting.run_id)
    assert (stored.status, stored.approval("apr-1").status) == (RunStatus.WAITING_APPROVAL, ApprovalStatus.APPROVED)  # 批准仍然有效，等预算
    assert len(model.prompts) == 2  # 预算检查在调用模型之前

    harness.adjust_budget(waiting.run_id, by="owner", max_steps=6)

    assert harness.resume(waiting.run_id).status is RunStatus.COMPLETED
    assert count_calls(handler_calls, "write_file") == 2  # 修复 + 报告各一次：上调预算之后，已批准的修复只执行了一遍
    model.assert_consumed()


# ---------- 安全边界：停止原因一律优先于完成 ----------

WITHHELD = "本轮的最终答复已通过完成检查，但没有被采纳为完成"


def test_h3_final_answer_on_the_step_that_exceeds_the_token_budget_is_withheld(inspect_run):
    """H3（P0）：最终答复这一轮记完账才超过 token 预算。完成迁移排在记账之后：这一轮不算完成，
    run 以 budget_exceeded 停下（非成功），上调预算、重新提交之后才完成。"""
    harness, model = inspect_run([READ, NOTE_CALL, DONE, DONE], policy=make_policy(budget={"max_tokens": 150_000}), tokens_per_step=(60_000, 0))

    state = harness.start()

    assert (state.status, state.stop_reason, state.step) == (RunStatus.SUSPENDED, StopReason.BUDGET_EXCEEDED, 3)
    assert state.budget.used_tokens == 180_000 and state.final_answer is None
    assert [step.status for step in state.plan.steps] == [PlanStepStatus.COMPLETED] * 2  # 计划其实已经全部完成：拦下它的只有预算
    assert WITHHELD in state.transitions[-1].note and state.transitions[-1].at_step == 3
    assert not [event for event in harness.trace(state.run_id) if event.event == "final_answer_accepted"]
    assert harness.checkpoints(state.run_id)[-1].reason == "stop_budget"  # 停止时的现场完整保留
    with pytest.raises(BudgetExhausted):
        harness.resume(state.run_id)

    harness.adjust_budget(state.run_id, by="owner", max_tokens=240_000)
    state = harness.resume(state.run_id)  # 模型重新提交最终答复

    assert (state.status, state.stop_reason, state.step) == (RunStatus.COMPLETED, StopReason.COMPLETED, 4)
    assert state.final_answer == DONE[1]["answer"] and state.budget.used_tokens == 240_000
    assert harness.verify_audit(state.run_id) == []
    model.assert_consumed()


def test_h3_a_turn_that_mixes_a_budget_rejected_call_with_final_answer_does_not_complete(inspect_run):
    """同一轮里既有超出工具调用预算的调用，又有最终答复（它通过了完成检查）。框架不承认这样的轮是最终答复，
    而且这一步同时踩到了预算停止条件：run 以 budget_exceeded 停下，不写入完成态。"""
    other_read = call("read_file", path="tools/check.py")
    harness, model = inspect_run([READ, NOTE_CALL, [other_read, DONE], DONE], policy=make_policy(budget={"max_tool_calls": 2}))

    state = harness.start()

    assert (state.status, state.stop_reason) == (RunStatus.SUSPENDED, StopReason.BUDGET_EXCEEDED)
    assert state.final_answer is None and state.budget.used_tool_calls == 2
    assert [(item.tool_name, item.rule) for item in state.actions if item.rule == BUDGET_EXCEEDED] == [("read_file", BUDGET_EXCEEDED)]
    assert not [event for event in harness.trace(state.run_id) if event.event == "final_answer_accepted"]
    failed = [event for event in harness.trace(state.run_id) if event.event == "model_turn_failed"]
    assert [(event.step, event.rule) for event in failed] == [(3, "AgentExecutionError")]  # 这一轮为什么没有被采纳，审计里有记录

    harness.adjust_budget(state.run_id, by="owner", max_tool_calls=3)
    state = harness.resume(state.run_id)

    assert state.status is RunStatus.COMPLETED and state.final_answer == DONE[1]["answer"]
    model.assert_consumed()


def test_a_pause_request_reaching_the_final_step_wins_over_completion(inspect_run):
    harness, model = inspect_run([READ, NOTE_CALL, DONE, DONE])

    state = harness.start(pause_after_steps=3)  # 步数上限恰好落在最终答复这一轮

    assert (state.status, state.stop_reason, state.step) == (RunStatus.SUSPENDED, StopReason.PAUSED, 3)
    assert state.final_answer is None and WITHHELD in state.transitions[-1].note
    assert "resume 之后重新提交即可" in state.transitions[-1].note

    assert harness.resume(state.run_id).status is RunStatus.COMPLETED
    model.assert_consumed()


def test_a_cancel_request_reaching_the_final_step_wins_over_completion(inspect_run, monkeypatch):
    """最终答复刚通过完成检查的那一刻收到取消：取消优先，run 以 cancelled 结束，不是完成。"""
    run_id = "run-cancel-final"
    monkeypatch.setattr(harness_module, "new_run_id", lambda: run_id)
    harness: GuardedHarness | None = None

    def cancel_as_the_answer_arrives(record) -> None:
        if record.tool_name == "final_answer":
            assert harness is not None
            harness.request_cancel(run_id, by="operator", reason="changed my mind")

    harness, model = inspect_run([READ, NOTE_CALL, DONE], fault_hooks=FaultHooks(before_result_saved=cancel_as_the_answer_arrives))

    state = harness.start()

    assert (state.status, state.stop_reason) == (RunStatus.CANCELLED, StopReason.CANCELLED)
    assert state.final_answer is None
    assert state.transitions[-1].note == f"用户取消（operator（changed my mind））；{WITHHELD}"
    assert harness.checkpoints(state.run_id)[-1].reason == "cancelled"
    model.assert_consumed()
