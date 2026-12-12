"""Harness：把模型、工具、Gate、Sandbox、State、Checkpoint、Audit 和完成检查装配成一条可恢复的运行链路。

Agent 只有一条运行入口（_run）：模型的每一次决策都发生在它里面，业务规则不散落在 handler。
- start / resume 是仅有的两个会驱动模型的入口；
- approve / reject / cancel / pause / resolve_unknown / accept_workspace / adjust_budget 是人工介入入口，
  只改状态、不驱动模型；
- 完成与否由程序根据"当前 Diff + 当前有效的测试证据 + 交付产物"判定，不从模型的最后一句话推断。

停止发生在安全步骤边界：先记账，再迁移状态并落盘，再存档，最后才打断 agent——之后不会再有任何模型调用或工具执行。
完成迁移也只发生在这个边界上，并且排在记账与停止判断之后：最终答复通过完成检查还不够，这一步不能同时踩到任何停止条件。
"""

from __future__ import annotations

import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from smolagents import Model
from smolagents.memory import ActionStep
from smolagents.monitoring import AgentLogger, LogLevel
from smolagents.utils import AgentError, AgentGenerationError

from .agent import GuardedToolCallingAgent, MaxStepsReached
from .audit import AuditEvent, AuditLog
from .checkpoint import (
    COMPLETED_REASON,
    STEP_REASON,
    Checkpoint,
    Checkpointer,
    ResumePlan,
    make_action_step,
    make_note_step,
    memory_from_dicts,
    memory_to_dicts,
    plan_resume,
)
from .config import ConfigError, Policy, TaskSpec, config_dir
from .gate import (
    FAILED,
    LIVE_APPROVALS,
    OK,
    REJECT,
    FaultHooks,
    Gate,
    final_answer_spec,
    specs_for,
)
from .prompts import (
    FINAL_REJECTED_PREFIX,
    approval_executed_note,
    approval_invalidated_note,
    approval_rejected_note,
    harness_instructions,
    recovered_note,
    resume_prompt,
    task_prompt,
)
from .sandbox import CancelSignal, Sandbox, SandboxViolation, read_marker, write_marker
from .state_store import (
    TERMINAL_STATUSES,
    ActionRecord,
    Approval,
    ApprovalStatus,
    Evidence,
    IllegalTransition,
    PlanStep,
    PlanStepStatus,
    RiskClass,
    RunState,
    RunStatus,
    RunLocked,
    StateStore,
    StopReason,
    TransitionRecord,
    advance,
    exhausted_budgets,
    new_run_id,
    new_run_state,
    next_id,
)
from .tools import TOOL_CLASSES, RepoTool, build_tools, unsatisfiable_steps
from .utils import clip, glob_match, sha256_bytes, truncate, utc_now_iso

AUDIT_FILE = "audit.jsonl"
CANCEL_MARKER = "CANCEL"
PAUSE_MARKER = "PAUSE"
NOTE_LIMIT = 500  # 写进状态迁移记录与审计的文字上限
ANSWER_LIMIT = 4000  # 保存在状态里的最终答复上限
FINAL_ACCEPTED = "FINAL_ACCEPTED"
UNRESOLVED = ("started", "unknown")
# 最终答复通过了完成检查、但这个安全边界有停止原因：答复不采纳为完成，原因写进状态迁移记录
WITHHELD_NOTE = "；本轮的最终答复已通过完成检查，但没有被采纳为完成"
RESUMABLE_STOPS = (StopReason.PAUSED, StopReason.BUDGET_EXCEEDED)  # 这些停止原因之下，resume 后重新提交最终答复即可


# ---------- 异常 ----------


class RunTerminal(Exception):
    """run 已经结束（完成、失败或取消），不能再驱动。"""


class ReviewRequired(Exception):
    """run 停在"等待人工核对"，核对完成之前不能继续。"""


class BudgetExhausted(Exception):
    """预算已用完：继续之前需要人工上调预算。"""


class ApprovalNotPending(Exception):
    """审批单不存在，或已经不是待审批状态。"""


class CompletionRejected(Exception):
    """模型给出了最终答复，但证据不足：列出缺什么，让模型继续。"""

    def __init__(self, missing: list[str]) -> None:
        self.missing = missing
        super().__init__(str(self))

    def __str__(self) -> str:
        items = "\n".join(f"- {item}" for item in self.missing)
        return (
            f"{FINAL_REJECTED_PREFIX}: 完成证据不足，最终答复未被接受。缺少:\n{items}\n"
            "请继续使用工具补齐证据和交付物，不要只给出文字说明。"
        )


# ---------- 完成检查（纯函数） ----------


@dataclass(frozen=True)
class WorkspaceFacts:
    """完成检查所依据的现场事实，全部由程序读取真实文件得到。"""

    deliverables_missing: tuple[str, ...]  # 不存在或为空的交付物（任务里写的原样路径）
    deliverables_present: tuple[str, ...]  # 存在且非空的交付物（规范化后的工作区相对路径）
    changed_paths: tuple[str, ...]  # 相对运行开始时新增或修改的文件
    out_of_scope: tuple[str, ...]  # 其中不在允许写入范围内的
    scope_digest: str | None  # 受测内容的当前指纹
    workspace_digest: str  # 整个工作区的当前摘要


@dataclass(frozen=True)
class CompletionReport:
    ok: bool
    missing: list[str]


def collect_facts(sandbox: Sandbox, task: TaskSpec, state: RunState) -> WorkspaceFacts:
    missing, present = [], []
    for path in task.deliverables:
        try:
            real = sandbox.resolve_path(path, write=False)
            if real.is_file() and real.stat().st_size > 0:
                present.append(real.relative_to(sandbox.root).as_posix())
                continue
        except (SandboxViolation, OSError):
            pass
        missing.append(path)
    changed = sandbox.changed_paths(state.workspace.baseline_hashes)
    out_of_scope = [path for path in changed if glob_match(path, task.writable_paths) is None]
    scope = sandbox.digest(task.tests.scope_paths) if task.tests is not None else None
    return WorkspaceFacts(tuple(missing), tuple(present), tuple(changed), tuple(out_of_scope), scope, sandbox.workspace_digest())


def matching_evidence(step: PlanStep, state: RunState) -> list[Evidence]:
    """某个计划步骤用得上的证据：仍然有效、类别与路径都符合条件，按产生顺序排列。"""
    condition = step.when
    items = [item for item in state.evidence if item.valid and (condition.evidence is None or item.kind == condition.evidence)]
    if condition.paths:
        items = [item for item in items if item.path is not None and any(glob_match(item.path, [pattern]) for pattern in condition.paths)]
    return items


