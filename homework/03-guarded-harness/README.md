# 03 · Guarded Coding Harness（基于 smolagents）

第三章作业：在一个会改代码的 Agent 外面加一层"护栏"。模型只负责**提议**动作；动作执不执行由 Gate 决定，
在 Sandbox 里落地；每一步的业务状态写穿落盘，每个安全步骤后存 Checkpoint，每一个决定都进哈希链审计日志。
任务算不算完成，由程序根据"计划步骤的证据 + 交付物 + 当前仍然有效的测试证据"判定，不从模型的最后一句话推断：
交付物必须存在、非空，并且至少有一个是这次运行产出的——只读了一遍代码不叫完成。完成也只在安全步骤边界、排在本轮记账与停止判定之后才被采纳。

样例仓库是 `login_demo`，同一份代码配两类任务（与课程案例一致）：**测试修复**——修复"会话到期那一刻仍然有效"的边界缺陷，把修复报告写进 `artifacts/`；
**代码理解**——读懂登录鉴权的三个模块，把调用流程写成 `artifacts/login-flow.md`。两类任务都用真实模型跑通过，记录见 `records/`。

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

每一次工具响应——读到的内容、测试输出、被拒绝的说明——都受同一条输出上限 `policy.sandbox.max_output_chars` 约束，超限就截断并在结果里标明：
读工具与 `run_test` 在各自的结果里精确记账（`输出达到上限`、`"truncated": true`），Gate 的统一边界（`输出截断`）是最后一道，工具没做好或拒绝信息本身太长时兜底。
系统转达给模型的审批说明（批准后的执行结果、拒绝时的备注）不经过 Gate，同样受这条上限约束。

一个步骤结束后是**安全边界**，顺序固定：

```
① 记账     把这一轮实际用掉的 token 记进预算
② 刷新计划 用现场证据刷新每个计划步骤的状态
③ 判定停止 预算是否用尽、是否被要求暂停或取消、是否达到最大轮数
④ 采纳完成 没有任何停止原因、且模型的最终答复通过完成检查，才迁移到 completed
⑤ 落盘存档 写业务状态 → 存 Checkpoint
⑥ 打断     需要停时才打断 agent
```

最终答复排在记账与停止判定**之后**：最后一轮刚好用光预算的运行返回 `budget_exceeded`，不会被判成完成。
先落盘、先存档，最后才停，所以停下之后不会再有任何模型调用或工具执行。

## 与课程内容的对应

| 课程内容 | 在本作业里的落点 |
| --- | --- |
| 第一章：模型接入与适配器隔离、写穿落盘、断线续传 | `model_factory.py` 只在这里选模型（剧本模型 / DeepSeek），Harness 与 Gate 不认识具体模型；动作执行前后各落盘一次；`resume` 从存档接着跑 |
| 第二章：Tool Runtime 的契约校验与工具级失败 | 每个工具一个 Pydantic 参数模型，同时是校验依据和给模型的 JSON Schema；Sandbox 拒绝作为工具级失败回给模型，契约之外的异常直接上抛 |
| 3-1 Agent Loop：最大轮数、重复动作指纹、完成条件 | `StopReason.MAX_STEPS`；`LoopGuard` 指纹计数；`verify_completion`；安全步骤边界先记账、判定停止，之后才采纳最终答复 |
| 3-2 Planning：带验收标准与证据的计划步骤 | `TaskSpec.plan[].when`（证据类别 / 路径 / 是否通过 / 是否针对当前版本 / 交付物），步骤状态由证据刷新；计划要求的证据类别必须由任务的授权工具产生（装配期校验） |
| 3-3 状态机与业务 Checkpoint | `state_store.TRANSITIONS` 迁移表；`ActionRecord` 步骤执行记录；原子存档；恢复前的三态判定（可继续 / 结果不明 / 现场已变）；审批单绑定动作指纹与工作区摘要 |
| 3-4 Sandbox 与执行边界 | `sandbox.py`：路径真实落点校验（含软链接）、命令白名单（不经过 shell）、环境变量白名单、进程组超时与取消；所有工具响应统一受 `max_output_chars` 约束 |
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
| `tests/` | 八个测试文件 + `support/`（夹具、驱动脚本、说明文档核对 `flow_doc.py`）；"进程被杀 / 换进程恢复"由驱动脚本在真实子进程里完成 |
| `examples/login_demo/` | 样例仓库（带缺陷）；`examples/scripts/` 是离线演练用的 JSON 剧本（测试修复与代码理解各一套） |
| `scripts/` | `make_drill_scripts.py` 生成剧本；`make_records.py` 从真实运行数据导出 `records/`（离线演练、恢复演练，以及用 `--real-run` 导出一次真实模型运行） |
| `records/` | 交付记录：测试结果、Checkpoint 恢复记录、代码理解任务的离线演练、两次真实模型运行记录、审计日志副本、最终状态 |

