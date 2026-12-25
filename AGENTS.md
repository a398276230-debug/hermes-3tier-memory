# AGENTS.md — `hermes-3tier-memory` 开发与验收宪法

> 架构总纲：`docs/ARCHITECTURE.md`（全渠道本体统一版）

适用于 `<PLUGIN_REPO>` 仓库及其对宿主内核 `<HERMES_HOST_REPO>` 产出的最小补丁集。

## 1. 绝不可触碰的线上安全红线

1. **严禁触碰线上生产进程与生产数据**：
   - 开发、单测、历史迁移预演与沙箱联调期间，禁止停止、修改或重启生产 Hermes、桥接程序和外部服务。
   - **严禁直接写入生产 `state.db`、`config.yaml`、`MEMORY.md`、`USER.md` 或 `example_bridge/data/*.db`**；历史数据源读取必须使用只读方式（SQLite `file:...?mode=ro&uri=True`）。
   - 切流与沙箱启动仅在主人明确批准后执行；本仓库内一切开发均面向独立测试/沙箱目录与单测。
2. **禁止擅自推送**：严禁执行 `git push`、`git tag`；所有改动做成本地清晰、原子化、随时可 `git revert` 的提交。
3. **临时产物收口**：调试日志、临时脚本和测试数据仅放本仓库 `scratch/`（已忽略），绝不提交。

## 2. 仓库分工与三层记忆核心契约

1. **全渠道本体统一（Gateway 原生 + API Server + CLI/Cron 一视同仁）**：
   - 必须通过统一的 `TurnActorMeta` 归一化 Telegram（含 `require_mention` 群聊静默消息旁路）、Discord/Slack、CLI、Cron 与 QQ Bridge v2（API Server `X-Hermes-*` Headers）。
   - 同一自然人通过 `objects.json` 的 `accounts`（如 `qq:100000001`、`tg:<uid>`、`cli:local`）跨平台聚合为同一 `person:<id>`。
2. **彻底替代 Hermes 原生静态记忆**：
   - 停用 `MEMORY.md`（2,200 字符上限）与 `USER.md`（1,375 字符上限）后，由 L2 `objects.json` + L3 `hindsight_hub`（含 `hermes_env`、`owner_private`、`<plat>_group_<id>`、`dm_<plat>_<uid>` 四类 Bank）及 `memory_remember` / `memory_forget` / `memory_search` / `entity_*` / `ctx_*` 工具集完整承接。
   - 静态 `SOUL.md`（人设，Slot 0）、`skills/`（操作规范）、`example_bridge` 静态术语表（包裹进 Slot 4 `<ephemeral-turn-context>`）保持各自职责不混杂。
3. **单 Session 终身永续 + 原地软归档**：
   - 取消 `07:00` 强切与自动轮转（Gateway `ResetPolicy.mode = "none"`）；`pimc` 折叠旧章节时联动 `state.db` `active = 0, compacted = 1` 原地软归档。
   - 显式 `/new`（`fold` / `hard`）必须走原地软重置，保持 `session_id` 恒定。

## 3. 架构硬门禁（每次提交前必须全部通过）

1. **Prefix Cache 守恒门禁（L1 `pimc`）**：
   - 热缓存期（`< cache_ttl` 默认 300s 且未触及 `force_materialization 60%` / `emergency 90%`）：`Slot 0`（含 `frozen_date_str` 与固定工具集）、`Slot 1`（`<entity-directory>`）、`Slot 2`（`frozen_session_history`）必须保持 **100% 逐字节 SHA-256 不变**。
   - `ctx_reduce` 仅写入 `pending_ops` 排队；`Historian` 仅写入 `status='staged'`；只在 `cache-busting pass` 才原子翻篇并推进归档。
2. **工具调用边界完整性门禁**：
   - 计算 `safe_cutoff_db_id` 时，绝不允许切分在 `assistant(tool_calls)` 与对应 `role == "tool"` 之间；必须向旧消息方向回退到该轮 `role == "user"` 之前，保证 `state.db` 留存的首条 `active = 1` 消息恒为 `role == "user"`。
3. **零回音瞬态隔离门禁**：
   - `<ephemeral-turn-context>`（含 L3 `<hindsight-memories>`、非常驻卡片、Bridge 世界书/好感/滑窗）仅在出站送模瞬间挂载在 `messages[-1]` 顶部，写入 `state.db` 前必须彻底剥离。
4. **物理隐私隔离与金丝雀守卫门禁**：
   - `allow_owner_secrets` 必须严格校验：`trusted_transport == True` 且 `chat_type in ("private", "cli")` 且 `scope_key in trusted_owner_scopes` 且 `resolve_person(sender_account) == owner_person_id`。
   - **主人在 QQ 群或 Telegram 群发言、`Cron` 投递至群聊、或未鉴权请求头，一律 `allow_owner_secrets = False`**，内存裁剪 `private_only`，隔离 `owner_private` 与 `hermes_env`，并通过 `LLM_REQUEST_MIDDLEWARE` 出站敏感指纹断言兜底。
5. **内核最小补丁契约（`<HERMES_HOST_REPO>`）**：
   - 宿主改动保持为独立、可回退的薄钩子；未启用插件时不改变宿主原有行为。接口要求见 README.md。

## 4. 工程协作分工与验证规范

- 后端与宿主联调：先在隔离配置下验证接口契约。
- 管理前端验收：分别检查桌面 `1280x800` 与移动端 `390x844`，记录浏览器错误。
- **验收标准**：改动后必须实跑 `pytest`（全绿，禁止删改既有断言放水）并附上真实测试输出、变更文件清单与 SHA；未运行项明确标 `BLOCKED`。
