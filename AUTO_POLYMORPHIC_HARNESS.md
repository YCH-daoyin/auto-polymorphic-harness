# Auto-Polymorphic Harness（JiuwenSwarm fork）

> 状态：`v0.2.12-alpha.5` 公开 alpha 快照。基于 JiuwenSwarm / WorkSwarm `0.2.12.alpha1`（Apache-2.0），上游仓库：https://github.com/openJiuwen-ai/jiuwenswarm 。

## 来源与修改声明

本仓库是 upstream 的修改版（modified distribution），不是上游官方发布。主要修改：新增入口元 LLM 四态路由、请求级执行 profile、任务账本、Design 隐藏会话回流、路由实时探针，并修复陪伴轮历史写入与元 LLM 判定权威性问题。当前快照另含项目作用域与会话分段、技能按需动态加载、Memory V3（Phase 1 line 休眠胶囊与唤醒装载 + Phase 2 作用域化台账与召回 + Phase 3 L4 旧轮次检索与旧记忆 L3/L0 只读接入 + Phase 4 写入侧闭环与单一记忆入口 + Phase 5 记忆维护（遗忘三分 `forget/revoke/supersede`、state 时效 `expires_at`、写入/重放前 LLM 近义合并与 `consolidate` 清洗、召回去重与 `v2←v1` 链证据）：独立 `ledger.sqlite3`、scope 必填 fail-closed、读/写权限矩阵与审计、`memory_v3_recall` 工具与 `mozi.line_recall` 自动召回附件）、实时 TTS 口型与隐缠序世界桥。原许可证见 `LICENSE`；上游版权与许可声明由上游 LICENSE 保留。实验性 alpha，不提供官方支持。

## 这是什么

一个面向“单一连续对话”的 harness 实验分支：用户不再手动切换模式、不因切模式新开会话；入口用元 LLM 按每轮内容自动分流到四种执行画像：

| 路由 | 说明 | 执行画像 |
|---|---|---|
| `companion` | 情感陪伴、闲聊、关系、回忆 | 陪伴主 LLM + 记忆召回/写回 |
| `work` | 一般工作、文档、分析、计划 | DeepAdapter |
| `code` | 软件开发：改代码、调试、仓库操作、构建测试 | CodeAdapter（统一 MemoryRail） |
| `design` | 视图设计：海报/封面/画布/流程图/视图呈现修改 | DesignerAdapter（隐藏子会话，结果回流） |

**路由权威**：元 LLM 返回可解析 JSON 时直接采用（`by=meta`）；只有 LLM 调用失败或输出不可解析时才走关键词规则兜底（`by=rule, confidence=0.4`）。规则不会在 LLM 成功后覆盖结果。

## 核心特性

- **每轮执行 profile**：`work/code` 可在同一会话内按轮切换，不写回会话锁定的 mode。
- **任务账本**：结构化 `task_ledger.db`（任务/步骤/产物/决策/尝试/教训）；摘要注入提示词；确认教训幂等写回 `memory.db`。
- **视图设计自动接入**：design 路由创建/复用隐藏设计会话，事件 `session_id` 翻译回父会话并回写 history；隐藏子会话通过 `mozi_hidden` 过滤。
- **可观测路由**：侧栏实时探针消费 `chat.route` / `chat.route.step`，按真实执行步骤点亮分支；可关闭。
- **可配置形态**：`MOZI_PROFILE_PATH` / `workspace/mozi_profile.json` 配置文件可覆盖助手名称、称呼、人设句、侧栏标签；前端形态集中在 `companionUiProfile.ts`。
- **作用域化记忆（Memory V3 Phase 2）**：`<profile>/memory_v3/{lines,capsules,ledger}.sqlite3` 物理分库；每次召回必须显式 `scope`（`companion` 或 `project:<line_id>`），缺省/越界 fail-closed 并记审计；陪伴线只出胶囊卡片不出项目正文，项目线只读本线 L2 与陪伴线坐标/偏好；`memory_v3_recall` 工具与 `mozi.line_recall` 自动召回附件把命中注入提示词。
- **L4 旧轮次与旧记忆接入（Memory V3 Phase 3）**：按线增量索引绑定会话的 `history.jsonl` 语义轮次（`transcript_entries` / `transcript_sync_state`，含已压缩出上下文的旧轮次）；只读桥接旧 `workspace/memory/memory.db` 的 L3（原话 `utterance` 不入 L3）与工作区 L0 坐标文件（SOUL/IDENTITY/USER/relation_profile）；召回块新增「L4 旧轮次命中」「旧记忆 L3 / 坐标」两节，`recall_events` 记录 `l4_hits / legacy_hits`。
- **写入侧闭环与单一记忆入口（Memory V3 Phase 4）**：每轮 `chat.final` 后由 LLM 从本轮抽取敲定的决定/约束/接口条目，经写回闸门写入本线 L2 台账（`source=turn:<request_id>`，最多 3 条，异步不阻塞回复，`MOZI_MEMORY_V3_TURN_WRITE=off` 可关）；旧 SDK 记忆工具（`memory_search/memory_get/write_memory/edit_memory/read_memory`）从模型可用工具中移除，`memory_v3_recall` 成为唯一记忆入口（`MOZI_MEMORY_V3_SINGLE_ENTRY=off` 可回滚）；`backfill` 可把历史胶囊 pointers 幂等重放进 L2；`prepare_turn*` 顺带建档 `line_companion`。结构化 JSON 抽取（休眠胶囊/turn 台账）显式传 `thinking={"type":"disabled"}`，避免推理模型的 `reasoning_content` 挤占 `max_tokens` 导致 JSON 截断。
- **记忆维护（Memory V3 Phase 5）**：遗忘三分 `forget`（写 tombstone 删行并清理该线胶囊 pointers，重放/召回不复活）/ `revoke`（保留文本、置 `revoked`、隐藏）+ `supersede`（版本 +1、`v2←v1` 链证据、同事实取更具体 kind）；治理权限沿用写回闸门（项目线仅本线 scope、陪伴线仅 companion，跨线 `cross_scope_denied` 并写 `governance_events` 审计）；`state` 条目默认 TTL（`MOZI_MEMORY_V3_STATE_TTL_HOURS`，默认 48h）过期不进召回；写入与胶囊重放前由 LLM 判断 `duplicate/supersede/new`（不靠字符串规则），`consolidate <scope>` 可对真实库做同义合并与旧 state 回填 `expires_at`；召回按文本归一化去重只出最高版本。