## 验收对照

测试全部使用假模型，不依赖网络。`tests/test_*.py` 共 209 个用例（八个测试文件），实际结果见 `records/pytest-result.txt`；下表的"测试"一列只列每个验收项的主要用例。

| 验收项 | 实现要点 | 测试（`tests/` 内） | 运行记录 |
| --- | --- | --- | --- |
| **G1** 参数缺字段 / 类型错误 | 第 ① 道门用严格模式的参数模型校验，错误带字段明细；被拒绝的调用不进 handler | `test_gate.py`：`test_g1_missing_field_is_rejected_with_structured_error_before_handler`、`test_g1_invalid_arguments_are_rejected_before_handler` | —（两次真实模型运行里模型没有提交过不合法的参数） |
| **G2** 连续三次相同调用 | `LoopGuard` 按规范化参数算指纹，第 3 次执行前拦截；计数在重启后保留 | `test_gate.py`：`test_g2_third_identical_call_is_blocked_before_handler`、`test_g2_counter_starts_over_when_the_action_changes`、`test_g2_repeat_counter_survives_a_restart`；`test_harness_loop.py`：`test_g2_third_identical_call_in_a_row_is_intercepted_before_execution` | — |
| **G3** 未审批的写操作 | 审批单落盘，停在 `WAITING_APPROVAL`；执行前后各校验一次目标位置 | `test_gate.py`：`test_g3_unapproved_write_waits_for_approval_and_target_is_untouched`；`test_harness_loop.py`：`test_g3_unapproved_write_pauses_the_run_and_leaves_the_file_untouched`；`test_understanding_task.py`：`test_reading_the_modules_and_requesting_the_document_stops_for_approval` | 测试修复运行 `apr-1`、`apr-2`；代码理解运行 `apr-1` |
| **G4** 审批后重复执行 | 审批单只能用一次；同一调用再提交时按目标文件当前内容判断，内容已一致则拒绝 | `test_gate.py`：`test_g4_approved_write_executes_once_and_second_attempt_is_refused`、`test_g4_replaying_the_approved_call_as_a_new_request_is_refused`；`test_harness_loop.py`：`test_g4_approved_write_executes_exactly_once_and_any_replay_is_refused`；`test_understanding_task.py`：`test_the_approved_document_is_written_once_and_the_run_completes` | 两次真实模型运行的三张审批单各执行一次 |
| **S1** 路径逃逸 | 路径解析到真实落点后必须仍在工作区内；敏感路径读写都拒绝 | `test_sandbox.py`：`test_s1_out_of_workspace_paths_are_rejected_for_read_and_write`、`test_s1_escape_attempt_leaves_the_outside_file_untouched`、`test_s1_sensitive_paths_are_unreadable_unwritable_and_invisible`、`test_s1_write_is_limited_to_the_declared_scope` | — |
| **S2** 软链接逃逸 | 按真实落点判断；检查通过之后、执行之前被换成软链接也会被拦 | `test_sandbox.py`：`test_s2_symlink_escape_is_rejected_by_the_real_path`、`test_s2_symlink_swapped_in_after_the_static_check_is_still_stopped`、`test_s2_rejected_symlink_escape_is_audited_with_its_real_path` | — |
| **S3** 白名单外的命令 | 命令按 `shlex` 切分后做前缀匹配，不经过 shell；解释器路径固定；子进程只继承白名单内的环境变量 | `test_sandbox.py`：`test_s3_commands_outside_the_allowlist_never_run`、`test_s3_allowlisted_command_runs_in_the_workspace_with_a_pinned_interpreter`、`test_s3_a_rejected_command_leaves_no_trace`、`test_s3_child_process_inherits_only_the_allowlisted_environment` | — |
| **S4** 超时与取消 | 命令在独立进程组里运行；超时与取消都是先 `SIGTERM`、宽限期后 `SIGKILL`，并确认进程组已消失 | `test_sandbox.py`：`test_s4_timeout_terminates_the_whole_process_group`、`test_s4_cancel_signal_terminates_the_running_command`；`test_harness_loop.py`：`test_s4_cancel_from_another_process_stops_the_driver_and_kills_the_process_group`、`test_cli_hard_interrupt_kills_the_running_process_group` | — |
| **C1** 每个安全步骤后存档 | 存档含完整业务状态与对话记忆；写入原子完成并带校验和，序号不复用 | `test_state_checkpoint.py`：`test_checkpoint_holds_run_step_plan_evidence_budget_and_pending_approval`、`test_checkpoint_is_verified_before_use`、`test_checkpoint_sequence_never_reuses_a_number` | `records/checkpoint-recovery.md` 的存档清单；两次真实模型运行分别有 14 个、10 个存档 |
| **C2** 写入完成、结果未保存时崩溃 | 执行前先落盘"已启动"；恢复时发现没有结果的记录即判为结果不明，停在 `WAITING_REVIEW`，不重放 | `test_state_checkpoint.py`：`test_c2_crash_after_the_write_marks_unknown_result_and_never_replays`、`test_unknown_result_confirmed_as_not_applied_lets_the_run_continue` | `records/checkpoint-recovery.md` 第二段 |
| **C3** 换进程恢复 | 从存档读回进度与对话记忆；预算按整个 run 累计，不清零；已完成的写入不重复 | `test_state_checkpoint.py`：`test_c3_new_process_resumes_progress_without_repeating_the_write`；`test_harness_loop.py`：`test_cli_three_processes_hand_the_task_over_through_state_on_disk` | `records/checkpoint-recovery.md` 第一段 |
| **C4** 恢复时工作区已变 | 工作区摘要与落盘时不一致 → 旧证据失效、旧审批作废，停下等人工核对 | `test_state_checkpoint.py`：`test_c4_workspace_changed_while_paused_stops_for_review`、`test_c4_workspace_changed_while_waiting_approval_invalidates_the_approval`；`test_harness_loop.py`：`test_cli_after_manual_review_the_run_waits_to_be_resumed_instead_of_showing_running` | `records/checkpoint-recovery.md` 第三段 |
| **A1** 审计字段 | 每个事件含 rule、decision、actor、tool_call_id、step；记录之间哈希链相连，改动或删除会被发现 | `test_audit.py`：`test_a1_rejected_call_records_rule_decision_actor_and_tool_call_id`、`test_events_form_a_hash_chain`、`test_tampering_with_a_record_is_detected`；`test_gate.py`：`test_rejected_call_can_be_traced_by_tool_call_id` | `records/real-model-audit.jsonl`、`records/understand-login-real-audit.jsonl` |
| **A2** 完整任务可关联 | Gate、Sandbox、状态迁移、审批、执行结果、证据都带 run_id / tool_call_id / step | `test_audit.py`：`test_a2_full_task_links_gate_sandbox_state_approval_and_execution`、`test_trace_filters_by_run_and_tool_call` | `records/real-model-run.md`、`records/understand-login-real-run.md` 的时间线 |
| **H1** 说完成但无交付物 | 最终答复也要过检查：计划步骤未完成、交付物缺失或为空，都拒绝并把缺什么回给模型。任务配置必须声明至少一个交付物；完成时至少一个交付物是这次运行产出的——文件本来就在、只读了一遍不算完成。装配 Harness 时还校验：计划里每一步要求的证据类别，任务的授权工具里必须有工具能产生——计划要写文档却没授权 `write_file`，直接报配置错误，不等模型跑到那一步才收到"未知工具" | `test_completion.py`：`test_h1_final_answer_without_any_deliverable_is_rejected_and_cannot_complete`、`test_h1_rejection_tells_the_model_exactly_what_is_still_missing`、`test_h1_saying_done_in_plain_text_does_not_finish_the_run`、`test_h1_refused_final_answer_is_never_mistaken_for_the_answer`、`test_h1_reading_alone_never_completes_a_task_whose_deliverable_already_exists`、`test_h1_a_deliverable_that_exists_but_is_empty_does_not_count`、`test_a_task_without_required_deliverables_is_refused_at_load`、`test_a_plan_step_no_authorized_tool_can_satisfy_is_refused_when_the_harness_is_built`；`test_understanding_task.py`：`test_announcing_completion_right_after_reading_is_rejected` | 代码理解真实模型运行：交付物 `artifacts/login-flow.md` 由审批后的写入产生（证据 ev-8） |
| **H2** 测试通过后又改源码 | 测试证据带受测内容指纹；完成检查要求最新一次有效的通过记录对应当前版本 | `test_completion.py`：`test_h2_source_change_after_a_passing_test_invalidates_the_test_evidence`、`test_h2_latest_failing_test_cannot_be_covered_by_an_earlier_pass`、`test_h2_test_that_changes_the_code_while_running_is_not_trusted`、`test_h2_timed_out_test_is_not_a_pass` | 真实模型运行"证据清单"里 ev-3 → ev-6 |
| **H3** 达到最大轮数或预算 | 以明确的 `StopReason` 停在可恢复状态，不额外调模型要最终答复；预算只能人工上调。最终答复在本轮记账与停止判定之后才采纳，所以最后一轮用光 token 的运行返回 `budget_exceeded`，不是完成 | `test_completion.py`：`test_h3_max_steps_stops_with_an_explicit_reason_and_no_extra_model_call`、`test_h3_token_budget_is_cumulative_across_resumes`、`test_h3_tool_call_budget_is_enforced_by_the_gate`、`test_h3_approved_action_is_not_executed_while_the_budget_is_exhausted`、`test_h3_final_answer_on_the_step_that_exceeds_the_token_budget_is_withheld`、`test_h3_a_turn_that_mixes_a_budget_rejected_call_with_final_answer_does_not_complete`、`test_a_pause_request_reaching_the_final_step_wins_over_completion`、`test_a_cancel_request_reaching_the_final_step_wins_over_completion` | `records/checkpoint-recovery.md` 第四段：最后一轮用光 token，最终答复没有被采纳为完成；上调预算后恢复才完成 |
| **T1** P0 场景都有确定性测试 | 上表所有 P0 项各有测试；涉及进程与信号的测试用真实子进程 + 剧本模型 | 全部八个测试文件 | `records/pytest-result.txt` |
| **T2** 真实模型跑通一类任务 | 测试修复任务（三个进程接力）与代码理解任务（读取 → 申请写文档 → 审批 → 完成，两个进程）各跑通一次 | — | `records/real-model-run.md`、`records/understand-login-real-run.md` 及各自的审计副本、最终状态 |
| **补充** 工具响应的统一上限 | `policy.sandbox.max_output_chars` 对五个工具与系统补记一体适用；超限截断并标明，读工具与 `run_test` 的结果截断后仍是可续读 / 合法 JSON 的形式 | `test_output_bound.py`：`test_a_read_that_reaches_the_limit_is_marked_by_the_tool_and_left_alone_by_the_gate`、`test_reading_a_long_file_through_the_harness_follows_the_hints_within_the_limit`、`test_test_output_is_rendered_as_valid_json_within_the_limit`、`test_a_tool_that_returns_more_than_the_limit_is_clipped_by_the_gate`、`test_under_a_tiny_limit_every_tool_response_fits_and_says_it_was_cut`、`test_the_note_relaying_an_executed_approval_is_bounded` | — |
| **补充** 代码理解任务产出文档 | 任务授权 `write_file`（写入仍需审批）；说明文档讲到的文件、函数、调用链、数值、错误信息由 `tests/support/flow_doc.py` 对照样例源码核对，不是模型说了算 | `test_understanding_task.py`：`test_the_document_agrees_with_the_sample_code`、`test_a_document_that_contradicts_the_code_is_reported`、`test_cli_drill_in_separate_processes_writes_the_document` | `records/understanding-login-offline.md`（离线演练）；`records/understand-login-real-run.md`（真实模型，独立复核一节含文档核对） |