def latest_test_evidence(state: RunState) -> Evidence | None:
    """最新一次有效的测试结果：失败、超时、取消也算一次结果，不能被更早的通过记录顶替。"""
    return next((item for item in reversed(state.evidence) if item.valid and item.kind == "test"), None)


def step_gaps(step: PlanStep, state: RunState, facts: WorkspaceFacts) -> list[str]:
    """该计划步骤距离完成还缺什么；空列表表示已完成。"""
    condition, gaps = step.when, []
    if condition.deliverable and facts.deliverables_missing:
        gaps.append(f"交付物缺失或为空: {', '.join(facts.deliverables_missing)}")
    if condition.evidence is not None:
        items = matching_evidence(step, state)
        if condition.evidence == "test" and condition.passed is False:
            # "先确认失败"是历史事实：出现过一次完整的失败结果即成立，也不要求它仍然是最新的一次结果。
            # 现场变化只会让证据"过期"（不再代表当前版本），不会让"曾经观察到失败"变成没有发生过
            history = [item for item in state.evidence if item.kind == "test" and item.exit_code is not None]
            if not any(item.passed is False for item in history):
                gaps.append("需要先运行测试并确认当前是失败的")
        elif not items:
            where = f"（路径需匹配 {', '.join(condition.paths)}）" if condition.paths else ""
            gaps.append(f"缺少 {condition.evidence} 证据{where}")
        elif condition.evidence == "test":
            finished = [item for item in items if item.exit_code is not None]  # 超时、取消的不算一次完整结果
            latest = finished[-1] if finished else None
            if latest is None:
                gaps.append("测试没有完整结果（超时或被取消），需要重新运行")
            else:
                if condition.passed is True and not latest.passed:
                    gaps.append("需要一次通过的测试")
                if condition.test_current and not (latest.passed and latest.stable and latest.scope_digest_after == facts.scope_digest):
                    gaps.append("需要对当前版本的内容重新运行一次通过的测试")
    return gaps


def evaluate_plan(state: RunState, facts: WorkspaceFacts) -> list[PlanStep]:
    """用当前证据刷新每个计划步骤的状态。返回仍未完成的步骤。"""
    unmet: list[PlanStep] = []
    for step in state.plan.steps:
        gaps = step_gaps(step, state, facts)
        step.status = PlanStepStatus.PENDING if gaps else PlanStepStatus.COMPLETED
        step.evidence_ids = [item.evidence_id for item in matching_evidence(step, state)[-3:]]
        if gaps:
            unmet.append(step)
    return unmet


def unproduced_deliverables(state: RunState, facts: WorkspaceFacts) -> list[str]:
    """存在、但不是这次运行产出的交付物：既不在当前 Diff 里，也没有仍然有效的写入证据。"""
    produced = set(facts.changed_paths) | {item.path for item in state.evidence if item.kind == "write" and item.valid}
    return [path for path in facts.deliverables_present if path not in produced]


def verify_completion(task: TaskSpec, state: RunState, facts: WorkspaceFacts) -> CompletionReport:
    """完成 = 当前 Diff + 当前有效的测试证据 + 交付产物。任何一项不满足都说明缺什么。"""
    missing: list[str] = []
    for step in state.plan.steps:
        gaps = step_gaps(step, state, facts)
        if gaps:
            missing.append(f"计划步骤未完成「{step.id}：{step.objective}」—— {'；'.join(gaps)}")
    if facts.deliverables_missing:
        missing.append(f"交付物缺失或为空: {', '.join(facts.deliverables_missing)}")
    unproduced = unproduced_deliverables(state, facts)
    if facts.deliverables_present and len(unproduced) == len(facts.deliverables_present):
        missing.append(f"没有交付物是这次运行产出的（只读取、没有写入或改动任何文件不算完成）: {', '.join(unproduced)}")
    waiting = [item for item in state.approvals if item.status in LIVE_APPROVALS]
    if waiting:
        missing.append("动作仍在等待审批: " + ", ".join(item.summary.splitlines()[0] for item in waiting))
    if task.tests is not None:
        latest = latest_test_evidence(state)
        if latest is None:
            missing.append("尚未运行测试：任务要求测试通过之后才算完成")
        elif latest.exit_code is None:
            missing.append("测试没有完整结果（超时或被取消），不能作为通过证据，需要重新运行")
        elif not latest.passed:
            missing.append(f"最近一次测试失败（exit={latest.exit_code}）")
        elif not latest.stable:
            missing.append("测试期间受测内容发生变化，这次结果不可信，需要重新运行")
        elif latest.scope_digest_after != facts.scope_digest:
            missing.append("测试证据过期：测试通过之后内容又发生了变化，必须对当前版本重新运行测试")
    if facts.out_of_scope:
        missing.append(f"改动超出允许写入的范围: {', '.join(facts.out_of_scope)}")
    return CompletionReport(not missing, missing)


# ---------- 运行期对象 ----------


@dataclass
class _Session:
    """一个 run 在一次操作里的全部运行期资源。每次操作重新打开，状态以磁盘上的为准。"""

    state: RunState
    sandbox: Sandbox
    cancel: CancelSignal
    audit: AuditLog
    checkpointer: Checkpointer
    tools: list[RepoTool]
    gate: Gate
    pause_marker: Path
    agent: GuardedToolCallingAgent | None = None

    @property
    def run_id(self) -> str:
        return self.state.run_id


class _Drive:
    """一次驱动过程的回调对象：在每个安全步骤边界记账、刷新计划、判定是否停止并存档。"""

    def __init__(self, harness: "GuardedHarness", session: _Session, *, pause_after_steps: int | None = None) -> None:
        self.harness = harness
        self.session = session
        self.state = session.state
        self.pause_after_steps = pause_after_steps
        self.stop_reason: StopReason | None = None  # 本轮边界上已落实的停止原因
        self.accepted_answer: Any = None  # 通过了完成检查、等待在安全边界落实的最终答复
        self.answer_rejected = False  # 本步的最终答复被完成检查拒绝：它已经单独记为 final_answer_rejected

    def on_step_end(self, memory_step: ActionStep, agent: GuardedToolCallingAgent | None = None) -> None:
        usage = memory_step.token_usage
        if usage is not None:
            self.state.budget.used_tokens += usage.input_tokens + usage.output_tokens
        if sys.exception() is not None:
            return  # 异常正在向外传播：状态迁移交给 _run 的异常处理
        self.state.step += 1
        self.harness._after_step(self, memory_step, agent)

    def check_final_answer(self, final_answer: Any, memory: Any, agent: Any = None) -> bool:
        """完成检查：证据不足就拒绝最终答复，并说明缺什么。通过的答复只记下——完成迁移留到安全边界，
        那时本步的 token 已经记账、预算与停止条件也已经判断过。"""
        self.accepted_answer = self.harness._check_completion(self, final_answer)
        return True


