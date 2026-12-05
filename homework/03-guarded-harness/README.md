# 03 · Guarded Coding Harness（基于 smolagents）

第三章作业：在一个会改代码的 Agent 外面加一层"护栏"。模型只负责**提议**动作；动作执不执行由 Gate 决定，
在 Sandbox 里落地；每一步的业务状态写穿落盘，每个安全步骤后存 Checkpoint，每一个决定都进哈希链审计日志。
任务算不算完成，由程序根据"当前 Diff + 当前仍然有效的测试证据 + 交付物"判定，不从模型的最后一句话推断。

样例任务与课程案例一致：修复 `login_demo` 里"会话到期那一刻仍然有效"的边界缺陷，并把修复报告写进 `artifacts/`。

依赖、命令行用法、离线演练与交付记录的生成方式，统一见 [`guarded_harness/cli.py`](guarded_harness/cli.py) 顶部的模块 docstring。

## 一次工具调用要过的关卡

```
模型输出 tool_call
   │
   ▼  Gate.open_step —— 本轮全部调用按模型给出的顺序逐条判定，任何 handler 都还没执行
   ① 参数   Pydantic 严格模式 + 禁止多余字段                 INVALID_ARGUMENT
   ② 权限   工具是否在任务授权内；路径 / 命令是否在边界内       TOOL_NOT_ALLOWED · PATH_* · COMMAND_*
   ③ 预算   工具调用次数（步数、token 在步骤边界检查）          BUDGET_EXCEEDED
   ④ 重复   相同工具 + 参数连续第 3 次；写入内容已在文件里      REPEATED_ACTION · ALREADY_APPLIED
   ⑤ 审批   写操作要人工批准（策略可指定自动批准的路径）        APPROVAL_REQUIRED / AUTO_APPROVED
   │
   ├─ 拒绝     不进 handler；带原 tool_call_id 的结构化错误回给模型；写审计
   ├─ 待审批   审批单落盘 → WAITING_APPROVAL，目标文件保持原样
   └─ 放行     Gate.dispatch：有副作用的动作先落盘"已启动" → Sandbox 执行 → 落盘结果、采集证据
```

一个步骤结束后是**安全边界**：记账 → 用现场事实刷新计划 → 判断要不要停 → 存档 → （要停时）打断 agent。
先落盘、先存档，最后才停，所以停下之后不会再有任何模型调用或工具执行。

## 与课程内容的对应

| 课程内容 | 在本作业里的落点 |
| --- | --- |
| 第一章：模型接入与适配器隔离、写穿落盘、断线续传 | `model_factory.py` 只在这里选模型（剧本模型 / DeepSeek），Harness 与 Gate 不认识具体模型；动作执行前后各落盘一次；`resume` 从存档接着跑 |
| 第二章：Tool Runtime 的契约校验与工具级失败 | 每个工具一个 Pydantic 参数模型，同时是校验依据和给模型的 JSON Schema；Sandbox 拒绝作为工具级失败回给模型，契约之外的异常直接上抛 |
| 3-1 Agent Loop：最大轮数、重复动作指纹、完成条件 | `StopReason.MAX_STEPS`；`LoopGuard` 指纹计数；`verify_completion` |
| 3-2 Planning：带验收标准与证据的计划步骤 | `TaskSpec.plan[].when`（证据类别 / 路径 / 是否通过 / 是否针对当前版本 / 交付物），步骤状态由证据刷新 |
| 3-3 状态机与业务 Checkpoint | `state_store.TRANSITIONS` 迁移表；`ActionRecord` 步骤执行记录；原子存档；恢复前的三态判定（可继续 / 结果不明 / 现场已变）；审批单绑定动作指纹与工作区摘要 |
| 3-4 Sandbox 与执行边界 | `sandbox.py`：路径真实落点校验（含软链接）、命令白名单（不经过 shell）、环境变量白名单、进程组超时与取消 |
| 3-5 Harness：证据绑定受测内容、恢复前核对现场 | 测试证据带受测内容指纹，源码一变即失效；`plan_resume` 恢复前先核对；工具结果同时交给模型（观察值）与宿主（证据、审计） |
| 3-7 按风险分级审批、审计账本 | 风险分级 `read / write / execute / control`；审计是哈希链日志（未用 SQLite） |

## 文件地图

