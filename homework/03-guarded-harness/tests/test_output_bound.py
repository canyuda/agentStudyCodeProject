"""工具响应的统一输出上限（批改缺陷 4）：policy.sandbox.max_output_chars 对所有工具一体适用。

两层配合：
- 读工具与 run_test 在自己的响应里精确记账，截断时带说明（"输出达到上限" / "truncated": true），到 Gate 手里不需要再动；
- Gate 的统一边界是所有工具共用的最后一道——工具没做好、或结构化拒绝本身太长时，超限就截断并标明。
系统转达给模型的补记（审批后的执行结果、恢复时补记的审批结论）不经过 Gate，同样受这条上限约束。
"""

from __future__ import annotations

import json
import re

import pytest

from guarded_harness.config import Policy
from guarded_harness.fake_model import ScriptedModel, call, text_of
from guarded_harness.harness import GuardedHarness
from guarded_harness.sandbox import CAP_MARK, READ_CAP_NOTE
from guarded_harness.state_store import RunStatus
from guarded_harness.tools import TOOL_CLASSES
from guarded_harness.utils import sha256_text

from .support.helpers import (
    CHECK_COMMAND,
    DONE,
    NOTE_CALL,
    NOTE_PATH,
    READ,
    base_policy,
    inspect_task,
    make_gate,
    make_policy,
    make_task,
    submit,
)

EVERY_TOOL = sorted(TOOL_CLASSES)
LIMIT = 400  # 读工具自己做好截断的场景：一份十几行的文件要分几次读完
SMALL = 800  # run_test：命令输出远超上限
TINY = 100  # 比一条结构化结果的固定字段还小：只剩 Gate 的兜底
RELAY = 150  # 系统补记：工具结果本身放得下，补记的前后缀放不下
BIG_PATH = "src/big.py"
BIG = "".join(f"line {number:03d} " + "x" * 50 + "\n" for number in range(1, 13))  # 12 行，每行 59 个字符：上限 400 时分三次读完
ROW_CHARS = 7 + 59  # 带行号的一行正文：行号与分隔符 7 个字符 + 内容
CLIP_MARK = "输出截断"  # Gate 兜底与命令输出共用的截断说明
HINT = re.compile(r"start_line=(\d+) 继续读取")
NOISY_COMMAND = "python tools/noisy.py"
NOISY = 'import sys\nprint("A" * 4900)\nprint("B" * 3000, file=sys.stderr)\nprint("PASS: done")\n'


def capped(limit: int, **overrides) -> Policy:
    """带上限的策略：另放行一个输出很大的脚本。"""
    commands = [*base_policy()["sandbox"]["commands"], {"name": "noisy", "argv_prefix": ["python", "tools/noisy.py"]}]
    return make_policy(sandbox={"max_output_chars": limit, "commands": commands}, **overrides)


def install_noisy(workspace) -> None:
    (workspace / "tools" / "noisy.py").write_text(NOISY, encoding="utf-8")


def system_notes(harness: GuardedHarness, run_id: str) -> list[str]:
    """最后一个存档的对话记忆里，由系统注入的说明（没有模型轮次号的步骤）。"""
    checkpoint = harness.checkpoints(run_id)[-1]
    return [step["observations"] for step in checkpoint.memory if step["kind"] == "action" and not step["step_number"] and step["observations"]]


def follow(messages) -> tuple[str, dict]:
    """模型照着最近一条观察值末尾的提示接着读（更早的观察值里也有提示，不能拿错）。"""
    hints = HINT.findall(text_of(messages[-1:]))
    assert hints, "上一次读取没有被截断，却还要再读一次"
    return call("read_file", path=BIG_PATH, start_line=int(hints[-1]))


# ---------- 读工具：自己截断并说明，Gate 不需要再动 ----------


def test_a_read_that_reaches_the_limit_is_marked_by_the_tool_and_left_alone_by_the_gate(workspace, tmp_path):
    (workspace / BIG_PATH).write_text(BIG, encoding="utf-8")
    gate, state, _ = make_gate(workspace, tmp_path / "audit.jsonl", policy=capped(LIMIT))

    decision, output = submit(gate, "read_file", {"path": BIG_PATH}, [])

    assert decision.allowed
    assert len(output) <= LIMIT
    assert output.endswith(READ_CAP_NOTE.format(limit=LIMIT, next=5))  # 说清从哪一行接着读
    assert output == gate.specs["read_file"].tool.forward(path=BIG_PATH)  # Gate 原样放行：截断是工具自己做的
    assert state.evidence[-1].summary == f"读取 {BIG_PATH} 第 1-4 行"


