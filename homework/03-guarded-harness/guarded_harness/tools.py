"""仓库工具：handler 只调用 Sandbox 原语，不含任何业务规则（规则都在 Gate 与 Harness）。

每个工具声明一个 Pydantic 参数模型（严格模式）：它既是 Gate 的校验依据，也是给模型的 JSON Schema 来源，
保证"模型看到的契约"与"程序校验的契约"是同一份。
"""

from __future__ import annotations

import json
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field

from smolagents import Tool

from .config import TaskSpec
from .sandbox import CommandResult, Sandbox
from .state_store import RiskClass
from .utils import clip


class _Args(BaseModel):
    # strict：类型错误一律拒绝，不做 "1" → 1 这类隐式转换；extra=forbid：未声明的字段一律拒绝
    model_config = ConfigDict(extra="forbid", strict=True)


class ListDirArgs(_Args):
    path: str = Field(default=".", description="工作区相对路径，默认根目录")


class ReadFileArgs(_Args):
    path: str = Field(description="要读取的文件，工作区相对路径")
    start_line: int = Field(default=1, ge=1, le=1_000_000, description="起始行号，从 1 开始")
    max_lines: int = Field(default=200, ge=1, le=2000, description="最多读取多少行")


class SearchCodeArgs(_Args):
    query: str = Field(min_length=1, max_length=200, description="要搜索的子串，区分大小写")
    pattern: str = Field(default="*", description="文件路径通配符，例如 *.py 或 src/*")


class WriteFileArgs(_Args):
    path: str = Field(min_length=1, description="要写入的文件，工作区相对路径，必须在允许写入范围内")
    content: str = Field(max_length=200_000, description="文件的完整内容（整体覆盖）")


class RunTestArgs(_Args):
    command: str = Field(min_length=1, max_length=500, description="完整命令行，例如 python -m pytest -q；必须在命令白名单内")


class FinalAnswerArgs(_Args):
    answer: Any = Field(description="最终答复")


# JSON Schema 里原样透传给模型的约束项（与 smolagents 的 inputs 结构兼容）
_PASSTHROUGH_KEYS = ("minimum", "maximum", "minLength", "maxLength", "enum")
AUTHORIZED_TYPES = {"string", "boolean", "integer", "number", "image", "audio", "array", "object", "any", "null"}


def inputs_from_model(args_model: type[BaseModel]) -> dict[str, dict]:
    """由参数模型生成 smolagents 的 Tool.inputs（即模型看到的工具契约）。

    与 smolagents 的约定保持一致：带默认值的参数标记 nullable（不属于 required）。
    注意"可省略"不等于"可为 null"——真正的校验在 Gate 的参数模型里（strict），这里只负责如实描述契约。
    """
    schema = args_model.model_json_schema()
    required = set(schema.get("required", []))
    inputs: dict[str, dict] = {}
    for name, prop in schema.get("properties", {}).items():
        json_type = prop.get("type", "any")
        if isinstance(json_type, list):
            json_type = next((item for item in json_type if item != "null"), "any")
        spec: dict[str, Any] = {
            "type": json_type if json_type in AUTHORIZED_TYPES else "any",
            "description": prop.get("description") or name,
        }
        for key in _PASSTHROUGH_KEYS:
            if key in prop:
                spec[key] = prop[key]
        if name not in required:
            spec["nullable"] = True
        inputs[name] = spec
    return inputs


class RepoTool(Tool):
    """仓库工具基类。handler 把结构化结果对象放在 last_outcome，由 Gate 在执行后采集为证据。"""

    risk: ClassVar[RiskClass]
    evidence_kind: ClassVar[str | None] = None  # 执行成功后由 Gate 采集的证据类别；None 表示这个工具不产生证据
    args_model: ClassVar[type[BaseModel]]
    path_arg: ClassVar[str | None] = None  # 需要交给 Sandbox 做路径检查的参数名
    command_arg: ClassVar[str | None] = None  # 需要交给 Sandbox 做命令白名单检查的参数名

    def __init__(self, sandbox: Sandbox) -> None:
        super().__init__()
        self.sandbox = sandbox
        self.last_outcome: Any = None

    @property
    def output_limit(self) -> int:
        """所有工具共用的响应上限：handler 自己的截断以它为准，Gate 在执行后还会再兜一次底。"""
        return self.sandbox.policy.max_output_chars


class ListDirTool(RepoTool):
    name = "list_dir"
    description = "列出工作区某个目录下的文件和子目录。受保护与被忽略的路径不会显示；条目过多时截断并标明。"
    inputs = inputs_from_model(ListDirArgs)
    output_type = "string"
    risk = RiskClass.READ
    args_model = ListDirArgs
    path_arg = "path"

    def forward(self, path: str = ".") -> str:
        self.last_outcome = None
        return self.sandbox.list_dir(path)