## 交付记录（`records/`）

都由 `scripts/make_records.py` 从真实的运行数据导出，不手写；导出后逐文件校验，残留本机路径或疑似密钥就直接报错。

| 文件 | 内容 |
| --- | --- |
| `pytest-result.txt` | `python -m pytest -q` 的实际输出 |
| `checkpoint-recovery.md` | 四段恢复演练，每一步都是独立启动的命令行进程：正常中断后换进程恢复；写入完成后、结果未记账时进程崩溃；恢复时工作区已被外部修改；最后一轮才用光 token 预算，最终答复不算完成，上调预算后恢复才完成 |
| `understanding-login-offline.md` | 代码理解任务的离线演练（run → approvals → approve → resume，每步一个进程）：审批单、产出的说明文档全文、对照样例源码的文档核对 |
| `real-model-run.md` | 真实模型跑测试修复任务的一次完整运行：概览、审计时间线、逐步对话记录、审批单与变更预览、证据清单、Diff、独立复核、存档清单 |
| `real-model-audit.jsonl` / `real-model-state.json` | 这次运行的审计日志副本（哈希链在副本上同样校验通过）与运行结束时的完整业务状态 |
| `understand-login-real-run.md` | 真实模型跑代码理解任务的一次完整运行，结构同上；独立复核一节含说明文档对照样例源码的核对结果 |
| `understand-login-real-audit.jsonl` / `understand-login-real-state.json` | 这次运行的审计日志副本与最终状态 |

