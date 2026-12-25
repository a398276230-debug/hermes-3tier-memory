# PiMC 运维与会话待办

## 配套版本与隔离

先升级配套宿主（含 `gateway.api_actor.TurnAuthorityPort`、`gateway.turn_identity`），再切换插件并重启服务。未升级宿主时，非 CLI 会话不会绕过身份检查。端口以规范化 profile 路径和 session ID 为键，提供方切换会话或关闭会注销。只启用 PiMC 时，宿主仍能从已验证的 API 请求和绑定的 Telegram 等会话取到传输身份；它不会创建 L2 人物档案或授予新的主人权限。

QQ 以经过认证的 `X-Hermes-Session-Key` 维持项目分区。仅有 `conversation_id` 不构成认证。已服务会话的命令身份不匹配时返回 `project authority unavailable`，不会转交模型。Telegram、Discord 和 Slack 的冷命令按本轮发送者绑定；本地 Web/TUI 仍使用本地路由。新版本不合并旧会话，不修改历史授权分区。跨会话维护遵守完整项目键（路由、私密权限、传输可信性），不靠相同群号推断授权。

## `pimc.historian.promote_facts`：独立关闭 Historian 项目记忆提升

默认 `true`（缺省向后兼容）。用于在不关闭 Historian LLM 章节摘要的前提下，独立阻断 Historian 将每章 `facts[]` 自动写入项目记忆表 `memories`（`source_kind='historian'`）：

```yaml
pimc:
  historian:
    enabled: true
    promote_facts: false  # 或环境变量 PIMC_HISTORIAN_PROMOTE_FACTS=false
```

- **`promote_facts: true`（默认）**：保持既有行为，已物化的非 fallback 章节在翻页归档、启动补跑（backfill）、fallback 异步升级及 `/ctx-recomp` 时将 `facts[]` 提升写入 `memories` 并记录 `compartments.facts_promoted_at`。
- **`promote_facts: false`**：
  - Historian **照常调用 LLM 生成并物化 P1–P4 分级章节摘要**，`<session-history>` 渲染、章节全文/向量索引以及 Dreamer 读取章节输入均不受影响；
  - 翻页归档（pagination）、启动补跑（backfill）、fallback 异步升级（archive upgrade）与 `/ctx-recomp` 全路径**不再向 `memories` 新增或更新任何 Historian 记忆**；
  - 既有 `memories` 行保持原样（不删除、不归档），`ctx_memory` 手动写入（`source_kind='manual'`）与 Dreamer 写入（`source_kind='dreamer'` / `'retrospective'` / `'primer'`）照常工作；
  - 期间新物化章节的 `compartments.facts_promoted_at` 保持 `NULL`（章节自身 JSON `facts` 仍保留在 `compartments` 供检索与 Dreamer 参考），若未来改回 `true` 并重启可按既有授权规则回填。
- **与相邻开关的区别**：
  - `pimc.historian.enabled`：控制是否启用 Historian LLM 章节摘要；设为 `false` 会退化为纯抽取式 fallback 滚木摘要。
  - `pimc.memory.enabled`：整块 `<project-memory>` 项目记忆板总开关；设为 `false` 会同时关闭项目记忆注入、`ctx_memory` 与 Dreamer，不能用来单独止住 Historian 灌记忆。
  - `pimc.historian.promote_facts`：仅切断 `compartments.facts -> memories(source_kind='historian')` 的自动提升链路。
- **生效方式**：修改 `config.yaml`、`.env` 或环境变量 `PIMC_HISTORIAN_PROMOTE_FACTS` 后，**需重启 Hermes 网关服务**生效。

## `ctx_note`：只在工作边界提醒

普通待办仅在成功归档新章节、`/ctx-wrapup` 实际翻页，或距离上一条用户消息 **超过** 30 分钟时提醒。`when` 条件首次满足也会触发。15 分钟是两次提醒的最小间隔，不是轮询周期。近期可见的已读内容不会重复提醒。相同用户轮重试不重新求值，提醒只挂在最后的临时块里。没有后台发消息的定时器；条件在下一条新的用户消息到达时检查。待办仍按会话和重置轮次划分，`/new` 隔离旧待办。

```json
{"action":"write","content":"复核索引进度","when":{"after":"+2h"}}
{"action":"write","content":"讨论部署方案","when":{"mentions":["发布","部署"]}}
{"action":"write","content":"检查版本说明","when":{"file_contains":{"path":"CHANGELOG.md","text":"1.2.0"}}}
{"action":"write","content":"确认提交后的门禁","when":{"git_commit_after":"2026-12-16T10:00:00+08:00"}}
```

