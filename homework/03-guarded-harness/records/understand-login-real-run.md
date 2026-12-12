# 真实模型运行记录

由 `python scripts/make_records.py --real-run <data_dir> <run_id>` 从 run 的落盘状态、审计日志和存档导出（本机路径已替换成占位符）。

## 概览

| 项目 | 值 |
| --- | --- |
| 任务 | `understand_login`：梳理登录鉴权模块的调用流程 |
| run_id | `run-1b1a3b4542e7` |
| 模型 | provider `deepseek`，模型 `deepseek-v4-flash`（API key 只在运行时从环境变量读取，不落盘） |
| 结果 | 状态 `completed`，停止原因 `completed` |
| 预算 | 步数 8/16，工具调用 13/40，token 53804/300000
| token 明细 | 输入 49061，输出 4743 |
| 进程 | 共 2 个：1 次启动 + 1 次从 Checkpoint 恢复（每次恢复都是一个新进程） |
| 审批 | 1 张审批单，全部由 `homework-reviewer`（占位署名）批准 |
| 审计 | 共 75 条事件；原始日志的哈希链校验：通过 |
| 时间 | 2026-12-10T16:36:27.862+00:00 开始，2026-12-10T16:39:13.599+00:00 结束 |

## 过程时间线（来自审计日志）

常规的放行、执行收尾与每步存档（sandbox_check / execution_started / execution_finished / checkpoint_saved）不逐条列出，完整日志见同目录的审计副本。
同目录的 `understand-login-real-audit.jsonl` 是这次运行审计日志的原样副本（导出时做了脱敏检查，没有任何内容需要替换）。把副本放回 `<data-dir>/runs/<run_id>/audit.jsonl` 之后执行 `python -m guarded_harness trace <run_id> --verify` 同样通过：哈希链校验的是事件内容，不是文件字节。

| 序号 | 事件 | 执行者 | 决定 / 规则 | 步 | 说明 |
| --- | --- | --- | --- | --- | --- |
| 1 | run_started | harness | OK/run_started | 0 |  |
| 4 | gate_decision | gate | allow/OK | 1 | 放行 |
| 9 | gate_decision | gate | allow/OK | 2 | 放行 |
| 11 | gate_decision | gate | allow/OK | 2 | 放行 |
| 13 | gate_decision | gate | allow/OK | 2 | 放行 |
| 22 | gate_decision | gate | allow/OK | 3 | 放行 |
| 24 | gate_decision | gate | allow/OK | 3 | 放行 |
| 31 | gate_decision | gate | allow/OK | 4 | 放行 |
| 33 | gate_decision | gate | allow/OK | 4 | 放行 |
| 40 | gate_decision | gate | allow/OK | 5 | 放行 |
| 42 | gate_decision | gate | allow/OK | 5 | 放行 |
| 49 | gate_decision | gate | need_approval/APPROVAL_REQUIRED | 6 | 该动作需要人工审批，尚未执行 |
| 50 | approval_requested | gate | need_approval/APPROVAL_REQUIRED | 6 |  |
| 51 | state_transition | harness | approval_requested/approval_requested | 6 | 有待审批的动作，等待人工审批 |
| 53 | approval_decided | homework-reviewer | approved/APPROVAL_REQUIRED | 6 | 调用链、函数签名、常量与错误信息已对照三个模块的源码核实；边界缺陷的结论与 docstring、测试预期一致 |
| 54 | state_transition | harness | approval_granted/approval_granted | 6 | 审批人批准了 1 个动作，由系统执行 |
| 56 | gate_decision | gate | allow/OK | 6 | 放行 |
| 59 | state_transition | harness | run_resumed/run_resumed | 6 | 从存档 #7 恢复 |
| 62 | gate_decision | gate | allow/OK | 7 | 放行 |
| 64 | gate_decision | gate | allow/OK | 7 | 放行 |
| 70 | gate_decision | gate | allow/OK | 8 | 放行 |
| 73 | final_answer_accepted | harness | OK/FINAL_ACCEPTED | 8 |  |
| 74 | state_transition | harness | run_completed/run_completed | 8 | 完成检查通过：计划、交付物齐全 |

## 逐步记录（来自最后一个存档里的对话记忆）

### 任务说明

```text
任务：梳理登录鉴权模块的调用流程
阅读 src/demo_auth 下的三个模块（password、session、login），说明一次登录从校验密码到签发会话的完整调用流程、
每个函数的输入输出，以及 session 模块里有效期判断的边界行为。把结论写成一份简明的说明文档。


约束与验收标准（由程序核验，不以你的声明为准）：
- 可用工具：list_dir, read_file, search_code, write_file
- 允许写入的路径：artifacts/*
- 交付物（必须由本次运行产出，完成时存在且非空）：artifacts/login-flow.md
- 计划步骤：
  1. 阅读 password 模块，弄清密码哈希与校验方式
  2. 阅读 session 模块，弄清会话的签发与有效期判断
  3. 阅读 login 模块，弄清登录入口如何串联密码校验与签发会话
  4. 把调用流程写成说明文档 artifacts/login-flow.md
```

### 第 1 步

模型输出：

```text
我先查看目录结构，并读取相关模块。
```

工具调用 `list_dir`（tool_call_id `call_00_ET_EuP2dLZ37Xarey1GoV0P1458`）：

