"""配置：策略（Policy）、任务（TaskSpec）的模型与 YAML 加载，以及模型相关的环境变量。

配置缺失或不合法时直接抛 ConfigError，不做静默回退（fail fast）。
所有阈值、路径范围、命令白名单都在配置里，代码中不写死。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal, TypeVar

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_DIR = PROJECT_ROOT / "config"

CONFIG_DIR_ENV = "GUARDED_HARNESS_CONFIG_DIR"
ENV_FILE_ENV = "GUARDED_HARNESS_ENV_FILE"
MODEL_PROVIDER_ENV = "GUARDED_HARNESS_MODEL"
SCRIPT_PATH_ENV = "GUARDED_HARNESS_SCRIPT"  # fake provider 的 JSON 剧本：命令行离线演练用


class ConfigError(Exception):
    """配置文件或环境变量缺失、不合法。"""


class _Model(BaseModel):
    # frozen：策略在运行期间不可被改写；extra=forbid：写错配置键名立即报错
    model_config = ConfigDict(extra="forbid", frozen=True)


# ---------- 策略 ----------


class CommandRule(_Model):
    name: str
    argv_prefix: list[str] = Field(min_length=1, description="允许的命令前缀（shlex 切分后逐项比较）")


class SandboxPolicy(_Model):
    protected_paths: list[str] = Field(
        default_factory=lambda: [".env", ".env.*", ".git/*", "*.pem", "*.key"],
        description="读写都拒绝的敏感路径模式（工作区相对路径）",
    )
    ignored_paths: list[str] = Field(
        default_factory=lambda: [".git/*", "__pycache__/*", "*.pyc", ".pytest_cache/*", ".DS_Store"],
        description="不参与工作区摘要、搜索与目录列举的路径模式",
    )
    commands: list[CommandRule] = Field(default_factory=list, description="命令白名单")
    command_timeout_s: float = Field(default=60, gt=0, description="命令超时秒数，超时后终止整个进程组")
    kill_grace_s: float = Field(default=1.0, ge=0, description="SIGTERM 之后等多久升级为 SIGKILL")
    max_output_chars: int = Field(default=20000, gt=0, description="单个工具响应进入模型上下文的字符上限：所有工具统一适用，超限截断并标明")
    env_allowlist: list[str] = Field(
        default_factory=lambda: ["PATH", "HOME", "LANG", "LC_ALL", "TMPDIR"],
        description="子进程只能继承这些环境变量，其余（含各种 key）一律不透传",
    )


class ApprovalRule(_Model):
    mode: Literal["required", "auto"] = Field(default="required", description="required=需要人工审批；auto=自动放行")
    auto_paths: list[str] = Field(
        default_factory=list, description="仅对 write 生效：命中这些路径模式时由策略自动批准"
    )


class RiskPolicy(_Model):
    write: ApprovalRule = Field(default_factory=ApprovalRule)
    execute: ApprovalRule = Field(default_factory=lambda: ApprovalRule(mode="auto"))


class BudgetPolicy(_Model):
    max_steps: int = Field(default=12, gt=0, description="最大模型轮数（整个 Run 累计，恢复不清零）")
    max_tool_calls: int = Field(default=40, gt=0, description="最大工具调用次数")
    max_tokens: int = Field(default=200_000, gt=0, description="最大 token 用量（输入+输出）")


class LoopGuardPolicy(_Model):
    repeat_threshold: int = Field(default=3, ge=2, description="相同工具+参数连续出现多少次时拦截")


class Policy(_Model):
    sandbox: SandboxPolicy = Field(default_factory=SandboxPolicy)
    risk: RiskPolicy = Field(default_factory=RiskPolicy)
    budget: BudgetPolicy = Field(default_factory=BudgetPolicy)
    loop_guard: LoopGuardPolicy = Field(default_factory=LoopGuardPolicy)


# ---------- 任务 ----------


class PlanCondition(_Model):
    """计划步骤的完成条件：由程序根据证据判断，模型说了不算。"""

    evidence: Literal["read", "write", "test"] | None = Field(default=None, description="要求出现哪一类证据")
    paths: list[str] = Field(default_factory=list, description="证据关联的路径须命中这些模式；空=不限")
    passed: bool | None = Field(default=None, description="仅 test 证据：false=出现过一次完整的失败结果即可（历史事实，证据过期也仍成立）；true=最新一次有效的完整结果必须通过")
    test_current: bool = Field(default=False, description="要求在当前版本的内容上有一次通过的测试")
    deliverable: bool = Field(default=False, description="要求任务声明的交付物全部存在且非空")

    @model_validator(mode="after")
    def _check_combination(self) -> "PlanCondition":
        if self.evidence is None and not self.deliverable:
            raise ValueError("完成条件不能为空：至少要指定 evidence 或 deliverable")
        if self.evidence != "test" and (self.passed is not None or self.test_current):
            raise ValueError("passed / test_current 只能配合 evidence: test 使用")
        if self.evidence == "test" and self.paths:
            raise ValueError("test 证据不绑定单个路径；受测范围由任务的 tests.scope_paths 决定，这里不要写 paths")
        return self


class PlanStepSpec(_Model):
    id: str
    objective: str
    when: PlanCondition


class TestSpec(_Model):
    command: str = Field(description="推荐给模型的测试命令；执行时仍须通过命令白名单")
    scope_paths: list[str] = Field(min_length=1, description="测试证据绑定的内容范围（受测内容指纹）")


class TaskSpec(_Model):
    name: str
    title: str = ""
    brief: str
    workspace: str = Field(description="工作区路径：相对项目根目录，或绝对路径")
    allowed_tools: list[str] = Field(min_length=1)
    writable_paths: list[str] = Field(min_length=1, description="允许写入的路径模式（写拒绝优先于它）")
    deliverables: list[str] = Field(
        default_factory=list,
        description="必需交付物：完成时每一个都必须存在且非空，且至少有一个是这次运行产出的文件（只凭读取证据不算完成）",
    )
    tests: TestSpec | None = None
    plan: list[PlanStepSpec] = Field(default_factory=list, description="计划步骤：每一步的完成条件由程序按证据判定；全部完成后才算完成")

    def resolve_workspace(self, config_dir: Path) -> Path:
        workspace = Path(self.workspace).expanduser()
        if not workspace.is_absolute():
            workspace = config_dir.parent / workspace
        return workspace.resolve()

    @model_validator(mode="after")
    def _require_deliverables(self) -> "TaskSpec":
        # 任务级的必需交付约束：没有交付物的任务，完成检查只能靠读取证据——模型读几眼就能宣布完成。
        # plan 与 tests 是在此之上的附加验收条件，不能代替交付物。
        if not self.deliverables:
            raise ValueError("任务必须声明必需交付物（deliverables 至少一项）：只凭读取证据不能宣布完成")
        return self


def _load_yaml(path: Path) -> Any:
    if not path.is_file():
        raise ConfigError(f"配置文件不存在: {path}")
    with open(path, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


_TModel = TypeVar("_TModel", bound=_Model)


def _validate(model: type[_TModel], data: Any, source: Path) -> _TModel:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"配置不合法: {source}\n{exc}") from exc


def config_dir() -> Path:
    return Path(os.environ.get(CONFIG_DIR_ENV, str(DEFAULT_CONFIG_DIR))).resolve()


class PolicyFile(_Model):
    policy: Policy


def load_policy(path: Path | str | None = None) -> Policy:
    path = Path(path) if path else config_dir() / "policy.yaml"
    return _validate(PolicyFile, _load_yaml(path), path).policy


def load_tasks(path: Path | str | None = None) -> dict[str, TaskSpec]:
    """tasks.yaml 顶层每个键是一个任务名。"""
    path = Path(path) if path else config_dir() / "tasks.yaml"
    data = _load_yaml(path)
    if not isinstance(data, dict) or not data:
        raise ConfigError(f"任务配置为空或格式错误: {path}")
    tasks: dict[str, TaskSpec] = {}
    for name, body in data.items():
        if not isinstance(body, dict):
            raise ConfigError(f"任务 {name} 的配置格式错误: {path}")
        tasks[name] = _validate(TaskSpec, {"name": name, **body}, path)
    return tasks


# ---------- 模型接入 ----------

# 环境变量覆盖项（优先于 config/model.yaml 里的默认值）
BASE_URL_ENV = "DEEPSEEK_BASE_URL"
MODEL_NAME_ENV = "DEEPSEEK_MODEL"


class DeepSeekDefaults(_Model):
    """接口地址与模型名：非敏感配置，放 config/model.yaml。"""

    base_url: str = Field(min_length=1)
    model: str = Field(min_length=1)
    api_key_env: str = Field(default="DEEPSEEK_API_KEY", min_length=1, description="API key 只从这个环境变量读取")


class ModelFile(_Model):
    model: DeepSeekDefaults


class ModelSettings(_Model):
    provider: Literal["fake", "deepseek"]
    script_path: str | None = None  # fake：JSON 剧本文件（命令行离线演练用）；None 表示没有可构造的假模型
    api_key: str | None = None
    base_url: str | None = None
    model_name: str | None = None


def find_env_file() -> Path | None:
    """定位 .env：可用 GUARDED_HARNESS_ENV_FILE 指定；否则从本包所在目录逐级向上找第一个 .env。"""
    explicit = os.environ.get(ENV_FILE_ENV)
    if explicit:
        found = Path(explicit).expanduser().resolve()
        if not found.is_file():
            raise ConfigError(f"{ENV_FILE_ENV} 指向的文件不存在")
        return found
    for directory in Path(__file__).resolve().parents:
        candidate = directory / ".env"
        if candidate.is_file():
            return candidate
    return None


def load_model_settings(path: Path | str | None = None) -> ModelSettings:
    """读取模型配置。

    分工：API key 只来自环境变量 / .env（绝不出现在配置文件与代码里）；接口地址与模型名默认取自
    config/model.yaml，可用环境变量覆盖。缺任何一项都直接报 ConfigError，不做静默回退。
    """
    from dotenv import load_dotenv

    env_file = find_env_file()
    if env_file is not None:
        # 命令行已 export 的同名变量优先于 .env
        load_dotenv(dotenv_path=str(env_file), override=False)

    provider = os.environ.get(MODEL_PROVIDER_ENV, "fake")
    if provider not in ("fake", "deepseek"):
        raise ConfigError(f"{MODEL_PROVIDER_ENV} 只能是 fake 或 deepseek，当前为 {provider!r}")
    if provider == "fake":
        script_path = os.environ.get(SCRIPT_PATH_ENV, "")
        if script_path:
            resolved = Path(script_path).expanduser().resolve()
            if not resolved.is_file():
                raise ConfigError(f"{SCRIPT_PATH_ENV} 指向的剧本文件不存在")
            return ModelSettings(provider="fake", script_path=str(resolved))
        return ModelSettings(provider="fake")

    path = Path(path) if path else config_dir() / "model.yaml"
    defaults = _validate(ModelFile, _load_yaml(path), path).model
    api_key = os.environ.get(defaults.api_key_env, "")
    if not api_key:
        raise ConfigError(f"真实模型的 API key 未配置：请设置环境变量 {defaults.api_key_env}（可以放在 .env 里）")
    return ModelSettings(
        provider="deepseek",
        api_key=api_key,
        base_url=os.environ.get(BASE_URL_ENV) or defaults.base_url,
        model_name=os.environ.get(MODEL_NAME_ENV) or defaults.model,
    )