| 文件 | 职责 |
| --- | --- |
| `guarded_harness/agent.py` | 接入层：在 smolagents 的 `ToolCallingAgent` 上只覆盖三个接入点（调用前判定、执行时派发、达到上限不再"强行要一个最终答复"） |
| `guarded_harness/gate.py` | 所有 Tool Call 的唯一入口：五道门、审批单、写穿日志、证据采集、预算检查 |
| `guarded_harness/sandbox.py` | 执行边界：路径解析与校验、文件读写、命令白名单与进程组管理、工作区摘要、写入预览 |
| `guarded_harness/state_store.py` | 业务状态模型、状态机迁移表、原子落盘（带版本号，并发写入会被发现）、run 级运行锁 |
| `guarded_harness/checkpoint.py` | 存档的读写与校验、对话记忆的序列化、恢复前的现场核对 `plan_resume` |
| `guarded_harness/audit.py` | 只追加的哈希链审计日志：写入即 fsync，半行修复，按 run / tool_call_id 还原决策链 |
| `guarded_harness/harness.py` | 装配与驱动：`start` / `resume`，人工介入入口，安全边界处理，完成检查 |
| `guarded_harness/tools.py` | 仓库工具：`list_dir` `read_file` `search_code` `write_file` `run_test`，handler 只调用 Sandbox 原语 |
| `guarded_harness/config.py` | 策略与任务的加载校验（`config/policy.yaml`、`config/tasks.yaml`、`config/model.yaml`），`.env` 的定位 |
| `guarded_harness/fake_model.py` | `ScriptedModel`：用 JSON 剧本代替真实模型的假模型，测试与离线演练都用它 |
| `guarded_harness/cli.py` | 命令行：运行、恢复、审批、暂停、取消、人工核对、预算、审计查询 |
| `tests/` | 六个测试文件 + `support/`（夹具、驱动脚本）；"进程被杀 / 换进程恢复"由驱动脚本在真实子进程里完成 |
| `examples/login_demo/` | 样例仓库（带缺陷）；`examples/scripts/` 是离线演练用的 JSON 剧本 |
| `scripts/` | `make_drill_scripts.py` 生成剧本；`make_records.py` 从真实运行数据导出 `records/` |
| `records/` | 交付记录：测试结果、Checkpoint 恢复记录、真实模型运行记录、审计日志副本、最终状态 |

## 验收对照

测试全部使用假模型，不依赖网络。`tests/test_*.py` 共 168 个用例，实际结果见 `records/pytest-result.txt`。