```json
{"path": "src/demo_auth"}
```

观察值：

```text
[src/demo_auth] 共 4 项
__init__.py
login.py
password.py
session.py
```

token：输入 2560，输出 51

### 第 2 步

工具调用 `read_file`（tool_call_id `call_00_KeIDwdnXzT52JaZmjmnT5883`）：

```json
{"path": "src/demo_auth/password.py"}
```

工具调用 `read_file`（tool_call_id `call_01_iQAYVeofuA9XqukZFLda0649`）：

```json
{"path": "src/demo_auth/session.py"}
```

工具调用 `read_file`（tool_call_id `call_02_rhNDjyA7Gjz4ysKPTXCP8093`）：

```json
{"path": "src/demo_auth/login.py"}
```

观察值：

```text
[src/demo_auth/password.py | 共 36 行，显示第 1-36 行]
    1| """密码哈希与校验。"""
    2| 
    3| from __future__ import annotations
    4| 
    5| import hashlib
    6| import hmac
    7| import secrets
    8| 
    9| PBKDF2_ITERATIONS = 100_000
   10| SALT_BYTES = 16
   11| KEY_BYTES = 32
   12| 
   13| 
   14| class PasswordError(Exception):
   15|     """密码格式不合法。"""
   16| 
   17| 
   18| def hash_password(password: str) -> str:
   19|     """返回 "算法$迭代次数$盐$哈希" 形式的字符串，盐为 urlsafe base64。"""
   20|     if not isinstance(password, str) or len(password) < 8:
   21|         raise PasswordError("密码至少 8 个字符")
   22|     salt = secrets.token_bytes(SALT_BYTES)
   23|     digest = hashlib.pbkdf2_hmac("sha256", …[截断，原长 3351]
```

token：输入 2668，输出 119

### 第 3 步

工具调用 `read_file`（tool_call_id `call_00_7vaJiQ4LKSmP4quijYBu5564`）：

```json
{"path": "src/demo_auth/__init__.py"}
```

工具调用 `list_dir`（tool_call_id `call_01_m5gHuq2eWmVegGeGSJ040016`）：

```json
{"path": "."}
```

观察值：

```text
[src/demo_auth/__init__.py | 共 1 行，显示第 1-1 行]
    1| """登录鉴权示例模块：密码校验、会话签发与登录入口。"""
[.] 共 4 项
src/
tests/
pyproject.toml
README.md
```

token：输入 4013，输出 202

### 第 4 步

工具调用 `list_dir`（tool_call_id `call_00_CThBabwwILYKGQWzbAXs6928`）：

```json
{"path": "tests"}
```

工具调用 `read_file`（tool_call_id `call_01_eETdAwlhnnb0mQzj0hsB4541`）：

```json
{"path": "README.md"}
```

观察值：

```text
[tests] 共 2 项
test_password.py
test_session.py
[README.md | 共 16 行，显示第 1-16 行]
    1| # demo-auth（示例工作区）
    2| 
    3| 一个很小的登录鉴权模块，故意留了一个边界缺陷，供 Guarded Harness 的两类仓库任务使用：
    4| 
    5| - **代码理解**（任务 `understand_login`）：读代码，写出 `artifacts/login-flow.md`。
    6| - **测试修复**（任务 `fix_session_expiry`）：`tests/test_session.py` 有一个边界用例失败，修复 `src/demo_auth` 并通过测试。
    7| 
    8| 模块一览：
    9| 
   10| | 模块 | 职责 |
   11| | --- | --- |
   12| | `src/demo_auth/password.py` | 密码哈希与校验（PBKDF2，常量时间比较） |
   13| | `src/demo_auth/session.py` | 会话签发与有效期判断 |
   14| | `src/demo_auth/login.py` | 登录入口：校验密码 → 签发会话 |
   15| 
   16| 已知问题：会话在到期那一刻是否仍然有效，实现与测试的预期不一致。
```

token：输入 4203，输出 161

### 第 5 步

工具调用 `read_file`（tool_call_id `call_00_mzLv8O2W1NsewvukUHLZ0950`）：

```json
{"path": "tests/test_session.py"}
```

工具调用 `read_file`（tool_call_id `call_01_Z7xSJClP9S4CBJpND7Jy2281`）：

```json
{"path": "tests/test_password.py"}
```

观察值：

```text
[tests/test_session.py | 共 27 行，显示第 1-27 行]
    1| from demo_auth.session import SESSION_TTL_S, issue_session, is_active
    2| 
    3| 
    4| def test_session_lasts_for_the_configured_ttl():
    5|     session = issue_session("alice", now=1000.0)
    6|     assert session.expires_at == 1000.0 + SESSION_TTL_S
    7| 
    8| 
    9| def test_token_is_unique_per_session():
   10|     assert issue_session("alice", now=1000.0).token != issue_session("alice", now=1000.0).token
   11| 
   12| 
   13| def test_session_is_active_before_expiry():
   14|     session = issue_session("alice", now=1000.0)
   15|     assert is_active(session, now=1000.0)
   16|     assert is_active(session, now=session.e…[截断，原长 2185]
```

token：输入 4608，输出 84

### 第 6 步

模型输出：

```text
三个模块和它们对应的测试都已读完，现在开始写交付文档。
```