# ---------- Harness ----------


STOP_EVENTS: dict[StopReason, str] = {
    StopReason.WAITING_APPROVAL: "approval_requested",
    StopReason.BUDGET_EXCEEDED: "stop_budget",
    StopReason.PAUSED: "paused",
    StopReason.MAX_STEPS: "stop_max_steps",
    StopReason.CANCELLED: "cancelled",
    StopReason.WORKSPACE_CHANGED: "review_required",
}


def _budget_summary(state: RunState) -> str:
    budget = state.budget
    return f"步数 {state.step}/{budget.max_steps}，工具调用 {budget.used_tool_calls}/{budget.max_tool_calls}，token {budget.used_tokens}/{budget.max_tokens}"


def _in_brackets(note: str) -> str:
    note = note.strip()
    return f"（{note}）" if note else ""


def _is_blank(step: ActionStep) -> bool:
    return step.model_output is None and not step.tool_calls and step.error is None and not step.observations


class GuardedHarness:
    def __init__(
        self,
        *,
        task: TaskSpec,
        policy: Policy,
        data_dir: Path | str,
        model: Model | None = None,
        fault_hooks: FaultHooks | None = None,
        verbosity_level: LogLevel = LogLevel.OFF,
    ) -> None:
        unknown = sorted(set(task.allowed_tools) - set(TOOL_CLASSES))
        if unknown:
            raise ConfigError(f"任务 {task.name!r} 声明了不存在的工具: {unknown}")
        if "final_answer" in task.allowed_tools:
            raise ConfigError("final_answer 由 Harness 自己登记，不要写进任务的 allowed_tools")
        blocked = unsatisfiable_steps(task)
        if blocked:
            # 例如计划里有"写说明文档"这一步，任务却没有授权 write_file：这样的步骤永远完不成，
            # 与其等模型跑到那一步才收到"未知工具"，不如在装配时就拒绝
            details = "；".join(f"「{step_id}」需要 {kind} 证据" for step_id, kind in blocked)
            raise ConfigError(f"任务 {task.name!r} 的计划无法完成：{details}，但 allowed_tools 里没有能产生这类证据的工具（{', '.join(task.allowed_tools)}）")
        self.task = task
        self.policy = policy
        self.store = StateStore(Path(data_dir))
        self.model = model  # 只有人工介入与查询时可以为 None；驱动模型前在 _prepare 里校验
        self.fault_hooks = fault_hooks or FaultHooks()
        self.verbosity_level = verbosity_level
        self._active: _Session | None = None  # 当前进程正在驱动的 run（供 Ctrl-C 等进程内信号使用）
        self._active_lock = threading.Lock()

    # ---------- 运行入口 ----------

    def start(self, instruction: str = "", *, pause_after_steps: int | None = None) -> RunState:
        """发起新的 run 并驱动它。返回时 run 一定停在一个安全边界上（或已结束）。"""
        run_id = new_run_id()
        root = self.task.resolve_workspace(config_dir())
        if not root.is_dir():
            raise ConfigError(f"任务工作区不存在: {root}")
        with self.store.lock(run_id):
            run_dir = self.store.run_dir(run_id)
            cancel = CancelSignal(run_dir / CANCEL_MARKER)
            sandbox = Sandbox(root, self.policy.sandbox, writable=self.task.writable_paths, cancel=cancel)
            state = new_run_state(run_id, self.task, root, self.policy.budget, sandbox.file_hashes(), sandbox.workspace_digest())
            state.instruction = instruction
            advance(state, "run_started")
            audit = AuditLog(run_dir / AUDIT_FILE)
            audit.append(
                run_id=run_id,
                event="run_started",
                actor="harness",
                decision=OK,
                rule="run_started",
                step=0,
                task=self.task.name,
                instruction=instruction,
                budget=_budget_summary(state),
            )
            self.store.create(state)
            session = self._session(state, sandbox, cancel, audit)
            self._checkpoint(session, [], "start")
            return self._run(session, task_prompt(self.task, instruction), pause_after_steps=pause_after_steps)

    def resume(self, run_id: str, *, pause_after_steps: int | None = None) -> RunState:
        """从最近的安全存档恢复。恢复前先核对现场；核对不过就停在等待人工核对，不带着过期事实继续跑。"""
        with self.store.lock(run_id):
            session = self._open(run_id)
            state = session.state
            if state.status in TERMINAL_STATUSES:
                raise RunTerminal(f"run {run_id} 已经结束（{state.status.value}），不能恢复")
            if session.cancel.is_set():
                # 之前发出的取消请求还没被落实（例如驱动进程在落实之前就结束了）
                note = f"落实此前发出的取消请求{_in_brackets(session.cancel.note())}"
                session.cancel.clear()
                self._transition(session, "cancelled", stop_reason=StopReason.CANCELLED, note=note)
                return state
            if not Path(state.workspace.root).is_dir():
                raise ConfigError(f"run 绑定的工作区不存在: {state.workspace.root}")
            # 暂停标记只对"当时那次驱动"有效：上一次驱动已经结束，遗留的标记不能让这次恢复一开步就停
            session.pause_marker.unlink(missing_ok=True)

            checkpoint = session.checkpointer.latest()
            plan = plan_resume(state, session.checkpointer.latest_seen(), session.sandbox.workspace_digest())
            if not plan.ok:
                if state.status is RunStatus.WAITING_REVIEW:
                    raise ReviewRequired(plan.note)
                self._enter_review(session, plan, checkpoint)
                return state

            agent, drive = self._prepare(session, pause_after_steps)
            agent.memory.steps = memory_from_dicts(checkpoint.memory, agent.logger) if checkpoint else []
            notes = self._reconcile(session, plan)
            self.store.save(state)  # 作废的申请已经写进审计：状态必须同步落盘，哪怕下面立刻因为预算停下
            if state.status is RunStatus.WAITING_REVIEW:
                self._transition(session, "review_resolved", stop_reason=None, note="人工核对完成，现场与落盘状态一致")
            # 与运行中的边界检查、Gate 的预算检查保持同一口径：预算见底就不执行任何动作（包括已批准的），
            # 先上调预算再 resume；否则已批准的写入会发生，模型却没有机会看到它的结果
            exhausted = exhausted_budgets(state)
            if exhausted:
                raise BudgetExhausted(f"{'、'.join(exhausted)}预算已用完（{_budget_summary(state)}），继续之前请先上调预算（命令行 budget <run_id>，接口 adjust_budget）")
            if state.status is RunStatus.WAITING_APPROVAL:
                approved = [item for item in state.approvals if item.status is ApprovalStatus.APPROVED]
                pending = [item for item in state.approvals if item.status is ApprovalStatus.PENDING]
                if approved:
                    self._transition(session, "approval_granted", stop_reason=None, note=f"审批人批准了 {len(approved)} 个动作，由系统执行")
                    notes.extend(self._execute_approved(session, agent, approved))
                    if pending:
                        agent.memory.steps.extend(notes)
                        self._sync_plan(session)
                        self._transition(session, "approval_requested", stop_reason=StopReason.WAITING_APPROVAL, note="仍有动作等待审批")
                        self._checkpoint(session, agent.memory.steps, STOP_EVENTS[StopReason.WAITING_APPROVAL])
                        return state
                elif pending:
                    return state  # 没有新的审批决定：继续等待
                else:
                    self._transition(session, "approval_rejected", stop_reason=StopReason.APPROVAL_REJECTED, note="待审批的动作都已被拒绝或失效")

            if state.status not in (RunStatus.RUNNING, RunStatus.SUSPENDED):
                raise IllegalTransition(f"run {run_id} 当前状态是 {state.status.value}，不能驱动模型")
            self._transition(session, "run_resumed", stop_reason=None, note=f"从存档 #{plan.checkpoint_seq} 恢复")
            agent.memory.steps.extend(notes)
            self._sync_plan(session)
            self.store.save(state)
            self._checkpoint(session, agent.memory.steps, "resume")
            note = self._resume_note(plan)
            return self._run(session, resume_prompt(state, note), agent=agent, drive=drive)

    # ---------- 人工介入入口（只改状态，不驱动模型） ----------

    def approve(self, run_id: str, approval_id: str, *, by: str, note: str = "") -> Approval:
        return self._decide(run_id, approval_id, approve=True, by=by, note=note)

    def reject(self, run_id: str, approval_id: str, *, by: str, note: str = "") -> Approval:
        return self._decide(run_id, approval_id, approve=False, by=by, note=note)

    def _decide(self, run_id: str, approval_id: str, *, approve: bool, by: str, note: str) -> Approval:
        if not by.strip():
            raise ValueError("审批必须署名（by 不能为空）")
        with self.store.lock(run_id):
            session = self._open(run_id)
            state = session.state
            if state.status is not RunStatus.WAITING_APPROVAL:
                raise IllegalTransition(f"run {run_id} 当前状态是 {state.status.value}，不能审批（只有 waiting_approval 可以）")
            approval = self._approval(state, approval_id)
            if approval.status is not ApprovalStatus.PENDING:
                raise ApprovalNotPending(f"审批单 {approval_id} 的状态是 {approval.status.value}，不能再次处理")
            approval.status = ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
            approval.decided_at = utc_now_iso()
            approval.decided_by = by.strip()
            approval.decided_note = note or None
            session.audit.append(
                run_id=run_id,
                event="approval_decided",
                actor=approval.decided_by,
                decision="approved" if approve else "rejected",
                rule=approval.rule,
                tool_call_id=approval.tool_call_id,
                tool_name=approval.tool_name,
                step=approval.step,
                approval_id=approval_id,
                fingerprint=approval.fingerprint,
                note=note,
            )
            if not approve and not state.pending_approvals:
                self._transition(session, "approval_rejected", stop_reason=StopReason.APPROVAL_REJECTED, note=f"{approval.decided_by} 拒绝了全部待审批动作")
            else:
                self.store.save(state)
            return approval

    def cancel(self, run_id: str, *, by: str = "user", reason: str = "") -> RunState:
        """取消。有进程正在驱动时只发信号（正在执行的命令会被真实终止，运行在下一个安全边界停止）；
        没有进程驱动时直接迁移到 cancelled。"""
        state = self.status(run_id)
        if state.status in TERMINAL_STATUSES:
            raise RunTerminal(f"run {run_id} 已经结束（{state.status.value}），不能取消")
        self.request_cancel(run_id, by=by, reason=reason)
        try:
            with self.store.lock(run_id):
                session = self._open(run_id)
                session.cancel.clear()
                if session.state.status in TERMINAL_STATUSES:
                    return session.state
                note = f"取消：{by}{_in_brackets(reason)}"
                self._transition(session, "cancelled", stop_reason=StopReason.CANCELLED, note=note)
                return session.state
        except RunLocked:
            return self.status(run_id)

    def request_cancel(self, run_id: str, *, by: str = "user", reason: str = "") -> None:
        """只发取消信号，不迁移状态：驱动进程读到标记后在安全边界落实，并把请求写进审计。"""
        marker = f"{by}{_in_brackets(reason)}"
        CancelSignal(self.store.run_dir(run_id) / CANCEL_MARKER).request(marker)

    def pause(self, run_id: str, *, by: str = "user", reason: str = "") -> RunState:
        """在下一个安全边界暂停（可恢复）。有进程正在驱动时只发信号。"""
        state = self.status(run_id)
        if state.status is not RunStatus.RUNNING:
            raise IllegalTransition(f"run {run_id} 当前状态是 {state.status.value}，只有运行中的 run 可以暂停")
        write_marker(self.store.run_dir(run_id) / PAUSE_MARKER, f"{by}{_in_brackets(reason)}")
        try:
            with self.store.lock(run_id):
                session = self._open(run_id)
                session.pause_marker.unlink(missing_ok=True)
                if session.state.status in TERMINAL_STATUSES:
                    return session.state
                note = f"暂停：{by}{_in_brackets(reason)}"
                self._transition(session, "paused", stop_reason=StopReason.PAUSED, note=note)
                return session.state
        except RunLocked:
            return self.status(run_id)

    def resolve_unknown(self, run_id: str, action_id: str, *, applied: bool, by: str, note: str = "") -> RunState:
        """人工核对一个"结果不明"的动作：它到底发生了没有。核对之后才允许继续；全程不自动重放。"""
        if not by.strip():
            raise ValueError("核对必须署名（by 不能为空）")
        with self.store.lock(run_id):
            session = self._open(run_id)
            state = session.state
            if state.status is not RunStatus.WAITING_REVIEW:
                raise IllegalTransition(f"run {run_id} 当前状态是 {state.status.value}，不能做结果核对")
            record = self._action(state, action_id)
            if record.state != "unknown":
                raise ValueError(f"动作 {action_id} 的状态是 {record.state}，不是待核对的结果不明动作")
            record.ended_at = record.ended_at or utc_now_iso()
            if applied:
                record.state = "succeeded"
                record.result_summary = f"人工核对确认：动作已实际发生（{by.strip()}）{_in_brackets(note)}"
                self._confirm_applied(session, record)
            else:
                record.state = "failed"
                record.failure_rule = "MANUAL_NOT_APPLIED"
                record.result_summary = f"人工核对确认：动作没有发生（{by.strip()}）{_in_brackets(note)}"
            if record.approval_id is not None:
                approval = self._approval(state, record.approval_id)
                if approval.status is ApprovalStatus.EXECUTING:
                    approval.status = ApprovalStatus.INVALIDATED
            session.audit.append(
                run_id=run_id,
                event="unknown_resolved",
                actor=by.strip(),
                decision=OK if applied else FAILED,
                rule="applied" if applied else "not_applied",
                tool_call_id=record.tool_call_id,
                tool_name=record.tool_name,
                step=record.step,
                action_id=action_id,
                note=note,
            )
            if any(item.state in UNRESOLVED for item in state.actions):
                self.store.save(state)
            else:
                self._transition(session, "review_resolved", stop_reason=None, note="结果不明的动作已全部核对")
            return state

    def _confirm_applied(self, session: _Session, record: ActionRecord) -> None:
        """确认动作已发生：补上它本该留下的证据与幂等记录，并让工作区基线跟上现场。"""
        state = session.state
        if record.risk is RiskClass.WRITE:
            if record.fingerprint not in state.loop_guard.applied_mutations:
                state.loop_guard.applied_mutations.append(record.fingerprint)
            content_hash = None
            path = record.arguments.get("path") if isinstance(record.arguments, dict) else None
            if path is not None:
                try:
                    content_hash = sha256_bytes(session.sandbox.resolve_path(path, write=True).read_bytes())
                except (SandboxViolation, OSError):
                    content_hash = None
            state.evidence.append(
                Evidence(
                    evidence_id=next_id(state, "evidence", "ev"),
                    kind="write",
                    step=record.step,
                    action_id=record.action_id,
                    tool_call_id=record.tool_call_id,
                    tool_name=record.tool_name,
                    path=path,
                    content_hash=content_hash,
                    summary=f"{record.result_summary}；文件当前哈希 {content_hash or '读取失败'}",
                    created_at=utc_now_iso(),
                )
            )
        state.workspace.digest = session.sandbox.workspace_digest()

    def accept_workspace(self, run_id: str, *, by: str, note: str = "") -> RunState:
        """人工核对后接受当前现场：过期证据与旧审批作废（需要重新产生的必须重新产生），工作区基线改为当前现场。"""
        if not by.strip():
            raise ValueError("核对必须署名（by 不能为空）")
        with self.store.lock(run_id):
            session = self._open(run_id)
            state = session.state
            if state.status is not RunStatus.WAITING_REVIEW:
                raise IllegalTransition(f"run {run_id} 当前状态是 {state.status.value}，不能接受现场")
            if any(item.state in UNRESOLVED for item in state.actions):
                raise ReviewRequired("仍有结果不明的动作没有核对，请先 resolve_unknown")
            reason = f"人工核对后接受当前现场（{by.strip()}）{_in_brackets(note)}"
            self._adopt_accepted_scene(session, by.strip())
            # 现场基线改为当前：此后"当前 Diff"从被接受的现场算起，外部改动不再是 Harness 的越界改动
            state.workspace.baseline_hashes = session.sandbox.file_hashes()
            state.workspace.digest = session.sandbox.workspace_digest()
            self._transition(session, "review_resolved", stop_reason=None, note=reason)
            return state

    def _adopt_accepted_scene(self, session: _Session, by: str) -> None:
        """人工接受现场之后，让"写入类事实"与现场一致——否则计划会卡在永远补不回来的步骤上：
        - 模型此前的写入仍然在现场（内容哈希一致）：对应证据重新有效；
        - 已经不在现场的写入：证据保持失效，模型可以重新发起（写幂等按文件当前内容判断，不会拦它）；
        - 现场里由外部产生的改动：记一条署名的写入证据（计划里的步骤也可能由人完成）。
        测试与读取证据不恢复：它们必须对当前版本重新产生。
        """
        state, sandbox = session.state, session.sandbox

        def current_hash(path: str) -> str | None:
            try:
                return sha256_bytes(sandbox.resolve_path(path, write=False).read_bytes())
            except (SandboxViolation, OSError):
                return None

        changed = {path: current_hash(path) for path in sandbox.changed_paths(state.workspace.baseline_hashes)}
        for item in state.evidence:
            if item.kind != "write" or item.valid or item.path is None:
                continue
            if changed.get(item.path) == item.content_hash:
                item.valid = True
                session.audit.append(run_id=state.run_id, event="evidence_revalidated", actor="harness", decision=OK, rule="WORKSPACE_ACCEPTED", step=state.step, evidence_id=item.evidence_id, path=item.path, accepted_by=by)
        covered = {item.path for item in state.evidence if item.kind == "write" and item.valid}
        for path, content_hash in sorted(changed.items()):
            if path in covered:
                continue
            evidence = Evidence(
                evidence_id=next_id(state, "evidence", "ev"),
                kind="write",
                step=state.step,
                action_id="external",
                tool_call_id="external",
                tool_name="accept_workspace",
                path=path,
                content_hash=content_hash,
                summary=f"外部修改，经人工核对后接受（{by}）",
                created_at=utc_now_iso(),
            )
            state.evidence.append(evidence)
            session.audit.append(run_id=state.run_id, event="evidence_recorded", actor=by, decision=OK, rule="WORKSPACE_ACCEPTED", step=state.step, evidence_id=evidence.evidence_id, path=path, content_hash=content_hash)

    def adjust_budget(self, run_id: str, *, by: str, note: str = "", max_steps: int | None = None, max_tool_calls: int | None = None, max_tokens: int | None = None) -> RunState:
        """上调预算（只能上调）。因预算停止的 run 由此可以恢复。"""
        with self.store.lock(run_id):
            session = self._open(run_id)
            state = session.state
            if state.status in TERMINAL_STATUSES:
                raise RunTerminal(f"run {run_id} 已经结束（{state.status.value}），不能调整预算")
            updates = {name: value for name, value in (("max_steps", max_steps), ("max_tool_calls", max_tool_calls), ("max_tokens", max_tokens)) if value is not None}
            if not updates:
                raise ValueError("至少指定一项要上调的预算")
            lowered = [name for name, value in updates.items() if value < getattr(state.budget, name)]
            if lowered:
                raise ValueError(f"预算只能上调，不能下调: {lowered}")
            before = _budget_summary(state)
            for name, value in updates.items():
                setattr(state.budget, name, value)
            session.audit.append(run_id=run_id, event="budget_adjusted", actor=by, decision=OK, rule="budget_adjusted", step=state.step, before=before, after=_budget_summary(state), note=note)
            self.store.save(state)
            return state

    # ---------- 只读入口 ----------

    def status(self, run_id: str) -> RunState:
        return self.store.load(run_id)

    def list_runs(self) -> list[RunState]:
        return self.store.list_runs()

    def trace(self, run_id: str, tool_call_id: str | None = None) -> list[AuditEvent]:
        return AuditLog(self.store.run_dir(run_id) / AUDIT_FILE).trace(run_id, tool_call_id)

    def verify_audit(self, run_id: str) -> list[int]:
        """校验审计哈希链，返回断链或被改写记录的 seq；空列表表示完整。"""
        return AuditLog(self.store.run_dir(run_id) / AUDIT_FILE).verify()

    def checkpoints(self, run_id: str) -> list[Checkpoint]:
        return Checkpointer(self.store.run_dir(run_id)).all()

    def pending_approvals(self, run_id: str) -> list[Approval]:
        return [item for item in self.status(run_id).approvals if item.status is ApprovalStatus.PENDING]

    def interrupt_active(self) -> bool:
        """请求当前进程正在驱动的 run 在下一个安全边界暂停（Ctrl-C 用）。没有在驱动的 run 时返回 False。"""
        with self._active_lock:
            session = self._active
        if session is None:
            return False
        write_marker(session.pause_marker, "sigint")
        return True

    # ---------- 内部：装配 ----------

    def _session(self, state: RunState, sandbox: Sandbox, cancel: CancelSignal, audit: AuditLog) -> _Session:
        run_dir = self.store.run_dir(state.run_id)
        tools = build_tools(sandbox, state.task.allowed_tools)
        gate = Gate(
            policy=self.policy,
            task=state.task,
            sandbox=sandbox,
            state=state,
            audit=audit,
            persist=lambda: self.store.save(state),
            specs=specs_for(tools),
            cancel=cancel,
            fault_hooks=self.fault_hooks,
        )
        if audit.repaired_tail_bytes:
            audit.append(run_id=state.run_id, event="audit_tail_repaired", actor="audit", decision="RECOVERED", rule="PARTIAL_LINE_DROPPED", dropped_bytes=audit.repaired_tail_bytes)
        return _Session(
            state=state,
            sandbox=sandbox,
            cancel=cancel,
            audit=audit,
            checkpointer=Checkpointer(run_dir),
            tools=tools,
            gate=gate,
            pause_marker=run_dir / PAUSE_MARKER,
        )

    def _open(self, run_id: str) -> _Session:
        state = self.store.load(run_id)
        run_dir = self.store.run_dir(run_id)
        cancel = CancelSignal(run_dir / CANCEL_MARKER)
        sandbox = Sandbox(Path(state.workspace.root), self.policy.sandbox, writable=state.task.writable_paths, cancel=cancel)
        return self._session(state, sandbox, cancel, AuditLog(run_dir / AUDIT_FILE))

    def _prepare(self, session: _Session, pause_after_steps: int | None) -> tuple[GuardedToolCallingAgent, _Drive]:
        if self.model is None:
            raise ConfigError("没有配置模型：只有审批、取消、查询这类人工介入入口不需要模型")
        drive = _Drive(self, session, pause_after_steps=pause_after_steps)
        agent = GuardedToolCallingAgent(
            gate=session.gate,
            tools=list(session.tools),
            model=self.model,
            instructions=harness_instructions(self.policy),
            final_answer_checks=[drive.check_final_answer],
            step_callbacks=[drive.on_step_end],
            verbosity_level=self.verbosity_level,
        )
        session.gate.specs["final_answer"] = final_answer_spec(agent.tools["final_answer"])
        session.agent = agent
        return agent, drive

    # ---------- 内部：驱动 ----------

    def _run(self, session: _Session, task_text: str, *, pause_after_steps: int | None = None, agent=None, drive=None) -> RunState:
        """唯一的运行入口：所有模型驱动的执行都发生在这里。"""
        state = session.state
        if agent is None or drive is None:
            agent, drive = self._prepare(session, pause_after_steps)
        remaining = state.budget.max_steps - state.step  # 步数预算按整个 Run 累计：恢复不会重新获得一轮预算
        with self._active_lock:
            self._active = session
        try:
            agent.run(task_text, reset=False, max_steps=remaining)
        except MaxStepsReached:
            if drive.stop_reason is None:
                self._transition(session, STOP_EVENTS[StopReason.MAX_STEPS], stop_reason=StopReason.MAX_STEPS, note=f"达到最大轮数 {_budget_summary(state)}")
                self._checkpoint(session, self._settled_memory(agent), STOP_EVENTS[StopReason.MAX_STEPS])
        except AgentGenerationError as exc:  # 模型调用失败（网络、鉴权、剧本演完等）
            self._fail(session, StopReason.MODEL_ERROR, f"模型调用失败: {exc}")
            raise
        except AgentError as exc:
            if drive.stop_reason is None:  # 只有 Harness 自己会打断 agent：没有对应停止原因说明出了 bug
                self._fail(session, StopReason.INTERNAL_ERROR, f"Agent 异常中断，且没有对应的停止原因: {exc}")
                raise
        except KeyboardInterrupt:
            self._abort(session, "用户硬中断")
            raise
        except Exception as exc:  # 非预期错误如实暴露，不吞掉
            self._fail(session, StopReason.INTERNAL_ERROR, f"{type(exc).__name__}: {exc}")
            raise
        finally:
            with self._active_lock:
                self._active = None
        return state

    def _fail(self, session: _Session, reason: StopReason, message: str) -> None:
        """以失败结束 run：留下明确的停止原因与存档，不伪装成功。"""
        state = session.state
        if state.status is not RunStatus.RUNNING:
            return  # 已经不在运行态：不再迁移，原异常照常抛出
        unresolved = [item.action_id for item in state.actions if item.state == "started"]
        note = truncate(message, NOTE_LIMIT)
        if unresolved:
            note += f"；已启动但结果不明的动作: {', '.join(unresolved)}"
        self._transition(session, "run_failed", stop_reason=reason, note=note)
        self._checkpoint(session, self._settled_memory(session.agent), "run_failed")

    def _abort(self, session: _Session, message: str) -> None:
        """用户硬中断（第二次 Ctrl-C、SIGTERM）：与普通取消落到同一个终态，同样留下停止原因与存档。"""
        state = session.state
        if state.status is not RunStatus.RUNNING:
            return
        self._transition(session, "cancelled", stop_reason=StopReason.CANCELLED, note=truncate(message, NOTE_LIMIT))
        self._checkpoint(session, self._settled_memory(session.agent), "cancelled")

    def _settled_memory(self, agent: GuardedToolCallingAgent | None) -> list:
        """被打断的那一步在记忆里可能只有半截：去掉末尾没有任何内容的步骤再存档。"""
        steps = list(agent.memory.steps) if agent is not None else []
        while steps and isinstance(steps[-1], ActionStep) and _is_blank(steps[-1]):
            steps.pop()
        return steps

    def _after_step(self, drive: _Drive, memory_step: ActionStep, agent: GuardedToolCallingAgent) -> None:
        """安全步骤边界。本步的 token 与步数已经记完账，这里按固定的顺序收尾：
        刷新计划 → 判断要不要停 → 没有停止原因才落实完成迁移 → 落盘并存档 →（要停时）打断 agent。

        完成迁移排在记账与停止判断之后：最后一轮才把预算用光的最终答复不算完成，
        取消 / 暂停请求也不会被"恰好在这一轮完成"盖过去。
        """
        session, state = drive.session, drive.state
        self._audit_failed_turn(drive, memory_step)
        memory_steps = [*agent.memory.steps, memory_step]  # 此时 smolagents 还没有把当前步骤放进记忆
        facts = collect_facts(session.sandbox, state.task, state)
        evaluate_plan(state, facts)
        reason, note = self._stop_reason(session, drive.pause_after_steps, facts)
        if reason is None and memory_step.is_final_answer:
            assert drive.accepted_answer is not None  # is_final_answer 只在完成检查通过之后才会被置位
            self._complete(session, drive.accepted_answer)
            self.store.save(state)
            self._checkpoint(session, memory_steps, COMPLETED_REASON)
            drive.stop_reason = StopReason.COMPLETED
            return
        if reason is None:
            self.store.save(state)
            self._checkpoint(session, memory_steps, STEP_REASON)
            return
        if memory_step.is_final_answer:
            note += WITHHELD_NOTE + ("，resume 之后重新提交即可" if reason in RESUMABLE_STOPS else "")
        if reason is StopReason.WORKSPACE_CHANGED:
            self._invalidate_for_workspace_change(session, note)
        self._transition(session, STOP_EVENTS[reason], stop_reason=reason, note=note)
        self._checkpoint(session, memory_steps, STOP_EVENTS[reason])
        drive.stop_reason = reason
        agent.interrupt()  # 状态已落盘、存档已写好，此后不再有任何模型调用或工具执行

    def _audit_failed_turn(self, drive: _Drive, memory_step: ActionStep) -> None:
        """模型这一轮的输出没有被采纳（只回了文字、解析不出工具调用、把 final_answer 和别的调用混在一轮……）：
        错误回给模型、循环继续——这个决定要留痕。
        被完成检查拒绝的最终答复已经单独记为 final_answer_rejected，这里不重复记。"""
        state = drive.state
        rejected, drive.answer_rejected = drive.answer_rejected, False
        if memory_step.error is None or rejected:
            return
        drive.session.audit.append(
            run_id=state.run_id,
            event="model_turn_failed",
            actor="harness",
            decision=FAILED,
            rule=type(memory_step.error).__name__,
            step=state.step,
            message=truncate(str(memory_step.error), NOTE_LIMIT),
        )

    def _stop_reason(self, session: _Session, pause_after_steps: int | None, facts: WorkspaceFacts) -> tuple[StopReason | None, str]:
        """按优先级判断是否需要在这个边界停下来。返回 (停止原因, 说明)。"""
        state, gate = session.state, session.gate
        if session.cancel.is_set():
            return StopReason.CANCELLED, f"用户取消{_in_brackets(session.cancel.note())}"
        pause_note = read_marker(session.pause_marker)
        if pause_note is not None:
            session.pause_marker.unlink(missing_ok=True)
            return StopReason.PAUSED, f"在安全边界暂停{_in_brackets(pause_note)}"
        if gate.stop_request is not None:
            reason, gate.stop_request = gate.stop_request, None
            return reason, "有待审批的动作，等待人工审批" if reason is StopReason.WAITING_APPROVAL else f"预算用尽：{_budget_summary(state)}"
        if state.budget.used_tokens > state.budget.max_tokens:
            return StopReason.BUDGET_EXCEEDED, f"预算用尽：{_budget_summary(state)}"
        if pause_after_steps is not None and state.step >= pause_after_steps:
            return StopReason.PAUSED, f"已达到本次驱动的步数上限（{pause_after_steps} 步），在安全边界暂停"
        if facts.workspace_digest != state.workspace.digest:
            return StopReason.WORKSPACE_CHANGED, "工作区在运行期间被外部修改：旧证据与旧审批失效，停止并等待人工核对"
        return None, ""

    def _check_completion(self, drive: _Drive, final_answer: Any) -> Any:
        """完成检查：证据不足就拒绝最终答复，并说明缺什么。通过时原样返回，由安全边界落实完成迁移。"""
        session, state = drive.session, drive.state
        report = verify_completion(state.task, state, collect_facts(session.sandbox, state.task, state))
        if not report.ok:
            drive.answer_rejected = True
            session.audit.append(run_id=state.run_id, event="final_answer_rejected", actor="harness", decision=REJECT, rule=FINAL_REJECTED_PREFIX, step=state.step + 1, missing=report.missing)
            raise CompletionRejected(report.missing)
        return final_answer

    def _complete(self, session: _Session, answer: Any) -> None:
        """完成迁移：只在安全边界执行——此刻本步的 token 与步数都已记完账，并且没有任何停止原因。"""
        state = session.state
        state.final_answer = truncate(str(answer), ANSWER_LIMIT)
        session.audit.append(run_id=state.run_id, event="final_answer_accepted", actor="harness", decision=OK, rule=FINAL_ACCEPTED, step=state.step)
        required = ["计划", "交付物", *(["当前版本的测试证据"] if state.task.tests is not None else [])]  # 任务没要求测试，就不提测试证据
        self._transition(session, "run_completed", stop_reason=StopReason.COMPLETED, note=f"完成检查通过：{'、'.join(required)}齐全")

    # ---------- 内部：恢复 ----------

    def _enter_review(self, session: _Session, plan: ResumePlan, checkpoint: Checkpoint | None) -> None:
        """核对不过：把事实标记清楚（结果不明 / 证据与审批失效），停在等待人工核对。"""
        state = session.state
        if plan.stop_reason is StopReason.UNKNOWN_RESULT:
            for action_id in plan.unknown_action_ids:
                state.action(action_id).state = "unknown"
        else:
            self._invalidate_for_workspace_change(session, plan.note)
        self._transition(session, "review_required", stop_reason=plan.stop_reason, note=plan.note)
        logger = AgentLogger(level=self.verbosity_level)
        memory = memory_from_dicts(checkpoint.memory, logger) if checkpoint else []
        self._checkpoint(session, memory, "review_required")

    def _invalidate_for_workspace_change(self, session: _Session, note: str) -> None:
        state = session.state
        for item in state.evidence:
            if item.valid:
                item.valid = False
                session.audit.append(run_id=state.run_id, event="evidence_invalidated", actor="harness", decision=REJECT, rule="WORKSPACE_CHANGED", step=item.step, evidence_id=item.evidence_id, kind=item.kind, path=item.path)
        for item in state.approvals:
            if item.status in LIVE_APPROVALS:
                item.status = ApprovalStatus.INVALIDATED
                session.audit.append(run_id=state.run_id, event="approval_invalidated", actor="harness", decision=REJECT, rule="WORKSPACE_CHANGED", tool_call_id=item.tool_call_id, tool_name=item.tool_name, step=item.step, approval_id=item.approval_id)
        session.audit.append(run_id=state.run_id, event="workspace_changed", actor="harness", decision=REJECT, rule="WORKSPACE_CHANGED", step=state.step, message=note)

    def _reconcile(self, session: _Session, plan: ResumePlan) -> list:
        """让模型的对话记忆追上落盘的业务状态：作废它没见过的审批申请，补记它没见过的结果。"""
        state = session.state
        notes: list = []
        for approval_id in plan.orphan_approval_ids:
            approval = self._approval(state, approval_id)
            approval.status = ApprovalStatus.INVALIDATED
            session.audit.append(run_id=state.run_id, event="approval_invalidated", actor="harness", decision=REJECT, rule="ORPHAN_APPROVAL", tool_call_id=approval.tool_call_id, tool_name=approval.tool_name, step=approval.step, approval_id=approval_id, message="申请发生在存档之后，模型的记忆里没有它：作废，由模型重新申请")
        unseen = set(plan.unseen_approval_ids)
        for action_id in plan.recovered_action_ids:
            record = self._action(state, action_id)
            if record.approval_id in unseen:
                continue  # 已批准并执行的动作在下面连同审批决定一起说明
            notes.append(make_action_step([(record.tool_name, record.arguments, record.tool_call_id)], self._relay(recovered_note(record))))
        for approval_id in plan.unseen_approval_ids:
            approval = self._approval(state, approval_id)
            if approval.status is ApprovalStatus.EXECUTED:
                record = self._action(state, approval.executed_action_id) if approval.executed_action_id else None
                output = record.result_summary if record is not None else "（结果未记录）"
                notes.append(make_action_step([(approval.tool_name, approval.arguments, approval.tool_call_id)], self._relay(approval_executed_note(approval, output))))
            elif approval.status is ApprovalStatus.REJECTED:
                notes.append(make_note_step(self._relay(approval_rejected_note(approval))))
            else:
                notes.append(make_note_step(self._relay(approval_invalidated_note(approval))))
        return notes

    def _execute_approved(self, session: _Session, agent: GuardedToolCallingAgent, approvals: list[Approval]) -> list:
        """逐个执行已批准的动作，并把结果构造成模型能读懂的动作步骤。"""
        steps = []
        for approval in approvals:
            output = agent.execute_approved(approval)
            text = str(output)
            if approval.status is ApprovalStatus.EXECUTED:
                note = approval_executed_note(approval, text)
            else:  # 审批单在执行前被守住（已失效、已被拒绝、已被用过……），动作没有发生
                note = f"【系统】这个动作虽然被批准，但未能执行：{text}"
            steps.append(make_action_step([(approval.tool_name, approval.arguments, approval.tool_call_id)], self._relay(note)))
        return steps

    def _relay(self, text: str) -> str:
        """系统转达给模型的工具结果与审批说明不经过 Gate，但同样受统一输出上限约束：超限截断并标明。"""
        return clip(text, self.policy.sandbox.max_output_chars)[0]

    def _resume_note(self, plan: ResumePlan) -> str:
        parts = []
        if plan.recovered_action_ids:
            parts.append(f"{len(plan.recovered_action_ids)} 个动作在上次存档之后已经执行结束（见上方系统补记）")
        if plan.unseen_approval_ids:
            parts.append(f"{len(plan.unseen_approval_ids)} 个审批单有了处理结果（见上方系统说明）")
        return "；".join(parts) + "。" if parts else "没有需要补记的内容。"

    # ---------- 内部：落盘 ----------

    def _sync_plan(self, session: _Session) -> None:
        """用当前现场的事实刷新计划状态：存档里的计划永远是当时的真实进度。"""
        evaluate_plan(session.state, collect_facts(session.sandbox, session.state.task, session.state))

    def _transition(self, session: _Session, event: str, *, stop_reason: StopReason | None, note: str = "") -> TransitionRecord:
        state = session.state
        record = advance(state, event, stop_reason=stop_reason, note=truncate(note, NOTE_LIMIT))
        session.audit.append(
            run_id=state.run_id,
            event="state_transition",
            actor="harness",
            decision=event,
            rule=record.event,
            step=state.step,
            from_status=record.from_status.value,
            to_status=record.to_status.value,
            stop_reason=stop_reason.value if stop_reason is not None else None,
            note=record.note,
        )
        self.store.save(state)
        return record

    def _checkpoint(self, session: _Session, memory_steps: list, reason: str) -> Checkpoint:
        state = session.state
        checkpoint = session.checkpointer.save(state, memory_to_dicts(memory_steps), session.audit.watermark, reason)
        self.store.save(state)  # 存档序号已经自增：随之落盘，恢复后才不会与已有存档撞号
        session.audit.append(
            run_id=state.run_id,
            event="checkpoint_saved",
            actor="harness",
            decision=OK,
            rule=reason,
            step=state.step,
            checkpoint_seq=checkpoint.seq,
            status=state.status.value,
            stop_reason=state.stop_reason.value if state.stop_reason is not None else None,
        )
        hook = self.fault_hooks.after_checkpoint
        if hook is not None:
            hook(checkpoint)
        return checkpoint

    @staticmethod
    def _approval(state: RunState, approval_id: str) -> Approval:
        approval = next((item for item in state.approvals if item.approval_id == approval_id), None)
        if approval is None:
            raise ApprovalNotPending(f"审批单不存在: {approval_id}")
        return approval

    @staticmethod
    def _action(state: RunState, action_id: str) -> ActionRecord:
        record = next((item for item in state.actions if item.action_id == action_id), None)
        if record is None:
            raise ValueError(f"动作记录不存在: {action_id}")
        return record
