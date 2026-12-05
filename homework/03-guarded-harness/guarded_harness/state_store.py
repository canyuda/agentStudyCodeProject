"""业务状态与落盘：Run、计划、步骤执行记录、证据、预算、审批、停止原因。

- 状态是一份完整的 RunState 文档（state.json，原子替换），任何时刻都能读回完整业务状态。
- 任务阶段（RunStatus）与停止原因（StopReason）是两个字段：暂停不等于取消，工具失败不等于任务失败。
- 迁移表 TRANSITIONS 是唯一权威：非法迁移直接抛 IllegalTransition。
"""

from __future__ import annotations

import errno
import fcntl
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .config import BudgetPolicy, PlanCondition, TaskSpec
from .utils import atomic_write_json, new_id, read_json, utc_now_iso


class _StrEnum(str, Enum):
    # str() 得到枚举值本身，不受 Python 版本差异影响
    __str__ = str.__str__


# ---------- 枚举 ----------


class RiskClass(_StrEnum):
    READ = "read"
    WRITE = "write"
    EXECUTE = "execute"
    CONTROL = "control"  # final_answer 之类的控制动作：无副作用，不走审批


class RunStatus(_StrEnum):
    CREATED = "created"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    WAITING_REVIEW = "waiting_review"  # 结果不明或现场变化：停下等人工核对
    SUSPENDED = "paused"  # 非完成的停止（预算、步数、人工暂停、审批被拒、人工核对完成）：可恢复，等 resume
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATUSES = frozenset({RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED})


class StopReason(_StrEnum):
    COMPLETED = "completed"
    WAITING_APPROVAL = "waiting_approval"
    UNKNOWN_RESULT = "unknown_result"
    WORKSPACE_CHANGED = "workspace_changed"
    APPROVAL_REJECTED = "approval_rejected"
    PAUSED = "paused"
    MAX_STEPS = "max_steps"
    BUDGET_EXCEEDED = "budget_exceeded"
    CANCELLED = "cancelled"
    MODEL_ERROR = "model_error"
    INTERNAL_ERROR = "internal_error"


# 事件 → 目标状态。未登记的组合一律视为非法迁移。
TRANSITIONS: dict[tuple[RunStatus, str], RunStatus] = {
    (RunStatus.CREATED, "run_started"): RunStatus.RUNNING,
    (RunStatus.RUNNING, "run_resumed"): RunStatus.RUNNING,
    (RunStatus.RUNNING, "approval_requested"): RunStatus.WAITING_APPROVAL,
    (RunStatus.RUNNING, "paused"): RunStatus.SUSPENDED,
    (RunStatus.RUNNING, "stop_budget"): RunStatus.SUSPENDED,
    (RunStatus.RUNNING, "stop_max_steps"): RunStatus.SUSPENDED,
    (RunStatus.RUNNING, "review_required"): RunStatus.WAITING_REVIEW,
    (RunStatus.RUNNING, "run_completed"): RunStatus.COMPLETED,
    (RunStatus.RUNNING, "run_failed"): RunStatus.FAILED,
    (RunStatus.RUNNING, "cancelled"): RunStatus.CANCELLED,
    (RunStatus.WAITING_APPROVAL, "approval_granted"): RunStatus.RUNNING,
    (RunStatus.WAITING_APPROVAL, "approval_rejected"): RunStatus.SUSPENDED,
    (RunStatus.WAITING_APPROVAL, "review_required"): RunStatus.WAITING_REVIEW,
    (RunStatus.WAITING_APPROVAL, "cancelled"): RunStatus.CANCELLED,
    (RunStatus.SUSPENDED, "run_resumed"): RunStatus.RUNNING,
    (RunStatus.SUSPENDED, "review_required"): RunStatus.WAITING_REVIEW,
    (RunStatus.SUSPENDED, "cancelled"): RunStatus.CANCELLED,
    (RunStatus.WAITING_REVIEW, "review_resolved"): RunStatus.SUSPENDED,  # 核对由人工命令完成：没有进程在驱动，等 resume
    (RunStatus.WAITING_REVIEW, "cancelled"): RunStatus.CANCELLED,
}


class IllegalTransition(Exception):
    """尝试了迁移表里不存在的状态迁移（或终态之后还想继续）。"""


# ---------- 状态模型 ----------


class PlanStepStatus(_StrEnum):
    PENDING = "pending"
    COMPLETED = "completed"


class PlanStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    objective: str
    when: PlanCondition
    status: PlanStepStatus = PlanStepStatus.PENDING
    evidence_ids: list[str] = Field(default_factory=list)


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    steps: list[PlanStep] = Field(default_factory=list)