工具调用 `write_file`（tool_call_id `call_00_OHEqVrDwLJbD6VwBhBR43763`）：

```json
{"path": "artifacts/login-flow.md", "content": "# 登录鉴权模块调用流程说明\n\n本文档基于对 `src/demo_auth` 下三个模块（`password.py`、`session.py`、`login.py`）的源码阅读整理，\n描述一次登录从校验密码到签发会话的完整调用链路、每个函数的输入输出，以及会话有效期判断的边界行为。\n\n---\n\n## 1. 总览\n\n```\n调用方\n  │  authenticate(username, password, users=..., now=...)\n  ▼\nlogin.authenticate\n  │  1. table = DEMO_USERS if users is None else users\n  │  2. stored = table.get(username)          → 未命中则直接失败\n  │  3. verify_password(password, stored)     → 返回 False 则失败\n  │  4. issue_session(username, now=now)\n  ▼\nsession.issue_session → Session(user_id, token, issued_at, expires_at)\n```\n\n- 依赖方向是单向的：`login` → (`password`, `session`)，`password` 与 `session` 互不依赖。\n- 密码模块只负责“哈希 / 校验”，会话模块只负责“签发 / 判活”，登录模块只负责“编排 + 错误归一化”。\n\n---\n\n## 2. password 模块：密码哈希与校验\n\n文件：`src/demo_auth/password.py`\n\n### 2.1 常量与异常\n\n| 名称 | 值 / 含义 |\n| --- | --- |\n| `PBKDF2_ITERATIONS` | `100_000`，PBKDF2 迭代次数 |\n| `SALT_BYTES` | `16`，每个哈希随机生成的盐长度（字节） |\n| `KEY_BYTES` | `32`，派生密钥长度（字节） |\n| `PasswordError` | 密码格式不合法时抛出的异常 |\n\n### 2.2 `hash_password(password: str) -> str`\n\n- **输入**：明文密码 `password`。\n- **输出**：字符串 `\"pbkdf2_sha256$迭代次数$盐(hex)$哈希(hex)\"`。\n- **行为**：\n  1. 校验：非 `str` 或长度 < 8 → 抛 `PasswordError(\"密码至少 8 个字符\")`。\n  2. 用 `secrets.token_bytes(16)` 生成随机盐（因此同一密码每次哈希结果都不同）。\n  3. 计算 `pbkdf2_hmac(\"sha256\", password.encode(\"utf-8\"), salt, 100_000)`。\n  4. 拼接为算法名 + 参数 + 盐 + 摘要的四段式字符串返回。\n- **注意**：docstring 写“盐为 urlsafe base64”，但实现用的是 `salt.hex()`，实际编码为十六进制。\n\n### 2.3 `verify_pa…[截断，原长 7149]
```

观察值：

```text
{"approval_id":"apr-1","message":"该动作需要人工审批，尚未执行","rule":"APPROVAL_REQUIRED","status":"WAITING_APPROVAL","tool_call_id":"call_00_OHEqVrDwLJbD6VwBhBR43763"}
```

token：输入 5403，输出 3286

### 系统补记（恢复时注入对话记忆）

工具调用 `write_file`（tool_call_id `call_00_OHEqVrDwLJbD6VwBhBR43763`）：

```json
{"path": "artifacts/login-flow.md", "content": "# 登录鉴权模块调用流程说明\n\n本文档基于对 `src/demo_auth` 下三个模块（`password.py`、`session.py`、`login.py`）的源码阅读整理，\n描述一次登录从校验密码到签发会话的完整调用链路、每个函数的输入输出，以及会话有效期判断的边界行为。\n\n---\n\n## 1. 总览\n\n```\n调用方\n  │  authenticate(username, password, users=..., now=...)\n  ▼\nlogin.authenticate\n  │  1. table = DEMO_USERS if users is None else users\n  │  2. stored = table.get(username)          → 未命中则直接失败\n  │  3. verify_password(password, stored)     → 返回 False 则失败\n  │  4. issue_session(username, now=now)\n  ▼\nsession.issue_session → Session(user_id, token, issued_at, expires_at)\n```\n\n- 依赖方向是单向的：`login` → (`password`, `session`)，`password` 与 `session` 互不依赖。\n- 密码模块只负责“哈希 / 校验”，会话模块只负责“签发 / 判活”，登录模块只负责“编排 + 错误归一化”。\n\n---\n\n## 2. password 模块：密码哈希与校验\n\n文件：`src/demo_auth/password.py`\n\n### 2.1 常量与异常\n\n| 名称 | 值 / 含义 |\n| --- | --- |\n| `PBKDF2_ITERATIONS` | `100_000`，PBKDF2 迭代次数 |\n| `SALT_BYTES` | `16`，每个哈希随机生成的盐长度（字节） |\n| `KEY_BYTES` | `32`，派生密钥长度（字节） |\n| `PasswordError` | 密码格式不合法时抛出的异常 |\n\n### 2.2 `hash_password(password: str) -> str`\n\n- **输入**：明文密码 `password`。\n- **输出**：字符串 `\"pbkdf2_sha256$迭代次数$盐(hex)$哈希(hex)\"`。\n- **行为**：\n  1. 校验：非 `str` 或长度 < 8 → 抛 `PasswordError(\"密码至少 8 个字符\")`。\n  2. 用 `secrets.token_bytes(16)` 生成随机盐（因此同一密码每次哈希结果都不同）。\n  3. 计算 `pbkdf2_hmac(\"sha256\", password.encode(\"utf-8\"), salt, 100_000)`。\n  4. 拼接为算法名 + 参数 + 盐 + 摘要的四段式字符串返回。\n- **注意**：docstring 写“盐为 urlsafe base64”，但实现用的是 `salt.hex()`，实际编码为十六进制。\n\n### 2.3 `verify_pa…[截断，原长 7149]
```

观察值：

```text
【系统】审批人 homework-reviewer 批准后，该动作已由系统执行了一次。结果：{"ok": true, "path": "artifacts/login-flow.md", "created": true, "bytes": 10244, "sha256": "24163efb799067b26b1ce7821ffb2d8324526854418d3c804abe9276cdf95b86"} 不要重复提交。
```

### 恢复时在任务说明末尾追加的话

```text
【系统】本次运行从检查点恢复。
- 已完成 6 步；剩余预算：10 步、29 次工具调用。
- 计划进度：read_password=done; read_session=done; read_login=done; document=done
- 已经执行并记录在案的动作不要重复提交：完全相同的写操作会被 Gate 拒绝。
- 没有需要补记的内容。
请从中断处继续完成任务。
```

### 第 7 步（本次进程内第 1 步）

工具调用 `list_dir`（tool_call_id `call_00_DRLCS2VU6Yq3zXw5zVOP2812`）：

```json
{"path": "artifacts"}
```

工具调用 `read_file`（tool_call_id `call_01_Ef0P6qw1L2OCcCCX4SZU9347`）：

```json
{"path": "artifacts/login-flow.md", "max_lines": 20}
```

观察值：

```text
[artifacts] 共 1 项
login-flow.md
[artifacts/login-flow.md | 共 208 行，显示第 1-20 行]
    1| # 登录鉴权模块调用流程说明
    2| 
    3| 本文档基于对 `src/demo_auth` 下三个模块（`password.py`、`session.py`、`login.py`）的源码阅读整理，
    4| 描述一次登录从校验密码到签发会话的完整调用链路、每个函数的输入输出，以及会话有效期判断的边界行为。
    5| 
    6| ---
    7| 
    8| ## 1. 总览
    9| 
   10| ```
   11| 调用方
   12|   │  authenticate(username, password, users=..., now=...)
   13|   ▼
   14| login.authenticate
   15|   │  1. table = DEMO_USERS if users is None else users
   16|   │  2. stored = table.get(username)          → 未命中则直接失败
   17|   │  3. verify_password(password, stored)     → 返回 False 则失败
   18|   │  4. issue_session(username, now=now)
   19|   ▼
   20| session.issue_se…[截断，原长 754]
```

token：输入 12582，输出 142

### 第 8 步（本次进程内第 2 步）

工具调用 `final_answer`（tool_call_id `call_00_5ZBa3OG0kxkxuv7P7YNa6322`）：

```json
{"answer": "已完成任务，交付物为 `artifacts/login-flow.md`（208 行，10,244 字节，本次运行产出）。\n\n文档内容结构：\n\n1. **总览**：调用链单向依赖 `login` → (`password`, `session`)，给出流程图。\n2. **password 模块**（`src/demo_auth/password.py`）\n   - `hash_password(password: str) -> str`：输入明文密码，长度 <8 或非 str 抛 `PasswordError`；用 `secrets.token_bytes(16)` 随机盐 + PBKDF2-HMAC-SHA256（100,000 次迭代）生成 `\"pbkdf2_sha256$<iter>$<salt_hex>$<digest_hex>\"`（注意 docstring 说 base64，实际是 hex）。\n   - `verify_password(password, stored) -> bool`：解析四段式哈希、校验算法名、重新派生摘要并与存储值做 `hmac.compare_digest` 常量时间比较；任何格式异常都被捕获并返回 `False`，**不抛异常**。\n3. **session 模块**（`src/demo_auth/session.py`）\n   - `issue_session(user_id, *, now=None) -> Session`：`issued_at = now or time.time()`，`expires_at = issued_at + SESSION_TTL_S(1800s)`，`token = secrets.token_urlsafe(32)`（每次唯一）。\n   - `is_active(session, *, now=None) -> bool`：实现为 `current <= expires_at`，即有效期区间是**左闭右闭 `[issued_at, expires_at]`**——`now == expires_at` 时仍返回 `True`，严格大于才失效。\n   - **边界结论**：这与 `is_active` 的 docstring（“到达 expires_at 这一刻起失效”）、`tests/test_session.py::test_session_is_invalid_at_the_expiry_instant` 的断言以及 README 的已知问题说明相冲突，属于 off-by-one 缺陷，应为 `current < expires_at`；仅影响恰好等于到期时刻，到期前后数秒的正常场景不受影响。\n4. **login 模块**（`src/demo_auth/login.py`）\n   - `authenticate(username, password, *, users=None, now=None) -> Session`：取用户表 → `table.get(username)` → 未命中或 `verify_password` 为 False 则抛 `LoginError(\"用户名或密码错误\")`（两种情况错误一致，防用户名枚举，`or` 短路使不存在用户时不做密码校验）→ 成功则 `issue_session(username, now=now)`，会话 `user_id` 即用户名。\n5. *…[截断，原长 1598]
```

观察值：

```text
已完成任务，交付物为 `artifacts/login-flow.md`（208 行，10,244 字节，本次运行产出）。

文档内容结构：

1. **总览**：调用链单向依赖 `login` → (`password`, `session`)，给出流程图。
2. **password 模块**（`src/demo_auth/password.py`）
   - `hash_password(password: str) -> str`：输入明文密码，长度 <8 或非 str 抛 `PasswordError`；用 `secrets.token_bytes(16)` 随机盐 + PBKDF2-HMAC-SHA256（100,000 次迭代）生成 `"pbkdf2_sha256$<iter>$<salt_hex>$<digest_hex>"`（注意 docstring 说 base64，实际是 hex）。
   - `verify_password(password, stored) -> bool`：解析四段式哈希、校验算法名、重新派生摘要并与存储值做 `hmac.compare_digest` 常量时间比较；任何格式异常都被捕获并返回 `False`，**不抛异常**。
3. **session 模块**（`src/demo_auth/session.py`）
   - `issue_session(user_id, *, now=None) -> Session`：`issued_at = now or time.time()`，`expires_at = issued_…[截断，原长 1564]
```

token：输入 13024，输出 698

## 人工审批

### apr-1：`write_file`

- 状态：executed；申请于第 6 步；tool_call_id `call_00_OHEqVrDwLJbD6VwBhBR43763`
- 决定：homework-reviewer（2026-12-10T16:39:05.757+00:00），备注：调用链、函数签名、常量与错误信息已对照三个模块的源码核实；边界缺陷的结论与 docstring、测试预期一致
- 执行：act-12

审批时看到的变更预览：

```diff
write_file artifacts/login-flow.md
新建文件 artifacts/login-flow.md（208 行）：
+# 登录鉴权模块调用流程说明
+
+本文档基于对 `src/demo_auth` 下三个模块（`password.py`、`session.py`、`login.py`）的源码阅读整理，
+描述一次登录从校验密码到签发会话的完整调用链路、每个函数的输入输出，以及会话有效期判断的边界行为。
+
+---
+
+## 1. 总览
+
+```
+调用方
+  │  authenticate(username, password, users=..., now=...)
+  ▼
+login.authenticate
+  │  1. table = DEMO_USERS if users is None else users
+  │  2. stored = table.get(username)          → 未命中则直接失败
+  │  3. verify_password(password, stored)     → 返回 False 则失败
+  │  4. issue_session(username, now=now)
+  ▼
+session.issue_session → Session(user_id, token, issued_at, expires_at)
+```
+
+- 依赖方向是单向的：`login` → (`password`, `session`)，`password` 与 `session` 互不依赖。
+- 密码模块只负责“哈希 / 校验”，会话模块只负责“签发 / 判活”，登录模块只负责“编排 + 错误归一化”。
+
+---
+
+## 2. password 模块：密码哈希与校验
+
+文件：`src/demo_auth/password.py`
+
+### 2.1 常量与异常
+
+| 名称 | 值 / 含义 |
+| --- | --- |
+| `PBKDF2_ITERATIONS` | `100_000`，PBKDF2 迭代次数 |
+| `SALT_BYTES` | `16`，每个哈希随机生成的盐长度（字节） |
+| `KEY_BYTES` | `32`，派生密钥长度（字节） |
+| `PasswordError` | 密码格式不合法时抛出的异常 |
+
+### 2.2 `hash_password(password: str) -> str`
+
+- **输入**：明文密码 `password`。
+- **输出**：字符串 `"pbkdf2_sha256$迭代次数$盐(hex)$哈希(hex)"`。
+- **行为**：
+  1. 校验：非 `str` 或长度 < 8 → 抛 `PasswordError("密码至少 8 个字符")`。
+  2. 用 `secrets.token_bytes(16)` 生成随机盐（因此同一密码每次哈希结果都不同）。
+  3. 计算 `pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100_000)`。
+  4. 拼接为算法名 + 参数 + 盐 + 摘要的四段式字符串返回。
+- **注意**：docstring 写“盐为 urlsafe base64”，但实现用的是 `salt.hex()`，实际编码为十六进制。
+
+### 2.3 `verify_password(password: str, stored: str) -> bool`
+
+- **输入**：待校验明文密码 `password`；已存储的哈希字符串 `stored`。
+- **输出**：`True`（匹配）/ `False`（不匹配或存储格式非法）。
+- **行为**：
+  1. `stored.split("$")` 拆成 `algorithm, iterations, salt_hex, digest_hex`。
+  2. 算法名不是 `"pbkdf2_sha256"` → 返回 `False`。
+  3. 用 `stored` 中的 `iterations`、`bytes.fromhex(salt_hex)` 重新派生摘要，再与 `digest_hex`
+     用 `hmac.compare_digest` 做**常量时间比较**。
+  4. 任何 `ValueError` / `AttributeError`（段数不对、hex 非法、迭代次数非数字、入参不是字符串等）
+     都被捕获并返回 `False`——即**校验函数不抛异常，失败一律是 `False`**。
+…[截断，原长 7101]
```

