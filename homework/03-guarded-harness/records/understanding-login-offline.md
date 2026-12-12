# 代码理解任务的离线演练记录

任务 `understand_login`：阅读 `src/demo_auth` 下的三个模块，把调用流程写成说明文档 `artifacts/login-flow.md`。
策略与任务配置用仓库自带的 `config/policy.yaml`、`config/tasks.yaml`（原样复制到临时目录，工作区因此落在样例仓库 `examples/login_demo` 的副本上）。
模型由 JSON 剧本代替（`examples/scripts/understand_login.start.json`、`understand_login.resume.json`，不花 token），每一步是独立进程。

**步骤 1：第一个进程：一轮读完三个模块，申请写说明文档，停在等待审批**（退出码 2）

```text
run: run-28ef7167dce2   任务: understand_login
状态: 等待人工审批（停止原因: waiting_approval）
预算: 步数 2/16，工具调用 4/40，token 520/300000
动作: 共 5 条（成功 4，待审批 1，结果不明 0）
证据: 有效 3 条（读取 3，写入 0，测试 0），失效 0 条
计划:
  [x] read_password: 阅读 password 模块，弄清密码哈希与校验方式
  [x] read_session: 阅读 session 模块，弄清会话的签发与有效期判断
  [x] read_login: 阅读 login 模块，弄清登录入口如何串联密码校验与签发会话
  [ ] document: 把调用流程写成说明文档 artifacts/login-flow.md
待审批:
  apr-1  write_file artifacts/login-flow.md
    新建文件 artifacts/login-flow.md（27 行）：
    +# 登录鉴权模块调用流程
    +
    +说明对象：`src/demo_auth/` 下的 `password.py`、`session.py`、`login.py`。
    +
    +## 模块与函数
    +
    +| 函数 | 输入 | 输出 / 异常 |
    +| --- | --- | --- |
    +| `password.hash_password(password)` | 明文密码 | 「算法$迭代次数$盐$哈希」字符串：PBKDF2-SHA256，100000 次迭代，16 字节盐；密码不是字符串或少于 8 个字符时抛 `PasswordError`（错误信息：密码至少 8 个字符） |
    +| `password.verify_password(password, stored)` | 明文密码、存储的哈希字符串 | `bool`：常量时间比较；存储格式不合法或算法名不是 `pbkdf2_sha256` 时返回 `False` |
    +| `session.issue_session(user_id, *, now)` | 用户名、签发时刻（缺省取当前时间） | `Session`：`issued_at = now`，`expires_at = issued_at + SESSION_TTL_S`（30 分钟），`token` 是随机串 |
    +| `session.is_active(session, *, now)` | 会话、当前时刻（缺省取当前时间） | `bool`：当前时刻是否仍在有效期内 |
    +| `login.authenticate(username, password, *, users, now)` | 用户名、明文密码、用户表（缺省为 `DEMO_USERS`）、时刻 | 成功返回签发的 `Session`；失败抛 `LoginError("用户名或密码错误")` |
    +
    +## 一次登录的调用流程
    +
    +调用链：`login.authenticate` → `password.verify_password` → `session.issue_session`。
    +
    +1. `authenticate` 在用户表 `users`（缺省为模块级的 `DEMO_USERS`）里查 `username` 对应的密码哈希。
    +2. 用户不存在，或 `verify_password(password, stored)` 返回 `False`：抛出同一条 `LoginError("用户名或密码错误")`，不区分是哪一项出错。
    +3. 校验通过：调用 `issue_session(username, now=now)` 签发会话并返回。
    +
    +## 有效期判断的边界行为
    +
    +`session.is_active` 的函数文档约定「到达 expires_at 这一刻起失效」，当前实现却是 `current <= session.expires_at`：
    +到达 `expires_at` 这一刻会话仍然被判定为有效，与约定不一致——`tests/test_session.py` 里的边界用例
    +`test_session_is_invalid_at_the_expiry_instant` 因此失败。
下一步: 先 approvals <run_id> 查看变更预览，再 approve 或 reject <run_id> <approval_id> --by 名字，最后 resume <run_id>
```

