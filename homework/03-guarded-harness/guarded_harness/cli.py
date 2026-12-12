"""命令行入口：运行、恢复、审批、暂停、取消、人工核对与审计查询。

依赖与命令（README 不重复这些内容，以这里为准）：
    python -m pip install -r requirements.txt       # 运行：smolagents / pydantic / pyyaml / python-dotenv
    python -m pip install -r requirements-dev.txt   # 测试与真实模型：另加 pytest / openai
    python -m pytest -q                             # 全部测试，不依赖真实模型

在 03-guarded-harness 目录下执行。真实模型用 GUARDED_HARNESS_MODEL=deepseek 启用：API key 只从环境变量
DEEPSEEK_API_KEY 或 .env 读取，接口地址与模型名默认取 config/model.yaml（见 .env.example）：
    GUARDED_HARNESS_MODEL=deepseek python -m guarded_harness run fix_session_expiry
    python -m guarded_harness resume <run_id>
    python -m guarded_harness approvals <run_id> [--full]        # --full：不截断，显示将要写入的完整内容
    python -m guarded_harness approve <run_id> <approval_id> --by 名字 [--note 文本]
    python -m guarded_harness reject <run_id> <approval_id> --by 名字 [--note 文本]
    python -m guarded_harness pause <run_id> [--by 名字] [--reason 文本]
    python -m guarded_harness cancel <run_id> [--by 名字] [--reason 文本]
    python -m guarded_harness status <run_id>
    python -m guarded_harness review <run_id>
    python -m guarded_harness resolve <run_id> <action_id> (--applied | --not-applied) --by 名字 [--note 文本]
    python -m guarded_harness accept-workspace <run_id> --by 名字 [--note 文本]
    python -m guarded_harness budget <run_id> --by 名字 [--max-steps N] [--max-tool-calls N] [--max-tokens N]
    python -m guarded_harness trace <run_id> [--tool-call ID] [--verify] [--json]
    python -m guarded_harness checkpoints <run_id> [--json]
    python -m guarded_harness list
通用选项（放在子命令之前）：--data-dir DIR  --policy FILE  --tasks FILE  --verbose

不花 token 的离线演练：用 JSON 剧本代替真实模型，命令、审批、恢复、取消的流程完全一样。
剧本是一个数组，每一项是一轮模型输出：{"tool": 名字, "arguments": {...}}、{"tools": [同一轮的多个调用]}、
{"text": "不带工具调用的回复"} 或 {"final": "最终答复"}（示例见 examples/scripts/）。演练直接在样例工作区
examples/login_demo 上进行，会真实改动它（写 artifacts/、修 src/）；结束后用 git checkout 并删掉 artifacts/ 复原：
    GUARDED_HARNESS_MODEL=fake GUARDED_HARNESS_SCRIPT=examples/scripts/understand_login.start.json \
        python -m guarded_harness run understand_login        # 读取三个模块 → 申请写说明文档 → 停在等待审批
    python -m guarded_harness approvals <run_id>
    python -m guarded_harness approve <run_id> apr-1 --by 名字
    GUARDED_HARNESS_MODEL=fake GUARDED_HARNESS_SCRIPT=examples/scripts/understand_login.resume.json \
        python -m guarded_harness resume <run_id>             # 执行已批准的写入 → 最终答复通过完成检查
    GUARDED_HARNESS_MODEL=fake GUARDED_HARNESS_SCRIPT=examples/scripts/fix_session_expiry.start.json \
        python -m guarded_harness run fix_session_expiry      # 测试修复任务的剧本分 start / resume-1 / resume-2 三段

交付记录不手写：records/ 里的测试结果、Checkpoint 恢复记录、代码理解任务的离线演练、真实模型运行记录与审计，都由脚本从真实的
运行数据导出并脱敏，导出时在 Harness 之外独立复核：
    python scripts/make_records.py                                  # 测试结果 + 四段离线恢复演练 + 代码理解任务的离线演练（每一步都是独立进程，不花 token）
    python scripts/make_records.py --real-run <data_dir> <run_id> [--record 名字]   # 另加一次真实模型运行的记录、审计日志副本与最终状态

退出码：0=任务完成；2=停在需要人工处理的状态（待审批 / 已暂停 / 等待核对）；1=失败或取消；64=用法或状态错误；130=硬中断。
运行中按一次 Ctrl-C：在下一个安全边界暂停（可恢复，正在执行的命令会跑到结束或超时）；
再按一次（或收到 SIGTERM）：硬中断，正在执行的进程组被终止，本次运行按"已取消"结束。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import signal
import sys
from collections.abc import Iterator
from pathlib import Path

from smolagents.monitoring import LogLevel
from smolagents.utils import AgentError

from . import __version__
from .audit import AuditEvent
from .config import ConfigError, TaskSpec, load_model_settings, load_policy, load_tasks
from .harness import ApprovalNotPending, BudgetExhausted, GuardedHarness, ReviewRequired, RunTerminal
from .model_factory import build_model
from .sandbox import Sandbox
from .state_store import ActionRecord, Approval, ApprovalStatus, IllegalTransition, RunLocked, RunNotFound, RunState, RunStatus, StateStore, exhausted_budgets

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_STOPPED = 2
EXIT_USAGE = 64
EXIT_INTERRUPTED = 130

DEFAULT_DATA_DIR = Path("data")
DETAIL_LIMIT = 400  # 终端上一行审计详情的长度上限
APPROVAL_PREVIEW_LINES = 40  # 终端上默认显示的预览行数；完整内容用 approvals --full

STATUS_TEXT = {
    RunStatus.CREATED: "已创建",
    RunStatus.RUNNING: "运行中",
    RunStatus.WAITING_APPROVAL: "等待人工审批",
    RunStatus.WAITING_REVIEW: "等待人工核对",
    RunStatus.SUSPENDED: "已暂停（可恢复）",
    RunStatus.COMPLETED: "已完成",
    RunStatus.FAILED: "已失败",
    RunStatus.CANCELLED: "已取消",
}

NEXT_ACTION = {
    RunStatus.WAITING_APPROVAL: "先 approvals <run_id> 查看变更预览，再 approve 或 reject <run_id> <approval_id> --by 名字，最后 resume <run_id>",
    RunStatus.WAITING_REVIEW: "先 review <run_id> 查看待核对项并逐项处理，再 resume <run_id>",
    RunStatus.SUSPENDED: "resume <run_id> 继续运行",
}

EVIDENCE_KINDS = {"read": "读取", "write": "写入", "test": "测试"}
UNRESOLVED_STATES = ("started", "unknown")


# ---------- 终端输出 ----------


def action_stage(state: RunState, record: ActionRecord) -> str:
    """动作记录的展示分类。等待审批的申请要看它那张审批单后来怎么样了，不能一律显示成"待审批"。"""
    if record.state != "pending_approval":
        return record.state
    approval = next((item for item in state.approvals if item.approval_id == record.approval_id), None)
    if approval is not None and approval.status is ApprovalStatus.APPROVED:
        return "approved_waiting"
    if approval is not None and approval.status is not ApprovalStatus.PENDING:
        return "request_closed"
    return "pending_approval"


def print_state(state: RunState) -> None:
    budget = state.budget
    reason = f"（停止原因: {state.stop_reason.value}）" if state.stop_reason is not None else ""
    print(f"run: {state.run_id}   任务: {state.task.name}")
    print(f"状态: {STATUS_TEXT[state.status]}{reason}")
    print(f"预算: 步数 {state.step}/{budget.max_steps}，工具调用 {budget.used_tool_calls}/{budget.max_tool_calls}，token {budget.used_tokens}/{budget.max_tokens}")

    stages = [action_stage(state, item) for item in state.actions]
    unresolved = sum(1 for stage in stages if stage in UNRESOLVED_STATES)
    labels = (("succeeded", "成功"), ("failed", "失败"), ("rejected", "被拒绝"), ("pending_approval", "待审批"), ("approved_waiting", "已批准待执行"), ("request_closed", "审批已结束的申请"))
    detail = "，".join(f"{label} {stages.count(name)}" for name, label in labels if stages.count(name))
    print(f"动作: 共 {len(state.actions)} 条（{detail}，结果不明 {unresolved}）")

    valid = [item for item in state.evidence if item.valid]
    kinds = "，".join(f"{label} {sum(1 for item in valid if item.kind == kind)}" for kind, label in EVIDENCE_KINDS.items())
    print(f"证据: 有效 {len(valid)} 条（{kinds or '无'}），失效 {len(state.evidence) - len(valid)} 条")

    if state.plan.steps:
        print("计划:")
        for step in state.plan.steps:
            print(f"  [{'x' if step.status.value == 'completed' else ' '}] {step.id}: {step.objective}")

    if state.pending_approvals:
        print("待审批:")
        for approval in state.pending_approvals:
            print_approval(approval, indent="  ")
    if state.final_answer is not None:
        print("最终答复:")
        for line in state.final_answer.splitlines()[:20]:
            print(f"  {line}")


def print_approval(approval: Approval, indent: str = "", *, full: str | None = None) -> None:
    head, *rest = (approval.summary if full is None else full).splitlines()
    print(f"{indent}{approval.approval_id}  {head}")
    if full is not None:  # approvals --full：现场重新生成的完整预览，一行不少
        for line in rest:
            print(f"{indent}  {line}")
        return
    for line in rest[:APPROVAL_PREVIEW_LINES]:
        print(f"{indent}  {line}")
    if len(rest) > APPROVAL_PREVIEW_LINES or "…[截断，原长" in approval.summary:
        print(f"{indent}  …（预览不完整。查看将要写入的完整内容：approvals <run_id> --full）")


def full_preview(approval: Approval, state: RunState, policy_path: str | None) -> str:
    """审批单里存的预览是截断过的；完整的一份对照当前工作区现场重新生成——审批的就是现在真正会被写入的内容。"""
    if approval.tool_name != "write_file":
        return f"{approval.tool_name}\n" + json.dumps(approval.arguments, ensure_ascii=False, indent=2)
    sandbox = Sandbox(Path(state.workspace.root), load_policy(policy_path).sandbox, writable=state.task.writable_paths)
    return f"write_file {approval.arguments['path']}\n" + sandbox.write_preview(approval.arguments["path"], approval.arguments["content"], limit=None)


def print_trace(events: list[AuditEvent]) -> None:
    if not events:
        print("（没有相关审计记录）")
    for event in events:
        details = json.dumps(event.details, ensure_ascii=False)
        if len(details) > DETAIL_LIMIT:
            details = details[:DETAIL_LIMIT] + "…"
        columns = [str(event.seq), event.ts, event.event, event.actor, event.decision, event.rule or "-", event.tool_call_id or "-", event.tool_name or "-"]
        print("\t".join(columns) + "\t" + details)


def exit_code(state: RunState) -> int:
    if state.status is RunStatus.COMPLETED:
        return EXIT_OK
    if state.status in (RunStatus.FAILED, RunStatus.CANCELLED):
        return EXIT_FAILED
    return EXIT_STOPPED


def next_action(state: RunState) -> str | None:
    """根据当前状态给出下一步该做什么。"""
    if state.status is RunStatus.WAITING_APPROVAL:
        if any(item.status is ApprovalStatus.APPROVED for item in state.approvals):
            return "已批准的动作由系统在 resume 时各执行一次：resume <run_id>"
        return NEXT_ACTION[RunStatus.WAITING_APPROVAL]
    if state.status is RunStatus.SUSPENDED and exhausted_budgets(state):
        return "预算已用完：先用 budget <run_id> 上调，再 resume <run_id>"
    return NEXT_ACTION.get(state.status)


def _report(state: RunState) -> int:
    print_state(state)
    hint = next_action(state)
    if hint is not None:
        print(f"下一步: {hint}")
    return exit_code(state)


# ---------- Ctrl-C：分两级处理 ----------


@contextlib.contextmanager
def graceful_sigint(harness: GuardedHarness) -> Iterator[None]:
    """第一次 Ctrl-C：请求在下一个安全边界暂停（先落盘、先存档，再停）；再按一次：恢复默认行为，硬中断。

    SIGTERM（kill / 服务管理器停止）按硬中断处理：正在执行的进程组会被终止，运行按"已取消"落盘，而不是留下一地残局。
    """
    original = signal.getsignal(signal.SIGINT)
    original_term = signal.getsignal(signal.SIGTERM)
    pressed = 0

    def on_sigint(signum: int, frame: object) -> None:
        nonlocal pressed
        pressed += 1
        if pressed == 1 and harness.interrupt_active():
            print("\n已请求在安全边界暂停… 再按一次 Ctrl-C 立即硬中断", file=sys.stderr, flush=True)
            return
        raise KeyboardInterrupt

    def on_sigterm(signum: int, frame: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, on_sigint)
    signal.signal(signal.SIGTERM, on_sigterm)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, original)
        signal.signal(signal.SIGTERM, original_term)


# ---------- 装配 ----------


def _harness(args: argparse.Namespace, task: TaskSpec, *, with_model: bool) -> GuardedHarness:
    policy = load_policy(args.policy)
    level = LogLevel.INFO if args.verbose else LogLevel.OFF
    # 模型只在驱动时需要：审批、取消、查询这些人工介入入口不构造模型，也就不要求配置 key
    model = build_model(load_model_settings()) if with_model else None
    return GuardedHarness(task=task, policy=policy, data_dir=args.data_dir, model=model, verbosity_level=level)


def _harness_for_run(args: argparse.Namespace, *, with_model: bool = False) -> GuardedHarness:
    task = StateStore(args.data_dir).load(args.run_id).task
    return _harness(args, task, with_model=with_model)


# ---------- 子命令 ----------


def cmd_run(args: argparse.Namespace) -> int:
    tasks = load_tasks(args.tasks)
    if args.task not in tasks:
        raise ConfigError(f"任务不存在: {args.task}（可用任务: {', '.join(sorted(tasks))}）")
    harness = _harness(args, tasks[args.task], with_model=True)
    with graceful_sigint(harness):
        state = harness.start(args.instruction, pause_after_steps=args.pause_after)
    return _report(state)


def cmd_resume(args: argparse.Namespace) -> int:
    harness = _harness_for_run(args, with_model=True)
    with graceful_sigint(harness):
        state = harness.resume(args.run_id, pause_after_steps=args.pause_after)
    return _report(state)


def cmd_approve(args: argparse.Namespace) -> int:
    harness = _harness_for_run(args)
    approval = harness.approve(args.run_id, args.approval_id, by=args.by, note=args.note)
    print(f"已批准 {approval.approval_id}：{approval.summary.splitlines()[0]}（由系统在 resume 时执行一次）")
    return _report(harness.status(args.run_id))


def cmd_reject(args: argparse.Namespace) -> int:
    harness = _harness_for_run(args)
    approval = harness.reject(args.run_id, args.approval_id, by=args.by, note=args.note)
    print(f"已拒绝 {approval.approval_id}：{approval.summary.splitlines()[0]}")
    return _report(harness.status(args.run_id))


def cmd_pause(args: argparse.Namespace) -> int:
    harness = _harness_for_run(args)
    state = harness.pause(args.run_id, by=args.by, reason=args.reason)
    if state.status is RunStatus.RUNNING:
        print("已发出暂停信号：运行会在下一个安全边界暂停（先落盘、先存档，再停）。")
    return _report(state)


def cmd_cancel(args: argparse.Namespace) -> int:
    harness = _harness_for_run(args)
    state = harness.cancel(args.run_id, by=args.by, reason=args.reason)
    if state.status is RunStatus.RUNNING:
        print("已发出取消信号：正在执行的命令会被真实终止，运行会在下一个安全边界停止。")
    return _report(state)


def driver_alive(store: StateStore, run_id: str) -> bool:
    """有没有进程正在驱动这个 run：运行锁拿不到，就是有。"""
    try:
        with store.lock(run_id):
            return False
    except RunLocked:
        return True


def cmd_status(args: argparse.Namespace) -> int:
    store = StateStore(args.data_dir)
    state = store.load(args.run_id)
    if state.status is RunStatus.RUNNING and not driver_alive(store, args.run_id):
        # 状态文件是驱动进程写的：进程被杀掉就来不及改，「运行中」只是它最后一次落下的话
        print("注意：状态是「运行中」，但当前没有进程在驱动这个 run——上一次驱动没有正常收尾。执行 resume 会先核对现场，不会直接继续。")
    return _report(state)


def cmd_approvals(args: argparse.Namespace) -> int:
    state = StateStore(args.data_dir).load(args.run_id)
    if not state.pending_approvals:
        print(f"run {args.run_id} 没有待审批的动作（状态: {STATUS_TEXT[state.status]}）")
        return EXIT_OK
    for approval in state.pending_approvals:
        print_approval(approval, full=full_preview(approval, state, args.policy) if args.full else None)
        print()
    print("处理后执行: approve 或 reject <run_id> <approval_id> --by 名字")
    return EXIT_OK


def cmd_review(args: argparse.Namespace) -> int:
    state = StateStore(args.data_dir).load(args.run_id)
    print_state(state)
    if state.status is not RunStatus.WAITING_REVIEW:
        print("这个 run 不在等待人工核对的状态。")
        return exit_code(state)
    print()
    print("待核对项:")
    unresolved = [item for item in state.actions if item.state in UNRESOLVED_STATES]
    for record in unresolved:
        arguments = json.dumps(record.arguments, ensure_ascii=False)
        if len(arguments) > DETAIL_LIMIT:
            arguments = arguments[:DETAIL_LIMIT] + "…"
        print(f"- {record.action_id}  {record.tool_name}  {arguments}")
        print(f"    开始于 {record.started_at or '-'}；没有结果记录——请对照工作区确认它到底有没有发生")
        print(f"    确认后执行: resolve {args.run_id} {record.action_id} --applied 或 --not-applied --by 名字")
    stale = [item for item in state.evidence if not item.valid]
    invalidated = [item for item in state.approvals if item.status.value == "invalidated"]
    if stale or invalidated:
        print(f"- 已失效的旧证据 {len(stale)} 条、旧审批 {len(invalidated)} 张（现场已变化，需要重新产生）")
        if not unresolved:
            print(f"    确认接受当前现场后执行: accept-workspace {args.run_id} --by 名字")
    print(f"全部处理完之后执行: resume {args.run_id}")
    return EXIT_STOPPED


def cmd_resolve(args: argparse.Namespace) -> int:
    harness = _harness_for_run(args)
    state = harness.resolve_unknown(args.run_id, args.action_id, applied=args.applied, by=args.by, note=args.note)
    print(f"已记录核对结论：{args.action_id} {'已实际发生' if args.applied else '没有发生'}")
    return _report(state)


def cmd_accept_workspace(args: argparse.Namespace) -> int:
    harness = _harness_for_run(args)
    return _report(harness.accept_workspace(args.run_id, by=args.by, note=args.note))


def cmd_budget(args: argparse.Namespace) -> int:
    harness = _harness_for_run(args)
    return _report(
        harness.adjust_budget(
            args.run_id,
            by=args.by,
            max_steps=args.max_steps,
            max_tool_calls=args.max_tool_calls,
            max_tokens=args.max_tokens,
        )
    )


def cmd_trace(args: argparse.Namespace) -> int:
    harness = _harness_for_run(args)
    if args.verify:
        # 校验持有 run 锁：写入了半行就被杀掉的日志尾部，只能在没有人写入的时候修复
        with harness.store.lock(args.run_id):
            broken = harness.verify_audit(args.run_id)
        print("审计哈希链完整。" if not broken else f"审计哈希链断链或被改写，seq: {broken}")
        if broken:
            return EXIT_FAILED
    events = harness.trace(args.run_id, args.tool_call)
    if args.json:
        print(json.dumps([event.model_dump(mode="json") for event in events], ensure_ascii=False, indent=1))
    else:
        print_trace(events)
    return EXIT_OK


def cmd_checkpoints(args: argparse.Namespace) -> int:
    checkpoints = _harness_for_run(args).checkpoints(args.run_id)
    if not checkpoints:
        print("这个 run 还没有存档。")
        return EXIT_OK
    if args.json:
        print(json.dumps([item.model_dump(mode="json") for item in checkpoints], ensure_ascii=False, indent=1))
        return EXIT_OK
    for item in checkpoints:
        status = item.state.get("status")
        print(f"#{item.seq}  {item.created_at}  原因: {item.reason}  已完成步数: {item.step}  状态: {status}")
    return EXIT_OK


def cmd_list(args: argparse.Namespace) -> int:
    runs = StateStore(args.data_dir).list_runs()
    if not runs:
        print("还没有 run。用 run <task> 发起一次运行。")
        return EXIT_OK
    for state in sorted(runs, key=lambda item: item.created_at):
        reason = f"  停止原因: {state.stop_reason.value}" if state.stop_reason is not None else ""
        print(f"{state.run_id}  {state.created_at}  {state.task.name}  {STATUS_TEXT[state.status]}{reason}  步数 {state.step}")
    return EXIT_OK


# ---------- 参数解析 ----------


def _signed(parser: argparse.ArgumentParser, *, required: bool = True) -> None:
    parser.add_argument("--by", required=required, default=None if required else "user", help="署名：谁做的决定，写进审计")
    parser.add_argument("--note", default="", help="备注，写进状态与审计")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="guarded_harness", description="Guarded Coding Harness：可恢复、可审计的代码仓库 Agent")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR), help="run 状态、审计与存档的根目录（默认 ./data）")
    parser.add_argument("--policy", default=None, help="策略文件路径（默认 config/policy.yaml）")
    parser.add_argument("--tasks", default=None, help="任务文件路径（默认 config/tasks.yaml）")
    parser.add_argument("--verbose", action="store_true", help="在终端显示模型的每一步输出")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="发起一次新的运行")
    run.add_argument("task", help="任务名（tasks.yaml 的顶层键）")
    run.add_argument("--instruction", default="", help="补充说明，随任务说明一起下发给模型")
    run.add_argument("--pause-after", type=int, default=None, metavar="N", help="完成 N 步后在安全边界暂停")

    resume = sub.add_parser("resume", help="从最近的安全存档恢复")
    resume.add_argument("run_id")
    resume.add_argument("--pause-after", type=int, default=None, metavar="N", help="再完成 N 步后在安全边界暂停")

    for name, help_text in (("approve", "批准一个待审批动作"), ("reject", "拒绝一个待审批动作")):
        decided = sub.add_parser(name, help=help_text)
        decided.add_argument("run_id")
        decided.add_argument("approval_id")
        _signed(decided)

    for name, help_text in (("pause", "在下一个安全边界暂停（可恢复）"), ("cancel", "取消运行")):
        signalled = sub.add_parser(name, help=help_text)
        signalled.add_argument("run_id")
        _signed(signalled, required=False)
        signalled.add_argument("--reason", default="", help="原因，写进状态迁移记录与审计")

    for name, help_text in (
        ("status", "查看完整业务状态"),
        ("approvals", "列出待审批动作及变更预览"),
        ("review", "列出等待人工核对的事项"),
    ):
        viewed = sub.add_parser(name, help=help_text)
        viewed.add_argument("run_id")
        if name == "approvals":
            viewed.add_argument("--full", action="store_true", help="显示将要写入的完整内容（默认只显示前几十行，过长会截断）")

    resolve = sub.add_parser("resolve", help="人工核对一个结果不明的动作：它到底发生了没有")
    resolve.add_argument("run_id")
    resolve.add_argument("action_id")
    outcome = resolve.add_mutually_exclusive_group(required=True)
    outcome.add_argument("--applied", dest="applied", action="store_true", help="确认动作已实际发生")
    outcome.add_argument("--not-applied", dest="applied", action="store_false", help="确认动作没有发生")
    _signed(resolve)

    accept = sub.add_parser("accept-workspace", help="人工核对后接受当前现场（旧证据与旧审批作废）")
    accept.add_argument("run_id")
    _signed(accept)

    budget = sub.add_parser("budget", help="上调预算（只能上调）")
    budget.add_argument("run_id")
    _signed(budget, required=False)
    budget.add_argument("--max-steps", type=int, default=None, metavar="N")
    budget.add_argument("--max-tool-calls", type=int, default=None, metavar="N")
    budget.add_argument("--max-tokens", type=int, default=None, metavar="N")

    trace = sub.add_parser("trace", help="还原决策链：按 run、可进一步按 tool_call_id")
    trace.add_argument("run_id")
    trace.add_argument("--tool-call", default=None, metavar="ID", help="只看这个 tool_call_id 的事件")
    trace.add_argument("--verify", action="store_true", help="先校验审计哈希链")
    trace.add_argument("--json", action="store_true", help="输出 JSON")

    checkpoints = sub.add_parser("checkpoints", help="列出全部存档")
    checkpoints.add_argument("run_id")
    checkpoints.add_argument("--json", action="store_true", help="输出 JSON（含完整状态与对话记忆）")

    sub.add_parser("list", help="列出全部 run")
    return parser


HANDLERS = {
    "run": cmd_run,
    "resume": cmd_resume,
    "approve": cmd_approve,
    "reject": cmd_reject,
    "pause": cmd_pause,
    "cancel": cmd_cancel,
    "status": cmd_status,
    "approvals": cmd_approvals,
    "review": cmd_review,
    "resolve": cmd_resolve,
    "accept-workspace": cmd_accept_workspace,
    "budget": cmd_budget,
    "trace": cmd_trace,
    "checkpoints": cmd_checkpoints,
    "list": cmd_list,
}

# 这些异常说明"用法不对"或"run 当前状态不允许这个操作"：原因已经写在异常里，run 状态没有被破坏
EXPECTED_ERRORS = (
    ConfigError,
    RunNotFound,
    RunLocked,
    IllegalTransition,
    ApprovalNotPending,
    BudgetExhausted,
    ReviewRequired,
    RunTerminal,
    ValueError,
)


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return HANDLERS[args.command](args)
    except AgentError as exc:  # 模型调用失败：run 已按 model_error 落盘，这里只转述
        print(f"模型调用失败，run 已按失败结束并保留存档: {exc}", file=sys.stderr)
        return EXIT_FAILED
    except EXPECTED_ERRORS as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:
        print("\n已硬中断：运行按「已取消」结束。", file=sys.stderr)
        return EXIT_INTERRUPTED