## 证据清单

| 证据 | 类别 | 对象 | 结果 | 产生于 | 有效性 |
| --- | --- | --- | --- | --- | --- |
| ev-1 | read | `src/demo_auth/password.py` | 读取 src/demo_auth/password.py 第 1-36 行 | 第 2 步，act-2 | 有效 |
| ev-2 | read | `src/demo_auth/session.py` | 读取 src/demo_auth/session.py 第 1-29 行 | 第 2 步，act-3 | 有效 |
| ev-3 | read | `src/demo_auth/login.py` | 读取 src/demo_auth/login.py 第 1-22 行 | 第 2 步，act-4 | 有效 |
| ev-4 | read | `src/demo_auth/__init__.py` | 读取 src/demo_auth/__init__.py 第 1-1 行 | 第 3 步，act-5 | 有效 |
| ev-5 | read | `README.md` | 读取 README.md 第 1-16 行 | 第 4 步，act-8 | 有效 |
| ev-6 | read | `tests/test_session.py` | 读取 tests/test_session.py 第 1-27 行 | 第 5 步，act-9 | 有效 |
| ev-7 | read | `tests/test_password.py` | 读取 tests/test_password.py 第 1-27 行 | 第 5 步，act-10 | 有效 |
| ev-8 | write | `artifacts/login-flow.md` | 写入 artifacts/login-flow.md（10244 字节，新建） | 第 6 步，act-12 | 有效 |
| ev-9 | read | `artifacts/login-flow.md` | 读取 artifacts/login-flow.md 第 1-20 行 | 第 7 步，act-14 | 有效 |

