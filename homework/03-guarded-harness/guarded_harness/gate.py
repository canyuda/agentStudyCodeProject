"""Gate：所有 Tool Call 的唯一入口。

执行前依次完成五项检查：参数 → 权限 → 预算 → 重复动作 → 审批。被拒绝的动作不会进入 handler，
而是返回带原 tool_call_id 的结构化错误；需要审批的动作进入 WAITING_APPROVAL。

两阶段协议（与 smolagents 的线程模型解耦）：
- open_step：agent 在执行任何调用之前，按模型给出的顺序把本轮全部 tool_call 交进来。
  这里逐条判定、留痕、申请审批——顺序确定，不受并行执行的影响。
- dispatch：smolagents 真正执行某个调用时经过这里，按 open_step 的判定放行、拒绝或转审批。

写操作与命令是"有副作用"的动作：执行前先把意图落盘（ActionRecord.state=started），执行后再落盘结果。
两者之间崩溃，恢复时会看到一条没有结果的 started 记录，即"结果不明"。
"""

from __future__ import annotations

import threading
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Callable

from pydantic import BaseModel, ValidationError

from smolagents.utils import AgentToolExecutionError

from .audit import AuditLog
from .config import Policy, TaskSpec
from .sandbox import CancelSignal, CommandResult, ReadOutcome, Sandbox, SandboxViolation, WriteOutcome
from .state_store import (
    ActionRecord,
    Approval,
    ApprovalStatus,
    Evidence,
    RiskClass,
    RunState,
    StopReason,
    next_id,
)
from .tools import FinalAnswerArgs, RepoTool
from .utils import canonical_json, clip, fingerprint_of, glob_match, sha256_bytes, sha256_text, truncate, utc_now_iso

# ---------- 规则码 ----------

OK = "OK"
AUTO_APPROVED = "AUTO_APPROVED"
TOOL_NOT_FOUND = "TOOL_NOT_FOUND"
TOOL_NOT_ALLOWED = "TOOL_NOT_ALLOWED"
INVALID_ARGUMENT = "INVALID_ARGUMENT"
BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
REPEATED_ACTION = "REPEATED_ACTION"
ALREADY_APPLIED = "ALREADY_APPLIED"
APPROVAL_ALREADY_PENDING = "APPROVAL_ALREADY_PENDING"
APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
APPROVAL_BINDING_MISMATCH = "APPROVAL_BINDING_MISMATCH"
APPROVAL_ALREADY_USED = "APPROVAL_ALREADY_USED"
APPROVAL_REJECTED = "APPROVAL_REJECTED"
APPROVAL_STALE = "APPROVAL_STALE"
APPROVAL_NOT_EXECUTABLE = "APPROVAL_NOT_EXECUTABLE"
UNEXPECTED_ERROR = "UNEXPECTED_ERROR"

ALLOW = "allow"
REJECT = "reject"
NEEDS_APPROVAL = "need_approval"
SUCCEEDED = "SUCCEEDED"
FAILED = "FAILED"

JOURNALED_RISKS = (RiskClass.WRITE, RiskClass.EXECUTE)  # 有副作用：执行前后各落盘一次
# handler 里允许出现、并且应当作为"工具级失败"回报给模型的异常；其余异常直接向上抛（fail fast）
TOOL_FAILURES = (SandboxViolation, OSError)
LIVE_APPROVALS = (ApprovalStatus.PENDING, ApprovalStatus.APPROVED)
SUMMARY_LIMIT = 500  # 写进状态与审计的观察值摘要长度（完整内容只保留哈希）

STATUS_TEXT = {ALLOW: "OK", REJECT: "REJECTED", NEEDS_APPROVAL: "WAITING_APPROVAL"}


class Refusal(str):
    """被拒绝的结构化结果。它仍是字符串（模型照常把它当观察值读），但框架能据此知道这次调用没有被执行。"""


def structured(status: str, tool_call_id: str, rule: str, message: str, **extra: Any) -> str:
    """回填给模型的结构化结果：始终带原 tool_call_id，模型能把它和自己的调用对上。"""
    return canonical_json({"status": status, "tool_call_id": tool_call_id, "rule": rule, "message": message, **extra})