> 策略是仓库自带的 config/policy.yaml：写操作一律需要人工审批。三个模块在同一轮里读完（3 条读取证据），模型随后申请写 artifacts/login-flow.md——任务授权了 write_file，这个申请成立；文件要等批准之后才写入。

**步骤 2：人工查看待审批的动作与将要写入的内容**（退出码 0）

```text
apr-1  write_file artifacts/login-flow.md
  新建文件 artifacts/login-flow.md（27 行）：
  +# 登录鉴权模块调用流程
  +
  +说明对象：`src/demo_auth/` 下的 `password.py`、`session.py`、`login.py`。
  +
  +## 模块与函数
  +
  +| 函数 | 输入 | 输出 / 异常 |
  +| --- | --- | --- |
  +| `password.hash_password(password)` | 明文密码 | 「算法$迭代次数$盐$哈希」字符串：PBKDF2-SHA256，100000 次迭代，16 字节盐；密码不是字符串或少于 8 个字符时抛 `PasswordError`（错误信息：密码至少 8 个字符） |
  +| `password.verify_password(password, stored)` | 明文密码、存储的哈希字符串 | `bool`：常量时间比较；存储格式不合法或算法名不是 `pbkdf2_sha256` 时返回 `False` |
  +| `session.issue_session(user_id, *, now)` | 用户名、签发时刻（缺省取当前时间） | `Session`：`issued_at = now`，`expires_at = issued_at + SESSION_TTL_S`（30 分钟），`token` 是随机串 |
  +| `session.is_active(session, *, now)` | 会话、当前时刻（缺省取当前时间） | `bool`：当前时刻是否仍在有效期内 |
  +| `login.authenticate(username, password, *, users, now)` | 用户名、明文密码、用户表（缺省为 `DEMO_USERS`）、时刻 | 成功返回签发的 `Session`；失败抛 `LoginError("用户名或密码错误")` |
  +
  +## 一次登录的调用流程
  +
  +调用链：`login.authenticate` → `password.verify_password` → `session.issue_session`。
  +
  +1. `authenticate` 在用户表 `users`（缺省为模块级的 `DEMO_USERS`）里查 `username` 对应的密码哈希。
  +2. 用户不存在，或 `verify_password(password, stored)` 返回 `False`：抛出同一条 `LoginError("用户名或密码错误")`，不区分是哪一项出错。
  +3. 校验通过：调用 `issue_session(username, now=now)` 签发会话并返回。
  +
  +## 有效期判断的边界行为
  +
  +`session.is_active` 的函数文档约定「到达 expires_at 这一刻起失效」，当前实现却是 `current <= session.expires_at`：
  +到达 `expires_at` 这一刻会话仍然被判定为有效，与约定不一致——`tests/test_session.py` 里的边界用例
  +`test_session_is_invalid_at_the_expiry_instant` 因此失败。

处理后执行: approve 或 reject <run_id> <approval_id> --by 名字
```

**步骤 3：人工批准（另一个进程，不需要模型）**（退出码 2）

```text
已批准 apr-1：write_file artifacts/login-flow.md（由系统在 resume 时执行一次）
run: run-28ef7167dce2   任务: understand_login
状态: 等待人工审批（停止原因: waiting_approval）
预算: 步数 2/16，工具调用 4/40，token 520/300000
动作: 共 5 条（成功 4，已批准待执行 1，结果不明 0）
证据: 有效 3 条（读取 3，写入 0，测试 0），失效 0 条
计划:
  [x] read_password: 阅读 password 模块，弄清密码哈希与校验方式
  [x] read_session: 阅读 session 模块，弄清会话的签发与有效期判断
  [x] read_login: 阅读 login 模块，弄清登录入口如何串联密码校验与签发会话
  [ ] document: 把调用流程写成说明文档 artifacts/login-flow.md
下一步: 已批准的动作由系统在 resume 时各执行一次：resume <run_id>
```

