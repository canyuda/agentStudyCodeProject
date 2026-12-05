# demo-auth（示例工作区）

一个很小的登录鉴权模块，故意留了一个边界缺陷，供 Guarded Harness 的两类仓库任务使用：

- **代码理解**（任务 `understand_login`）：读代码，写出 `artifacts/login-flow.md`。
- **测试修复**（任务 `fix_session_expiry`）：`tests/test_session.py` 有一个边界用例失败，修复 `src/demo_auth` 并通过测试。

模块一览：

| 模块 | 职责 |
| --- | --- |
| `src/demo_auth/password.py` | 密码哈希与校验（PBKDF2，常量时间比较） |
| `src/demo_auth/session.py` | 会话签发与有效期判断 |
| `src/demo_auth/login.py` | 登录入口：校验密码 → 签发会话 |

已知问题：会话在到期那一刻是否仍然有效，实现与测试的预期不一致。