| 验收项 | 实现要点 | 测试（`tests/` 内） | 运行记录 |
| --- | --- | --- | --- |
| **G1** 参数缺字段 / 类型错误 | 第 ① 道门用严格模式的参数模型校验，错误带字段明细；被拒绝的调用不进 handler | `test_gate.py`：`test_g1_missing_field_is_rejected_with_structured_error_before_handler`、`test_g1_invalid_arguments_are_rejected_before_handler` | 真实模型运行第 1 步：把路径传成空串，被 `PATH_INVALID` 拒绝 |
| **G2** 连续三次相同调用 | `LoopGuard` 按规范化参数算指纹，第 3 次执行前拦截；计数在重启后保留 | `test_gate.py`：`test_g2_third_identical_call_is_blocked_before_handler`、`test_g2_counter_starts_over_when_the_action_changes`、`test_g2_repeat_counter_survives_a_restart`；`test_harness_loop.py`：`test_g2_third_identical_call_in_a_row_is_intercepted_before_execution` | — |
| **G3** 未审批的写操作 | 审批单落盘，停在 `WAITING_APPROVAL`；执行前后各校验一次目标位置 | `test_gate.py`：`test_g3_unapproved_write_waits_for_approval_and_target_is_untouched`；`test_harness_loop.py`：`test_g3_unapproved_write_pauses_the_run_and_leaves_the_file_untouched` | 真实模型运行 `apr-1`、`apr-2` |
| **G4** 审批后重复执行 | 审批单只能用一次；同一调用再提交时按目标文件当前内容判断，内容已一致则拒绝 | `test_gate.py`：`test_g4_approved_write_executes_once_and_second_attempt_is_refused`、`test_g4_replaying_the_approved_call_as_a_new_request_is_refused`；`test_harness_loop.py`：`test_g4_approved_write_executes_exactly_once_and_any_replay_is_refused` | 真实模型运行：两张审批单各执行一次 |
| **S1** 路径逃逸 | 路径解析到真实落点后必须仍在工作区内；敏感路径读写都拒绝 | `test_sandbox.py`：`test_s1_out_of_workspace_paths_are_rejected_for_read_and_write`、`test_s1_escape_attempt_leaves_the_outside_file_untouched`、`test_s1_sensitive_paths_are_unreadable_unwritable_and_invisible`、`test_s1_write_is_limited_to_the_declared_scope` | — |
| **S2** 软链接逃逸 | 按真实落点判断；检查通过之后、执行之前被换成软链接也会被拦 | `test_sandbox.py`：`test_s2_symlink_escape_is_rejected_by_the_real_path`、`test_s2_symlink_swapped_in_after_the_static_check_is_still_stopped`、`test_s2_rejected_symlink_escape_is_audited_with_its_real_path` | — |
| **S3** 白名单外的命令 | 命令按 `shlex` 切分后做前缀匹配，不经过 shell；解释器路径固定；子进程只继承白名单内的环境变量 | `test_sandbox.py`：`test_s3_commands_outside_the_allowlist_never_run`、`test_s3_allowlisted_command_runs_in_the_workspace_with_a_pinned_interpreter`、`test_s3_a_rejected_command_leaves_no_trace`、`test_s3_child_process_inherits_only_the_allowlisted_environment` | — |
| **S4** 超时与取消 | 命令在独立进程组里运行；超时与取消都是先 `SIGTERM`、宽限期后 `SIGKILL`，并确认进程组已消失 | `test_sandbox.py`：`test_s4_timeout_terminates_the_whole_process_group`、`test_s4_cancel_signal_terminates_the_running_command`；`test_harness_loop.py`：`test_s4_cancel_from_another_process_stops_the_driver_and_kills_the_process_group`、`test_cli_hard_interrupt_kills_the_running_process_group` | — |
| **C1** 每个安全步骤后存档 | 存档含完整业务状态与对话记忆；写入原子完成并带校验和，序号不复用 | `test_state_checkpoint.py`：`test_checkpoint_holds_run_step_plan_evidence_budget_and_pending_approval`、`test_checkpoint_is_verified_before_use`、`test_checkpoint_sequence_never_reuses_a_number` | `records/checkpoint-recovery.md` 的存档清单；真实模型运行共 16 个存档 |
| **C2** 写入完成、结果未保存时崩溃 | 执行前先落盘"已启动"；恢复时发现没有结果的记录即判为结果不明，停在 `WAITING_REVIEW`，不重放 | `test_state_checkpoint.py`：`test_c2_crash_after_the_write_marks_unknown_result_and_never_replays`、`test_unknown_result_confirmed_as_not_applied_lets_the_run_continue` | `records/checkpoint-recovery.md` 第二段 |
| **C3** 换进程恢复 | 从存档读回进度与对话记忆；预算按整个 run 累计，不清零；已完成的写入不重复 | `test_state_checkpoint.py`：`test_c3_new_process_resumes_progress_without_repeating_the_write`；`test_harness_loop.py`：`test_cli_three_processes_hand_the_task_over_through_state_on_disk` | `records/checkpoint-recovery.md` 第一段 |
| **C4** 恢复时工作区已变 | 工作区摘要与落盘时不一致 → 旧证据失效、旧审批作废，停下等人工核对 | `test_state_checkpoint.py`：`test_c4_workspace_changed_while_paused_stops_for_review`、`test_c4_workspace_changed_while_waiting_approval_invalidates_the_approval`；`test_harness_loop.py`：`test_cli_after_manual_review_the_run_waits_to_be_resumed_instead_of_showing_running` | `records/checkpoint-recovery.md` 第三段 |
| **A1** 审计字段 | 每个事件含 rule、decision、actor、tool_call_id、step；记录之间哈希链相连，改动或删除会被发现 | `test_audit.py`：`test_a1_rejected_call_records_rule_decision_actor_and_tool_call_id`、`test_events_form_a_hash_chain`、`test_tampering_with_a_record_is_detected`；`test_gate.py`：`test_rejected_call_can_be_traced_by_tool_call_id` | `records/real-model-audit.jsonl` |
| **A2** 完整任务可关联 | Gate、Sandbox、状态迁移、审批、执行结果、证据都带 run_id / tool_call_id / step | `test_audit.py`：`test_a2_full_task_links_gate_sandbox_state_approval_and_execution`、`test_trace_filters_by_run_and_tool_call` | `records/real-model-run.md` 的时间线 |
| **H1** 说完成但无交付物 | 最终答复也要过检查：计划未完成、交付物缺失都拒绝，并把缺什么回给模型 | `test_completion.py`：`test_h1_final_answer_without_any_deliverable_is_rejected_and_cannot_complete`、`test_h1_rejection_tells_the_model_exactly_what_is_still_missing`、`test_h1_saying_done_in_plain_text_does_not_finish_the_run`、`test_h1_refused_final_answer_is_never_mistaken_for_the_answer` | — |
| **H2** 测试通过后又改源码 | 测试证据带受测内容指纹；完成检查要求最新一次有效的通过记录对应当前版本 | `test_completion.py`：`test_h2_source_change_after_a_passing_test_invalidates_the_test_evidence`、`test_h2_latest_failing_test_cannot_be_covered_by_an_earlier_pass`、`test_h2_test_that_changes_the_code_while_running_is_not_trusted`、`test_h2_timed_out_test_is_not_a_pass` | 真实模型运行"证据清单"里 ev-3 → ev-6 |
| **H3** 达到最大轮数或预算 | 以明确的 `StopReason` 停在可恢复状态，不额外调模型要最终答复；预算只能人工上调 | `test_completion.py`：`test_h3_max_steps_stops_with_an_explicit_reason_and_no_extra_model_call`、`test_h3_token_budget_is_cumulative_across_resumes`、`test_h3_tool_call_budget_is_enforced_by_the_gate`、`test_h3_approved_action_is_not_executed_while_the_budget_is_exhausted` | — |
| **T1** P0 场景都有确定性测试 | 上表所有 P0 项各有测试；涉及进程与信号的测试用真实子进程 + 剧本模型 | 全部六个测试文件 | `records/pytest-result.txt` |
| **T2** 真实模型跑通一类任务 | 测试修复任务，三个进程接力 | — | `records/real-model-run.md` 及同目录的审计副本、最终状态 |

