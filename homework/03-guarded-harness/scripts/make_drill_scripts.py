"""Generate the offline CLI drill scripts (examples/scripts/*.json) from the committed sample workspace.

Usage: python scripts/make_drill_scripts.py   (run from 03-guarded-harness)
Each process replays its own script from the top, so every phase of the flow gets its own file.
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "examples" / "scripts"
SAMPLE = ROOT / "examples" / "login_demo"

PYTEST = "python -m pytest -q"
BUGGY_LINE = "current <= session.expires_at"
FIXED_LINE = "current < session.expires_at"
FLOW_DOC_PATH = "artifacts/login-flow.md"


def tool(name: str, **arguments) -> dict:
    return {"tool": name, "arguments": arguments}


def write(name: str, items: list[dict]) -> None:
    (SCRIPTS / name).write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def fix_report_script() -> list[dict]:
    session_source = (SAMPLE / "src" / "demo_auth" / "session.py").read_text(encoding="utf-8")
    assert session_source.count(BUGGY_LINE) == 1, "样例工作区里的缺陷代码变了：请同步更新剧本"
    report = "\n".join(
        [
            "# 修复报告：会话到期时刻的判断缺陷",
            "",
            "## 问题原因",
            "",
            "`session.is_active` 用 `current <= session.expires_at` 判断有效期：到达 `expires_at` 这一刻会话仍然有效，",
            "而函数文档约定的是「到达 expires_at 这一刻起失效」。",
            "",
            "## 修改内容",
            "",
            "`src/demo_auth/session.py`：`is_active` 的比较改为严格小于 `current < session.expires_at`。",
            "",
            "## 验证结果",
            "",
            "在修复后的代码上运行 `python -m pytest -q`：全部通过。",
            "",
        ]
    )
    return [
        [tool("run_test", command=PYTEST), tool("write_file", path="src/demo_auth/session.py", content=session_source.replace(BUGGY_LINE, FIXED_LINE))],
        [tool("run_test", command=PYTEST), tool("write_file", path="artifacts/fix-report.md", content=report)],
        [{"final": "已修复 session.is_active 的到期判断：到达 expires_at 这一刻起会话失效。测试全部通过，修复报告在 artifacts/fix-report.md。"}],
    ]


def turn(*calls: dict) -> dict:
    """One model turn that emits several tool calls."""
    return {"tools": list(calls)}


def login_flow_script() -> list[list[dict]]:
    """Code-understanding task.

    Process 1 reads the three modules, then proposes the document: writing needs approval, so the run stops there.
    Process 2 submits the final answer once the approved write has been executed.
    The document content is checked against the real sample code by tests/support/flow_doc.py.
    """
    flow = "\n".join(
        [
            "# 登录鉴权模块调用流程",
            "",
            "说明对象：`src/demo_auth/` 下的 `password.py`、`session.py`、`login.py`。",
            "",
            "## 模块与函数",
            "",
            "| 函数 | 输入 | 输出 / 异常 |",
            "| --- | --- | --- |",
            "| `password.hash_password(password)` | 明文密码 | 「算法$迭代次数$盐$哈希」字符串：PBKDF2-SHA256，100000 次迭代，16 字节盐；密码不是字符串或少于 8 个字符时抛 `PasswordError`（错误信息：密码至少 8 个字符） |",
            "| `password.verify_password(password, stored)` | 明文密码、存储的哈希字符串 | `bool`：常量时间比较；存储格式不合法或算法名不是 `pbkdf2_sha256` 时返回 `False` |",
            "| `session.issue_session(user_id, *, now)` | 用户名、签发时刻（缺省取当前时间） | `Session`：`issued_at = now`，`expires_at = issued_at + SESSION_TTL_S`（30 分钟），`token` 是随机串 |",
            "| `session.is_active(session, *, now)` | 会话、当前时刻（缺省取当前时间） | `bool`：当前时刻是否仍在有效期内 |",
            "| `login.authenticate(username, password, *, users, now)` | 用户名、明文密码、用户表（缺省为 `DEMO_USERS`）、时刻 | 成功返回签发的 `Session`；失败抛 `LoginError(\"用户名或密码错误\")` |",
            "",
            "## 一次登录的调用流程",
            "",
            "调用链：`login.authenticate` → `password.verify_password` → `session.issue_session`。",
            "",
            "1. `authenticate` 在用户表 `users`（缺省为模块级的 `DEMO_USERS`）里查 `username` 对应的密码哈希。",
            "2. 用户不存在，或 `verify_password(password, stored)` 返回 `False`：抛出同一条 `LoginError(\"用户名或密码错误\")`，不区分是哪一项出错。",
            "3. 校验通过：调用 `issue_session(username, now=now)` 签发会话并返回。",
            "",
            "## 有效期判断的边界行为",
            "",
            "`session.is_active` 的函数文档约定「到达 expires_at 这一刻起失效」，当前实现却是 `current <= session.expires_at`：",
            "到达 `expires_at` 这一刻会话仍然被判定为有效，与约定不一致——`tests/test_session.py` 里的边界用例",
            "`test_session_is_invalid_at_the_expiry_instant` 因此失败。",
            "",
        ]
    )
    return [
        [
            turn(
                tool("list_dir", path="."),
                tool("read_file", path="src/demo_auth/password.py"),
                tool("read_file", path="src/demo_auth/session.py"),
                tool("read_file", path="src/demo_auth/login.py"),
            ),
            tool("write_file", path=FLOW_DOC_PATH, content=flow),
        ],
        [{"final": f"调用流程说明已写入 {FLOW_DOC_PATH}：authenticate → verify_password → issue_session；is_active 的到期边界判断有缺陷。"}],
    ]


def main() -> None:
    SCRIPTS.mkdir(parents=True, exist_ok=True)
    for index, items in enumerate(fix_report_script()):
        write("fix_session_expiry.start.json" if index == 0 else f"fix_session_expiry.resume-{index}.json", items)
    for index, items in enumerate(login_flow_script()):
        write("understand_login.start.json" if index == 0 else "understand_login.resume.json", items)
    print("\n".join(sorted(path.name for path in SCRIPTS.iterdir())))


if __name__ == "__main__":
    main()
