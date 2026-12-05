"""跨进程恢复演练的驱动脚本：用真实的独立进程扮演"驱动进程"，由测试通过子进程启动。

这样"进程被杀 / 正常退出后再恢复"是真实发生的，而不是在同一个进程里模拟。

用法：python tests/support/driver.py <scenario.json>
scenario.json 的字段：
    scenario   pause | crash_after_write | cancel
    phase      start | resume
    workspace / data_dir / policy / task / contents   与 tests/support/helpers.py 的默认策略、任务一致
    run_id     phase=resume 时必填
退出码与命令行一致：0=完成，1=失败或取消，2=停在需要人工处理的状态；崩溃演练固定为 70。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from guarded_harness.config import Policy, TaskSpec  # noqa: E402
from guarded_harness.fake_model import ScriptedModel, call, final  # noqa: E402
from guarded_harness.gate import FaultHooks  # noqa: E402
from guarded_harness.harness import GuardedHarness  # noqa: E402
from guarded_harness.state_store import RunStatus  # noqa: E402

CRASH_EXIT_CODE = 70  # 崩溃演练的退出码：与正常收尾的 0 / 1 / 2 都不冲突

APP = "src/app.py"
REPORT = "artifacts/fix-report.md"
SPAWN = "python tools/spawn_tree.py out"


def script(name: str, phase: str, contents: dict) -> list:
    check = call("run_test", command=contents["check_command"])
    fix = call("write_file", path=APP, content=contents["app_fixed"])
    report = call("write_file", path=REPORT, content=contents["report"])
    done = final("done")
    scripts = {
        "pause": {
            "start": [check, fix, check, report, done],
            # 第一条是原样重提上次已完成的写操作：应当被写幂等拒绝，不会重复写入
            "resume": [fix, check, report, done],
        },
        "crash_after_write": {
            "start": [check, fix, check, report, done],
            "resume": [check, report, done],
        },
        "cancel": {
            "start": [call("run_test", command=SPAWN), check, fix, report, done],
            "resume": [],
        },
    }
    return scripts[name][phase]


def main() -> int:
    scenario = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    name, phase = scenario["scenario"], scenario["phase"]
    hooks = None
    if name == "crash_after_write":
        # 写入已经完成、结果还没落盘的瞬间让进程直接退出：不走任何清理与异常处理，相当于断电
        def crash(record) -> None:
            if record.tool_name == "write_file":
                os._exit(CRASH_EXIT_CODE)

        hooks = FaultHooks(before_result_saved=crash)
    harness = GuardedHarness(
        task=TaskSpec.model_validate(scenario["task"]),
        policy=Policy.model_validate(scenario["policy"]),
        data_dir=Path(scenario["data_dir"]),
        model=ScriptedModel(script(name, phase, scenario["contents"])),
        fault_hooks=hooks,
    )
    if phase == "start":
        state = harness.start(pause_after_steps=scenario.get("pause_after"))
    else:
        state = harness.resume(scenario["run_id"])
    print(
        json.dumps(
            {
                "run_id": state.run_id,
                "status": state.status.value,
                "stop_reason": state.stop_reason.value if state.stop_reason is not None else None,
                "step": state.step,
            }
        ),
        flush=True,
    )
    if state.status is RunStatus.COMPLETED:
        return 0
    return 1 if state.status in (RunStatus.FAILED, RunStatus.CANCELLED) else 2


if __name__ == "__main__":
    raise SystemExit(main())
