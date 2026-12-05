"""ScriptedModel：按剧本回应的假模型。

每一轮按剧本返回预设的工具调用（或一段文本、或一个异常），并记录收到的上下文。
用它可以在不依赖真实模型的情况下，确定性地复现全部边界场景。
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from smolagents.models import ChatMessage, ChatMessageToolCall, ChatMessageToolCallFunction, MessageRole, Model
from smolagents.monitoring import TokenUsage

from .utils import read_json

# 剧本条目：单个工具调用 (name, arguments)、一轮多个调用、现成的 ChatMessage、要抛出的异常，
# 或者一个根据上下文现算的函数 (messages) -> 上述任意一种
ScriptItem = (
    tuple[str, dict[str, Any]]
    | Sequence[tuple[str, dict[str, Any]]]
    | ChatMessage
    | BaseException
    | Callable[[list[ChatMessage]], Any]
)


class ScriptExhausted(RuntimeError):
    """剧本演完了模型还被要求回应：说明场景与剧本不一致，或者 Agent 陷入了预期之外的循环。"""


def call(name: str, **arguments: Any) -> tuple[str, dict[str, Any]]:
    return name, dict(arguments)


def final(answer: str) -> tuple[str, dict[str, Any]]:
    return "final_answer", {"answer": answer}


def plain(text: str) -> ChatMessage:
    """不带工具调用的纯文本回复（模型"只说话不做事"的情形）。"""
    return ChatMessage(role=MessageRole.ASSISTANT, content=text)


def text_of(messages: Sequence[Any]) -> str:
    """把上下文压成纯文本（断言用）。"""
    parts: list[str] = []
    for message in messages:
        role = message.role.value if isinstance(message, ChatMessage) else message.get("role")
        content = message.content if isinstance(message, ChatMessage) else message.get("content")
        if isinstance(content, str):
            parts.append(f"[{role}] {content}")
        elif isinstance(content, list):
            parts.extend(f"[{role}] {item['text']}" for item in content if isinstance(item, dict) and item.get("type") == "text")
    return "\n".join(parts)


def script_from_json(items: Sequence[dict[str, Any]]) -> list[ScriptItem]:
    """JSON 剧本 → 内存剧本。每一项是下面四种之一：
    {"tool": 名字, "arguments": {...}}（一轮一个调用）、{"tools": [{"tool": ..., "arguments": ...}, ...]}（一轮多个调用）、
    {"text": "..."}（不带工具调用的纯文本回复）、{"final": "..."}（最终答复）。
    """
    script: list[ScriptItem] = []
    for item in items:
        keys = set(item)
        if keys == {"final"}:
            script.append(final(item["final"]))
        elif keys == {"text"}:
            script.append(plain(item["text"]))
        elif keys == {"tool", "arguments"}:
            script.append(call(item["tool"], **item["arguments"]))
        elif keys == {"tools"}:
            script.append([call(step["tool"], **step["arguments"]) for step in item["tools"]])
        else:
            raise ValueError(f"剧本条目不认识（只支持 tool+arguments / tools / text / final）: {item}")
    return script


class ScriptedModel(Model):
    def __init__(
        self,
        script: Sequence[ScriptItem],
        *,
        tokens_per_step: tuple[int, int] | Callable[[int], tuple[int, int]] = (200, 60),
        model_id: str = "scripted-model",
        id_prefix: str = "call",
    ) -> None:
        """
        id_prefix：tool_call_id 的前缀。同一个 run 的审计按 tool_call_id 还原决策链，所以 id 在整个 run 内必须唯一。
        默认值可预期（call-轮-序号），适合同一进程内的测试；跨进程使用时每次构造都要换一个前缀，否则会撞号。
        """
        super().__init__(model_id=model_id)
        self.script = list(script)
        self.cursor = 0
        self.tokens_per_step = tokens_per_step
        self.id_prefix = id_prefix
        self.turns: list[list[dict[str, Any]]] = []  # 每一轮实际发出的调用
        self.prompts: list[list[ChatMessage]] = []  # 每一轮收到的上下文

    @classmethod
    def from_json_path(cls, path: str | Path, **kwargs: Any) -> "ScriptedModel":
        """从 JSON 剧本文件构造：命令行离线演练用（GUARDED_HARNESS_MODEL=fake）。

        每个进程都从头演剧本，所以 id 带一个进程级的随机前缀：多次命令行（run → resume → resume）之间不会撞号。
        """
        kwargs.setdefault("id_prefix", f"call-{uuid.uuid4().hex[:8]}")
        return cls(script_from_json(read_json(Path(path))), **kwargs)

    def generate(
        self,
        messages: list[ChatMessage],
        stop_sequences: list[str] | None = None,
        response_format: dict[str, str] | None = None,
        tools_to_call_from: list | None = None,
        **kwargs: Any,
    ) -> ChatMessage:
        self.prompts.append(list(messages))
        if self.cursor >= len(self.script):
            raise ScriptExhausted(f"第 {self.cursor + 1} 轮没有剧本可演（剧本共 {len(self.script)} 条）")
        item = self.script[self.cursor]
        self.cursor += 1
        if callable(item):
            item = item(list(messages))
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, ChatMessage):
            return self._with_usage(item)
        calls = [item] if isinstance(item, tuple) else list(item)
        turn = len(self.turns) + 1
        tool_calls = [
            ChatMessageToolCall(
                id=f"{self.id_prefix}-{turn}-{index}",
                type="function",
                function=ChatMessageToolCallFunction(name=name, arguments=arguments),
            )
            for index, (name, arguments) in enumerate(calls, start=1)
        ]
        self.turns.append([{"id": tool_call.id, "name": name, "arguments": arguments} for tool_call, (name, arguments) in zip(tool_calls, calls)])
        return ChatMessage(role=MessageRole.ASSISTANT, content=None, tool_calls=tool_calls, token_usage=self._usage(turn))

    def _usage(self, turn: int) -> TokenUsage:
        input_tokens, output_tokens = self.tokens_per_step(turn) if callable(self.tokens_per_step) else self.tokens_per_step
        return TokenUsage(input_tokens=input_tokens, output_tokens=output_tokens)

    def _with_usage(self, message: ChatMessage) -> ChatMessage:
        if message.token_usage is None:
            message.token_usage = self._usage(len(self.turns) + 1)
        return message

    def assert_consumed(self) -> None:
        """场景结束后剧本应当恰好演完：没演完说明 Agent 提前停在了预期之外的地方。"""
        if self.cursor != len(self.script):
            raise AssertionError(f"剧本没有演完：已演 {self.cursor} 条，共 {len(self.script)} 条")