**步骤 4：第二个进程：系统执行已批准的写入，模型提交最终答复，通过完成验收**（退出码 0）

```text
run: run-28ef7167dce2   任务: understand_login
状态: 已完成（停止原因: completed）
预算: 步数 3/16，工具调用 5/40，token 780/300000
动作: 共 7 条（成功 6，审批已结束的申请 1，结果不明 0）
证据: 有效 4 条（读取 3，写入 1，测试 0），失效 0 条
计划:
  [x] read_password: 阅读 password 模块，弄清密码哈希与校验方式
  [x] read_session: 阅读 session 模块，弄清会话的签发与有效期判断
  [x] read_login: 阅读 login 模块，弄清登录入口如何串联密码校验与签发会话
  [x] document: 把调用流程写成说明文档 artifacts/login-flow.md
最终答复:
  调用流程说明已写入 artifacts/login-flow.md：authenticate → verify_password → issue_session；is_active 的到期边界判断有缺陷。
```

**步骤 5：按 tool_call_id 还原这次写入的决策链：路径检查 → 门禁判定 → 申请审批 → 人工批准 → 执行 → 收尾**（退出码 0）

```text
20	2026-12-10T16:48:00.429+00:00	sandbox_check	sandbox	allow	PATH_WRITABLE	call-06284aaf-2-1	write_file	{"message": "路径在工作区允许范围内", "real_path": "artifacts/login-flow.md"}
21	2026-12-10T16:48:00.429+00:00	gate_decision	gate	need_approval	APPROVAL_REQUIRED	call-06284aaf-2-1	write_file	{"errors": [], "message": "该动作需要人工审批，尚未执行", "repeat_count": 1, "risk": "write"}
22	2026-12-10T16:48:00.429+00:00	approval_requested	gate	need_approval	APPROVAL_REQUIRED	call-06284aaf-2-1	write_file	{"approval_id": "apr-1", "bound_digest": "906fa3c0280748c3cbac11946e7e6ec7b5cccff06fe43136244c5e1360f7ba2d", "risk": "write", "summary": "write_file artifacts/login-flow.md\n新建文件 artifacts/login-flow.md（27 行）：\n+# 登录鉴权模块调用流程\n+\n+说明对象：`src/demo_auth/` 下的 `password.py`、`session.py`、`login.py`。\n+\n+## 模块与函数\n+\n+| 函数 | 输入 | 输出 / 异常 |\n+| --- | --- | --- |\n+| `password.hash_password(password)` | 明文…
25	2026-12-10T16:48:01.155+00:00	approval_decided	homework-reviewer	approved	APPROVAL_REQUIRED	call-06284aaf-2-1	write_file	{"approval_id": "apr-1", "note": "文档内容与源码一致"}
27	2026-12-10T16:48:01.535+00:00	sandbox_check	sandbox	allow	PATH_WRITABLE	call-06284aaf-2-1	write_file	{"message": "路径在工作区允许范围内", "real_path": "artifacts/login-flow.md"}
28	2026-12-10T16:48:01.535+00:00	gate_decision	gate	allow	OK	call-06284aaf-2-1	write_file	{"errors": [], "message": "放行", "repeat_count": 0, "risk": "write"}
29	2026-12-10T16:48:01.537+00:00	execution_started	harness	allow	OK	call-06284aaf-2-1	write_file	{"action_id": "act-6", "approval_id": "apr-1"}
30	2026-12-10T16:48:01.539+00:00	execution_finished	harness	SUCCEEDED	OK	call-06284aaf-2-1	write_file	{"action_id": "act-6", "approval_id": "apr-1", "evidence_id": "ev-4", "result_digest": "b21ddd149daf6c6a2a691182da23e0b577292b5bd1b03cefeb1a503bbaca141d"}
```

**步骤 6：列出全部存档**（退出码 0）