def test_reading_a_long_file_through_the_harness_follows_the_hints_within_the_limit(make_harness, workspace):
    """经 Harness 的完整链路：每次读取都不超过上限，照着提示接着读，整份文件不重不漏地读完。"""
    (workspace / BIG_PATH).write_text(BIG, encoding="utf-8")
    model = ScriptedModel([call("read_file", path=BIG_PATH), follow, follow, NOTE_CALL, DONE], id_prefix="reads")
    harness, model = make_harness(model=model, task=inspect_task(workspace), policy=capped(LIMIT))

    state = harness.start()

    assert state.status is RunStatus.COMPLETED
    model.assert_consumed()
    reads = [
        step
        for step in harness.checkpoints(state.run_id)[-1].memory
        if step["kind"] == "action" and step["tool_calls"] and step["tool_calls"][0]["function"]["name"] == "read_file"
    ]
    sizes = [len(step["observations"]) for step in reads]
    assert len(reads) == 3  # 分三次读完
    assert all(size <= LIMIT for size in sizes)  # 没有一次超过上限
    assert all(LIMIT - ROW_CHARS - 2 <= size for size in sizes[:2])  # 前两次都是"再多一行就放不下"：顶到上限，只给续读提示留了位置
    rows = [line.split("| ", 1) for step in reads for line in step["observations"].splitlines()[1:] if not line.startswith("…")]
    assert [int(number) for number, _ in rows] == list(range(1, 13))  # 不重不漏
    assert all(text == f"line {int(number):03d} " + "x" * 50 for number, text in rows)  # 放得下的行都是完整的


# ---------- run_test：序列化之后仍是一条约在上限内的合法 JSON ----------


def test_test_output_is_rendered_as_valid_json_within_the_limit(workspace, tmp_path):
    install_noisy(workspace)
    gate, state, _ = make_gate(workspace, tmp_path / "audit.jsonl", policy=capped(SMALL))

    decision, output = submit(gate, "run_test", {"command": NOISY_COMMAND}, [])

    result = json.loads(output)  # 仍然是一条合法的结构化结果
    assert decision.allowed
    assert len(output) <= SMALL
    assert (result["exit_code"], result["truncated"]) == (0, True)
    assert CLIP_MARK in result["stdout"] and CLIP_MARK in result["stderr"]
    evidence = state.evidence[-1]
    assert (evidence.kind, evidence.passed, evidence.exit_code) == ("test", True, 0)  # 输出被截断不影响退出码与证据


def test_short_test_output_is_returned_untouched(workspace, tmp_path):
    gate, _, _ = make_gate(workspace, tmp_path / "audit.jsonl", policy=capped(SMALL))

    decision, output = submit(gate, "run_test", {"command": CHECK_COMMAND}, [])

    result = json.loads(output)
    assert decision.allowed
    assert result["truncated"] is False
    assert (result["exit_code"], result["stdout"], result["stderr"]) == (1, "FAIL: bug present\n", "")


# ---------- Gate 的统一边界：工具没做好、或拒绝信息本身太长 ----------


def test_a_tool_that_returns_more_than_the_limit_is_clipped_by_the_gate(workspace, tmp_path, monkeypatch):
    gate, state, _ = make_gate(workspace, tmp_path / "audit.jsonl", policy=capped(LIMIT), task=make_task(workspace, allowed_tools=EVERY_TOOL), tools=EVERY_TOOL)
    monkeypatch.setattr(gate.specs["list_dir"].tool, "forward", lambda path=".": "x" * (LIMIT * 3))  # 一个不讲道理的工具：远超上限

    decision, output = submit(gate, "list_dir", {"path": "."}, [])

    assert decision.allowed
    assert len(output) == LIMIT
    assert CLIP_MARK in output
    assert state.actions[-1].result_digest == sha256_text(output)  # 记进状态的是模型实际看到的那一份