class ActionRecord(BaseModel):
    """步骤执行记录：每一次工具调用申请一条，按"准备做什么 → 实际发生了什么"两段落盘。

    state=started 是执行前落盘的意图（intent）。崩溃后仍停留在 started 的记录即"结果不明"，
    恢复时绝不自动重放，必须先人工核对。
    """

    model_config = ConfigDict(extra="forbid")

    action_id: str
    step: int
    tool_call_id: str
    tool_name: str
    fingerprint: str
    risk: RiskClass
    arguments: Any
    decision: str
    rule: str
    state: Literal["rejected", "pending_approval", "started", "succeeded", "failed", "unknown"]
    approval_id: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    failure_rule: str | None = None  # 执行阶段被 Sandbox 拒绝或执行失败时的规则码
    result_summary: str | None = None
    result_digest: str | None = None  # 完整观察值的哈希：入库截断，但可核对全量


class Evidence(BaseModel):
    """证据：由程序从真实执行结果采集，并钉在它所对应的内容指纹上。"""

    model_config = ConfigDict(extra="forbid")

    evidence_id: str
    kind: Literal["read", "write", "test"]
    step: int
    action_id: str
    tool_call_id: str
    tool_name: str
    path: str | None = None  # read/write：工作区相对路径
    content_hash: str | None = None  # write：写入后的文件哈希
    passed: bool | None = None  # test：退出码是否为 0；None 表示没有得到完整结果
    stable: bool | None = None  # test：测试期间受测内容是否未变
    scope_digest_before: str | None = None
    scope_digest_after: str | None = None
    command: str | None = None
    exit_code: int | None = None
    summary: str
    valid: bool = True  # 现场变化后置为 False（过期证据）
    created_at: str