class ReadFileTool(RepoTool):
    name = "read_file"
    description = "按行读取工作区内的文本文件，返回带行号的内容。超过单次输出上限时只显示到某一行并标明，用 start_line 接着读。"
    inputs = inputs_from_model(ReadFileArgs)
    output_type = "string"
    risk = RiskClass.READ
    evidence_kind = "read"
    args_model = ReadFileArgs
    path_arg = "path"

    def forward(self, path: str, start_line: int = 1, max_lines: int = 200) -> str:
        text, self.last_outcome = self.sandbox.read_lines(path, start_line=start_line, max_lines=max_lines)
        return text


class SearchCodeTool(RepoTool):
    name = "search_code"
    description = "在工作区内按子串逐行搜索（区分大小写），返回 文件:行号: 内容。匹配过多时截断并标明；过长的行只显示匹配位置附近的一段。"
    inputs = inputs_from_model(SearchCodeArgs)
    output_type = "string"
    risk = RiskClass.READ
    args_model = SearchCodeArgs

    def forward(self, query: str, pattern: str = "*") -> str:
        matches = self.sandbox.search(query, pattern)
        self.last_outcome = None
        return "\n".join(matches) if matches else f"没有找到包含 {query!r} 的行。"


class WriteFileTool(RepoTool):
    name = "write_file"
    description = "把文本内容整体写入工作区内的文件（不存在则创建，存在则覆盖）。写操作需要审批。"
    inputs = inputs_from_model(WriteFileArgs)
    output_type = "string"
    risk = RiskClass.WRITE
    evidence_kind = "write"
    args_model = WriteFileArgs
    path_arg = "path"

    def forward(self, path: str, content: str) -> str:
        outcome = self.sandbox.write_text(path, content)
        self.last_outcome = outcome
        return json.dumps(
            {"ok": True, "path": outcome.path, "created": outcome.created, "bytes": outcome.bytes_written, "sha256": outcome.sha256},
            ensure_ascii=False,
        )


class RunTestTool(RepoTool):
    name = "run_test"
    description = "在工作区根目录运行测试命令（不经过 shell，必须在命令白名单内），返回退出码与输出。"
    inputs = inputs_from_model(RunTestArgs)
    output_type = "string"
    risk = RiskClass.EXECUTE
    evidence_kind = "test"
    args_model = RunTestArgs
    command_arg = "command"

    def forward(self, command: str) -> str:
        result = self.sandbox.run_command(command)
        self.last_outcome = result
        return self._render(result)

    def _render(self, result: CommandResult) -> str:
        """把命令结果渲染成一条不超过统一上限的 JSON 观察值。

        两个输出流在 Sandbox 里已经各自截断过；序列化（转义）之后整条响应仍可能超限，
        这时逐步收紧每个流的长度再渲染。小的关键字段排在前面，内容字段排在后面。
        """
        limit = self.output_limit
        per_stream = limit
        while True:
            out, out_cut = clip(result.stdout, per_stream)
            err, err_cut = clip(result.stderr, per_stream)
            text = json.dumps(
                {
                    "command": result.command_text,
                    "exit_code": result.exit_code,
                    "timed_out": result.timed_out,
                    "cancelled": result.cancelled,
                    "duration_s": result.duration_s,
                    "truncated": result.truncated or out_cut or err_cut,
                    "stdout": out,
                    "stderr": err,
                },
                ensure_ascii=False,
            )
            if len(text) <= limit or per_stream == 0:
                return text
            per_stream //= 2


TOOL_CLASSES: dict[str, type[RepoTool]] = {
    tool.name: tool
    for tool in (ListDirTool, ReadFileTool, SearchCodeTool, WriteFileTool, RunTestTool)
}


def build_tools(sandbox: Sandbox, names: list[str]) -> list[RepoTool]:
    unknown = sorted(set(names) - set(TOOL_CLASSES))
    if unknown:
        raise ValueError(f"任务声明了不存在的工具: {unknown}")
    return [TOOL_CLASSES[name](sandbox) for name in names]


def unsatisfiable_steps(task: TaskSpec) -> list[tuple[str, str]]:
    """计划里要求了、但任务的工具授权产生不出来的证据：返回 (计划步骤 id, 缺的证据类别)。

    这样的步骤永远完不成（任务也永远完不成），而且只会在运行到那一步时才以"未知工具 / 工具未授权"暴露出来。
    """
    producible = {TOOL_CLASSES[name].evidence_kind for name in task.allowed_tools if name in TOOL_CLASSES}
    return [(step.id, step.when.evidence) for step in task.plan if step.when.evidence is not None and step.when.evidence not in producible]