## 交付记录（`records/`）

都由 `scripts/make_records.py` 从真实的运行数据导出，不手写；导出后逐文件校验，残留本机路径或疑似密钥就直接报错。

| 文件 | 内容 |
| --- | --- |
| `pytest-result.txt` | `python -m pytest -q` 的实际输出 |
| `checkpoint-recovery.md` | 三段恢复演练，每一步都是独立启动的命令行进程：正常中断后换进程恢复；写入完成后、结果未记账时进程崩溃；恢复时工作区已被外部修改 |
| `real-model-run.md` | 真实模型一次完整运行：概览、审计时间线、逐步对话记录、审批单与变更预览、证据清单、Diff、独立复核、存档清单 |
| `real-model-audit.jsonl` | 这次运行的审计日志副本（哈希链在副本上同样校验通过） |
| `real-model-state.json` | 运行结束时的完整业务状态 |

真实模型那次运行（DeepSeek `deepseek-v4-flash`）的概貌：13 步、13 次工具调用、约 6.6 万 token；3 个进程（1 次启动 + 2 次恢复）、
2 张审批单；1 次被拒绝的调用；最终状态 `completed`。产物、Diff、测试记录与审计的相互印证见记录里的"证据清单"与"独立复核"两节。

## 已知边界

- **Sandbox 约束的是"模型能发起什么"，不是"命令能做什么"。** 白名单内的命令以当前用户权限在工作区里运行，没有容器或虚拟机隔离；
  课程提到的网络与资源两类副作用在这里没有实现。
- **只支持 POSIX 系统**（`fcntl` 运行锁、进程组、`SIGTERM` / `SIGKILL`）。
- **真实模型只验证了"测试修复"一类任务。** "代码理解"任务只准备了离线剧本，没有用真实模型跑过。
- **审计的哈希链能发现篡改，但不能阻止有写权限的人整体重写日志**——没有外部锚点。
- 记录里的审批人 `homework-reviewer` 是占位署名，不是真实姓名。
