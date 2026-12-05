"""Checkpoint：在安全步骤边界保存和恢复状态。

存档 = 当时的完整业务状态 + 模型对话记忆 + 审计水位 + 工作区摘要，整体带校验和，原子写盘。
恢复前先核对现场（plan_resume 是纯函数）：
- 有"已启动但没有结果记录"的动作 → 结果不明（UNKNOWN_RESULT），不得自动重放；
- 工作区摘要与落盘时不一致 → 现场被改过（WORKSPACE_CHANGED），旧证据与旧审批失效。
两种情况都让恢复停在"等待人工核对"，而不是带着过期事实继续跑。
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from smolagents.memory import ActionStep, TaskStep, ToolCall
from smolagents.monitoring import AgentLogger, Timing, TokenUsage
from smolagents.utils import AgentError

from .state_store import ApprovalStatus, RiskClass, RunState, StopReason
from .utils import atomic_write_json, canonical_json, read_json, sha256_text, utc_now_iso

SCHEMA_VERSION = 1

# 原因 → 存档时机（与状态迁移事件同名，另有每步的 step 与收官的 completed）
STEP_REASON = "step"
COMPLETED_REASON = "completed"
# 这些存档不是从模型看过的对话记忆里存下来的：状态快照领先于模型的记忆
UNSEEN_REASONS = ("review_required", "run_failed")


class CheckpointError(Exception):
    """存档不可用。"""


class CheckpointNotFound(CheckpointError):
    pass


class CheckpointCorrupt(CheckpointError):
    """存档被截断、被改写或版本不兼容。"""


class Checkpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int
    run_id: str
    seq: int
    created_at: str
    reason: str
    step: int  # 存档时已完成的模型轮数
    audit_seq: int  # 存档时审计日志的水位
    workspace_digest: str
    state: dict[str, Any]  # RunState 的完整快照：run、计划、步骤执行记录、证据、预算、待审批动作
    memory: list[dict[str, Any]]  # smolagents 的对话记忆
    checksum: str

    def body(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude={"checksum"})


class Checkpointer:
    """一个 run 的存档目录：runs/<run_id>/checkpoints/ckpt-<seq>.json。"""

    def __init__(self, run_dir: Path) -> None:
        self.directory = Path(run_dir) / "checkpoints"

    def _path(self, seq: int) -> Path:
        return self.directory / f"ckpt-{seq:06d}.json"

    def _last_seq(self) -> int:
        if not self.directory.is_dir():
            return 0
        return max((int(path.stem.split("-")[1]) for path in self.directory.glob("ckpt-*.json")), default=0)

    def save(self, state: RunState, memory: list[dict[str, Any]], audit_seq: int, reason: str) -> Checkpoint:
        """在安全步骤边界存档：先写临时文件再 rename，失败不会破坏旧存档。"""
        # 序号取"状态里的计数器"与"磁盘上已有存档"两者的最大值再加一：任何情况下都不会覆盖已有存档
        # （例如存档写完、状态还没来得及落盘时崩溃，恢复后计数器会落后一格）
        state.counters.checkpoint = max(state.counters.checkpoint, self._last_seq()) + 1
        body = {
            "schema_version": SCHEMA_VERSION,
            "run_id": state.run_id,
            "seq": state.counters.checkpoint,
            "created_at": utc_now_iso(),
            "reason": reason,
            "step": state.step,
            "audit_seq": audit_seq,
            "workspace_digest": state.workspace.digest,
            "state": state.model_dump(mode="json"),
            "memory": memory,
        }
        checkpoint = Checkpoint(**body, checksum=sha256_text(canonical_json(body)))
        atomic_write_json(self._path(checkpoint.seq), checkpoint.model_dump(mode="json"))
        return checkpoint

    def latest(self) -> Checkpoint | None:
        files = sorted(self.directory.glob("ckpt-*.json")) if self.directory.is_dir() else []
        return self._read(files[-1]) if files else None

    def load(self, seq: int) -> Checkpoint:
        path = self._path(seq)
        if not path.is_file():
            raise CheckpointNotFound(f"存档不存在: {path.name}")
        return self._read(path)

    def all(self) -> list[Checkpoint]:
        if not self.directory.is_dir():
            return []
        return [self._read(path) for path in sorted(self.directory.glob("ckpt-*.json"))]

    def latest_seen(self) -> Checkpoint | None:
        """最近一次"从模型看过的对话记忆里存下来"的存档。

        等待人工核对、运行失败时写的存档只是为了保留现场：它们的状态快照领先于模型的记忆
        （例如审批已经被作废，而模型还不知道），不能拿来当"模型见过什么"的依据。
        """
        return next((item for item in reversed(self.all()) if item.reason not in UNSEEN_REASONS), None)

    @staticmethod
    def _read(path: Path) -> Checkpoint:
        # 读取顺序：JSON 合法 → 字段齐全 → 版本兼容 → 校验和匹配 → run_id 一致
        try:
            checkpoint = Checkpoint.model_validate(read_json(path))
        except Exception as exc:
            raise CheckpointCorrupt(f"存档损坏: {path.name}（{exc}）") from exc
        if checkpoint.schema_version != SCHEMA_VERSION:
            raise CheckpointCorrupt(f"存档版本不兼容: {checkpoint.schema_version}（期望 {SCHEMA_VERSION}）")
        if checkpoint.checksum != sha256_text(canonical_json(checkpoint.body())):
            raise CheckpointCorrupt(f"存档校验和不匹配（内容被改动或写入不完整）: {path.name}")
        if checkpoint.run_id != path.parent.parent.name:
            raise CheckpointCorrupt(f"存档不属于这个 run: {path}")
        return checkpoint


# ---------- smolagents 对话记忆的编解码 ----------

def _agent_error_classes() -> dict[str, type[AgentError]]:
    """smolagents 里全部 AgentError 类型（含子类）：存档里的步骤错误按类名还原。

    步骤里可能留下任何一种 AgentError——例如最终答复被完成检查拒绝时，smolagents 记下的就是最基础的 AgentError。
    这里按继承关系收集，不靠手工维护名单。
    """
    classes: dict[str, type[AgentError]] = {}
    pending = [AgentError]
    while pending:
        cls = pending.pop()
        classes[cls.__name__] = cls
        pending.extend(cls.__subclasses__())
    return classes


_ERROR_CLASSES = _agent_error_classes()


def memory_to_dicts(steps: Sequence[Any]) -> list[dict[str, Any]]:
    """把 smolagents 的记忆步骤压成可存档的字典。只保留下一轮提示词真正用到的字段。"""
    dicts: list[dict[str, Any]] = []
    for step in steps:
        if isinstance(step, TaskStep):
            dicts.append({"kind": "task", "task": step.task})
        elif isinstance(step, ActionStep):
            output = step.model_output
            if isinstance(output, list):  # 多段内容：拼成纯文本
                output = "\n".join(str(part.get("text", "")) for part in output if isinstance(part, dict))
            dicts.append(
                {
                    "kind": "action",
                    "step_number": step.step_number,
                    "model_output": output if isinstance(output, str) else None,
                    "tool_calls": [call.dict() for call in step.tool_calls or []],
                    "observations": step.observations,
                    "error": step.error.dict() if step.error is not None else None,
                    "token_usage": (
                        {"input_tokens": step.token_usage.input_tokens, "output_tokens": step.token_usage.output_tokens}
                        if step.token_usage is not None
                        else None
                    ),
                    "is_final_answer": step.is_final_answer,
                }
            )
        else:
            raise CheckpointError(f"不支持的对话记忆步骤类型: {type(step).__name__}")
    return dicts


def memory_from_dicts(dicts: Sequence[dict[str, Any]], logger: AgentLogger) -> list[Any]:
    """从存档还原对话记忆。新进程恢复后，模型看到的上下文与中断前一致。"""
    steps: list[Any] = []
    for item in dicts:
        if item["kind"] == "task":
            steps.append(TaskStep(task=item["task"]))
            continue
        step = ActionStep(step_number=item["step_number"], timing=Timing(start_time=0.0, end_time=0.0))
        step.model_output = item["model_output"]
        step.tool_calls = [
            ToolCall(name=call["function"]["name"], arguments=call["function"]["arguments"], id=call["id"])
            for call in item["tool_calls"]
        ]
        step.observations = item["observations"]
        error = item["error"]
        if error is not None:
            error_class = _ERROR_CLASSES.get(error["type"])
            if error_class is None:
                raise CheckpointError(f"存档里的步骤错误无法还原（未知的错误类型）: {error['type']}")
            step.error = error_class(error["message"], logger)
        usage = item["token_usage"]
        step.token_usage = TokenUsage(input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"]) if usage else None
        step.is_final_answer = item["is_final_answer"]
        steps.append(step)
    return steps


def make_action_step(tool_calls: Sequence[tuple[str, dict, str]], observations: str) -> ActionStep:
    """构造一条"系统执行"的动作步骤（审批后的执行、恢复时补记的动作），注入对话记忆让模型知道结果。"""
    step = ActionStep(step_number=0, timing=Timing(start_time=0.0, end_time=0.0))
    step.tool_calls = [ToolCall(name=name, arguments=arguments, id=call_id) for name, arguments, call_id in tool_calls]
    step.observations = observations
    return step


def make_note_step(text: str) -> ActionStep:
    """以一条没有工具调用的动作步骤向模型转达系统说明。"""
    step = ActionStep(step_number=0, timing=Timing(start_time=0.0, end_time=0.0))
    step.observations = text
    return step


# ---------- 恢复前的现场核对（纯函数） ----------


class ResumePlan(BaseModel):
    """恢复核对结论。ok=False 时 stop_reason 说明为什么要停下来等人工核对。

    "模型见过什么"以最近存档里的状态快照为准：存档之后才出现的结果，模型的对话记忆里没有，
    恢复时要补记；存档之后才出现、且未被处理的待审批申请，模型也从没见过，恢复时作废并由模型重新申请。
    """

    model_config = ConfigDict(extra="forbid")

    ok: bool
    stop_reason: StopReason | None = None
    note: str
    unknown_action_ids: list[str] = Field(default_factory=list)  # 已启动但没有结果记录
    stale_evidence_ids: list[str] = Field(default_factory=list)  # 因现场变化而失效的证据
    invalidated_approval_ids: list[str] = Field(default_factory=list)  # 因现场变化而失效的审批
    orphan_approval_ids: list[str] = Field(default_factory=list)  # 存档之后才创建、模型从未见过的待审批申请
    recovered_action_ids: list[str] = Field(default_factory=list)  # 模型记忆里没有其结果的、已结束的写/执行动作
    unseen_approval_ids: list[str] = Field(default_factory=list)  # 模型记忆里没有其处理结果的审批单
    checkpoint_seq: int | None = None
    checkpoint_step: int = 0


_UNRESOLVED = ("started", "unknown")
_LIVE_APPROVALS = (ApprovalStatus.PENDING, ApprovalStatus.APPROVED)
_JOURNALED_RISKS = (RiskClass.WRITE.value, RiskClass.EXECUTE.value)
_DECIDED = (ApprovalStatus.REJECTED, ApprovalStatus.INVALIDATED, ApprovalStatus.EXECUTED)
_UNDECIDED = (None, ApprovalStatus.PENDING, ApprovalStatus.APPROVED)


def plan_resume(state: RunState, seen: Checkpoint | None, current_digest: str) -> ResumePlan:
    """对照"落盘的业务状态 / 模型见过的最近一次存档 / 当前现场"，判断能不能继续、要不要先停下来核对。

    seen 必须是模型真正看过其对话记忆的存档（Checkpointer.latest_seen），否则"模型没见过的结果"会漏补记。
    """
    checkpoint_step = seen.step if seen else 0
    base = dict(checkpoint_seq=seen.seq if seen else None, checkpoint_step=checkpoint_step)
    unknown = [record.action_id for record in state.actions if record.state in _UNRESOLVED]
    if unknown:
        # 没有成功记录不代表动作没发生：宁可停下核对，也不重放可能已经发生的写入
        return ResumePlan(
            ok=False,
            stop_reason=StopReason.UNKNOWN_RESULT,
            note=f"{len(unknown)} 个动作已启动但没有结果记录（结果不明），不得自动重放，等待人工核对",
            unknown_action_ids=unknown,
            **base,
        )

    live = [item.approval_id for item in state.approvals if item.status in _LIVE_APPROVALS]
    if current_digest != state.workspace.digest:
        return ResumePlan(
            ok=False,
            stop_reason=StopReason.WORKSPACE_CHANGED,
            note="工作区与落盘时不一致：旧证据与旧审批失效，停止并等待人工核对",
            stale_evidence_ids=[item.evidence_id for item in state.evidence if item.valid],
            invalidated_approval_ids=live,
            **base,
        )

    snapshot = RunState.model_validate(seen.state) if seen else None
    seen_actions = {record.action_id: record.state for record in snapshot.actions} if snapshot else {}
    seen_approvals = {item.approval_id: item.status for item in snapshot.approvals} if snapshot else {}
    recovered = [
        record.action_id
        for record in state.actions
        if record.risk.value in _JOURNALED_RISKS
        and record.state in ("succeeded", "failed")
        and seen_actions.get(record.action_id) != record.state
    ]
    orphans = [
        item.approval_id
        for item in state.approvals
        if item.status is ApprovalStatus.PENDING and seen_approvals.get(item.approval_id) is not ApprovalStatus.PENDING
    ]
    unseen = [
        item.approval_id
        for item in state.approvals
        if item.status in _DECIDED and seen_approvals.get(item.approval_id) in _UNDECIDED
    ]
    return ResumePlan(
        ok=True,
        note="现场与落盘状态一致，可以继续",
        orphan_approval_ids=orphans,
        recovered_action_ids=recovered,
        unseen_approval_ids=unseen,
        **base,
    )