class ApprovalStatus(_StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXECUTING = "executing"  # 已认领、正在执行（崩溃窗口）
    EXECUTED = "executed"  # 单次使用：已消耗
    INVALIDATED = "invalidated"  # 现场变化或申请丢失：作废


class Approval(BaseModel):
    """审批单：绑定到具体的 tool_call、参数指纹和申请时的工作区摘要，单次使用。"""

    model_config = ConfigDict(extra="forbid")

    approval_id: str
    step: int
    tool_call_id: str
    tool_name: str
    arguments: dict
    fingerprint: str
    risk: RiskClass
    rule: str
    status: ApprovalStatus = ApprovalStatus.PENDING
    summary: str = ""  # 给审批人看的内容：目标路径、变更预览
    bound_digest: str  # 申请时的工作区摘要：现场变化后旧审批失效
    requested_at: str
    decided_at: str | None = None
    decided_by: str | None = None
    decided_note: str | None = None
    executed_at: str | None = None
    executed_action_id: str | None = None


class BudgetState(BaseModel):
    """预算上限与消耗：整个 Run 累计，恢复时原样保留，不清零。

    已用步数只有一个来源——RunState.step（已完成的模型轮数），这里不再重复记一份，避免两处数字对不上。
    """

    model_config = ConfigDict(extra="forbid")

    max_steps: int
    max_tool_calls: int
    max_tokens: int
    used_tool_calls: int = 0
    used_tokens: int = 0


class LoopGuardState(BaseModel):
    """重复动作检测的计数。last_fingerprint / repeat_count 是"连续相同动作"的口径。

    applied_mutations 是本 run 内执行过的写操作指纹，只作记录：是否"已经写入过"由 Gate 按目标文件的当前内容判断。
    """

    model_config = ConfigDict(extra="forbid")

    last_fingerprint: str | None = None
    repeat_count: int = 0
    applied_mutations: list[str] = Field(default_factory=list)


class WorkspaceBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root: str  # 绝对路径：新进程恢复时靠它找回现场
    baseline_hashes: dict[str, str] = Field(default_factory=dict)  # 运行开始时的工作区文件哈希
    digest: str  # 最近一次落盘时的工作区摘要：恢复前与现场比对


class Counters(BaseModel):
    """各类 ID 的单调计数器，跨恢复续编。"""

    model_config = ConfigDict(extra="forbid")

    action: int = 0
    approval: int = 0
    evidence: int = 0
    transition: int = 0
    checkpoint: int = 0


class TransitionRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seq: int
    ts: str
    at_step: int
    from_status: RunStatus
    event: str
    to_status: RunStatus
    stop_reason: StopReason | None
    note: str = ""


class RunState(BaseModel):
    """一次 Run 的完整业务状态。"""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    task: TaskSpec
    instruction: str = ""  # 发起运行时的补充说明；恢复时随任务说明一起重新下发给模型
    revision: int = 0
    status: RunStatus = RunStatus.CREATED
    stop_reason: StopReason | None = None
    created_at: str
    updated_at: str
    step: int = 0  # 已完成的模型轮数
    plan: Plan
    actions: list[ActionRecord] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    budget: BudgetState
    approvals: list[Approval] = Field(default_factory=list)
    loop_guard: LoopGuardState = Field(default_factory=LoopGuardState)
    workspace: WorkspaceBinding
    counters: Counters = Field(default_factory=Counters)
    final_answer: str | None = None
    transitions: list[TransitionRecord] = Field(default_factory=list)

    def action(self, action_id: str) -> ActionRecord:
        return next(record for record in self.actions if record.action_id == action_id)

    def approval(self, approval_id: str) -> Approval:
        return next(item for item in self.approvals if item.approval_id == approval_id)

    @property
    def pending_approvals(self) -> list[Approval]:
        return [item for item in self.approvals if item.status is ApprovalStatus.PENDING]


# ---------- 纯函数：构造与迁移 ----------


def new_run_state(run_id: str, task: TaskSpec, workspace_root: Path, budget: BudgetPolicy, baseline_hashes: dict[str, str], digest: str) -> RunState:
    now = utc_now_iso()
    return RunState(
        run_id=run_id,
        task=task,
        created_at=now,
        updated_at=now,
        plan=Plan(steps=[PlanStep(id=spec.id, objective=spec.objective, when=spec.when) for spec in task.plan]),
        budget=BudgetState(max_steps=budget.max_steps, max_tool_calls=budget.max_tool_calls, max_tokens=budget.max_tokens),
        workspace=WorkspaceBinding(root=str(workspace_root), baseline_hashes=baseline_hashes, digest=digest),
    )


def new_run_id() -> str:
    return new_id("run")


def advance(state: RunState, event: str, *, stop_reason: StopReason | None = None, note: str = "") -> TransitionRecord:
    """按迁移表推进任务阶段；stop_reason 每次显式给定（继续执行时传 None 清空）。"""
    target = TRANSITIONS.get((state.status, event))
    if target is None:
        raise IllegalTransition(f"非法的状态迁移: {state.status.value} --{event}--> ?（run={state.run_id}）")
    record = TransitionRecord(
        seq=state.counters.transition + 1,
        ts=utc_now_iso(),
        at_step=state.step,
        from_status=state.status,
        event=event,
        to_status=target,
        stop_reason=stop_reason,
        note=note,
    )
    state.counters.transition += 1
    state.status = target
    state.stop_reason = stop_reason
    state.transitions.append(record)
    return record


def exhausted_budgets(state: RunState) -> list[str]:
    """已经见底的预算项（步数 / 工具调用 / token）；空列表表示还能继续驱动模型。

    步数与工具调用达到上限即算用完（再走一步就会超），token 是事后记账的，所以是超出才算。
    """
    budget = state.budget
    return [
        name
        for name, out_of_budget in (
            ("步数", state.step >= budget.max_steps),
            ("工具调用", budget.used_tool_calls >= budget.max_tool_calls),
            ("token", budget.used_tokens > budget.max_tokens),
        )
        if out_of_budget
    ]


def next_id(state: RunState, counter: Literal["action", "approval", "evidence"], prefix: str) -> str:
    value = getattr(state.counters, counter) + 1
    setattr(state.counters, counter, value)
    return f"{prefix}-{value}"


# ---------- 落盘 ----------


class RunNotFound(Exception):
    """run_id 对应的状态文件不存在。"""


class RunLocked(Exception):
    """另一个进程正在驱动这个 run：同一时刻只允许一个写者。"""


class ConcurrentModification(Exception):
    """磁盘上的状态版本与内存不一致：有别的写者绕过了锁。"""


_RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


class StateStore:
    """以 run 为单位的文件存储：runs/<run_id>/state.json + 进程锁。"""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.runs_dir = self.data_dir / "runs"

    def run_dir(self, run_id: str) -> Path:
        if not _RUN_ID_PATTERN.match(run_id):
            raise RunNotFound(f"非法的 run_id: {run_id!r}")
        return self.runs_dir / run_id

    def state_path(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "state.json"

    def create(self, state: RunState) -> None:
        path = self.state_path(state.run_id)
        if path.exists():
            raise ConcurrentModification(f"run 已存在: {state.run_id}")
        self.save(state)

    def load(self, run_id: str) -> RunState:
        path = self.state_path(run_id)
        if not path.is_file():
            raise RunNotFound(f"run 不存在: {run_id}")
        return RunState.model_validate(read_json(path))

    def save(self, state: RunState) -> None:
        """写穿保存：校验磁盘版本后整体原子替换，revision 自增。"""
        path = self.state_path(state.run_id)
        if path.exists():
            on_disk = json.loads(path.read_text(encoding="utf-8")).get("revision")
            if on_disk != state.revision:
                raise ConcurrentModification(f"状态被其他写者修改（磁盘 revision={on_disk}，内存 revision={state.revision}）")
        state.revision += 1
        state.updated_at = utc_now_iso()
        atomic_write_json(path, state.model_dump(mode="json"))

    def list_runs(self) -> list[RunState]:
        if not self.runs_dir.is_dir():
            return []
        return [self.load(path.parent.name) for path in sorted(self.runs_dir.glob("*/state.json"))]

    @contextmanager
    def lock(self, run_id: str) -> Iterator[None]:
        """独占锁：驱动 run 期间持有；进程退出（包括被 kill）后由操作系统自动释放。"""
        run_dir = self.run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        with open(run_dir / "lock", "a+") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN):
                    raise RunLocked(f"run 正被另一个进程驱动: {run_id}") from exc
                raise
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
