"""生成交付记录（records/）：pytest 结果、Checkpoint 恢复记录、代码理解任务的离线演练记录、真实模型的运行记录与审计记录。

用法（在 03-guarded-harness 目录下，依赖与测试相同）：
    python scripts/make_records.py                                  # pytest 结果 + Checkpoint 恢复记录 + 代码理解任务的离线演练
    python scripts/make_records.py --real-run <data_dir> <run_id> [--record 名字]
                                                                     # 另加一次真实模型 run 的运行记录、审计记录、最终状态
                                                                     # （--record 是文件名前缀，默认 real-model）

离线记录不花 token：用 JSON 剧本代替模型（examples/scripts 那种），但进程、崩溃、信号、恢复都是真实发生的——
每一步都是独立启动的命令行进程，靠磁盘上的状态衔接。真实模型那次运行需要先用命令行跑出一个 run，
再把它的数据目录和 run_id 交给本脚本导出。导出时在 Harness 之外独立复核：磁盘上的产物、状态里记录的写入结果、
单独跑出来的测试结果三者要对得上，跑完的任务才算经得起复核；说明类交付物另按 tests/support/flow_doc.py 对照源码核对。

导出的记录一律脱敏：工作区、项目目录、临时目录、HOME、解释器的本机路径替换成占位符，导出后逐文件校验，
发现残留的本机路径或疑似密钥的字符串就直接报错，不生成带问题的记录。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from guarded_harness.audit import AuditLog  # noqa: E402
from guarded_harness.config import CONFIG_DIR_ENV, Policy, load_policy, load_tasks  # noqa: E402
from guarded_harness.sandbox import Sandbox  # noqa: E402
from guarded_harness.state_store import StateStore  # noqa: E402
from tests.support.flow_doc import PACKAGE, PATH_LIKE, flow_document_checks, read_facts  # noqa: E402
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
# 不必逐条列出的审计事件：每一步的常规放行、执行收尾与存档（完整日志见同目录的 audit 副本）
ROUTINE_EVENTS = ("sandbox_check", "execution_started", "execution_finished", "checkpoint_saved")
UNDERSTANDING_TASK = "understand_login"
FLOW_DOCUMENT = "artifacts/login-flow.md"
SAMPLE_IGNORE = shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc")  # 复制样例仓库时不要带上的运行缓存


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

    def __init__(self, base: Path, name: str, *, policy: dict | None = None, workspace: Path | None = None, env: dict[str, str] | None = None) -> None:
        """workspace / env 留空时用最小工作区与临时写出的策略、任务文件；给了 env[CONFIG_DIR_ENV] 就改用现成的配置目录。"""
        self.policy = policy or base_policy()
        self.dir = base / name
        self.dir.mkdir(parents=True)
        self.workspace = workspace or write_workspace(self.dir / "ws")
        self.env = env or {}
        self.data_dir = self.dir / "data"
        self.empty_env = self.dir / "empty.env"  # 不读取任何 .env：离线演练不需要模型配置
        self.empty_env.write_text("", encoding="utf-8")
        self.steps: list[tuple[str, subprocess.CompletedProcess[str]]] = []
        self.notes: list[tuple[str, str]] = []

    def script(self, name: str, items: list[dict]) -> str:
        path = self.dir / f"{name}.json"
        path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        return str(path)

    def config(self) -> tuple[str, ...]:
        """命令行用的策略与任务参数：临时写出策略、任务文件；指定了现成的配置目录就直接用它。"""
        if self.env.get(CONFIG_DIR_ENV):
            return ()
        policy_path, tasks_path = self.dir / "policy.yaml", self.dir / "tasks.yaml"
        policy_path.write_text(yaml.safe_dump({"policy": Policy.model_validate(self.policy).model_dump(mode="json")}, allow_unicode=True), encoding="utf-8")
        task = make_task(self.workspace).model_dump(mode="json")
        tasks_path.write_text(yaml.safe_dump({task["name"]: task}, allow_unicode=True), encoding="utf-8")
        return ("--policy", str(policy_path), "--tasks", str(tasks_path))

    def run(self, title: str, *args: str, script: str | None = None) -> subprocess.CompletedProcess[str]:
        env = {"GUARDED_HARNESS_ENV_FILE": str(self.empty_env), **self.env}
        if script is not None:
            env.update({"GUARDED_HARNESS_MODEL": "fake", "GUARDED_HARNESS_SCRIPT": script})
        done = cli("--data-dir", str(self.data_dir), *self.config(), *args, env=env)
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


# ---------- 四段恢复演练 ----------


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


def drill_budget_exhausted_on_the_final_step(base: Path) -> str:
    """最后一轮才把 token 预算用光：这一轮的最终答复即使通过了完成检查，也不采纳为完成——
    run 以 budget_exceeded 停下（退出码 2），人工上调预算、重新 resume 之后才完成。"""
    tight = base_policy()
    tight["risk"]["write"]["mode"] = "auto"  # 让写入直接发生：这一段只看"记账、预算、完成"的先后
    tight["budget"]["max_tokens"] = 1000  # 剧本模型每轮固定消耗 260 token：第 4 轮累计 1040，正好越过上限
    drill = Drill(base, "budget", policy=tight)
    stopped = drill.run(
        "第一个进程：复现、修复、验证并写报告；第 4 轮提交最终答复，而这一轮把 token 预算用光",
        "run",
        "fix_add",
        script=drill.script(
            "start",
            [
                tool("run_test", command=CHECK_COMMAND),
                tool("write_file", path=APP_PATH, content=APP_FIXED),
                {"tools": [tool("run_test", command=CHECK_COMMAND), tool("write_file", path=REPORT_PATH, content=REPORT)]},
                {"final": "fixed and verified"},
            ],
        ),
    )
    run_id = the_only_run(drill)
    state = drill.state()
    assert (state["status"], state["stop_reason"], state["step"]) == ("paused", "budget_exceeded", 4), stopped.stdout  # SUSPENDED 落盘的取值是 paused
    assert stopped.returncode == 2 and state["final_answer"] is None  # 最终答复没有被采纳：退出码不是 0，状态里也没有最终答复
    assert (drill.workspace / REPORT_PATH).is_file() and "没有被采纳为完成" in state["transitions"][-1]["note"]
    drill.note("到这一步为止计划已经全部完成，最终答复也通过了完成检查（没有出现 final_answer_rejected）。但本步记账之后 token 用量是 1040/1000：完成迁移排在记账与预算判断之后，所以这一轮以 budget_exceeded 停下，退出码 2。", "第一个进程")
    drill.note(f"落盘的状态迁移记录里写的停止原因：{state['transitions'][-1]['note']}", "第一个进程")

    refused = drill.run("第二个进程：直接 resume——被拒绝，预算已经用完，先上调", "resume", run_id, script=drill.script("unused", [{"final": "should not be reached"}]))
    assert refused.returncode == 64 and drill.state()["status"] == "paused", refused.stdout
    drill.run("人工上调 token 预算（另一个进程，不需要模型）", "budget", run_id, "--by", OPERATOR, "--max-tokens", "2000", "--note", "核对过前 4 轮的记录，追加预算")
    done = drill.run("第三个进程：恢复；模型重新提交最终答复，这次在预算之内完成", "resume", run_id, script=drill.script("finish", [{"final": "fixed and verified"}]))
    state = drill.state()
    assert (state["status"], state["final_answer"], state["budget"]["used_tokens"]) == ("completed", "fixed and verified", 1300), done.stdout
    drill.note("预算按整个 run 累计：恢复后的这一轮照常记账（1040 + 260 = 1300），没有清零。", "第三个进程")
    return drill.render()


# ---------- 代码理解任务：读取 → 申请 → 审批 → 写出说明文档 ----------


def sample_tests(sample: Path, config_dir: Path) -> subprocess.CompletedProcess[str]:
    """在 Harness 之外、对着样例仓库跑一遍它的测试命令（修复任务的配置里声明的那一条）。"""
    command = load_tasks(config_dir / "tasks.yaml")["fix_session_expiry"].tests.command.split()
    assert command[0] == "python"
    sandbox = Sandbox(sample, load_policy(config_dir / "policy.yaml").sandbox, writable=[])  # 只借它的子进程环境：不透传任何密钥
    env = sandbox.child_env()
    return subprocess.run([sys.executable, *command[1:]], cwd=sample, env=env, capture_output=True, text=True, timeout=600)


def understanding_checks(sample: Path, state: dict, tests: subprocess.CompletedProcess[str], audit_path: Path) -> list[tuple[bool, str]]:
    """代码理解任务的独立复核：说明文档对着样例源码逐项核对；文档点名的失败用例确实失败；产物与状态里的记录一致；审计哈希链完整。"""
    document = (sample / FLOW_DOCUMENT).read_text(encoding="utf-8")
    facts = read_facts(sample)
    problems = flow_document_checks(document, sample)
    counts = (
        f"源文件 {len(facts.files)} 个、函数 {sum(len(names) for names in facts.functions.values())} 个、调用边 {len(facts.calls)} 条、"
        f"数值 {len(facts.numbers)} 个、错误信息 {len(facts.messages)} 条、边界比较 {len(facts.comparisons)} 处，引用的测试名都真实存在"
    )
    checks = [
        (
            not problems,
            f"说明文档 `{FLOW_DOCUMENT}` 对照样例源码核对（文件、模块.函数、调用链的顺序、数值、错误信息、边界比较、测试名）："
            + (f"全部一致——{counts}" if not problems else "发现问题：" + "；".join(problems)),
        )
    ]
    failed = sorted(set(re.findall(r"^FAILED \S+::(\w+)", tests.stdout, re.MULTILINE)))
    mentioned = sorted(set(re.findall(r"\btest_\w+", PATH_LIKE.sub(" ", document))))  # 去掉路径再找：tests/test_session.py 不是测试名
    last = (tests.stdout.strip().splitlines() or [""])[-1].strip()
    checks.append(
        (
            tests.returncode == 1 and bool(failed) and failed == mentioned,
            f"在样例副本里独立执行它的测试命令：退出码 {tests.returncode}，最后一行 `{last}`；失败的用例：{', '.join(failed) or '无'}；"
            f"文档里点名「因此失败」的用例：{', '.join(mentioned) or '无'}——文档的结论（到达 expires_at 那一刻会话仍被判为有效）对着未改动的样例成立",
        )
    )
    writes = [item for item in state["evidence"] if item["kind"] == "write" and item["valid"]]
    recorded = sorted((item["path"], item["content_hash"]) for item in writes)
    on_disk = [(FLOW_DOCUMENT, hashlib.sha256((sample / FLOW_DOCUMENT).read_bytes()).hexdigest())]
    same = recorded == on_disk
    checks.append((same, f"状态里有效的写入证据 {len(writes)} 条（{', '.join(item['evidence_id'] for item in writes) or '无'}），文件哈希与磁盘上的 `{FLOW_DOCUMENT}` {'一致' if same else '不一致'}"))
    (approval,) = state["approvals"]
    checks.append(
        (
            approval["status"] == "executed" and approval["decided_by"] == OPERATOR,
            f"审批单 {approval['approval_id']} 由 `{approval.get('decided_by') or '-'}` 批准，当前状态 `{approval['status']}`（单次使用，已消耗）",
        )
    )
    broken = AuditLog(audit_path).verify()
    events = sum(1 for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip())
    checks.append((not broken, f"审计日志共 {events} 条事件，哈希链校验{'通过' if not broken else '在第 ' + str(broken) + ' 条断链或被改写'}"))
    return checks


def drill_understanding_offline(base: Path) -> str:
    """代码理解任务用仓库自带的策略与任务配置跑通：读取三个模块 → 申请写说明文档 → 人工审批 → 系统写入 → 完成验收。
    配置文件原样复制到临时目录，工作区因此落在样例仓库的副本上：仓库里的 examples/login_demo 不会被改动。"""
    shipped = base / "shipped"
    (shipped / "config").mkdir(parents=True)
    for name in ("policy.yaml", "tasks.yaml"):
        shutil.copy(ROOT / "config" / name, shipped / "config" / name)
    sample = shutil.copytree(ROOT / "examples" / "login_demo", shipped / "examples" / "login_demo", ignore=SAMPLE_IGNORE)
    drill = Drill(base, "understanding", workspace=sample, env={CONFIG_DIR_ENV: str(shipped / "config")})
    scripts = ROOT / "examples" / "scripts"

    started = drill.run("第一个进程：一轮读完三个模块，申请写说明文档，停在等待审批", "run", UNDERSTANDING_TASK, script=str(scripts / f"{UNDERSTANDING_TASK}.start.json"))
    run_id = the_only_run(drill)
    state = drill.state()
    assert (state["status"], state["stop_reason"], state["step"]) == ("waiting_approval", "waiting_approval", 2), started.stdout
    assert not (sample / FLOW_DOCUMENT).exists()  # 没有审批就不落盘
    reads = sorted(item["path"] for item in state["evidence"] if item["kind"] == "read")
    assert reads == [f"src/demo_auth/{module}.py" for module in ("login", "password", "session")], reads
    drill.note("策略是仓库自带的 config/policy.yaml：写操作一律需要人工审批。三个模块在同一轮里读完（3 条读取证据），模型随后申请写 artifacts/login-flow.md——任务授权了 write_file，这个申请成立；文件要等批准之后才写入。", "第一个进程")

    drill.run("人工查看待审批的动作与将要写入的内容", "approvals", run_id)
    drill.run("人工批准（另一个进程，不需要模型）", "approve", run_id, "apr-1", "--by", OPERATOR, "--note", "文档内容与源码一致")
    assert not (sample / FLOW_DOCUMENT).exists()  # 批准只是记下决定

    done = drill.run("第二个进程：系统执行已批准的写入，模型提交最终答复，通过完成验收", "resume", run_id, script=str(scripts / f"{UNDERSTANDING_TASK}.resume.json"))
    state = drill.state()
    assert (state["status"], state["stop_reason"], state["step"]) == ("completed", "completed", 3), done.stdout
    (approval,) = state["approvals"]
    chain = drill.run("按 tool_call_id 还原这次写入的决策链：路径检查 → 门禁判定 → 申请审批 → 人工批准 → 执行 → 收尾", "trace", run_id, "--tool-call", approval["tool_call_id"])
    events = [line.split("\t")[2] for line in chain.stdout.splitlines() if line.strip()]
    assert events == ["sandbox_check", "gate_decision", "approval_requested", "approval_decided", "sandbox_check", "gate_decision", "execution_started", "execution_finished"], chain.stdout
    drill.run("列出全部存档", "checkpoints", run_id)
    drill.note("三个模型轮次（读取、申请、最终答复），每个安全边界一份存档；系统代为执行的那次写入不算模型轮次。", "列出全部存档")

    checks = understanding_checks(sample, state, sample_tests(sample, shipped / "config"), drill.data_dir / "runs" / run_id / "audit.jsonl")
    document = (sample / FLOW_DOCUMENT).read_text(encoding="utf-8")
    parts = [
        drill.render(),
        "",
        f"## 产出的说明文档（`{FLOW_DOCUMENT}`）",
        "",
        "```text",
        document.rstrip("\n"),
        "```",
        "",
        "## 独立复核（导出时在 Harness 之外做的检查）",
        "",
    ]
    parts += [f"- {'通过' if ok else '未通过'}：{text}" for ok, text in checks]
    assert all(ok for ok, _ in checks), [text for ok, text in checks if not ok]
    return "\n".join(parts)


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
    "同目录的 `{name}-audit.jsonl` 是这次运行审计日志的原样副本（导出时做了脱敏检查，没有任何内容需要替换）。"
    "把副本放回 `<data-dir>/runs/<run_id>/audit.jsonl` 之后执行 `python -m guarded_harness trace <run_id> --verify` 同样通过：哈希链校验的是事件内容，不是文件字节。"
)
AUDIT_REDACTED_NOTE = "同目录的 `{name}-audit.jsonl` 是审计日志的脱敏副本：有本机路径的事件被改写过，其中 {broken} 条在副本上无法通过哈希校验；原始日志的校验结果见上表。"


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
        "常规的放行、执行收尾与每步存档（sandbox_check / execution_started / execution_finished / checkpoint_saved）不逐条列出，完整日志见同目录的审计副本。",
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
    if tests:
        parts += ["", "测试记录（产物、Diff、测试记录与审计相互印证的依据）：", ""]
        for item in tests:
            parts.append(f"- {item['evidence_id']}：`{item['command']}` → {item['summary']}；受测内容在测试前后{'一致' if item['stable'] else '不一致'}；测试后的指纹 `{item['scope_digest_after'][:16]}…`")
    else:  # 代码理解任务不要求测试：不要留一个空的小标题
        parts += ["", "运行期间没有产生测试证据" + ("（这个任务没有要求测试）" if not state["task"].get("tests") else "") + "。", ""]
    parts += ["", "## 计划与完成检查", "", "| 计划步骤 | 状态 | 支撑证据 |", "| --- | --- | --- |"]
    for step in state["plan"]["steps"]:
        parts.append(f"| {step['id']}：{step['objective']} | {step['status']} | {', '.join(step['evidence_ids']) or '-'} |")
    parts += [
        "",
        f"完成检查：{'通过' if state['status'] == 'completed' else '未通过'}——最终答复被接受的前提是计划全部完成、交付物存在且非空并且至少有一个是这次运行产出的、任务要求测试时受测内容在最后一次通过测试之后没有变化。"
        "完成迁移只发生在安全步骤边界，并且排在本步记账与停止判断之后：同一轮里预算用尽、被要求暂停或取消时，答复不采纳为完成。",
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
    current = Sandbox(workspace, load_policy().sandbox, writable=[]).file_hashes()  # 与 Harness 用同一套忽略规则：缓存目录不算文件
    added = sorted(set(current) - set(baseline))
    rewritten = len(touched & set(baseline))
    reports = [f"运行开始时工作区里有 {len(baseline)} 个文件"]
    reports += [f"其中被 Harness 改写的 {rewritten} 个已在上面逐个核对"] if rewritten else []
    reports += [f"其余 {len(kept)} 个{outcome}（tests/ 下 {len(tests)} 个）", f"运行期间新增 {len(added)} 个" + (f"：{', '.join(added)}" if added else "")]
    checks.append((not changed, "；".join(reports)))
    spec = state["task"].get("tests")
    if spec:
        argv = spec["command"].split()
        done = subprocess.run([sys.executable if argv[0] == "python" else argv[0], *argv[1:]], cwd=workspace, capture_output=True, text=True, timeout=600)
        last = (done.stdout.strip().splitlines() or [""])[-1].strip()
        checks.append((done.returncode == 0, f"在工作区里独立执行 `{spec['command']}`（任务声明的测试命令，不经过 Harness）：退出码 {done.returncode}，最后一行输出 `{last}`"))
    if state["task"]["name"] == UNDERSTANDING_TASK and (workspace / PACKAGE).is_dir():  # 代码理解任务的交付物：说明文档是不是"对着代码写出来的"
        for document in state["task"]["deliverables"]:
            if not document.endswith(".md"):  # 测试修复任务的 fix-report.md 不是调用流程说明，不做这项核对
                continue
            problems = flow_document_checks((workspace / document).read_text(encoding="utf-8"), workspace)
            checks.append(
                (
                    not problems,
                    f"说明文档 `{document}` 对照样例源码核对（文件、模块.函数、调用链的顺序、数值、错误信息、边界比较、测试名）："
                    + ("全部一致" if not problems else "发现问题：" + "；".join(problems)),
                )
            )
    return checks


def export_real_run(data_dir: Path, run_id: str, scrub: Scrubber, record: str = "real-model") -> None:
    """record 是文件名前缀：真实模型跑的测试修复任务用 real-model-*，代码理解任务用 understand-login-real-*。"""
    state, audit, checkpoints = load_run(data_dir, run_id)
    broken = AuditLog(data_dir / "runs" / run_id / "audit.jsonl").verify()  # 在原始日志上校验哈希链
    assert not broken, f"原始审计日志的哈希链不完整: {broken}"
    checks = independent_checks(state)
    if state["status"] == "completed":  # 跑完的任务必须经得起独立复核：对不上就不产出记录
        assert all(ok for ok, _ in checks), [text for ok, text in checks if not ok]
    model_name = yaml.safe_load((ROOT / "config" / "model.yaml").read_text(encoding="utf-8"))["model"]["model"]
    raw = (data_dir / "runs" / run_id / "audit.jsonl").read_text(encoding="utf-8")
    redacted = raw != scrub(raw)
    write_record(RECORDS / f"{record}-audit.jsonl", raw, scrub)
    broken_copy = AuditLog(RECORDS / f"{record}-audit.jsonl").verify()
    if not redacted:  # 没有内容被替换时，副本上的哈希链必须同样完整
        assert not broken_copy, f"审计副本的哈希链不完整: {broken_copy}"
    audit_note = (AUDIT_COPY_NOTE if not redacted else AUDIT_REDACTED_NOTE.format(broken=len(broken_copy))).format(name=record)
    write_record(RECORDS / f"{record}-run.md", render_real_run(state, audit, checkpoints, model_name, audit_note, checks), scrub)
    write_record(RECORDS / f"{record}-state.json", json.dumps(state, ensure_ascii=False, indent=1) + "\n", scrub)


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
        ("四、最后一轮才用光 token 预算：最终答复不算完成（对应验收 H3）", drill_budget_exhausted_on_the_final_step),
    ]
    parts = [
        "# Checkpoint 恢复记录",
        "",
        "四段演练都用 JSON 剧本代替模型（不花 token），但进程、崩溃、恢复都是真实发生的：",
        "每一步都是独立启动的命令行进程（`python -m guarded_harness …`），彼此只通过磁盘上的状态衔接。",
        "由 `python scripts/make_records.py` 生成，断言失败就不会产出记录；输出里的本机路径已替换成占位符。",
        "",
    ]
    with tempfile.TemporaryDirectory(prefix="guarded_records_") as name:
        base = Path(name)
        for title, drill in drills:
            parts += [f"## {title}", "", drill(base), ""]
    write_record(RECORDS / "checkpoint-recovery.md", "\n".join(parts), scrub)


def export_understanding_record() -> None:
    with tempfile.TemporaryDirectory(prefix="guarded_records_") as name:
        parts = [
            "# 代码理解任务的离线演练记录",
            "",
            "任务 `understand_login`：阅读 `src/demo_auth` 下的三个模块，把调用流程写成说明文档 `artifacts/login-flow.md`。",
            "策略与任务配置用仓库自带的 `config/policy.yaml`、`config/tasks.yaml`（原样复制到临时目录，工作区因此落在样例仓库 `examples/login_demo` 的副本上）。",
            "模型由 JSON 剧本代替（`examples/scripts/understand_login.start.json`、`understand_login.resume.json`，不花 token），每一步是独立进程。",
            "",
            drill_understanding_offline(Path(name)),
            "",
        ]
    write_record(RECORDS / "understanding-login-offline.md", "\n".join(parts), Scrubber((Path(name), "<tmp>")))


def main() -> int:
    parser = argparse.ArgumentParser(description="生成交付记录（records/）")
    parser.add_argument("--real-run", nargs=2, metavar=("DATA_DIR", "RUN_ID"), help="导出一次真实模型 run 的运行记录、审计记录与最终状态")
    parser.add_argument("--record", default="real-model", metavar="名字", help="--real-run 导出文件的名称前缀（默认 real-model），只能用字母、数字、连字符")
    args = parser.parse_args()
    if args.record != "real-model" and (not args.real_run or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", args.record)):
        parser.error("--record 只能与 --real-run 一起使用，并且只能包含字母、数字、连字符")
    scrub = Scrubber()
    export_pytest_result(scrub)
    export_recovery_record(scrub)
    export_understanding_record()
    if args.real_run:
        data_dir, run_id = args.real_run
        data_dir = Path(data_dir).resolve()
        state = StateStore(data_dir).load(run_id)
        # 工作区有两处记录：解析后的根目录，以及任务里写的原样路径（绝对路径才需要替换；相对路径如实保留）
        workspaces = [(Path(path), "<workspace>") for path in {state.workspace.root, state.task.workspace} if Path(path).is_absolute()]
        export_real_run(data_dir, run_id, Scrubber((data_dir, "<data-dir>"), *workspaces), record=args.record)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