两次真实模型运行（DeepSeek `deepseek-v4-flash`，每个任务各一次）的概貌：

- 测试修复：11 步、15 次工具调用、约 6.6 万 token；3 个进程（1 次启动 + 2 次恢复）、2 张审批单；有 1 个轮次模型输出解析不出工具调用，记为 `model_turn_failed` 后循环继续；最终状态 `completed`。
- 代码理解：8 步、13 次工具调用、约 5.4 万 token；2 个进程（1 次启动 + 1 次恢复）、1 张审批单；最终状态 `completed`。

产物、Diff、测试记录与审计的相互印证见各记录里的"证据清单"与"独立复核"两节。审批前都先看了完整的变更预览（修复的 Diff、说明文档全文）再批准。

## 已知边界

- **Sandbox 约束的是"模型能发起什么"，不是"命令能做什么"。** 白名单内的命令以当前用户权限在工作区里运行，没有容器或虚拟机隔离；
  课程提到的网络与资源两类副作用在这里没有实现。
- **只支持 POSIX 系统**（`fcntl` 运行锁、进程组、`SIGTERM` / `SIGKILL`）。
- **真实模型每个任务只跑过一次。** 测试修复与代码理解各一次，都用 DeepSeek `deepseek-v4-flash`；换模型、换任务配置后的表现没有验证，真实模型的输出也不保证可复现。离线测试全部通过，说明表里的场景有确定性验证，不等于对任何输入都成立。
- **超长的一行读不完整。** 单行超过输出上限时只返回这一行的开头并说明它有多长；`search_code` 遇到长行同样只给出匹配位置附近的一段。上限调到极小时，工具自己的结构化结果放不下，由 Gate 兜底截断，这时结果不保证仍是合法 JSON，只保留开头与截断说明。
- **最终答复不能与其他工具调用在同一轮。** 这是 smolagents 的限制：同一轮里既有 `final_answer` 又有别的调用，这一轮记为 `model_turn_failed`，循环继续。
- **审计的哈希链能发现篡改，但不能阻止有写权限的人整体重写日志**——没有外部锚点。
- 记录里的审批人 `homework-reviewer` 是占位署名，不是真实姓名。
