"""生成交付记录（records/）：pytest 结果、Checkpoint 恢复记录、真实模型的完整运行记录与审计记录。

用法（在 03-guarded-harness 目录下，依赖与测试相同）：
    python scripts/make_records.py                                  # pytest 结果 + Checkpoint 恢复记录
    python scripts/make_records.py --real-run <data_dir> <run_id>   # 另加一次真实模型 run 的运行记录、审计记录、最终状态

恢复记录不花 token：用 JSON 剧本代替模型（examples/scripts 那种），但进程、崩溃、信号、恢复都是真实发生的——
每一步都是独立启动的命令行进程，靠磁盘上的状态衔接。真实模型那次运行需要先用命令行跑出一个 run，
再把它的数据目录和 run_id 交给本脚本导出。

导出的记录一律脱敏：工作区、项目目录、临时目录、HOME、解释器的本机路径替换成占位符，导出后逐文件校验，
发现残留的本机路径或疑似密钥的字符串就直接报错，不生成带问题的记录。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from guarded_harness.audit import AuditLog  # noqa: E402
from guarded_harness.config import Policy  # noqa: E402
from guarded_harness.state_store import StateStore  # noqa: E402
from tests.support.helpers import (  # noqa: E402
    APP_FIXED,
    APP_PATH,
    CHECK_COMMAND,
    REPORT,
    REPORT_PATH,
    base_policy,
    make_task,
    scenario,
    write_workspace,
)

RECORDS = ROOT / "records"
OPERATOR = "homework-reviewer"  # 演练里的审批人署名：占位身份，不是真实姓名
CLI_TIMEOUT_S = 300
OBSERVATION_LIMIT = 700
ARGUMENT_LIMIT = 1500
DELIVERABLE_LIMIT = 6000
# 不必逐条列出的审计事件：每一步的常规放行与存档（完整日志见同目录的 audit.jsonl）
ROUTINE_EVENTS = ("sandbox_check", "execution_started", "checkpoint_saved", "evidence_recorded")


# ---------- 脱敏 ----------


class Scrubber:
    """把本机路径替换成占位符。check() 用来在导出后校验：仍有残留就报错。"""

    def __init__(self, *roots: tuple[Path, str]) -> None:
        pairs = {
            str(Path.home()): "<home>",
            str(ROOT): "<project>",
            sys.executable: "python",
            "/private/var/folders": "<tmp>",
            "/var/folders": "<tmp>",
            tempfile.gettempdir(): "<tmp>",
        }
        for root, name in roots:
            pairs[str(root)] = name
            pairs[str(root.resolve())] = name  # macOS 上 /tmp 是 /private/tmp 的软链接：任务里写的与解析后的都要替换
        self.pairs = sorted(pairs.items(), key=lambda item: -len(item[0]))

    def __call__(self, text: str) -> str:
        for old, new in self.pairs:
            text = text.replace(old, new)
        return text

    def check(self, text: str, source: str) -> None:
        leftovers = re.findall(r"/Users/[^\s\"'\\]*", text) + re.findall(r"sk-[A-Za-z0-9]{16,}", text)
        if leftovers:
            raise RuntimeError(f"{source} 脱敏后仍有本机路径或疑似密钥的字符串: {leftovers[:3]}")


def write_record(path: Path, text: str, scrub: Scrubber) -> None:
    cleaned = scrub(text)
    scrub.check(cleaned, str(path.relative_to(ROOT)))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(cleaned, encoding="utf-8")
    print(f"已生成 {path.relative_to(ROOT)}（{len(cleaned)} 字符）")


# ---------- 运行外部进程 ----------


def cli(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """独立进程里执行命令行入口。"""
    return subprocess.run([sys.executable, "-m", "guarded_harness", *args], cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT), **env}, capture_output=True, text=True, timeout=CLI_TIMEOUT_S)


def driver(spec: dict, path: Path) -> subprocess.CompletedProcess[str]:
    """独立进程里运行测试驱动脚本（tests/support/driver.py）：用来制造真实的进程崩溃。"""
    path.write_text(json.dumps(spec), encoding="utf-8")
    return subprocess.run([sys.executable, str(ROOT / "tests" / "support" / "driver.py"), str(path)], cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True, timeout=120)


class Drill:
    """一次命令行演练：独立的工作区与数据目录，JSON 剧本代替模型，每一步的输出都记进清单。"""

    def __init__(self, base: Path, name: str, *, policy: dict | None = None) -> None:
        self.policy = policy or base_policy()
        self.dir = base / name
        self.dir.mkdir(parents=True)
        self.workspace = write_workspace(self.dir / "ws")
        self.data_dir = self.dir / "data"
        self.empty_env = self.dir / "empty.env"  # 不读取任何 .env：离线演练不需要模型配置
        self.empty_env.write_text("", encoding="utf-8")
        self.steps: list[tuple[str, subprocess.CompletedProcess[str]]] = []
        self.notes: list[tuple[str, str]] = []

    def script(self, name: str, items: list[dict]) -> str:
        path = self.dir / f"{name}.json"
        path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        return str(path)

    def config(self) -> tuple[str, str]:
        policy_path, tasks_path = self.dir / "policy.yaml", self.dir / "tasks.yaml"
        policy_path.write_text(yaml.safe_dump({"policy": Policy.model_validate(self.policy).model_dump(mode="json")}, allow_unicode=True), encoding="utf-8")
        task = make_task(self.workspace).model_dump(mode="json")
        tasks_path.write_text(yaml.safe_dump({task["name"]: task}, allow_unicode=True), encoding="utf-8")
        return str(policy_path), str(tasks_path)

    def run(self, title: str, *args: str, script: str | None = None) -> subprocess.CompletedProcess[str]:
        env = {"GUARDED_HARNESS_ENV_FILE": str(self.empty_env)}
        if script is not None:
            env.update({"GUARDED_HARNESS_MODEL": "fake", "GUARDED_HARNESS_SCRIPT": script})
        policy_path, tasks_path = self.config()
        done = cli("--data-dir", str(self.data_dir), "--policy", policy_path, "--tasks", tasks_path, *args, env=env)
        self.steps.append((title, done))
        return done

    def state(self) -> dict:
        return json.loads((self.data_dir / "runs" / the_only_run(self) / "state.json").read_text(encoding="utf-8"))

    def note(self, text: str, when: str = "") -> None:
        """给某一步补一句说明。when 是步骤标题里的关键词；不给就挂在最后一步上。"""
        index = next((number for number, (title, _) in enumerate(self.steps, start=1) if when and when in title), len(self.steps))
        self.notes.append((index, text))

    def render(self) -> str:
        parts = []
        for index, (title, done) in enumerate(self.steps, start=1):
            output = (done.stdout + done.stderr).strip() or "（这个进程没有输出）"
            parts.append(f"**步骤 {index}：{title}**（退出码 {done.returncode}）\n\n```text\n{output}\n```")
            remarks = [text for at, text in self.notes if at == index]
            if remarks:
                parts.append("\n>\n".join(f"> {text}" for text in remarks))
        return "\n\n".join(parts)


def tool(name: str, **arguments) -> dict:
    return {"tool": name, "arguments": arguments}


def the_only_run(drill: Drill) -> str:
    """数据目录里只有一个 run：返回它的 run_id。"""
    (run_dir,) = (drill.data_dir / "runs").iterdir()
    return run_dir.name


# ---------- 三段恢复演练 ----------


def drill_paused_then_resumed_in_new_processes(base: Path) -> str:
    """正常中断（--pause-after）之后，换进程从存档恢复；中间照常经过人工审批。"""
    drill = Drill(base, "paused")
    drill.run("第一个进程：跑完第 1 步就在安全边界暂停", "run", "fix_add", "--pause-after", "1", script=drill.script("start", [tool("run_test", command=CHECK_COMMAND)]))
    run_id = the_only_run(drill)
    assert (drill.state()["status"], drill.state()["step"]) == ("paused", 1), drill.state()

    waiting = drill.run("第二个进程：恢复；模型提出修复，停下等审批", "resume", run_id, script=drill.script("propose", [tool("write_file", path=APP_PATH, content=APP_FIXED)]))
    assert drill.state()["status"] == "waiting_approval", waiting.stdout
    drill.run("人工审批（另一个进程，不需要模型）", "approve", run_id, "apr-1", "--by", OPERATOR, "--note", "diff 正确")

    done = drill.run("第三个进程：恢复；系统执行已批准的修复，模型验证并收尾", "resume", run_id, script=drill.script("finish", [tool("run_test", command=CHECK_COMMAND), tool("write_file", path=REPORT_PATH, content=REPORT), {"final": "fixed and verified"}]))
    state = drill.state()
    assert (state["status"], state["final_answer"]) == ("completed", "fixed and verified"), done.stdout
    drill.run("列出全部存档", "checkpoints", run_id)
    drill.note("三个进程共用同一份磁盘状态：第二个进程从存档 #3（paused）恢复，第三个从存档 #5（approval_requested）恢复；步数与预算在整个 run 内累计，没有清零。")
    return drill.render()


def drill_crash_between_write_and_journal(base: Path) -> str:
    """写入已经完成、结果还没记账的瞬间进程直接退出（os._exit）：恢复时标记 UNKNOWN_RESULT，不自动重放。"""
    auto_write = base_policy()
    auto_write["risk"]["write"]["mode"] = "auto"  # 让写入直接发生：要制造的是"写完之后、记账之前"的崩溃点
    drill = Drill(base, "crash", policy=auto_write)
    task = make_task(drill.workspace).model_dump(mode="json")
    crashed = driver(scenario("crash_after_write", "start", workspace=str(drill.workspace), data_dir=str(drill.data_dir), policy=auto_write, task=task), drill.dir / "driver.json")
    drill.steps.append(("第一个进程：复现失败后写入修复，写完的瞬间进程被 os._exit 杀掉", crashed))
    run_id = the_only_run(drill)
    assert crashed.returncode == 70 and drill.state()["status"] == "running", crashed.stdout + crashed.stderr  # 状态还停在"运行中"：它不知道自己已经死了
    drill.note("这一段里写操作按策略自动批准（为的是让写入真正发生）。", "os._exit")
    drill.note("退出码 70 是驱动脚本约定的崩溃码。文件已经写完，但「这次写入成功」的结果没有来得及记账——磁盘上只留下一条已启动、没有结果的记录。", "os._exit")

    drill.run("第二个进程：status 读到的仍是落盘时的状态", "status", run_id)
    drill.note("状态文件是驱动进程写的，它被杀掉就来不及改，所以还停在「运行中」。status 试了一下运行锁：锁是空的，说明已经没有进程在驱动这个 run。")
    review = drill.run("第二个进程：resume——发现有一个动作已启动但没有结果记录，停在等待人工核对", "resume", run_id, script=drill.script("unused", [{"final": "should not be reached"}]))
    state = drill.state()
    assert (state["status"], state["stop_reason"]) == ("waiting_review", "unknown_result"), review.stdout
    assert state["final_answer"] is None

    drill.run("第二个进程：review 列出待核对的动作", "review", run_id)
    (action,) = [item for item in state["actions"] if item["state"] == "unknown"]
    on_disk = (drill.workspace / APP_PATH).read_text(encoding="utf-8")
    drill.note(f"人工核对：对照工作区，src/app.py 的当前内容{'等于' if on_disk == APP_FIXED else '不等于'}这次写入要产生的内容 → 结论：{'已实际发生' if on_disk == APP_FIXED else '没有发生'}。")
    assert on_disk == APP_FIXED, "崩溃发生在写入之后：文件应当已经是修复后的内容"

    drill.run("人工记录核对结论（另一个进程）", "resolve", run_id, action["action_id"], "--applied", "--by", OPERATOR, "--note", "文件内容已经是修复后的版本")
    done = drill.run("第三个进程：恢复；模型被告知该动作已经执行过，接着验证并收尾（没有重复写入）", "resume", run_id, script=drill.script("finish", [tool("run_test", command=CHECK_COMMAND), tool("write_file", path=REPORT_PATH, content=REPORT), {"final": "fixed and verified"}]))
    state = drill.state()
    assert (state["status"], state["final_answer"]) == ("completed", "fixed and verified"), done.stdout
    writes = [item for item in state["actions"] if item["tool_name"] == "write_file" and item["state"] == "succeeded"]
    assert [item["arguments"]["path"] for item in writes] == [APP_PATH, REPORT_PATH]  # 修复只落盘一次：系统没有重放，文件内容也没有被写第二遍
    return drill.render()


def drill_workspace_changed_while_paused(base: Path) -> str:
    """暂停期间有人改了工作区：恢复时旧证据与旧审批失效，停下等待人工核对，而不是带着过期事实继续跑。"""
    drill = Drill(base, "changed")
    drill.run("第一个进程：跑完第 1 步就在安全边界暂停", "run", "fix_add", "--pause-after", "1", script=drill.script("start", [tool("run_test", command=CHECK_COMMAND)]))
    run_id = the_only_run(drill)
    assert drill.state()["status"] == "paused"

    (drill.workspace / APP_PATH).write_text(APP_FIXED, encoding="utf-8")  # 暂停期间有人直接改了源码
    drill.run("暂停期间：工作区被外部修改（这里由人直接把 src/app.py 改成了修复后的内容）", "status", run_id)
    drill.note("这一步的输出是改动之后的落盘状态：状态文件里记着的工作区摘要还是暂停时的，所以它看不出来现场已经变了；要等恢复时的现场核对才能发现。")
    review = drill.run("第二个进程：resume——工作区摘要与落盘时不一致，停在等待人工核对", "resume", run_id, script=drill.script("unused", [{"final": "should not be reached"}]))
    state = drill.state()
    assert (state["status"], state["stop_reason"]) == ("waiting_review", "workspace_changed"), review.stdout
    assert state["evidence"][0]["valid"] is False  # 之前那次"测试失败"的证据已失效：它描述的是改动之前的版本

    drill.run("第二个进程：review 列出失效的证据", "review", run_id)
    drill.run("人工核对后接受当前现场（另一个进程）", "accept-workspace", run_id, "--by", OPERATOR, "--note", "现场的改动是我做的，接受")

    done = drill.run("第三个进程：恢复；在当前版本上重新验证并收尾", "resume", run_id, script=drill.script("finish", [tool("run_test", command=CHECK_COMMAND), tool("write_file", path=REPORT_PATH, content=REPORT), {"final": "fixed and verified"}]))
    state = drill.state()
    assert (state["status"], state["final_answer"]) == ("completed", "fixed and verified"), done.stdout
    return drill.render()


# ---------- 真实模型的运行记录 ----------


def load_run(data_dir: Path, run_id: str) -> tuple[dict, list[dict], list[dict]]:
    run_dir = data_dir / "runs" / run_id
    state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    audit = [json.loads(line) for line in (run_dir / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
    checkpoints = [json.loads(path.read_text(encoding="utf-8")) for path in sorted((run_dir / "checkpoints").glob("ckpt-*.json"))]
    return state, audit, checkpoints


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}…[截断，原长 {len(text)}]"


def render_timeline(audit: list[dict]) -> str:
    rows = ["| 序号 | 事件 | 执行者 | 决定 / 规则 | 步 | 说明 |", "| --- | --- | --- | --- | --- | --- |"]
    for event in audit:
        if event["event"] in ROUTINE_EVENTS:
            continue
        details = event.get("details") or {}
        note = details.get("note") or details.get("message") or details.get("to_status") or details.get("reason") or ""
        if event["event"] == "final_answer_rejected":
            note = "；".join(details.get("missing") or [])
        rows.append(f"| {event['seq']} | {event['event']} | {event['actor']} | {event['decision']}/{event.get('rule') or '-'} | {event.get('step') if event.get('step') is not None else '-'} | {clip(str(note), 160)} |")
    return "\n".join(rows)


RESUME_NOTICE = "【系统】本次运行从检查点恢复。"


def render_steps(checkpoints: list[dict]) -> str:
    """按对话记忆的原顺序逐步列出。步号按整个 run 累计：每次恢复都是一个全新的 agent，它自己的计数从 1 开始。"""
    memory = checkpoints[-1]["memory"]
    parts = []
    run_step = 0
    for step in memory:
        if step["kind"] == "task":
            if not any(part.startswith("### 任务说明") for part in parts):
                parts.append(f"### 任务说明\n\n```text\n{clip(step['task'], ARGUMENT_LIMIT)}\n```")
            elif RESUME_NOTICE in step["task"]:  # 恢复时任务说明原样重发，只在末尾追加了一段
                parts.append(f"### 恢复时在任务说明末尾追加的话\n\n```text\n{clip(RESUME_NOTICE + step['task'].split(RESUME_NOTICE, 1)[1], ARGUMENT_LIMIT)}\n```")
            continue
        if step["kind"] != "action":
            continue
        if step["step_number"]:
            run_step += 1
            within = f"（本次进程内第 {step['step_number']} 步）" if step["step_number"] != run_step else ""
            title = f"### 第 {run_step} 步{within}"
        else:
            title = "### 系统补记（恢复时注入对话记忆）"
        block = [title, ""]
        if step["model_output"]:
            block += ["模型输出：", "", "```text", step["model_output"].strip(), "```", ""]
        for call in step["tool_calls"] or []:
            arguments = call["function"]["arguments"]
            shown = json.dumps(arguments, ensure_ascii=False) if not isinstance(arguments, str) else arguments
            block += [f"工具调用 `{call['function']['name']}`（tool_call_id `{call['id']}`）：", "", "```json", clip(shown, ARGUMENT_LIMIT), "```", ""]
        if step["observations"]:
            block += ["观察值：", "", "```text", clip(step["observations"], OBSERVATION_LIMIT), "```", ""]
        if step["error"]:
            block += ["步骤错误（回给模型，循环继续）：", "", "```text", clip(step["error"]["message"], OBSERVATION_LIMIT), "```", ""]
        usage = step["token_usage"]
        if usage:
            block += [f"token：输入 {usage['input_tokens']}，输出 {usage['output_tokens']}", ""]
        parts.append("\n".join(block).strip())
    return "\n\n".join(parts)


AUDIT_COPY_NOTE = (
    "同目录的 `real-model-audit.jsonl` 是这次运行审计日志的原样副本（导出时做了脱敏检查，没有任何内容需要替换）。"
    "把副本放回 `<data-dir>/runs/<run_id>/audit.jsonl` 之后执行 `python -m guarded_harness trace <run_id> --verify` 同样通过：哈希链校验的是事件内容，不是文件字节。"
)
AUDIT_REDACTED_NOTE = "同目录的 `real-model-audit.jsonl` 是审计日志的脱敏副本：有本机路径的事件被改写过，其中 {broken} 条在副本上无法通过哈希校验；原始日志的校验结果见上表。"


def render_real_run(state: dict, audit: list[dict], checkpoints: list[dict], model_name: str, audit_note: str, checks: list[tuple[bool, str]]) -> str:
    budget = state["budget"]
    usage = [step["token_usage"] for step in checkpoints[-1]["memory"] if step["kind"] == "action" and step["token_usage"]]
    resumes = [event for event in audit if event["event"] == "state_transition" and event["decision"] == "run_resumed"]
    parts = [
        "# 真实模型运行记录",
        "",
        "由 `python scripts/make_records.py --real-run <data_dir> <run_id>` 从 run 的落盘状态、审计日志和存档导出（本机路径已替换成占位符）。",
        "",
        "## 概览",
        "",
        "| 项目 | 值 |",
        "| --- | --- |",
        f"| 任务 | `{state['task']['name']}`：{state['task']['title']} |",
        f"| run_id | `{state['run_id']}` |",
        f"| 模型 | provider `deepseek`，模型 `{model_name}`（API key 只在运行时从环境变量读取，不落盘） |",
        f"| 结果 | 状态 `{state['status']}`，停止原因 `{state['stop_reason']}` |",
        f"| 预算 | 步数 {state['step']}/{budget['max_steps']}，工具调用 {budget['used_tool_calls']}/{budget['max_tool_calls']}，token {budget['used_tokens']}/{budget['max_tokens']}",
        f"| token 明细 | 输入 {sum(item['input_tokens'] for item in usage)}，输出 {sum(item['output_tokens'] for item in usage)} |",
        f"| 进程 | 共 {len(resumes) + 1} 个：1 次启动 + {len(resumes)} 次从 Checkpoint 恢复（每次恢复都是一个新进程） |",
        f"| 审批 | {len(state['approvals'])} 张审批单，全部由 `{OPERATOR}`（占位署名）批准 |",
        f"| 审计 | 共 {len(audit)} 条事件；原始日志的哈希链校验：通过 |",
        f"| 时间 | {audit[0]['ts']} 开始，{audit[-1]['ts']} 结束 |",
        "",
        "## 过程时间线（来自审计日志）",
        "",
        "常规的放行与每步存档（sandbox_check / execution_started / checkpoint_saved）不逐条列出，完整日志见同目录的 `real-model-audit.jsonl`。",
        audit_note,
        "",
        render_timeline(audit),
        "",
        "## 逐步记录（来自最后一个存档里的对话记忆）",
        "",
        render_steps(checkpoints),
        "",
        "## 人工审批",
        "",
    ]
    for approval in state["approvals"]:
        parts += [
            f"### {approval['approval_id']}：`{approval['tool_name']}`",
            "",
            f"- 状态：{approval['status']}；申请于第 {approval['step']} 步；tool_call_id `{approval['tool_call_id']}`",
            f"- 决定：{approval.get('decided_by') or '-'}（{approval.get('decided_at') or '-'}）{('，备注：' + approval['decided_note']) if approval.get('decided_note') else ''}",
            f"- 执行：{approval.get('executed_action_id') or '-'}",
            "",
            "审批时看到的变更预览：",
            "",
            "```diff",
            approval["summary"],
            "```",
            "",
        ]
    tests = [item for item in state["evidence"] if item["kind"] == "test"]
    parts += [
        "## 证据清单",
        "",
        "| 证据 | 类别 | 对象 | 结果 | 产生于 | 有效性 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for item in state["evidence"]:
        target = item.get("path") or item.get("command") or "-"
        parts.append(f"| {item['evidence_id']} | {item['kind']} | `{target}` | {item['summary']} | 第 {item['step']} 步，{item['action_id']} | {'有效' if item['valid'] else '失效'} |")
    parts += ["", "测试记录（产物、Diff、测试记录与审计相互印证的依据）：", ""]
    for item in tests:
        parts.append(f"- {item['evidence_id']}：`{item['command']}` → {item['summary']}；受测内容在测试前后{'一致' if item['stable'] else '不一致'}；测试后的指纹 `{item['scope_digest_after'][:16]}…`")
    parts += ["", "## 计划与完成检查", "", "| 计划步骤 | 状态 | 支撑证据 |", "| --- | --- | --- |"]
    for step in state["plan"]["steps"]:
        parts.append(f"| {step['id']}：{step['objective']} | {step['status']} | {', '.join(step['evidence_ids']) or '-'} |")
    parts += [
        "",
        f"完成检查：{'通过' if state['status'] == 'completed' else '未通过'}——最终答复被接受的前提是计划全部完成、交付物存在且非空、受测内容在最后一次通过测试之后没有变化。",
        "",
        "## 最终答复",
        "",
        "```text",
        state["final_answer"] or "（无）",
        "```",
        "",
        "## 产物与 Diff",
        "",
    ]
    for approval in state["approvals"]:
        arguments = approval["arguments"]
        if approval["tool_name"] != "write_file":
            continue
        parts += [f"### `{arguments['path']}`", ""]
        if approval["summary"].startswith(f"write_file {arguments['path']}\n新建文件"):
            parts += ["新文件，由模型生成、经审批后写入：", "", "```text", clip(arguments["content"], DELIVERABLE_LIMIT), "```", ""]
        else:
            parts += ["相对运行开始时的改动：", "", "```diff", approval["summary"], "```", ""]
    parts += ["## 独立复核（导出时在 Harness 之外做的检查）", ""]
    parts += [f"- {'通过' if ok else '未通过'}：{text}" for ok, text in checks]
    parts += ["", "## Checkpoint 清单", "", "| 存档 | 原因 | 已完成步数 | 状态 |", "| --- | --- | --- |"]
    for item in checkpoints:
        parts.append(f"| #{item['seq']} | {item['reason']} | {item['step']} | {item['state']['status']} |")
    parts += [
        "",
        "每次恢复都是一个新进程：从最近一次存档读回完整业务状态与对话记忆，并先核对现场（结果不明的动作、工作区摘要）再继续。",
        "",
    ]
    return "\n".join(parts)


def file_digest(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def independent_checks(state: dict) -> list[tuple[bool, str]]:
    """在 Harness 之外重新核对：磁盘上的产物、状态里记录的写入结果、独立跑出来的测试结果，三者要对得上。
    返回 (是否一致, 说明)；说明原样写进记录，对不上的由调用方决定是否中止导出。"""
    workspace = Path(state["workspace"]["root"])
    checks: list[tuple[bool, str]] = []
    written = [json.loads(item["result_summary"]) for item in state["actions"] if item["tool_name"] == "write_file" and item["state"] == "succeeded" and item["result_summary"]]
    for result in written:
        current = file_digest(workspace / result["path"])
        same = current == result["sha256"]
        checks.append((same, f"`{result['path']}` 现在在磁盘上，内容的 sha256 为 `{current}`，与状态里记录的写入结果{'一致' if same else '不一致'}"))
    baseline = state["workspace"]["baseline_hashes"]
    touched = {result["path"] for result in written}
    kept = [path for path in baseline if path not in touched]
    changed = [path for path in kept if file_digest(workspace / path) != baseline[path]]
    tests = [path for path in kept if path.startswith("tests/")]
    outcome = "都与运行开始时一致" if not changed else "中有变化的: " + ", ".join(changed)
    checks.append((not changed, f"运行开始时工作区里有 {len(baseline)} 个文件；除被 Harness 写过的 {len(touched & set(baseline))} 个之外，其余 {len(kept)} 个{outcome}（tests/ 下 {len(tests)} 个）"))
    spec = state["task"].get("tests")
    if spec:
        argv = spec["command"].split()
        done = subprocess.run([sys.executable if argv[0] == "python" else argv[0], *argv[1:]], cwd=workspace, capture_output=True, text=True, timeout=600)
        last = (done.stdout.strip().splitlines() or [""])[-1].strip()
        checks.append((done.returncode == 0, f"在工作区里独立执行 `{spec['command']}`（任务声明的测试命令，不经过 Harness）：退出码 {done.returncode}，最后一行输出 `{last}`"))
    return checks


def export_real_run(data_dir: Path, run_id: str, scrub: Scrubber) -> None:
    state, audit, checkpoints = load_run(data_dir, run_id)
    broken = AuditLog(data_dir / "runs" / run_id / "audit.jsonl").verify()  # 在原始日志上校验哈希链
    assert not broken, f"原始审计日志的哈希链不完整: {broken}"
    checks = independent_checks(state)
    if state["status"] == "completed":  # 跑完的任务必须经得起独立复核：对不上就不产出记录
        assert all(ok for ok, _ in checks), [text for ok, text in checks if not ok]
    model_name = yaml.safe_load((ROOT / "config" / "model.yaml").read_text(encoding="utf-8"))["model"]["model"]
    raw = (data_dir / "runs" / run_id / "audit.jsonl").read_text(encoding="utf-8")
    redacted = raw != scrub(raw)
    write_record(RECORDS / "real-model-audit.jsonl", raw, scrub)
    broken_copy = AuditLog(RECORDS / "real-model-audit.jsonl").verify()
    if not redacted:  # 没有内容被替换时，副本上的哈希链必须同样完整
        assert not broken_copy, f"审计副本的哈希链不完整: {broken_copy}"
    audit_note = AUDIT_COPY_NOTE if not redacted else AUDIT_REDACTED_NOTE.format(broken=len(broken_copy))
    write_record(RECORDS / "real-model-run.md", render_real_run(state, audit, checkpoints, model_name, audit_note, checks), scrub)
    write_record(RECORDS / "real-model-state.json", json.dumps(state, ensure_ascii=False, indent=1) + "\n", scrub)


# ---------- 入口 ----------


def export_pytest_result(scrub: Scrubber) -> None:
    done = subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=ROOT, capture_output=True, text=True, timeout=900)
    import smolagents

    header = [
        "# 作业测试套件的实际结果",
        "",
        "命令：python -m pytest -q（在 03-guarded-harness 目录下；不依赖真实模型）",
        f"环境：Python {sys.version.split()[0]}，smolagents {smolagents.__version__}，{sys.platform}",
        "",
        "```text",
    ]
    write_record(RECORDS / "pytest-result.txt", "\n".join(header) + "\n" + (done.stdout + done.stderr).strip() + "\n```\n", scrub)
    assert done.returncode == 0, done.stdout[-2000:]


def export_recovery_record(scrub: Scrubber) -> None:
    drills = [
        ("一、正常中断后换进程恢复（对应验收 C1 / C3）", drill_paused_then_resumed_in_new_processes),
        ("二、写入完成后、结果未记账时进程崩溃（对应验收 C2）", drill_crash_between_write_and_journal),
        ("三、恢复时工作区已被外部修改（对应验收 C4）", drill_workspace_changed_while_paused),
    ]
    parts = [
        "# Checkpoint 恢复记录",
        "",
        "三段演练都用 JSON 剧本代替模型（不花 token），但进程、崩溃、恢复都是真实发生的：",
        "每一步都是独立启动的命令行进程（`python -m guarded_harness …`），彼此只通过磁盘上的状态衔接。",
        "由 `python scripts/make_records.py` 生成，断言失败就不会产出记录；输出里的本机路径已替换成占位符。",
        "",
    ]
    with tempfile.TemporaryDirectory(prefix="guarded_records_") as name:
        base = Path(name)
        for title, drill in drills:
            parts += [f"## {title}", "", drill(base), ""]
    write_record(RECORDS / "checkpoint-recovery.md", "\n".join(parts), scrub)


def main() -> int:
    parser = argparse.ArgumentParser(description="生成交付记录（records/）")
    parser.add_argument("--real-run", nargs=2, metavar=("DATA_DIR", "RUN_ID"), help="导出一次真实模型 run 的运行记录、审计记录与最终状态")
    args = parser.parse_args()
    scrub = Scrubber()
    export_pytest_result(scrub)
    export_recovery_record(scrub)
    if args.real_run:
        data_dir, run_id = args.real_run
        data_dir = Path(data_dir).resolve()
        state = StateStore(data_dir).load(run_id)
        # 工作区有两处记录：解析后的根目录，以及任务里写的原样路径（绝对路径才需要替换；相对路径如实保留）
        workspaces = [(Path(path), "<workspace>") for path in {state.workspace.root, state.task.workspace} if Path(path).is_absolute()]
        export_real_run(data_dir, run_id, Scrubber((data_dir, "<data-dir>"), *workspaces))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