@pytest.mark.parametrize(
    ("tool", "arguments", "rule"),
    [
        ("z" * 30_000, {}, "TOOL_NOT_FOUND"),
        ("read_file", {"path": "../" + "d/" * 400 + "secret.txt"}, "PATH_OUT_OF_WORKSPACE"),
    ],
    ids=["未知工具", "工作区之外的路径"],
)
def test_structured_refusals_are_bounded_too(workspace, tmp_path, tool, arguments, rule):
    """拒绝信息里带着模型或参数给的原文：再长也不能原样进上下文。"""
    gate, _, _ = make_gate(workspace, tmp_path / "audit.jsonl", policy=capped(LIMIT), task=make_task(workspace, allowed_tools=EVERY_TOOL), tools=EVERY_TOOL)

    decision, output = submit(gate, tool, arguments, [])

    assert decision.rule == rule
    assert len(output) <= LIMIT
    assert CLIP_MARK in output
    assert '"status":"REJECTED"' in output  # 保留头尾：结论还在，模型看得出这次调用被拒绝了


def test_under_a_tiny_limit_every_tool_response_fits_and_says_it_was_cut(workspace, tmp_path):
    """上限小到比一条结构化结果的固定字段还小：五个工具的响应仍然都不超过上限，并且都带着截断说明。"""
    pack = workspace / "pack"
    pack.mkdir()
    for index in range(30):
        (pack / f"module_{index:02d}_with_a_long_name.py").write_text("def f():\n    return 'NEEDLE here'\n", encoding="utf-8")
    (workspace / "src" / "big.py").write_text(BIG, encoding="utf-8")
    install_noisy(workspace)
    gate, _, _ = make_gate(workspace, tmp_path / "audit.jsonl", policy=capped(TINY), task=make_task(workspace, allowed_tools=EVERY_TOOL), tools=EVERY_TOOL)
    cases = [
        ("list_dir", {"path": "pack"}),
        ("read_file", {"path": "src/big.py"}),
        ("search_code", {"query": "NEEDLE"}),
        ("write_file", {"path": "artifacts/out.md", "content": "# hi\n"}),
        ("run_test", {"command": NOISY_COMMAND}),
    ]

    for index, (name, arguments) in enumerate(cases):
        decision, output = submit(gate, name, arguments, [], tool_call_id=f"tiny-{index}")

        assert decision.allowed, (name, decision.rule)
        assert len(output) <= TINY, (name, len(output))
        assert CAP_MARK in output or CLIP_MARK in output, (name, output)


# ---------- 系统补记：不经过 Gate，同样受上限约束 ----------


def approval_policy():
    return make_policy(sandbox={"max_output_chars": RELAY}, risk={"write": {"mode": "required", "auto_paths": []}})


def test_the_note_relaying_an_executed_approval_is_bounded(make_harness, workspace, data_dir):
    harness, _ = make_harness([READ, NOTE_CALL], task=inspect_task(workspace), policy=approval_policy())
    waiting = harness.start()
    assert waiting.status is RunStatus.WAITING_APPROVAL
    harness.approve(waiting.run_id, waiting.pending_approvals[0].approval_id, by="reviewer")
    second = ScriptedModel([DONE], id_prefix="resume")
    task = inspect_task(workspace)

    state = GuardedHarness(task=task, policy=approval_policy(), data_dir=data_dir, model=second).resume(waiting.run_id)

    assert state.status is RunStatus.COMPLETED
    (note,) = system_notes(harness, state.run_id)
    assert note.startswith("【系统】审批人 reviewer 批准后，该动作已由系统执行了一次。结果：")
    assert len(note) <= RELAY  # 写入结果本身放得下，加上前后的说明就超了：补记被截到上限之内
    assert CLIP_MARK in note


def test_a_long_rejection_note_is_bounded_before_it_reaches_the_model(make_harness, workspace, data_dir):
    """审批人写的备注会原样转达给模型：再长也不能不加说明地进入上下文。"""
    harness, _ = make_harness([READ, NOTE_CALL], task=inspect_task(workspace), policy=approval_policy())
    waiting = harness.start()
    harness.reject(waiting.run_id, waiting.pending_approvals[0].approval_id, by="reviewer", note="这份笔记太笼统，请写明调用的输入输出。" * 40)
    second = ScriptedModel([call("write_file", path=NOTE_PATH, content="# notes\n\nsecond attempt\n"), DONE], id_prefix="resume")

    state = GuardedHarness(task=inspect_task(workspace), policy=approval_policy(), data_dir=data_dir, model=second).resume(waiting.run_id)

    assert state.status is RunStatus.WAITING_APPROVAL  # 模型换了一份内容重新申请：又要审批
    (note,) = system_notes(harness, state.run_id)
    assert note.startswith("【系统】审批人 reviewer 拒绝了这个动作，它从未被执行。 审批人备注：")
    assert len(note) <= RELAY
    assert CLIP_MARK in note
