"""模型工厂：把配置里的 provider 变成 smolagents 的 Model 实例。

key 只来自环境变量 / .env，接口地址与模型名来自 config/model.yaml（环境变量可覆盖）：
代码与仓库里不出现明文 key，也不写死地址。
"""

from __future__ import annotations

from smolagents import Model
from smolagents.models import OpenAIModel

from .config import ConfigError, ModelSettings

REQUEST_TIMEOUT_S = 120.0
MAX_RETRIES = 2


def build_model(settings: ModelSettings) -> Model:
    """fake：给了 JSON 剧本才有模型可构造（命令行离线演练）；测试里直接使用 ScriptedModel，不经过这里。"""
    if settings.provider == "fake":
        if settings.script_path:
            from .fake_model import ScriptedModel  # 延迟 import：真实模型链路不需要加载假模型

            return ScriptedModel.from_json_path(settings.script_path)
        raise ConfigError("fake provider 没有可构造的模型：请用 GUARDED_HARNESS_SCRIPT 指定 JSON 剧本文件")
    return OpenAIModel(
        model_id=settings.model_name or "",
        api_base=settings.base_url,
        api_key=settings.api_key,
        client_kwargs={"timeout": REQUEST_TIMEOUT_S, "max_retries": MAX_RETRIES},
    )