@dataclass(frozen=True)
class ToolCallRef:
    """模型发起的一次工具调用：id 由模型提供方给出，是审计与回填结果的键。"""

    id: str
    name: str
    arguments: Any


@dataclass(frozen=True)
class ToolSpec:
    """Gate 认识的工具：风险等级、参数契约，以及哪个参数需要交给 Sandbox 检查。"""

    name: str
    risk: RiskClass
    args_model: type[BaseModel]
    tool: Any = None
    path_arg: str | None = None  # 需要做路径检查的参数名
    command_arg: str | None = None  # 需要做命令白名单检查的参数名


def specs_for(tools: Iterable[RepoTool]) -> dict[str, ToolSpec]:
    """由工具实例生成 Gate 的工具表（final_answer 由 agent 在构造后补登记）。"""
    return {
        tool.name: ToolSpec(
            name=tool.name, risk=tool.risk, args_model=tool.args_model, tool=tool, path_arg=tool.path_arg, command_arg=tool.command_arg
        )
        for tool in tools
    }


def final_answer_spec(tool: Any) -> ToolSpec:
    """final_answer 是控制动作：无副作用，不走审批与预算。"""
    return ToolSpec(name="final_answer", risk=RiskClass.CONTROL, args_model=FinalAnswerArgs, tool=tool)


@dataclass
class Decision:
    action: str  # allow / reject / need_approval
    rule: str
    message: str
    tool_call_id: str
    tool_name: str
    fingerprint: str
    risk: RiskClass
    arguments: dict | None = None  # 校验通过后的规范化参数（含默认值）
    errors: tuple[dict[str, str], ...] = ()
    approval_id: str | None = None

    @property
    def allowed(self) -> bool:
        return self.action == ALLOW

    def observation(self) -> Refusal:
        extra: dict[str, Any] = {}
        if self.errors:
            extra["errors"] = list(self.errors)
        if self.approval_id:
            extra["approval_id"] = self.approval_id
        return Refusal(structured(STATUS_TEXT[self.action], self.tool_call_id, self.rule, self.message, **extra))


class GateError(Exception):
    """Gate 协议被破坏（例如有调用没有经过 open_step 就来执行）。"""


def validate_arguments(args_model: type[BaseModel], arguments: Any) -> tuple[dict | None, list[dict[str, str]]]:
    """参数校验（第一道门）。返回 (规范化参数, 错误列表)；有错误时参数为 None。"""
    if not isinstance(arguments, dict):
        return None, [{"field": "", "code": "not_object", "message": f"参数必须是 JSON 对象，实际为 {type(arguments).__name__}"}]
    try:
        validated = args_model.model_validate(arguments)
    except ValidationError as exc:
        return None, [_format_error(error) for error in exc.errors()]
    return validated.model_dump(mode="json"), []


def _format_error(error: dict[str, Any]) -> dict[str, str]:
    kind = error["type"]
    field = ".".join(str(part) for part in error["loc"])
    if kind == "missing":
        message = "缺少必填字段"
    elif kind == "extra_forbidden":
        message = "未声明的字段（契约之外的字段一律拒绝）"
    else:
        message = f"类型或取值不合法: {error.get('msg', '')}".strip()
    return {"field": field, "code": kind, "message": message}


@dataclass
class FaultHooks:
    """故障注入点（测试与恢复演练用），默认什么都不做。"""

    # handler 已经返回、结果尚未落盘的瞬间：用来模拟"写完了但没来得及记账"的崩溃
    before_result_saved: Callable[[ActionRecord], None] | None = None
    # 存档刚刚写完的瞬间：用来模拟"存档之后进程退出"
    after_checkpoint: Callable[[Any], None] | None = None


@dataclass
class _Pending:
    decision: Decision
    consumed: bool = False