多个字段是“并且”，`mentions` 内是“任一”，按不区分大小写的字面子串匹配。时间支持 ISO 时间或 `+30m`、`+2h` 等相对时长，以写入时为基准；不带时区使用本地时间。`read` 可见条件和 `pending` / `ready` 状态，`update` 不传 `when` 保留原条件，传 `null` 清除条件，`dismiss` 关闭。同轮重试依照首次展示的至多三个待办 ID 重放，跨重启保序，已关闭或重新进入等待的待办不会再次展示。

文件和 Git 条件仅允许本地 CLI 工作区。文件必须是安全的项目相对路径；符号链接、隐藏路径、敏感内容不参与匹配。Git 条件检查 HEAD 提交时间，也可传完整的祖先提交 ID（向上最多 32 个第一父提交）。仅解析本地松散对象；工作树外部 `.git` 指针、打包对象或证据不可用时不会判为成功。无脚本、Shell、子进程或模型判断。

## `/ctx-embed`：语义索引维护

- `/ctx-embed status`（或无参数）：查看当前授权项目的活跃记忆、已物化章节、章节分块的覆盖率、缺失及模型指纹失配。状态读取不调用模型。`unchunked_chapters` 非零表示尚有章节缺少正文窗口；此时 `chapter_chunks.coverage` 为 `null`，不能按 100% 处理。
- `/ctx-embed drain`：投递到独立索引线程池，先从当前授权项目的原文补建缺失窗口和全文索引，再分批编码。若原文不可用或无可切分正文，该章节仍会计入未分块数量。排队不代表完成；再次使用 `status` 检查。编码失败不会清除已有向量；排除模型或网络故障后可重新执行。

该命令不重建消息历史、不修改 `state.db`、不强制清缓存。更换模型或维度后，新旧向量不能混用。远程模式会把所选分区内的待编码文本送往已配置的 embedding 端点；不要把私密工作区接到不受信任的端点。

## Voyage / 远程 Embedding 用量账本与硬预算刹车

PiMC 为远程 `openai-compatible` 向量模型（如 `voyage-4-large`）提供独立本地 SQLite 用量账本、免费额度估算、分级告警与月度预算硬停刹车。配置位于 `pimc.embedding` 的扁平字段：

```yaml
pimc:
  embedding:
    provider: openai-compatible
    model: voyage-4-large
    base_url: https://api.voyageai.com/v1
    api_key_env: VOYAGE_API_KEY
    dimensions: 1024
    usage_enabled: true          # 默认 true；环境变量 PIMC_EMBEDDING_USAGE_ENABLED
    usage_db: ""                 # 默认空 = <hermes_home>/memory/pimc_embedding_usage.db
    free_quota_tokens: 200000000 # 默认 200,000,000（Voyage 4 系列单账户前 200M 免费）
    price_per_million_usd: 0     # 默认 0 = 查内置模型单价表；显式正数覆盖单价
    monthly_budget_usd: 0        # 默认 0 = 不启用月度付费预算硬停
    hard_stop: true              # 默认 true；达预算后阻断远程 HTTP 请求
```

- **独立账本与记录口径**：
  - 默认存储在绑定 Profile 的 `<hermes_home>/memory/pimc_embedding_usage.db`（表 `embedding_usage`，开启 WAL 与 `busy_timeout=5000`），与主库 `pimc_context.db` 物理分离，不竞争 `store.lock`。相对 `usage_db` 按 `hermes_home` 解析；未绑定 `hermes_home` 且未显式配置 `usage_db` 时自动降级为 `available: false`，绝不抛错或影响向量检索。
  - 每次成功的远程 `/embeddings` HTTP 请求仅写 **1 行**，精确读取响应 `usage.total_tokens`（`estimated_tokens=0`），**批量请求按上游返回的 `usage.total_tokens` 记一次，不按条数重复计费**。若兼容 mock/第三方服务未返回 `usage.total_tokens`，则按输入字节粗估并标记 `estimated_tokens=1`（汇总输出 `usage_exact: false`）。
  - 请求失败（如 HTTP 429、超时、响应结构非法）仅记录脱敏安全码（`http_429`、`timeout`、`invalid_response`、`transport`）且 `total_tokens=0`、`estimated_cost_usd=0.0`，不计入额度或费用；API Key、Authorization、输入原文与响应体绝不入库或写日志。账本文件只读、锁定或损坏时仅打印脱敏 warning，不影响主流程。
  - 调用来源（`source`）自动标注：`search`（显式检索）、`search_hint`（提示探测）、`index`（增量索引）、`drain`（`/ctx-embed drain` 回填）、`primer`（Dreamer 高频问题聚类）、`reencode`（外部重编码脚本）。
