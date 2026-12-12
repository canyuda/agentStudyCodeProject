"""给模型的文字说明：Harness 规则、任务说明、恢复说明，以及系统向模型转达的补记。"""

from __future__ import annotations

from .config import Policy, TaskSpec
from .state_store import ActionRecord, Approval, ApprovalStatus, RunState

FINAL_REJECTED_PREFIX = "FINAL_REJECTED"


def harness_instructions(policy: Policy) -> str:
    """写进系统提示词的 Harness 规则：让模型知道拒绝、待审批、完成检查分别意味着什么。"""
    return "\n".join(
        [
            "你在一个受控的代码仓库助手（Guarded Harness）里工作。程序负责门禁、执行边界、状态、审计与验收，你只负责决策。",
            "- 每一次工具调用都会先经过 Gate。被拒绝时会收到 JSON 观察值，例如"
            ' {"status": "REJECTED", "rule": "...", "message": "..."}：按 message 调整做法，不要原样重试。'
            f" 相同的工具和参数连续出现 {policy.loop_guard.repeat_threshold} 次会被拦截。",
            '- 收到 {"status": "WAITING_APPROVAL"} 表示该动作需要人工审批、尚未执行，任务会在此暂停，等待审批人处理。',
            "- final_answer 只有在证据齐全时才会被接受：计划步骤全部完成、交付物由本次运行产出且非空、测试在当前版本上通过。"
            f' 证据不足时会收到 "{FINAL_REJECTED_PREFIX}" 以及缺失项，请继续用工具补齐，不要只用文字声明完成。',
            "- 测试证据绑定它所测试的内容：测试通过之后又修改了源码，证据即失效，必须重新运行测试。",
            "- 路径一律使用工作区相对路径。受保护文件、工作区之外的路径、白名单之外的命令都会被拒绝。",
            "- 工具返回的内容有统一的长度上限，被截断时会明确标明：read_file 被截断时按提示用 start_line 接着读，不要原样重读。",
        ]
    )


def plan_lines(task: TaskSpec) -> list[str]:
    return [f"{index}. {step.objective}" for index, step in enumerate(task.plan, start=1)]


def task_prompt(task: TaskSpec, instruction: str) -> str:
    """下发给模型的完整任务说明。每次（恢复后）驱动都带上它，模型不依赖进程内的记忆。"""
    lines = [f"任务：{task.title or task.name}", task.brief]
    if instruction:
        lines += ["", f"补充说明：{instruction}"]
    lines += ["", "约束与验收标准（由程序核验，不以你的声明为准）："]
    lines.append(f"- 可用工具：{', '.join(task.allowed_tools)}")
    lines.append(f"- 允许写入的路径：{', '.join(task.writable_paths)}")
    if task.deliverables:
        lines.append(f"- 交付物（必须由本次运行产出，完成时存在且非空）：{', '.join(task.deliverables)}")
    if task.tests is not None:
        lines.append(f"- 完成前必须通过测试：{task.tests.command}（受测范围：{', '.join(task.tests.scope_paths)}）")
    if task.plan:
        lines.append("- 计划步骤：")
        lines.extend(f"  {line}" for line in plan_lines(task))
    return "\n".join(lines)


def resume_prompt(state: RunState, note: str) -> str:
    budget = state.budget
    progress = "; ".join(f"{step.id}={'done' if step.status.value == 'completed' else 'pending'}" for step in state.plan.steps) or "-"
    return "\n".join(
        [
            task_prompt(state.task, state.instruction),
            "",
            "【系统】本次运行从检查点恢复。",
            f"- 已完成 {state.step} 步；剩余预算：{budget.max_steps - state.step} 步、{budget.max_tool_calls - budget.used_tool_calls} 次工具调用。",
            f"- 计划进度：{progress}",
            "- 已经执行并记录在案的动作不要重复提交：完全相同的写操作会被 Gate 拒绝。",
            f"- {note}",
            "请从中断处继续完成任务。",
        ]
    )


def recovered_note(record: ActionRecord) -> str:
    if record.failure_rule == "MANUAL_NOT_APPLIED":
        return "【系统补记】人工核对确认：这个动作没有发生，也没有被执行。如果任务仍然需要它，请重新发起。"
    outcome = "成功" if record.state == "succeeded" else f"失败（{record.failure_rule}）"
    return f"【系统补记】该动作在上次存档之后已经执行结束，记录为{outcome}，没有重复执行。结果：{record.result_summary}"


def approval_rejected_note(approval: Approval) -> str:
    note = f" 审批人备注：{approval.decided_note}" if approval.decided_note else ""
    return f"【系统】审批人 {approval.decided_by or '（未署名）'} 拒绝了这个动作，它从未被执行。{note} 请换一种做法，不要再次提交相同的动作。"


def approval_invalidated_note(approval: Approval) -> str:
    return "【系统】这个动作的审批已失效（期间现场发生了变化）。如果仍然需要，请重新发起。"


def approval_executed_note(approval: Approval, output: str) -> str:
    if approval.status is ApprovalStatus.EXECUTED:
        return f"【系统】审批人 {approval.decided_by or '（未署名）'} 批准后，该动作已由系统执行了一次。结果：{output} 不要重复提交。"
    return f"【系统】该动作已获批准，但未能执行：{output}"