class Gate:
    def __init__(
        self,
        *,
        policy: Policy,
        task: TaskSpec,
        sandbox: Sandbox,
        state: RunState,
        audit: AuditLog,
        persist: Callable[[], None],
        specs: dict[str, ToolSpec],
        cancel: CancelSignal | None = None,
        fault_hooks: FaultHooks | None = None,
    ) -> None:
        self.policy = policy
        self.task = task
        self.sandbox = sandbox
        self.state = state
        self.audit = audit
        self._persist = persist
        self.specs = specs
        self.cancel = cancel
        self.fault_hooks = fault_hooks or FaultHooks()
        self._pending: dict[tuple[str, str], list[_Pending]] = {}  # 同一轮里可能出现完全相同的调用：按顺序逐个认领
        self._observations: dict[str, str] = {}  # 本轮每个 tool_call_id 实际得到的观察值
        self._lock = threading.Lock()  # 保护 _pending / _observations 的登记与认领
        self._exec_lock = threading.Lock()  # 同一轮有多个调用时 smolagents 并行执行，这里串行化
        self.stop_request: StopReason | None = None  # 本轮出现的"需要在安全边界停下来"的请求

    # ---------- 阶段一：执行前逐条判定 ----------

    def open_step(self, calls: list[ToolCallRef]) -> list[Decision]:
        """本轮全部调用按模型给出的顺序过门禁。审批申请、计数、预算在执行任何 handler 之前先落盘。"""
        with self._lock:
            self._pending = {}
            self._observations = {}
        decisions = [self._admit(call) for call in calls]
        self._persist()
        return decisions

    def close_step(self) -> None:
        with self._lock:
            self._pending = {}
            self._observations = {}

    def observations_text(self) -> str:
        """本轮全部观察值（含被拒绝调用的结构化错误）。异常路径上由 agent 用它补齐对话记忆。"""
        with self._lock:
            return "\n".join(self._observations[call_id] for call_id in sorted(self._observations))

    def _admit(self, call: ToolCallRef) -> Decision:
        spec = self.specs.get(call.name)
        validated, errors = validate_arguments(spec.args_model, call.arguments) if spec else (None, [])
        # 指纹按规范化参数计算：字段顺序、默认值补齐都不影响"是不是同一个动作"
        fingerprint = fingerprint_of(call.name, validated if validated is not None else call.arguments)
        repeat_count = self._observe(fingerprint)
        decision = self._evaluate(call, spec, validated, errors, fingerprint, repeat_count, step=self.state.step + 1)
        self._audit_decision(decision, repeat_count, self.state.step + 1)
        self._record_admission(call, decision)
        return decision

    def _observe(self, fingerprint: str) -> int:
        """更新"连续相同动作"计数并返回当前次数（换一个动作即从头计数）。"""
        loop = self.state.loop_guard
        if fingerprint == loop.last_fingerprint:
            loop.repeat_count += 1
        else:
            loop.last_fingerprint, loop.repeat_count = fingerprint, 1
        return loop.repeat_count

    def _evaluate(
        self,
        call: ToolCallRef,
        spec: ToolSpec | None,
        validated: dict | None,
        errors: list[dict[str, str]],
        fingerprint: str,
        repeat_count: int,
        *,
        step: int,
        approval: Approval | None = None,
    ) -> Decision:
        """五道门按固定顺序判定，第一条不通过的规则就是最终结论。"""

        def reject(rule: str, message: str, risk: RiskClass, field_errors: list[dict[str, str]] | None = None) -> Decision:
            return Decision(REJECT, rule, message, call.id, call.name, fingerprint, risk, None, tuple(field_errors or ()))

        # ① 参数：契约校验（Pydantic 严格模式）
        if spec is None:
            return reject(TOOL_NOT_FOUND, f"工具 {call.name!r} 不存在，可用工具: {', '.join(sorted(self.specs))}", RiskClass.CONTROL)
        if errors:
            return reject(INVALID_ARGUMENT, "参数校验未通过，动作没有执行", spec.risk, errors)
        assert validated is not None  # 没有错误就一定有规范化参数

        # ② 权限：任务允许的工具，以及路径/命令的 Sandbox 静态检查
        if spec.risk is not RiskClass.CONTROL and call.name not in self.task.allowed_tools:
            return reject(TOOL_NOT_ALLOWED, f"当前任务不允许使用工具 {call.name!r}", spec.risk)
        check = self._sandbox_check(call.id, spec, validated, step)
        if check is not None and not check.ok:
            return reject(check.rule, check.message, spec.risk)

        # ③ 预算
        budget = self.state.budget
        if spec.risk is not RiskClass.CONTROL and budget.used_tool_calls >= budget.max_tool_calls:
            self.stop_request = self.stop_request or StopReason.BUDGET_EXCEEDED
            return reject(BUDGET_EXCEEDED, f"工具调用预算已用完（上限 {budget.max_tool_calls} 次），动作没有执行", spec.risk)

        if approval is None:
            # ④ 重复动作：连续相同工具+参数是死循环信号
            threshold = self.policy.loop_guard.repeat_threshold
            if repeat_count >= threshold:
                return reject(
                    REPEATED_ACTION,
                    f"相同的工具和参数已连续出现 {repeat_count} 次（阈值 {threshold}），本次调用未执行。请换一种做法，不要原样重试。",
                    spec.risk,
                )
            # 写幂等：同一个动作不会落盘两次。按目标文件的当前内容判断，而不是按"这个动作以前执行过"
            if spec.risk is RiskClass.WRITE and self._content_already_present(spec, validated):
                return reject(ALREADY_APPLIED, "目标文件当前的内容已经与要写入的内容一致，不会重复写入", spec.risk)
            existing = next(
                (item for item in self.state.approvals if item.fingerprint == fingerprint and item.status in LIVE_APPROVALS),
                None,
            )
            if existing is not None:
                decision = reject(APPROVAL_ALREADY_PENDING, "同一动作的审批单已经存在，不会重复申请", spec.risk)
                decision.approval_id = existing.approval_id
                return decision

            # ⑤ 审批：写操作、命令按风险策略决定是否需要人工批准
            if self._needs_approval(spec, validated):
                return Decision(NEEDS_APPROVAL, APPROVAL_REQUIRED, "该动作需要人工审批，尚未执行", call.id, call.name, fingerprint, spec.risk, validated)

        rule = OK if approval is not None or spec.risk not in JOURNALED_RISKS else AUTO_APPROVED
        return Decision(ALLOW, rule, "放行", call.id, call.name, fingerprint, spec.risk, validated)

    def _content_already_present(self, spec: ToolSpec, validated: dict) -> bool:
        """要写入的内容是否已经是目标文件的当前内容。

        按内容判断的好处：文件在这次写入之后又被改过（模型自己改的、人改的），同样的写入就是一个新的、
        需要执行的变更，不会被"以前写过一次"误拦；而重复提交、恢复后的重放、审批执行后的再次调用，
        因为内容已经一致，都会被拦下。
        """
        real = self.sandbox.resolve_path(validated[spec.path_arg], write=True)
        return real.is_file() and sha256_bytes(real.read_bytes()) == sha256_text(validated["content"])

    def _needs_approval(self, spec: ToolSpec, validated: dict) -> bool:
        rule = self.policy.risk.write if spec.risk is RiskClass.WRITE else self.policy.risk.execute
        if spec.risk not in JOURNALED_RISKS or rule.mode != "required":
            return False
        if spec.risk is RiskClass.WRITE:
            return glob_match(validated[spec.path_arg], rule.auto_paths) is None
        return True

    def _sandbox_check(self, tool_call_id: str, spec: ToolSpec, validated: dict, step: int) -> Any:
        if spec.path_arg is not None:
            check = self.sandbox.check_path(validated[spec.path_arg], write=spec.risk is RiskClass.WRITE)
        elif spec.command_arg is not None:
            check = self.sandbox.check_command(validated[spec.command_arg])
        else:
            return None
        self.audit.append(
            run_id=self.state.run_id,
            event="sandbox_check",
            actor="sandbox",
            decision=ALLOW if check.ok else REJECT,
            rule=check.rule,
            tool_call_id=tool_call_id,
            tool_name=spec.name,
            step=step,
            real_path=check.real_path,
            message=check.message,
        )
        return check

    def _audit_decision(self, decision: Decision, repeat_count: int, step: int) -> None:
        self.audit.append(
            run_id=self.state.run_id,
            event="gate_decision",
            actor="gate",
            decision=decision.action,
            rule=decision.rule,
            tool_call_id=decision.tool_call_id,
            tool_name=decision.tool_name,
            step=step,
            fingerprint=decision.fingerprint,
            risk=decision.risk.value,
            repeat_count=repeat_count,
            message=decision.message,
            errors=list(decision.errors),
        )

    def _record_admission(self, call: ToolCallRef, decision: Decision) -> None:
        state = self.state
        if decision.action == ALLOW:
            if decision.risk is not RiskClass.CONTROL:
                state.budget.used_tool_calls += 1
        else:
            # 放行的动作在真正执行时才建执行记录；被拒绝、待审批的申请立即留档
            state.actions.append(
                ActionRecord(
                    action_id=next_id(state, "action", "act"),
                    step=state.step + 1,
                    tool_call_id=call.id,
                    tool_name=call.name,
                    fingerprint=decision.fingerprint,
                    risk=decision.risk,
                    arguments=decision.arguments if decision.arguments is not None else call.arguments,
                    decision=decision.action,
                    rule=decision.rule,
                    state="rejected" if decision.action == REJECT else "pending_approval",
                )
            )
            if decision.action == NEEDS_APPROVAL:
                self._request_approval(call, decision, state.actions[-1])
        with self._lock:
            self._pending.setdefault((call.name, canonical_json(call.arguments)), []).append(_Pending(decision))

    def _request_approval(self, call: ToolCallRef, decision: Decision, request: ActionRecord) -> None:
        state = self.state
        approval = Approval(
            approval_id=next_id(state, "approval", "apr"),
            step=state.step + 1,
            tool_call_id=call.id,
            tool_name=call.name,
            arguments=decision.arguments,
            fingerprint=decision.fingerprint,
            risk=decision.risk,
            rule=decision.rule,
            summary=self._approval_summary(decision),
            bound_digest=state.workspace.digest,  # 绑定工作区摘要：现场被外部修改后旧审批失效
            requested_at=utc_now_iso(),
        )
        state.approvals.append(approval)
        decision.approval_id = approval.approval_id
        request.approval_id = approval.approval_id  # 申请记录 → 审批单 → 之后的执行记录：三者在状态里可以直接串起来
        self.audit.append(
            run_id=state.run_id,
            event="approval_requested",
            actor="gate",
            decision=NEEDS_APPROVAL,
            rule=decision.rule,
            tool_call_id=call.id,
            tool_name=call.name,
            step=approval.step,
            approval_id=approval.approval_id,
            risk=approval.risk.value,
            summary=approval.summary,
            bound_digest=approval.bound_digest,
        )

    def _approval_summary(self, decision: Decision) -> str:
        """给审批人看的内容：目标路径与变更预览（diff），或要执行的命令。"""
        args = decision.arguments or {}
        if decision.risk is RiskClass.WRITE:
            return f"write_file {args.get('path')}\n{self.sandbox.write_preview(args['path'], args['content'])}"
        if decision.risk is RiskClass.EXECUTE:
            return f"run_test {args.get('command')}"
        return f"{decision.tool_name} {args}"

    # ---------- 阶段二：执行 ----------

    def dispatch(self, tool_name: str, arguments: Any, runner: Callable[[dict], Any]) -> Any:
        """smolagents 执行每个工具调用时的必经之路。runner 只会收到通过校验的规范化参数。"""
        decision = self._take(tool_name, arguments)
        if decision.action != ALLOW:
            if decision.action == NEEDS_APPROVAL or decision.rule == APPROVAL_ALREADY_PENDING:
                self.stop_request = self.stop_request or StopReason.WAITING_APPROVAL
            observation = Refusal(self._bound(decision.observation()))
            self._remember(decision.tool_call_id, observation)
            return observation
        with self._exec_lock:
            output = self._execute(decision, runner)
            self._remember(decision.tool_call_id, str(output))
            return output

    def _bound(self, observation: Any) -> Any:
        """统一输出上限：回给模型的任何观察值（工具结果、结构化拒绝）都不超过 policy.sandbox.max_output_chars。
        工具自己应当在这条上限之内做好带说明的截断；这里是所有工具共用的最后一道边界，超限就截断并标明。"""
        limit = self.policy.sandbox.max_output_chars
        return clip(observation, limit)[0] if isinstance(observation, str) and len(observation) > limit else observation

    def _remember(self, tool_call_id: str, observation: str) -> None:
        with self._lock:
            self._observations[tool_call_id] = observation

    def _take(self, tool_name: str, arguments: Any) -> Decision:
        key = (tool_name, canonical_json(arguments))
        with self._lock:
            queue = self._pending.get(key, [])
            pending = next((item for item in queue if not item.consumed), None)
            if pending is None:
                raise GateError(f"调用未经 open_step 登记，或被重复执行: {tool_name} {arguments!r}")
            pending.consumed = True
            return pending.decision

    def _execute(self, decision: Decision, runner: Callable[[dict], Any], *, approval: Approval | None = None) -> Any:
        """调用 handler，并在前后各落盘一次。调用方必须持有 _exec_lock。"""
        state = self.state
        journaled = decision.risk in JOURNALED_RISKS
        record = ActionRecord(
            action_id=next_id(state, "action", "act"),
            step=approval.step if approval else state.step + 1,
            tool_call_id=decision.tool_call_id,
            tool_name=decision.tool_name,
            fingerprint=decision.fingerprint,
            risk=decision.risk,
            arguments=decision.arguments,
            decision=ALLOW,
            rule=decision.rule,
            state="started",
            approval_id=approval.approval_id if approval else None,
            started_at=utc_now_iso(),
        )
        state.actions.append(record)
        if journaled:
            self._persist()  # 意图先落盘：此刻起崩溃，恢复时会看到"结果不明"而不是当作没发生
        self.audit.append(
            run_id=state.run_id,
            event="execution_started",
            actor="harness",
            decision=ALLOW,
            rule=decision.rule,
            tool_call_id=record.tool_call_id,
            tool_name=record.tool_name,
            step=record.step,
            action_id=record.action_id,
            approval_id=record.approval_id,
        )

        before = self._scope_digest() if decision.risk is RiskClass.EXECUTE else None
        try:
            # 模型看到的、记进摘要与哈希的，都是经过统一输出上限之后的那一份
            output = self._bound(runner(decision.arguments))
            outcome = getattr(self.specs[decision.tool_name].tool, "last_outcome", None)
            if self.fault_hooks.before_result_saved is not None:
                self.fault_hooks.before_result_saved(record)
        except BaseException as exc:
            # smolagents 会把 handler 的异常包成 AgentToolExecutionError，真正原因在 __cause__
            cause = exc.__cause__ if isinstance(exc, AgentToolExecutionError) else exc
            if isinstance(cause, TOOL_FAILURES):
                return self._finish_with_violation(record, cause, journaled)
            if not journaled:
                record.state = "failed"  # 读操作没有落盘过"已启动"，可以直接记为失败
                record.failure_rule = UNEXPECTED_ERROR
            raise  # 非预期错误如实暴露：不吞掉（写操作的记录保持 started，恢复时按结果不明处理）
        return self._finish_success(record, decision, output, outcome, before, journaled)

    def _finish_with_violation(self, record: ActionRecord, violation: BaseException, journaled: bool) -> Refusal:
        """执行阶段被 Sandbox 拒绝或 I/O 失败：作为"工具级失败"回报给模型，并留痕。"""
        rule = getattr(violation, "rule", "TOOL_EXECUTION_FAILED")
        record.state = "failed"
        record.ended_at = utc_now_iso()
        record.failure_rule = rule
        record.result_summary = truncate(str(violation), SUMMARY_LIMIT)
        if journaled:
            self._refresh_digest()
            self._persist()
        self.audit.append(
            run_id=self.state.run_id,
            event="execution_finished",
            actor="sandbox",
            decision=FAILED,
            rule=rule,
            tool_call_id=record.tool_call_id,
            tool_name=record.tool_name,
            step=record.step,
            action_id=record.action_id,
            approval_id=record.approval_id,
            message=record.result_summary,
        )
        return Refusal(self._bound(structured("REJECTED", record.tool_call_id, rule, str(violation), actor="sandbox")))

    def _finish_success(
        self,
        record: ActionRecord,
        decision: Decision,
        output: Any,
        outcome: Any,
        before: str | None,
        journaled: bool,
    ) -> Any:
        state = self.state
        record.state = "succeeded"
        record.ended_at = utc_now_iso()
        record.result_summary = truncate(str(output), SUMMARY_LIMIT)  # 入库截断 + 全量哈希
        record.result_digest = sha256_text(str(output))
        evidence = self._collect_evidence(record, outcome, before)
        if decision.risk is RiskClass.WRITE and decision.fingerprint not in state.loop_guard.applied_mutations:
            state.loop_guard.applied_mutations.append(decision.fingerprint)
        if journaled:
            self._refresh_digest()
            self._persist()
        self.audit.append(
            run_id=state.run_id,
            event="execution_finished",
            actor="harness",
            decision=SUCCEEDED,
            rule=decision.rule,
            tool_call_id=record.tool_call_id,
            tool_name=record.tool_name,
            step=record.step,
            action_id=record.action_id,
            approval_id=record.approval_id,
            evidence_id=evidence.evidence_id if evidence else None,
            result_digest=record.result_digest,
        )
        return output

    def _scope_digest(self) -> str | None:
        """测试证据绑定的受测内容指纹。"""
        return self.sandbox.digest(self.task.tests.scope_paths) if self.task.tests else None

    def _refresh_digest(self) -> None:
        """Harness 自己完成了一次有副作用的动作：工作区摘要以当前现场为准。"""
        state = self.state
        state.workspace.digest = self.sandbox.workspace_digest()
        # 审批绑定的是"现场有没有被别人改过"。这里的变化是 Harness 自己做的，不是外部修改，
        # 所以其余仍有效的审批单一起平移到新的基线；外部修改仍会体现为摘要不一致。
        for approval in state.approvals:
            if approval.status in LIVE_APPROVALS:
                approval.bound_digest = state.workspace.digest

    def _collect_evidence(self, record: ActionRecord, outcome: Any, before: str | None) -> Evidence | None:
        """从真实执行结果采集证据：由程序记录，模型说了不算。"""
        state = self.state
        common = dict(
            step=record.step,
            action_id=record.action_id,
            tool_call_id=record.tool_call_id,
            tool_name=record.tool_name,
            created_at=utc_now_iso(),
        )
        if isinstance(outcome, ReadOutcome):
            evidence = Evidence(
                evidence_id=next_id(state, "evidence", "ev"),
                kind="read",
                path=outcome.path,
                summary=f"读取 {outcome.path} 第 {outcome.start_line}-{outcome.end_line} 行",
                **common,
            )
        elif isinstance(outcome, WriteOutcome):
            evidence = Evidence(
                evidence_id=next_id(state, "evidence", "ev"),
                kind="write",
                path=outcome.path,
                content_hash=outcome.sha256,
                summary=f"写入 {outcome.path}（{outcome.bytes_written} 字节，{'新建' if outcome.created else '覆盖'}）",
                **common,
            )
        elif isinstance(outcome, CommandResult):
            after = self._scope_digest()
            if outcome.exit_code is None:
                summary = "测试命令没有跑完（{}），不能作为通过证据".format("超时" if outcome.timed_out else "被取消")
            else:
                summary = "测试通过（exit=0）" if outcome.exit_code == 0 else f"测试失败（exit={outcome.exit_code}）"
            evidence = Evidence(
                evidence_id=next_id(state, "evidence", "ev"),
                kind="test",
                passed=outcome.exit_code == 0 if outcome.exit_code is not None else None,
                stable=before == after,
                scope_digest_before=before,
                scope_digest_after=after,
                command=outcome.command_text,
                exit_code=outcome.exit_code,
                summary=summary,
                **common,
            )
        else:
            return None
        state.evidence.append(evidence)
        return evidence

    # ---------- 审批后的执行 ----------

    def execute_approved(self, approval: Approval, runner: Callable[[dict], Any]) -> Any:
        """执行一张已批准的审批单。批准只对这一张单、这一次有效：第二次调用会被拒绝。"""
        call = ToolCallRef(approval.tool_call_id, approval.tool_name, approval.arguments)
        fingerprint = fingerprint_of(call.name, call.arguments)
        spec = self.specs.get(call.name)
        with self._exec_lock:
            guard = self._approval_guard(approval, fingerprint, spec)
            decision = guard or self._evaluate_approved(approval, spec, fingerprint)
            self._audit_decision(decision, 0, approval.step)
            if guard is not None or not decision.allowed:
                self._persist()
                # 这份拒绝结论会作为"系统补记"进入模型的对话记忆，所以同样受统一输出上限约束
                return Refusal(self._bound(decision.observation()))
            if decision.risk is not RiskClass.CONTROL:
                self.state.budget.used_tool_calls += 1  # 系统代为执行的真实调用同样计入工具调用预算
            approval.status = ApprovalStatus.EXECUTING  # 先认领并落盘：第二次执行拿不到"已批准"状态
            self._persist()
            output = self._execute(decision, runner, approval=approval)
            approval.status = ApprovalStatus.EXECUTED
            approval.executed_at = utc_now_iso()
            approval.executed_action_id = next(
                record.action_id for record in reversed(self.state.actions) if record.state != "pending_approval" and record.approval_id == approval.approval_id
            )
            self._persist()
            return output

    def _evaluate_approved(self, approval: Approval, spec: ToolSpec | None, fingerprint: str) -> Decision:
        """重新过一遍静态检查（配置可能在暂停期间收紧）；重复动作检查不适用于系统代为执行的已批准动作。"""
        call = ToolCallRef(approval.tool_call_id, approval.tool_name, approval.arguments)
        if spec is None:
            return Decision(REJECT, TOOL_NOT_FOUND, f"工具 {call.name!r} 已不存在", call.id, call.name, fingerprint, RiskClass.CONTROL)
        validated, errors = validate_arguments(spec.args_model, approval.arguments)
        return self._evaluate(call, spec, validated, errors, fingerprint, 0, step=approval.step, approval=approval)

    def _approval_guard(self, approval: Approval, fingerprint: str, spec: ToolSpec | None) -> Decision | None:
        """审批单本身是否仍然可执行。不可执行时返回一条拒绝结论。"""
        call = ToolCallRef(approval.tool_call_id, approval.tool_name, approval.arguments)

        def rejected(rule: str, message: str) -> Decision:
            return Decision(REJECT, rule, message, call.id, call.name, fingerprint, approval.risk)

        if fingerprint != approval.fingerprint:
            return rejected(APPROVAL_BINDING_MISMATCH, "审批单绑定的参数与要执行的参数不一致")
        if approval.status in (ApprovalStatus.EXECUTED, ApprovalStatus.EXECUTING):
            return rejected(APPROVAL_ALREADY_USED, "该审批已经执行过，不会重复写入")
        if approval.status is ApprovalStatus.REJECTED:
            return rejected(APPROVAL_REJECTED, "该动作已被审批人拒绝")
        if approval.status is ApprovalStatus.INVALIDATED:
            return rejected(APPROVAL_STALE, "该审批已作废（现场或参数发生变化），需要重新申请")
        if approval.status is not ApprovalStatus.APPROVED:
            return rejected(APPROVAL_NOT_EXECUTABLE, "该动作尚未获得批准")
        if spec is None or (spec.risk is not RiskClass.CONTROL and spec.name not in self.task.allowed_tools):
            return rejected(TOOL_NOT_ALLOWED, "该工具当前不可用")
        if self.sandbox.workspace_digest() != approval.bound_digest:
            approval.status = ApprovalStatus.INVALIDATED
            self.audit.append(
                run_id=self.state.run_id,
                event="approval_invalidated",
                actor="gate",
                decision=REJECT,
                rule=APPROVAL_STALE,
                tool_call_id=call.id,
                tool_name=call.name,
                step=approval.step,
                approval_id=approval.approval_id,
                message="申请审批之后工作区发生变化，旧审批失效",
            )
            return rejected(APPROVAL_STALE, "申请审批之后工作区发生变化，旧审批失效，需要重新申请")
        return None