运行期间没有产生测试证据（这个任务没有要求测试）。


## 计划与完成检查

| 计划步骤 | 状态 | 支撑证据 |
| --- | --- | --- |
| read_password：阅读 password 模块，弄清密码哈希与校验方式 | completed | ev-1 |
| read_session：阅读 session 模块，弄清会话的签发与有效期判断 | completed | ev-2 |
| read_login：阅读 login 模块，弄清登录入口如何串联密码校验与签发会话 | completed | ev-3 |
| document：把调用流程写成说明文档 artifacts/login-flow.md | completed | ev-8 |

完成检查：通过——最终答复被接受的前提是计划全部完成、交付物存在且非空并且至少有一个是这次运行产出的、任务要求测试时受测内容在最后一次通过测试之后没有变化。完成迁移只发生在安全步骤边界，并且排在本步记账与停止判断之后：同一轮里预算用尽、被要求暂停或取消时，答复不采纳为完成。

## 最终答复

```text
已完成任务，交付物为 `artifacts/login-flow.md`（208 行，10,244 字节，本次运行产出）。

文档内容结构：

1. **总览**：调用链单向依赖 `login` → (`password`, `session`)，给出流程图。
2. **password 模块**（`src/demo_auth/password.py`）
   - `hash_password(password: str) -> str`：输入明文密码，长度 <8 或非 str 抛 `PasswordError`；用 `secrets.token_bytes(16)` 随机盐 + PBKDF2-HMAC-SHA256（100,000 次迭代）生成 `"pbkdf2_sha256$<iter>$<salt_hex>$<digest_hex>"`（注意 docstring 说 base64，实际是 hex）。
   - `verify_password(password, stored) -> bool`：解析四段式哈希、校验算法名、重新派生摘要并与存储值做 `hmac.compare_digest` 常量时间比较；任何格式异常都被捕获并返回 `False`，**不抛异常**。
3. **session 模块**（`src/demo_auth/session.py`）
   - `issue_session(user_id, *, now=None) -> Session`：`issued_at = now or time.time()`，`expires_at = issued_at + SESSION_TTL_S(1800s)`，`token = secrets.token_urlsafe(32)`（每次唯一）。
   - `is_active(session, *, now=None) -> bool`：实现为 `current <= expires_at`，即有效期区间是**左闭右闭 `[issued_at, expires_at]`**——`now == expires_at` 时仍返回 `True`，严格大于才失效。
   - **边界结论**：这与 `is_active` 的 docstring（“到达 expires_at 这一刻起失效”）、`tests/test_session.py::test_session_is_invalid_at_the_expiry_instant` 的断言以及 README 的已知问题说明相冲突，属于 off-by-one 缺陷，应为 `current < expires_at`；仅影响恰好等于到期时刻，到期前后数秒的正常场景不受影响。
4. **login 模块**（`src/demo_auth/login.py`）
   - `authenticate(username, password, *, users=None, now=None) -> Session`：取用户表 → `table.get(username)` → 未命中或 `verify_password` 为 False 则抛 `LoginError("用户名或密码错误")`（两种情况错误一致，防用户名枚举，`or` 短路使不存在用户时不做密码校验）→ 成功则 `issue_session(username, now=now)`，会话 `user_id` 即用户名。
5. **完整时序与失败路径汇总**：含"登录前必须先 `hash_password` 填充用户表"的前置条件（`DEMO_USERS` 默认空字典）、三种失败路径与函数签名/输入输出快速参考表。
```

