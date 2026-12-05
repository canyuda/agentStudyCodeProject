"""接入层：在 smolagents 的 ToolCallingAgent 之上只覆盖三个接入点，不改它的核心。

- process_tool_calls：任何 handler 执行之前，先把本轮全部调用交给 Gate 判定（open_step）。
- execute_tool_call：每个调用真正执行时的必经之路，按 Gate 的结论放行、拒绝或转审批（dispatch）。
- _handle_max_steps_reached：达到最大轮数时不再让框架额外调一次模型"强行要一个最终答复"。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from smolagents import ToolCallingAgent
from smolagents.memory import ActionStep, ToolCall
from smolagents.models import ChatMessage
from smolagents.utils import AgentToolCallError

from .gate import Gate, Refusal, ToolCallRef
from .state_store import Approval

FINAL_ANSWER = "final_answer"


class MaxStepsReached(Exception):
    """达到最大轮数。Harness 会在安全边界以明确的 StopReason 停止，不伪装成功。"""


class GuardedToolCallingAgent(ToolCallingAgent):
    def __init__(self, *, gate: Gate, **kwargs: Any) -> None:
        self.gate = gate
        super().__init__(**kwargs)

    def process_tool_calls(self, chat_message: ChatMessage, memory_step: ActionStep) -> Iterator[Any]:
        # 真实模型可能不带参数（null）：与 smolagents 的口径一致，按空参数处理，交给 Gate 的参数校验去拒绝
        calls = [
            ToolCallRef(id=item.id, name=item.function.name, arguments=item.function.arguments if item.function.arguments is not None else {})
            for item in chat_message.tool_calls
        ]
        # 在任何 handler 执行之前：本轮全部调用已经判定、留痕、申请审批
        self.gate.open_step(calls)
        try:
            yield from super().process_tool_calls(chat_message, memory_step)
        finally:
            # smolagents 在异常路径上不会回填 tool_calls / observations，模型下一轮就看不到自己调用过什么、
            # 得到了什么。这里用 Gate 记下的观察值补齐，对话记忆在异常路径上也是完整的。
            if memory_step.tool_calls is None:
                memory_step.tool_calls = [
                    ToolCall(name=item.function.name, arguments=item.function.arguments, id=item.id) for item in chat_message.tool_calls
                ]
            if not memory_step.observations:
                memory_step.observations = self.gate.observations_text()
            self.gate.close_step()

    def execute_tool_call(self, tool_name: str, arguments: Any) -> Any:
        def runner(validated: dict) -> Any:
            # 只把通过校验的规范化参数交给 smolagents（嵌套函数里不能用零参 super()）
            return ToolCallingAgent.execute_tool_call(self, tool_name, validated)

        result = self.gate.dispatch(tool_name, arguments, runner)
        if tool_name == FINAL_ANSWER and isinstance(result, Refusal):
            # 框架会把 final_answer 的任何返回值当成最终答复：被拒绝的调用必须抛错，
            # 不能让一条拒绝信息进入完成检查，更不能让它被当成"任务完成"。
            raise AgentToolCallError(f"final_answer 未被接受: {result}", self.logger)
        return result

    def execute_approved(self, approval: Approval) -> Any:
        """审批通过后由系统代为执行一次：仍然走 Gate 的同一套检查（审批单是否仍有效、参数、Sandbox、任务权限）。"""

        def runner(validated: dict) -> Any:
            return ToolCallingAgent.execute_tool_call(self, approval.tool_name, validated)

        return self.gate.execute_approved(approval, runner)

    def _handle_max_steps_reached(self, task: str) -> Any:
        # 框架的默认做法是再调一次模型"强行要一个最终答复"。Harness 不接受这种收尾：达到上限就是停止。
        raise MaxStepsReached("已达到最大轮数")