```text
#1  2026-12-10T16:48:00.411+00:00  原因: start  已完成步数: 0  状态: running
#2  2026-12-10T16:48:00.427+00:00  原因: step  已完成步数: 1  状态: running
#3  2026-12-10T16:48:00.432+00:00  原因: approval_requested  已完成步数: 2  状态: waiting_approval
#4  2026-12-10T16:48:01.544+00:00  原因: resume  已完成步数: 2  状态: running
#5  2026-12-10T16:48:01.554+00:00  原因: completed  已完成步数: 3  状态: completed
```

> 三个模型轮次（读取、申请、最终答复），每个安全边界一份存档；系统代为执行的那次写入不算模型轮次。

## 产出的说明文档（`artifacts/login-flow.md`）

```text
# 登录鉴权模块调用流程

说明对象：`src/demo_auth/` 下的 `password.py`、`session.py`、`login.py`。

## 模块与函数

| 函数 | 输入 | 输出 / 异常 |
| --- | --- | --- |
| `password.hash_password(password)` | 明文密码 | 「算法$迭代次数$盐$哈希」字符串：PBKDF2-SHA256，100000 次迭代，16 字节盐；密码不是字符串或少于 8 个字符时抛 `PasswordError`（错误信息：密码至少 8 个字符） |
| `password.verify_password(password, stored)` | 明文密码、存储的哈希字符串 | `bool`：常量时间比较；存储格式不合法或算法名不是 `pbkdf2_sha256` 时返回 `False` |
| `session.issue_session(user_id, *, now)` | 用户名、签发时刻（缺省取当前时间） | `Session`：`issued_at = now`，`expires_at = issued_at + SESSION_TTL_S`（30 分钟），`token` 是随机串 |
| `session.is_active(session, *, now)` | 会话、当前时刻（缺省取当前时间） | `bool`：当前时刻是否仍在有效期内 |
| `login.authenticate(username, password, *, users, now)` | 用户名、明文密码、用户表（缺省为 `DEMO_USERS`）、时刻 | 成功返回签发的 `Session`；失败抛 `LoginError("用户名或密码错误")` |

## 一次登录的调用流程

调用链：`login.authenticate` → `password.verify_password` → `session.issue_session`。

1. `authenticate` 在用户表 `users`（缺省为模块级的 `DEMO_USERS`）里查 `username` 对应的密码哈希。
2. 用户不存在，或 `verify_password(password, stored)` 返回 `False`：抛出同一条 `LoginError("用户名或密码错误")`，不区分是哪一项出错。
3. 校验通过：调用 `issue_session(username, now=now)` 签发会话并返回。

## 有效期判断的边界行为

`session.is_active` 的函数文档约定「到达 expires_at 这一刻起失效」，当前实现却是 `current <= session.expires_at`：
到达 `expires_at` 这一刻会话仍然被判定为有效，与约定不一致——`tests/test_session.py` 里的边界用例
`test_session_is_invalid_at_the_expiry_instant` 因此失败。
```

## 独立复核（导出时在 Harness 之外做的检查）

- 通过：说明文档 `artifacts/login-flow.md` 对照样例源码核对（文件、模块.函数、调用链的顺序、数值、错误信息、边界比较、测试名）：全部一致——源文件 3 个、函数 5 个、调用边 2 条、数值 4 个、错误信息 2 条、边界比较 1 处，引用的测试名都真实存在
- 通过：在样例副本里独立执行它的测试命令：退出码 1，最后一行 `1 failed, 9 passed in 0.09s`；失败的用例：test_session_is_invalid_at_the_expiry_instant；文档里点名「因此失败」的用例：test_session_is_invalid_at_the_expiry_instant——文档的结论（到达 expires_at 那一刻会话仍被判为有效）对着未改动的样例成立
- 通过：状态里有效的写入证据 1 条（ev-4），文件哈希与磁盘上的 `artifacts/login-flow.md` 一致
- 通过：审批单 apr-1 由 `homework-reviewer` 批准，当前状态 `executed`（单次使用，已消耗）
- 通过：审计日志共 38 条事件，哈希链校验通过