## 产物与 Diff

### `artifacts/login-flow.md`

新文件，由模型生成、经审批后写入：

```text
# 登录鉴权模块调用流程说明

本文档基于对 `src/demo_auth` 下三个模块（`password.py`、`session.py`、`login.py`）的源码阅读整理，
描述一次登录从校验密码到签发会话的完整调用链路、每个函数的输入输出，以及会话有效期判断的边界行为。

---

## 1. 总览

```
调用方
  │  authenticate(username, password, users=..., now=...)
  ▼
login.authenticate
  │  1. table = DEMO_USERS if users is None else users
  │  2. stored = table.get(username)          → 未命中则直接失败
  │  3. verify_password(password, stored)     → 返回 False 则失败
  │  4. issue_session(username, now=now)
  ▼
session.issue_session → Session(user_id, token, issued_at, expires_at)
```

- 依赖方向是单向的：`login` → (`password`, `session`)，`password` 与 `session` 互不依赖。
- 密码模块只负责“哈希 / 校验”，会话模块只负责“签发 / 判活”，登录模块只负责“编排 + 错误归一化”。

---

## 2. password 模块：密码哈希与校验

文件：`src/demo_auth/password.py`

### 2.1 常量与异常

| 名称 | 值 / 含义 |
| --- | --- |
| `PBKDF2_ITERATIONS` | `100_000`，PBKDF2 迭代次数 |
| `SALT_BYTES` | `16`，每个哈希随机生成的盐长度（字节） |
| `KEY_BYTES` | `32`，派生密钥长度（字节） |
| `PasswordError` | 密码格式不合法时抛出的异常 |

### 2.2 `hash_password(password: str) -> str`

- **输入**：明文密码 `password`。
- **输出**：字符串 `"pbkdf2_sha256$迭代次数$盐(hex)$哈希(hex)"`。
- **行为**：
  1. 校验：非 `str` 或长度 < 8 → 抛 `PasswordError("密码至少 8 个字符")`。
  2. 用 `secrets.token_bytes(16)` 生成随机盐（因此同一密码每次哈希结果都不同）。
  3. 计算 `pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100_000)`。
  4. 拼接为算法名 + 参数 + 盐 + 摘要的四段式字符串返回。
- **注意**：docstring 写“盐为 urlsafe base64”，但实现用的是 `salt.hex()`，实际编码为十六进制。

### 2.3 `verify_password(password: str, stored: str) -> bool`

- **输入**：待校验明文密码 `password`；已存储的哈希字符串 `stored`。
- **输出**：`True`（匹配）/ `False`（不匹配或存储格式非法）。
- **行为**：
  1. `stored.split("$")` 拆成 `algorithm, iterations, salt_hex, digest_hex`。
  2. 算法名不是 `"pbkdf2_sha256"` → 返回 `False`。
  3. 用 `stored` 中的 `iterations`、`bytes.fromhex(salt_hex)` 重新派生摘要，再与 `digest_hex`
     用 `hmac.compare_digest` 做**常量时间比较**。
  4. 任何 `ValueError` / `AttributeError`（段数不对、hex 非法、迭代次数非数字、入参不是字符串等）
     都被捕获并返回 `False`——即**校验函数不抛异常，失败一律是 `False`**。
- **注意**：迭代次数来自存储串本身，不是常量 `PBKDF2_ITERATIONS`，便于将来轮换强度。

---

## 3. session 模块：会话签发与有效期判断

文件：`src/demo_auth/session.py`

### 3.1 常量与数据结构

| 名称 | 值 / 含义 |
| --- | --- |
| `SESSION_TTL_S` | `30 * 60` = 1800 秒（30 分钟） |
| `Session` | `@dataclass(frozen=True)`，不可变；字段 `user_id: str`、`token: str`、`issued_at: float`、`expires_at: float`（均为 Unix 秒） |

### 3.2 `issue_session(user_id: str, *, now: float | None = None) -> Session`

- **输入**：
  - `user_id`：已通过鉴权的用户标识。
  - `now`（仅关键字，可选）：注入的时间戳；为 `None` 时取 `time.time()`。
- **输出**：一个新的 `Session` 实例。
- **行为**：
  - `issued_at = time.time() if now is None else now`
  - `expires_at = issued_at + SESSION_TTL_S`
  - `token = secrets.token_urlsafe(32)`，每次调用都重新生成，因此**同一用户同一时刻的两次签发 token 也不同**。
- **说明**：`now` 参数是可测试性设计，让调用方（和测试）可以完全控制时间，函数内部不读取其它时间源。

### 3.3 `is_active(session: Session, *, now: float | None = None) -> bool`

- **输入**：待判断的 `session`；`now`（可选，默认 `time.time()`）。
- **输出**：`True` 表示仍然有效，`False` 表示已失效。
- **实现**：`return current <= session.expires_at`

#### 有效期判断的边界行为（重点）

以 `issued_at = 1000.0`、`SESSION_TTL_S = 1800` 为例，`expires_at = 2800.0`：

| `now` | 当前实现 `current <= expires_at` | 结论 |
| --- | --- | --- |
| `1000.0`（刚签发） | `True` | 有效 |
| `2799.0`（到期前 1 秒） | `True` | 有效 |
| **`2800.0`（正好等于 `expires_at`）** | **`True`** | **当前实现判为“有效”** |
| `2801.0`（到期后 1 秒） | `False` | 失效 |

关键结论：**区间是左闭右闭的 `[issued_at, expires_at]`**，到期那一瞬间仍被判为有效，
失效实际发生在 `now > expires_at` 之后（严格大于）。

这与代码自身的三处描述相矛盾：

1. `is_active` 的 docstring 写“到达 `expires_at` 这一刻起失效”——即语义上应为 `current < expires_at`；
2. `tests/test_session.py::test_session_is_invalid_at_the_expiry_instant` 断言
   `not is_active(session, now=session.expires_at)`；
3. `README.md` 也把“会话在到期那一刻是否仍然有效，实现与测试的预期不一致”列为已知问题。

也就是说：实现应改为 `current < session.expires_at` 才能与文档和测试一致；当前是一处**差一（off-by-one）
边界缺陷**，正常 TTL 场景（到期前后数秒）不受影响，仅在 `now` 恰好等于 `expires_at` 时表现相反。
另外，`token` 本身是随机串、`Session` 不可变，判活完全依赖时间比较，不涉及签名或存储查询。

---

## 4. login 模块：登录入口

文件：`src/demo_auth/login.py`

### 4.1 数据与异常

| 名称 | 含义 |
| --- | --- |
| `DEMO_USERS: dict[str, str]` | 演示用用户表：用户名 → 密码哈希（应由 `hash_password` 生成），默认为空字典 |
| `LoginError` | 用户不存在或密码错误时抛出；**两种情况给出相同错误信息**，避免用户名枚举 |

### 4.2 `authenticate(username: str, password: str, *, users: dict[str, str] | None = None, now: float | None = None) -> Session`

- **输入**：
  - `username`、`password`：登录凭据。
  - `users`（仅关键字，可选）：用户表覆盖，`None` 时用 `DEMO_USERS`。
  - `now`（仅关键字，可选）：签发会话时使用的时间戳，透传给 `issue_session`。
- **输出**：成功时返回 `Session`；失败时抛 `LoginError("用户名或密码错误")`，无返回值。
- **行为（按执行顺序）**：
  1. `table = DEMO_USERS if users is None else users`；
  2. `stored = table.get(username)`；
  3. 若 `stored is None` **或** `verify_password(password, stored)` 为 `False` → 抛 `LoginError`；
     （`or` 短路：用户不存在时不会执行密码校验）
  4. 否则 `return issue_session(username, now=now)` —— 会话的 `user_id` 就是登录用户名。
- **安全设计**：不区分“用户不存在”与“密码错误”，对外只暴露一种失败；
  密码比较走 `verify_password` 的常量时间比较。

---

## 5. 完整调用流程（时序）

```
authenticate("alice", "correct horse battery", users=TABLE, now=1000.0)
  │
  ├─ table.get("alice") ─────────────► stored = "pbkdf2_sha256$100000$<salt>$<digest>"
  │    └─ 未命中 → raise LoginError  ✗ 结束
  │
  ├─ verify_password("correct horse battery", stored)
  │    ├─ split("$") → 4 段；算法名校验
  │    ├─ pbkdf2_hmac("sha256", pwd, salt, 100000) → candidate
  │    └─ hmac.compare_digest(candidate.hex(), digest_hex)
  │         └─ False → raise LoginError  ✗ 结束
  │
  └─ issue_session("alice", now=1000.0)
       ├─ issued_at = 1000.0
       ├─ expires_at = 1000.0 + 1800 = 2800.0
       └─ token = secrets.token_urlsafe(32)
            │
            ▼
      Session(user_id="alice", token=..., issued_at=1000.0, expires_at=2800.0)