- **内置单价表、免费额度与权威来源边界**：
  - 内置单价（USD / 1M tokens）：`voyage-4-large: 0.12`、`voyage-4: 0.06`、`voyage-4-lite: 0.02`、`voyage-context-4: 0.12`、`voyage-code-4: 0.12`。未知远程模型且 `price_per_million_usd: 0` 时，成本字段返回 `null`（不猜测单价）。
  - 免费剩余与计费计算：按当前配置模型累计 `used_model_tokens` 估算 `free_remaining_estimate = max(0, free_quota_tokens - used_model_tokens)`；按时间顺序将前 `free_quota_tokens` 视为免费，超出后落在本自然月（按本机本地时区 `YYYY-MM`）的 tokens 计为 `billable_tokens_month` 并乘单价得出 `estimated_cost_month_usd`。多模型共用账户时按模型分别估算。
  - **权威余额免责声明**：Voyage 官方不提供查询剩余免费额度的公开 API，**本地账本仅覆盖经过当前 Hermes/PiMC 实例的在线请求**（多程序共用同一 API Key 或使用不扣减免费池的 Voyage Batch API 时存在偏差），最终剩余免费额度与账单务必以官方控制台为准：`https://dashboard.voyageai.com/organization/usage?tab=free-token`。
- **分级告警与月度硬预算刹车**：
  - `free_used_percent` 达到 `>= 25%`、`>= 50%`、`>= 90%` 时分别触发 `notice`（`free_quota_25`）、`warn`（`free_quota_50`）、`critical`（`free_quota_90`），可在 `/ctx-status`（`embedding.usage`）、`/ctx-embed status`（`usage`）及记忆控制台查看。
  - 当 `monthly_budget_usd > 0` 且 `hard_stop: true` 时，每次远程 `encode` / `encode_batch` 发起网络请求前都会检查持久化账本；一旦 `estimated_cost_month_usd >= monthly_budget_usd`，立即跳过 HTTP 调用并返回 `[]`（自动回退至词法 FTS 检索），`budget_blocked=true` 且 `alert_level=critical`。本地 ONNX 与散列回退不受远程预算影响。
  - **已知限制**：硬预算刹车是本地近似保护而非上游账单硬上限；账本穿越阈值的那一次并发或批量 in-flight 请求完成后才会在下一批阻断，最大过冲边界为单批请求（或并发在途批次）的 token 量。
- **外部批量重编码脚本（`reencode.py`）与重启生效**：
  - 外部重编码通过 `Embeddings.encode_batch(..., source='reencode')` 记账并遵守硬预算，同时支持 `--max-tokens <N>` 与 `--max-cost-usd <USD>` 在每批提交前检查本次增量用量/成本并在达标后安全停机，退出时输出包含 `processed`、`updated`、`fingerprint`、`usage_tokens`、`estimated_cost_usd` 与 `free_remaining_estimate` 的脱敏 JSON 摘要。
  - 修改 PiMC Python 代码、`config.yaml` 或 `.env` 中的 `PIMC_EMBEDDING_*` 配置后，**需在维护窗口手动重启 Hermes Gateway 服务**方可生效。

## `promote-primers`：高频问题与出处

本地时间每日 **04:30** 在 Dreamer 线程池执行，沿用已有的租约、空闲门控、重启补跑和超时。`/ctx-dream promote-primers` 可手动投递，`/ctx-dream all` 也包含它。覆盖默认时间或关闭自动执行：

```yaml
pimc:
  dreamer:
    tasks:
      promote-primers:
        schedule: '30 4 * * *'  # 改为 'off' 关闭自动执行
```

- 只记录显式 `ctx_search` 和 `ctx_expand` 的成功归档命中。一次调用最多投一票，重复命中同章同问题不叠加。同一授权项目留最近 512 个观测；搜索保存规范化查询，展开保存章节标题，不复制原始工具输出。仅关闭 cron 不会清除事件，也不会禁止手动运行。
- 每次最多取 128 条未消费记录，排除未物化和 fallback 章节。相对于种子问题的余弦相似度至少 0.82，且来自至少三个独立章节，才询问模型。模型不可用或只剩散列向量时跳过，不把关键词匹配当成语义聚类。每轮最多 4 个候选主题，每主题最多 12 章。
- 模型必须引用至少三个有效来源。落库前复验租约、权限、查询、章节内容。结果保存为 `category=primer`、`importance=0.95`，`primer_sources` 保存引用，`primer_consumed` 防止反复生成。通用分类、合并和工作区复验不改写 Primer。只复用冻结的项目事实板；热缓存期间不插播，冷刷新后按预算显示。
- 新增表为 `note_conditions`、`note_boundaries`、`primer_events`、`primer_consumed`、`primer_sources`。旧版 v2 库通过幂等建表和 `note_boundaries.shown_ids` 增列扩展，不重写旧项目键。部署前仍应停服备份并对齐配套宿主。