## 快速开始（草案）

依赖安装沿用上游：

```bash
pip install -e .
```

构建前端（仓库内）：

```bash
cd jiuwenswarm/channels/web/frontend
npm install
npm run build
```

启动与上游一致（按部署方式选择）：

```bash
jiuwenswarm-start --name dev all
```

可用开关（回滚）：

| 环境变量 | 默认 | 作用 |
|---|---|---|
| `MOZI_AUTO_PROFILE_OVERRIDE` | `on` | 设为 `off` 关闭每轮 work/code profile 覆盖 |
| `MOZI_AUTO_DESIGN_HANDOFF` | `on` | 设为 `off` 关闭 design 隐藏会话改道 |
| `MOZI_ROUTE_PROBE` | `on` | 设为 `off` 关闭侧栏探针事件 |
| `MOZI_PROFILE_PATH` | 空 | 指向陪伴 profile JSON（示例见 `examples/mozi_profile.example.json`） |

## 目录（新增/改造）

- `jiuwenswarm/server/runtime/companion_pipeline.py`：四态路由、路由持久化、陪伴回复
- `jiuwenswarm/server/runtime/companion_profile.py`：可配置人设 profile
- `jiuwenswarm/server/runtime/task_ledger.py`：任务账本
- `jiuwenswarm/server/runtime/design_bridge.py`：design handoff 桥
- `jiuwenswarm/server/agent_ws_server.py`：入口分流、profile override、探针事件
- `jiuwenswarm/common/memory_v3/`：line 管理、休眠胶囊与唤醒装载（Phase 1）+ 作用域化台账与召回（Phase 2：`recall.py`、`store.py`）
- `jiuwenswarm/common/memory_v3/transcript.py` / `legacy.py`：L4 旧轮次索引、旧记忆 L3/L0 只读桥（Phase 3）
- `jiuwenswarm/common/memory_v3/turn_write.py`：turn 级 L2 写入（Phase 4）；`jiuwenswarm/common/memory_v3/maintenance.py`：遗忘三分、权限审计、LLM 近义合并与 `consolidate`（Phase 5）；`jiuwenswarm/server/runtime/chat_router.py`：`call_chat_model(thinking="disabled")`
- `jiuwenswarm/agents/harness/common/tools/memory_v3_tools.py`：`memory_v3_recall` 会话绑定召回工具
- `jiuwenswarm/agents/harness/common/rails/runtime_prompt_rail.py`：`mozi.line_wakeup` / `mozi.line_recall` 提示词附件
- `jiuwenswarm/server/runtime/project_scope.py` + `rails/project_scope_rail.py`：项目作用域与会话分段
- `jiuwenswarm/channels/web/frontend/src/config/companionUiProfile.ts`：前端形态配置

## 已知限制（alpha）

- 实验性发布，不提供企业支持；接口可能变动。
- design 仍依赖隐藏 `team.design` 会话与 DesignerAdapter。
- 个人形态/头像资产/文档仍在继续拆分，公开版不应默认携带个人设定与私人素材。
- 仅在单模型环境验证；Memory V3 已做到 line 管理/休眠胶囊/唤醒装载（Phase 1）、作用域化台账/召回（Phase 2）、L4 旧轮次 + 旧记忆 L3/L0 接入（Phase 3）、写入侧闭环/单一入口（Phase 4）与记忆维护（Phase 5：遗忘三分/state 时效/LLM 合并/召回去重）；L4 只索引当前 `history.jsonl`，未索引轮转归档 `history.*.jsonl.gz`；胶囊正文展开仍只支持显式借用，未做跨线正文借用。

## License 与归属

Apache-2.0。保留上游 `LICENSE`、fork 来源说明与本修改声明；不得暗示 Jiuwen 团队对本修改版背书。