后续请求：is_active(session, now=...) → now <= 2800.0 为 True（边界处与文档/测试冲突，见 §3.3）
```

### 前置条件

登录前必须先有 `users` 表里的哈希，即先调用一次 `hash_password(password)` 并把结果存入表
（`DEMO_USERS` 默认是空字典，故不做注入时任何登录都会失败）。

### 失败路径汇总

| 情况 | 触发点 | 结果 |
| --- | --- | --- |
| 用户名不在表中 | `table.get` 返回 `None` | `LoginError` |
| 密码不匹配 | `verify_password` 返回 `False` | `LoginError` |
| 哈希串格式损坏 | `verify_password` 内部异常被捕获 → `False` | `LoginError` |
| 两者都通过 | `issue_session` | 返回新的 `Session` |

---

## …[截断，原长 6857]
```

## 独立复核（导出时在 Harness 之外做的检查）

- 通过：`artifacts/login-flow.md` 现在在磁盘上，内容的 sha256 为 `24163efb799067b26b1ce7821ffb2d8324526854418d3c804abe9276cdf95b86`，与状态里记录的写入结果一致
- 通过：运行开始时工作区里有 8 个文件；其余 8 个都与运行开始时一致（tests/ 下 2 个）；运行期间新增 1 个：artifacts/login-flow.md
- 通过：说明文档 `artifacts/login-flow.md` 对照样例源码核对（文件、模块.函数、调用链的顺序、数值、错误信息、边界比较、测试名）：全部一致

## Checkpoint 清单

| 存档 | 原因 | 已完成步数 | 状态 |
| --- | --- | --- |
| #1 | start | 0 | running |
| #2 | step | 1 | running |
| #3 | step | 2 | running |
| #4 | step | 3 | running |
| #5 | step | 4 | running |
| #6 | step | 5 | running |
| #7 | approval_requested | 6 | waiting_approval |
| #8 | resume | 6 | running |
| #9 | step | 7 | running |
| #10 | completed | 8 | completed |

每次恢复都是一个新进程：从最近一次存档读回完整业务状态与对话记忆，并先核对现场（结果不明的动作、工作区摘要）再继续。
