# Hermes 三层混合记忆架构白皮书（全渠道本体统一版）

> 历史设计与示例，不代表已发布的补丁或性能保证。本文中的路径、账号和部署参数均为占位；实际宿主要求与安装步骤见 [README](../README.md)。

- **目标仓库**：`<PLUGIN_REPO>`（`docs/ARCHITECTURE.md`）
- **宿主内核**：`<HERMES_HOST_REPO>`（最小非侵入式钩子补丁，共 5 个独立原子 Commit）
- **外围适配**：Hermes Gateway 原生平台（Telegram / Discord / Slack / CLI / Cron）与 HTTP 接入端（`example_bridge` / API Server）全渠道一视同仁

## 一、全局三层混合记忆架构与职责边界

### 1.1 核心架构原则

1. **Hermes 本体绝对核心**：L1（滚动章节上下文引擎 `pimc`）、L2（跨平台固定小本本 `objects.json`）、L3（动态长期记忆银行 `hindsight_hub`）100% 收敛至 Hermes 本体插件层。Telegram、Discord、CLI、Cron 与 QQ Bridge v2 共享同一套身份解析、同一套章节折叠引擎与同一套长期记忆银行，外围渠道退化为纯传输与元数据透传层。
2. **单 Session 终身永续 + `state.db` 原地软归档**：彻底废除 `指定时间` 每日强切 Session、`定时` 跨日闲聊总结交接以及 Gateway 定时重置策略（锁死 `ResetPolicy.mode = "none"`）。每个会话槽位（如 `qq_group_100000002`、`tg_group_-100xxx`、`tg_dm_<uid>`、`qq_private_100000001`）终身使用同一 `session_id`；`pimc` 在折叠旧章节时联动将 `state.db` 已归档消息原地标记为 `active = 0, compacted = 1`，单会话累积十万楼每次查询仍保持 `< 2ms`，且仅在管理员显式发送 `/new` 时执行原地软重置。
3. **彻底替代 Hermes 原生静态文件记忆**：正式关闭 Hermes 内置 `MEMORY.md`（2,200 字符硬上限）与 `USER.md`（1,375 字符硬上限）及其 `memory` 文件增删改工具，消除常驻 System Prompt 膨胀与字符串替换失败痛点，由 L2 `objects.json` + L3 Hindsight 多 Bank（含专属运维环境库 `hermes_env`）+ 新一代语义记忆工具集完整接管。

### 1.2 全局架构拓扑图

```mermaid
flowchart TB
    subgraph Channels["全渠道统一接入层 (纯传输与元数据归一化)"]
        TG["Telegram Adapter (私聊 / 群聊 + 静默消息旁路)"]
        DC["Discord / Slack Gateway (原生 SessionSource)"]
        CLI["Hermes CLI / Cron (本地授信终端与定时任务)"]
        QQ["QQ Bridge v2 (极薄 HTTP 透传 + 静态术语表)"]
    end

    subgraph Kernel["Hermes 本体最小补丁层 (<HERMES_HOST_REPO>)"]
        META["TurnActorMeta 归一化器 (零信任校验 is_owner_private)"]
        PASSIVE["全渠道旁路汇流口 (pre_gateway_dispatch + POST /v1/memory/ingest)"]
        EPHEM["瞬态隔离器 (<ephemeral-turn-context> 入库剥离 / 送模挂载)"]
        STATEDB["state.db 原地软归档层 (active=0, compacted=1 + 按主键回查)"]
    end

    subgraph PluginRepo["独立插件仓库 (hermes-3tier-memory)"]
        L2["L2 entity_registry (objects.json / observed / proposals)"]
        L1["L1 pimc ContextEngine (tags §N§ / P1..P4 章节 / 双态缓存门禁)"]
        L3["L3 hindsight_hub (IngestSpooler WAL / 多说话人精准 prefetch / 新记忆工具集)"]
    end

    subgraph External["本地常驻服务"]
        HS["Hindsight API + 可选 Embedding/Rerank"]
    end

    TG --> META
    DC --> META
    CLI --> META
    QQ --> META

    TG -. "未 @bot 群聊静默流水" .-> PASSIVE
    DC -. "未触发回复群聊流水" .-> PASSIVE
    QQ -. "POST /v1/memory/ingest" .-> PASSIVE

    META --> L2
    META --> L1
    META --> L3
    PASSIVE --> L3
    L1 <--> STATEDB
    L1 --> EPHEM
    L2 --> EPHEM
    L3 --> EPHEM
    L3 <--> HS
```

### 1.3 新旧资产职责重构与精确边界表

| 原有组件 / 机制 | 痛点与瓶颈 | 终极处置策略 | 承接目标与精确职责边界 |
| --- | --- | --- | --- |
| **Hermes `SOUL.md`** | 常混入零散业务规则 | **保留并提纯** | 常驻 **Slot 0**，仅存助手的静态人格、语气基调与说话风格（“我是谁、怎么说话”）。 |
| **Hermes `skills/`** | 无（按需加载） | **完整保留** | 存储多步操作流 SOP、工具手册与排障规程（“特定复杂任务怎么做”），触发时按需注入。 |
| **Bridge `lorebooks.db`** | 无（现存 公共术语） | **保留静态词典** | 仅存确定性关键词匹配的群公共黑话与定型文百科，包入 **Slot 4** 瞬态块，严禁写个人动态。 |
| **Hermes `USER.md`** | 1,375 字符死上限 | **彻底关闭并拆迁** | `memory.user_profile_enabled: false`；跨平台核心身份、称呼与隐私红线迁入 **L2 `objects.json`**，个人动态背景迁入 **L3 `owner_private` Bank**。 |
| **Hermes `MEMORY.md`** | 2,200 字符死上限，`replace` 易失败 | **彻底关闭并拆迁** | `memory.memory_enabled: false`；全局硬红线浓缩进 **L2 `system_invariants`（<=300 tokens）**，端口/目录/项目经验迁入 **L3 `hermes_env` Bank**（无上限，按需召回）。 |
| **默认 `ContextCompressor`** | 单层摘要反复覆盖失真，无法回查原文 | **插件级接管替换** | 由 **L1 `pimc` (`PiMagicContextEngine`)** 替换，提供 `§N§` 编号、`P1..P4` 衰减章节与 `ctx_expand` 秒级无损回捞。 |
| **Bridge `PortrayalStore`** | 定期自动覆写，人设漂移且不隔离群 | **停用自动重算** | `portrayal.enabled: false`；确认的静态名号/常用马甲提纯入 **L2 `objects.json`**，日常言行演化交由 **L3 Hindsight** 记录。 |
| **历史数据** | 来源和权限边界不同 | **离线预检后迁移** | 私聊与群聊分别验证，按授权范围导入独立 Bank。 |

## 二、Prompt Cache 100% 锁死前缀的 5 段式消息布局

无论请求来自 Telegram、CLI 还是 QQ Bridge v2，Hermes 在送往上游 LLM Provider 前，统一由 `pimc.select_context()` 组装为严格单向生长的 **Slot 0 ~ Slot 4** 五段结构：

| 槽位 | 消息位置 | 注入来源与内容组成 | 变动频率与缓存守恒契约 |
| --- | --- | --- | --- |
| **Slot 0** | `messages[0]` System 上半部 | `SOUL.md` + 固定工具 Schema 集合 + `pimc` 冻结日期锚点 `frozen_date_str` + `objects.json` 全局硬铁律 `system_invariants` + 渠道静态环境头（如 `[当前会话: Telegram群聊 <id>]`） | **0 字节变动**：`cache-stable pass` 期间连日期字符串与工具顺序均严格冻结。 |
| **Slot 1** | `messages[0]` System 下半部 | L2 `entity_registry` 按当前 `scope_key` 与 `allow_owner_secrets` 升序渲染的 `<entity-directory>`（仅含主人与本群 `pinned` 常驻成员，上限 25 人） | **0 字节变动**：未审批更新 `objects.json` 主表则整天一字不改；即使主表更新也延迟到下一次冷期刷新。 |
| **Slot 2** | `messages[1..2]` 桥接消息对 | `messages[1]` (User): `<session-history>`（`P1..P4` 分级章节目录与 `§start§-§end§` 索引）；`messages[2]` (Assistant): 固定确认回执 | **热期内 100% 冻结**：5 分钟 `cache_ttl` 内直接输出 `frozen_session_history` 快照，新生成的 `staged` 章节暂不合入。 |
| **Slot 3** | `messages[3..N-1]` 活跃历史流 | `state.db` 中 `active = 1` 且 `tag_number >= view_floor_tag` 的原始消息与完整 `tool_calls` / `tool` 轨迹，带 `§N§` 前缀与 `>=15m` 静态时间差 `[+Δt]` | **纯尾部 Append**：所有历史消息入库前已剥除 `<ephemeral-turn-context>`，前序字节永不回改，100% 命中 Prefix Cache。 |
| **Slot 4** | `messages[N]` 当轮最新 User | 顶部单一 `<ephemeral-turn-context>`（含 L3 `<hindsight-memories>`、非常驻发言人卡片、实时改名提示、Bridge 术语表 `<lorebook-context>` / 好感 / 滑窗、`[Auto-recall hint]`）+ 当轮 `[时间] 【说话人】原话` + 多模态图片 Parts | **唯一动态变化区**：仅存在于本轮送模内存副本的最末端，不写回 `state.db`，零破前缀、零跨轮回音污染。 |

## 三、全渠道统一接入矩阵与 `<HERMES_HOST_REPO>` 最小内核补丁清单

### 3.1 全渠道 `TurnActorMeta` 归一化矩阵

所有接入渠道在进入 Agent 回合前，统一映射为不可变的 `TurnActorMeta`，彻底消除“只认 HTTP 头、不认原生 Gateway”的割裂：

| 接入渠道 | 原始元数据载体 | `scope_key` 规范格式 | `sender_account` 格式 | Hindsight 读写 Bank 路由 | `is_owner_private` 授信条件 |
| --- | --- | --- | --- | --- | --- |
| **Telegram 私聊** | `gateway/session.py` `SessionSource(platform="telegram", chat_type="dm")` | `tg:private:<user_id>` | `tg:<user_id>` | 主人读写 `owner_private` + `hermes_env` 并只读联查全群；他人独立 `dm_tg_<uid>` | `scope_key` 命中 `trusted_owner_scopes` 且 `person_id == owner` |
| **Telegram 群聊 / Topic** | `SessionSource(platform="telegram", chat_type="group"\|"thread")` + Adapter `@` 实体 | `tg:group:<chat_id>` | `tg:<user_id>` | 仅读写 `tg_group_<chat_id>`（物理隔离私聊库） | **恒为 `False`**（哪怕主人在群内发言亦严格置 `False`） |
| **Discord / Slack** | `SessionSource(platform="discord", chat_type="dm"\|"channel"\|"group")` | `discord:private:<uid>` 或 `discord:channel:<cid>` | `discord:<user_id>` | 私聊同上；频道仅读写 `discord_channel_<cid>` | 仅当 `chat_type == "dm"` 且命中 `trusted_owner_scopes` 时为 `True` |
| **QQ Bridge v2 (API Server)** | `api_server.py` `X-Hermes-Session-Key` + `X-Hermes-Sender-*` Headers | `qq:private:100000001` 或 `qq:group:<gid>` | `qq:<sender_id>` | 主人私聊走 `owner_private` + `hermes_env` + 联查全群；群聊锁死 `qq_group_<gid>` | Bearer 鉴权通过 + `chat_type == "private"` + 命中 `trusted_owner_scopes` |
| **Hermes 本地 CLI** | 本地终端直接启动 `AIAgent` | `cli:local` | `cli:local` | 读写 `owner_private` + `hermes_env`，只读联查全部群 Bank | **恒为 `True`**（本机控制台进程级授信） |
| **Cron / 定时任务** | Scheduler `SessionSource` + 投递目标 `target_scope_key` | 继承投递目标的 `scope_key` | `cron:system` | 目标为主人私聊时读 `owner_private` + `hermes_env`；**目标为群聊时强制降权锁死该群 Bank** | **仅当投递目标命中 `trusted_owner_scopes` 时为 `True`**，防定时任务群内泄密 |

### 3.2 全渠道静默群聊流水（未触发回复消息）统一捕获路径

群聊中 90% 不触发模型回复的日常对话是构建 L3 动态世界书的核心原料，分两条零遗漏路径汇入同一内存缓冲池 `MemoryProvider.ingest_passive_events()`：

1. **Gateway 原生平台（Telegram / Discord）进程内直通**：
  - 在 `plugins/platforms/telegram/adapter.py`（及 Discord adapter）的群聊 `require_mention` 门禁处：当消息未 `@bot` 也未回复 Bot 消息、即将被过滤丢弃前，提取 `(chat_id, message_id, sender_id, sender_name, text, mentioned_ids, timestamp)` 调用内核轻量钩子 `emit_passive_chat_event(event)`，随后照常返回忽略。
  - 在 `gateway/run_inbound.py:66-101, 225` 的 `_hm_pre_gateway_dispatch_hook(event, source)` 中挂载 `pre_gateway_dispatch` 监听器，对已通过 Adapter 但后续因频控或非唤醒规则未进入 `_build_fresh_agent` 的消息做兜底捕获（按 `event_id` 幂等去重）。全程进程内内存入队，零 HTTP 往返。
2. **外部 HTTP 平台（QQ Bridge v2）微批推送**：
  - Bridge 在 `inbound-flow.js:222` 监听 `EVENTS.MESSAGE_RECEIVED`，将白名单群中 `ROUTES.IGNORE` 的静默消息按 5 秒 / 10 条微批 POST 至 `api_server.py` 新增的 `POST /v1/memory/ingest`，汇入同一个 `MemoryProvider.ingest_passive_events()`。

### 3.3 `<HERMES_HOST_REPO>` 最小内核补丁精确清单（5 个独立原子 Commit）

所有核心算法均放在新仓库 `hermes-3tier-memory` 中，`<HERMES_HOST_REPO>` 仅打以下 **5 个极薄钩子补丁（总计约 170 行，均带降级保护，未启用新插件时行为与原版 100% 一致）**：

#### Patch 1：新增 `agent/turn_actor.py` 并在 Gateway / API / CLI 全入口绑定 `TurnActorMeta`

- **涉及文件**：
  - `agent/turn_actor.py`（新增 ~55 行）
  - `gateway/run_turn_runner.py:1102-1120`（`_build_fresh_agent` 绑定 `SessionSource` → `TurnActorMeta`）
  - `gateway/platforms/api_server.py:75-76, 1621`（从 `X-Hermes-*` Headers 构造 `TurnActorMeta`）
  - `hermes_cli/` CLI 与 Cron 入口（构造 `cli:local` 或按目标降权的 `cron` `TurnActorMeta`）
- **核心代码骨架**：

```python
# <HERMES_HOST_REPO>/agent/turn_actor.py
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import unquote

@dataclass(frozen=True)
class TurnActorMeta:
    session_id: str
    scope_key: str               # 例: "tg:group:-100123", "qq:private:100000001", "cli:local"
    platform: str                # "telegram" | "discord" | "qq" | "cli" | "cron" | "api"
    chat_type: str               # "private" | "group" | "channel" | "thread" | "cli"
    chat_id: str
    sender_id: str
    sender_name: str = ""
    sender_card: str = ""
    mentioned_ids: tuple[str, ...] = ()
    trusted_transport: bool = False  # 本地进程 / 已过 Bearer 鉴权为 True
    is_owner_private: bool = False   # 仅由服务端 EntityRegistry 白名单二次签发

    @property
    def sender_account(self) -> str:
        return "cli:local" if self.platform == "cli" else f"{self.platform}:{self.sender_id}"

CURRENT_TURN_ACTOR: ContextVar[TurnActorMeta | None] = ContextVar("CURRENT_TURN_ACTOR", default=None)

def from_gateway_source(session_id: str, source, mentioned_ids: tuple[str, ...] = ()) -> TurnActorMeta:
    plat = "tg" if str(source.platform.value) == "telegram" else str(source.platform.value)
    is_dm = source.chat_type == "dm"
    norm_type = "private" if is_dm else source.chat_type
    scope = f"{plat}:private:{source.user_id or source.chat_id}" if is_dm else f"{plat}:group:{source.chat_id}"
    return TurnActorMeta(
        session_id=session_id,
        scope_key=scope,
        platform=plat,
        chat_type=norm_type,
        chat_id=str(source.chat_id),
        sender_id=str(source.user_id or source.chat_id),
        sender_name=source.user_name or "",
        mentioned_ids=mentioned_ids,
        trusted_transport=True,
    )

def from_api_headers(session_id: str, headers: dict, auth_verified: bool) -> TurnActorMeta:
    plat = (headers.get("x-hermes-platform") or "api").strip().lower()
    chat_type = (headers.get("x-hermes-chat-type") or "private").strip().lower()
    sender_id = (headers.get("x-hermes-sender-id") or "anonymous").strip()
    chat_id = (headers.get("x-hermes-chat-id") or sender_id).strip()
    scope = (headers.get("x-hermes-session-key") or f"{plat}:{chat_type}:{chat_id}").strip()
    mentions = tuple(x for x in (headers.get("x-hermes-mentioned-ids") or "").split(",") if x.strip())
    return TurnActorMeta(
        session_id=session_id,
        scope_key=scope,
        platform=plat,
        chat_type=chat_type,
        chat_id=chat_id,
        sender_id=sender_id,
        sender_name=unquote(headers.get("x-hermes-sender-name") or ""),
        sender_card=unquote(headers.get("x-hermes-sender-card") or ""),
        mentioned_ids=mentions,
        trusted_transport=bool(auth_verified),
    )
```

#### Patch 2：Telegram/Gateway 静默群聊钩子 + `POST /v1/memory/ingest` + `MemoryProvider` 扩展方法

- **涉及文件**：
  - `agent/memory_provider.py:75`（基类新增默认 no-op 方法 `ingest_passive_events(self, events: list[dict]) -> dict` 与 `handle_entity_api(self, method: str, payload: dict) -> dict`）
  - `plugins/platforms/telegram/adapter.py`（在 `require_mention` 群聊未命中 `@` 提前返回前，调用 `dispatch_passive_event`）
  - `gateway/platforms/api_server.py`（新增 Bearer 鉴权保护的 `POST /v1/memory/ingest` 与 `GET/POST /api/memory/entities`）
- **核心代码骨架**：

```python
# plugins/platforms/telegram/adapter.py (require_mention 过滤分支插入)
if is_group and self.require_mention and not is_mentioned_or_reply_to_bot:
    emit_passive_gateway_event(
        platform="tg",
        scope_key=f"tg:group:{chat_id}",
        chat_id=str(chat_id),
        event_id=f"tg:msg:{chat_id}:{message.message_id}",
        sender_id=str(sender.id),
        sender_display_name=sender.full_name or sender.username or "",
        sender_card=f"@{sender.username}" if sender.username else "",
        mentioned_ids=extracted_mention_ids,
        timestamp=int(message.date.timestamp()),
        text=extracted_plain_text,
        triggered_bot_reply=False,
    )
    return None
```

#### Patch 3：`state.db` 按主键水位线原地软归档、工具占位瘦身与按 ID 回查

- **涉及文件**：
  - `hermes_state_common.py:426`（新增复合索引 `idx_messages_session_active_id ON messages(session_id, active, id)`）
  - `hermes_state_messages.py`（`get_messages_as_conversation` 附带 `_db_id` 与 `_created_at`；新增 `archive_messages_in_place`、`replace_message_content_stub` 与 `get_messages_by_db_ids`）
- **核心代码骨架**：

```python
# <HERMES_HOST_REPO>/hermes_state_messages.py
def archive_messages_in_place(
    conn,
    session_id: str,
    max_db_id: int | None = None,
    extra_db_ids: list[int] | None = None,
) -> int:
    cur = conn.cursor()
    affected = 0
    if max_db_id is not None:
        cur.execute(
            "UPDATE messages SET active = 0, compacted = 1 "
            "WHERE session_id = ? AND active = 1 AND id <= ?",
            (session_id, int(max_db_id)),
        )
        affected += cur.rowcount
    if extra_db_ids:
        placeholders = ",".join("?" for _ in extra_db_ids)
        cur.execute(
            f"UPDATE messages SET active = 0, compacted = 1 "
            f"WHERE session_id = ? AND active = 1 AND id IN ({placeholders})",
            [session_id, *[int(i) for i in extra_db_ids]],
        )
        affected += cur.rowcount
    conn.commit()
    return affected

def get_messages_by_db_ids(conn, session_id: str, db_ids: list[int]) -> list[dict]:
    if not db_ids:
        return []
    placeholders = ",".join("?" for _ in db_ids)
    rows = conn.execute(
        f"SELECT id, role, content, api_content, created_at, active, compacted "
        f"FROM messages WHERE session_id = ? AND id IN ({placeholders}) ORDER BY id ASC",
        [session_id, *[int(i) for i in db_ids]],
    ).fetchall()
    return [dict(r) for r in rows]
```

#### Patch 4：`<ephemeral-turn-context>` 入库剥离与送模瞬态挂载 + 私有字段清理

- **涉及文件**：
  - `agent/turn_context.py:725, 1053`
  - `agent/turn_api_request.py:139`
- **设计要点**：
  1. 入站 User 消息持久化写入 `state.db` **之前**，用正则切离顶部的 `<ephemeral-turn-context\b[^>]*>[\s\S]*?</ephemeral-turn-context>` 存入本轮内存变量 `turn_ephemeral_blocks`，**仅将干净的用户原话落入 `state.db`**；
  2. `MemoryProvider.prefetch()` 返回的 `<hindsight-memories>` 同样追加入 `turn_ephemeral_blocks` 内存列表，由 `pimc.select_context()` 统一包裹挂载到出站 `messages[-1]` 顶部，从物理上消灭 Issue #7265 `<memory-context>` 历史落库回音污染；
  3. `turn_api_request.py` 序列化发往上游 API 前，统一剔除消息字典中 `_db_id`、`_created_at` 等以 `_` 开头的内部追踪键。

#### Patch 5：外部插件仓库目录挂载与全渠道 `/new` 原地软重置收口

- **涉及文件**：
  - `plugins/plugin_loader.py`（读取环境变量 `HERMES_EXTRA_PLUGIN_DIRS` 或 `config.yaml` `plugins.extra_dirs`，直接加载 `<PLUGIN_REPO>/plugins`）
  - `gateway/config.py:360`（确保 `ResetPolicy.mode = "none"`）
  - Gateway `/new` & `/reset` 处理器、CLI `/new` 处理器、`gateway/platforms/api_server.py`（新增 `POST /api/sessions/{session_id}/soft-reset`）：检测到当前激活的 `ContextEngine` 支持 `supports_in_place_reset = True` 时，不再创建新 `session_id`，统一调用 `context_engine.on_session_reset(session_id, mode="fold"|"hard")` 并置 `agent._last_compaction_in_place = True`。

## 四、L1 `pimc` ContextEngine 深度设计

### 4.1 对齐 `@cortexkit/pi-magic-context@0.49.125` 解耦形态

`pimc` 以 `memory.enabled: false` 解耦模式移植 `@cortexkit/pi-magic-context` 核心机制（关闭其与 L2/L3 重叠的 `<project-memory>`，100% 保留 `tags`、`compartments` P1~P4、双态缓存门禁、`pending_ops` 与 `ctx_*` 工具集）。

#### `pimc_context.db`（SQLite）表结构

- 日志模式遵循宿主 SQLite 安全检查。有 WAL-reset 风险或宿主无法检测时要求 `DELETE` + `FULL`，切换失败不继续写库。
- Slot 3 已裁剪的推理标签集合随冷刷新冻结，重开引擎也不在热轮移动。翻篇按当前压力渲染。`/ctx-wrapup --now` 在宿主 turn 与 compression 双租约内执行，发布保留历史；竞争失败不改保留数。
- Dreamer 预检与前台绑定同一授权项目。无驻留 actor 时后台任务可沿用本会话已鉴权目标，工具读取仍按当前权限判定。归并在每个授权 scope 内按 `end_tag` 正序推进，遇到首个未升级 fallback 时暂停该 scope。记忆快照按 ID 轮转，每页最多 128 条、64,000 字符，成功后推进页游标。

- `session_meta(scope_key PRIMARY KEY, session_id, last_served_at, frozen_date_str, frozen_entity_hash, frozen_session_history, materialized_up_to_tag, materialized_up_to_db_id, view_floor_tag, history_floor_tag)`
- `tags(scope_key, tag_number, session_id, db_message_id UNIQUE, role, sender_account, token_count, created_at, status, PRIMARY KEY(scope_key, tag_number))`（仅存索引与预计算 `token_count`，正文零冗余驻留 `state.db`）
- `compartments(id INTEGER PRIMARY KEY, scope_key, start_tag, end_tag, start_db_id, end_db_id, title, p1, p2, p3, p4, importance, p1_embedding BLOB, status TEXT CHECK(status IN ('staged','materialized')), created_at)` + `compartments_fts`（FTS5 虚拟表）
- `pending_ops(id INTEGER PRIMARY KEY, scope_key, op_type, target_tags_json, created_at, executed_at)`
- `archived_tool_blobs(db_message_id PRIMARY KEY, session_id, tag_number, tool_name, raw_content, created_at)`（仅供被 `ctx_reduce` 原地瘦身的超大工具输出无损还原）

### 4.2 双态缓存门禁与四级压力带

1. **热缓存期（`cache-stable pass`）**：
  - 判定条件：`now - last_served_at < cache_ttl`（默认 `300s`）**且** 当前上下文总 Token 未触及硬压力线 `force_materialization (60%)` 与 `emergency (90%)` **且** 未收到 `/ctx-flush` 或 `/new`。
  - 严格不变量：
    - Slot 0 保持 `frozen_date_str`；
    - Slot 1 保持缓存的 `<entity-directory>`（忽略热期内的 `entity_dirty`）；
    - Slot 2 原样输出 `frozen_session_history`（后台 Historian 刚写好的 `status='staged'` 章节**暂不合入**，已有章节 P1~P4 等级**绝不升降**）；
    - 模型调用的 `ctx_reduce(drop=[...])` 仅写入 `pending_ops` 表排队，本轮不删改任何历史消息；
    - Slot 3 严格只从 `materialized_up_to_db_id + 1` 向尾部追加新产生的消息。
2. **自然翻篇时刻（`cache-busting pass`）**：
  - 触发条件（满足其一）：① 距上一轮 `>= 300s`（群聊/私聊自然间隙，上游 KV Cache 本已过期，此时重构前缀**零额外缓存代价**）；② 活跃窗口达到压力带（冷期 `execute >= 45%`、热期强制 `force_materialization >= 60%`、紧急同步阻塞压缩 `emergency >= 90%`）；③ 显式 `/ctx-flush` 或 `/new`。

### 4.3 Historian 后台提炼与 `state.db` 原地软归档事务序

```mermaid
sequenceDiagram
    autonumber
    participant Turn as "Hermes TurnRunner"
    participant PIMC as "PiMagicContextEngine"
    participant CDB as "pimc_context.db"
    participant SDB as "Hermes state.db"
    participant Hist as "Historian 异步协程"

    Turn->>SDB: "get_messages_as_conversation(session_id) -> 仅读 active=1 行 (恒定 12~60 行)"
    Turn->>PIMC: "select_context(active_msgs, turn_actor)"
    PIMC->>CDB: "为新增 _db_id 分配连续 §N§ 并记录 token_count"

    alt "Cache-Busting Pass (间隔 >= 5m 或 水位 >= 60%)"
        PIMC->>CDB: "Step 1: 读取全部 staged 章节, 按 12k 预算重排 P1..P4"
        PIMC->>PIMC: "Step 2: 计算 safe_cutoff_db_id (保留尾部 >=16k tokens & >=12条, 回退对齐 role=='user' 前一轮)"
        PIMC->>CDB: "Step 3 (先提交索引库): BEGIN -> 更新 status='materialized' & 写入新 frozen_session_history -> COMMIT"
        PIMC->>SDB: "Step 4 (再软归档正文库): archive_messages_in_place(max_db_id=safe_cutoff_db_id) -> active=0, compacted=1"
        PIMC->>SDB: "Step 5: 执行 pending_ops 中超长 tool 输出原地替换为 stub (原文存 archived_tool_blobs)"
        PIMC->>Turn: "置 agent._last_compaction_in_place = True"
    else "Cache-Stable Pass (< 5m 热聊期)"
        PIMC->>CDB: "直接读取 frozen_session_history, 零改动 state.db"
    end

    PIMC-->>Turn: "返回 5 段式锁前缀 messages[0..N]"

    par "回合结束后后台非阻塞检查"
        PIMC-->>Hist: "若未覆盖活跃区 > 12,000 tokens, 启动 Historian"
        Hist->>Hist: "按 expand_tools 模板折叠长工具结果 (上限 1000 chars), 注入 >=15m [+Δt]"
        Hist->>CDB: "生成 Title + P1..P4 + p1_embedding, INSERT compartments (status='staged')"
    end
```

- **孤立 Tool 结果防崩铁律**：计算 `safe_cutoff_db_id` 时，若候选切点落在 `assistant(tool_calls)` 与其对应的 `role == "tool"` 之间，强制向旧消息方向回退至该轮发起的 `role == "user"` 消息之前，确保 `state.db` 留存的 `active = 1` 首条消息永远是合法的 `user` 消息，彻底杜绝 OpenAI / Claude / Gemini API `orphaned tool_result` `400` 报错。
- **`/new` 原地软重置语义（全渠道不换 `session_id`）**：
  - 默认 `/new`（`mode="fold"`）：立即调用 `archive_active_up_to` 将当前会话全部 `active = 1` 消息置为 `active = 0, compacted = 1`（Slot 3 瞬间归零），`view_floor_tag` 推进至 `max_tag + 1`，并将旧章节在 Slot 2 中全部折叠为单行 `P4` 索引；同时递增 `session_meta.note_epoch` 隔离重置前的会话级 `ctx_note` 待办（避免旧待办跨 `/new` 串台），而按稳定 `project`（如 `qq:group:<群号>` / `qq:private:<QQ号>`）共享的 `<project-memory>` 长期事实完整保留。
  - `/new --hard`（`mode="hard"`）：额外推进 `history_floor_tag = view_floor_tag`，连 Slot 2 旧章节目录与旧 `ctx_note` 一并隐藏，仅保留 `<project-memory>`、L2 小本本与 L3 Hindsight 长期记忆。
- **`<session-history>` 重要性衰减与后台自动收敛**：
  - `Historian.render()` 基于章节 `importance` 执行指数半衰期衰减（`H = 24 * 2^((imp_100 - 50)/25) / pressure`）映射 `P1..P4` 与 Tier 5 归档省略提示，并对章节文本执行 XML 转义；当同步压缩先生成 `is_fallback=1` 应急摘要时，后台线程池自动异步升级为完整 LLM 摘要并在下次冷刷新生效（热期绝不破前缀）。
  - 首章满 30 分钟后由 15 分钟空闲巡检排队。累计至少 3 章时可在翻篇或轮末触发增量归并，默认设 60 秒防抖。手动归并每次最多 4 批，每批 8 章。已排空时返回 `up_to_date`，`--force` 可重查近期章节。

**本地 Dreamer 定时维护**

| 系统本地时间 | 任务 | 行为 |
| --- | --- | --- |
| 每日 02:00 | `map-memories` | 在工作区内只读建立路径和符号映射 |
| 每日 03:00 | `consolidate`、`verify` | 排空已物化账本，复核失效的工作区引用 |
| 周日 04:00 | `verify-broad`、`curate` | 广查已映射引用，归档 TTL 过期条目、轮转分类去重并补齐向量 |
| 每日 05:00 | `retrospective` | 读取原始对话增量，经摩擦门控提炼纠错规则。群聊过滤个人画像类输入和产出 |
| 每日 06:00 | `classify-memories` | 为待分类记忆校准重要性，保留项目归属 |

- `DreamScheduler` 随文件库开启，已选用 PiMC 的 profile 在插件注册时恢复既有数据库。启动延迟 60–75 秒，之后每 15 分钟检查。关机错过多个周期时，每项任务补跑一次并推进到未来最近周期。
- `task_schedule_state` 按 `(project_key, task_name)` 持久化到期时间、最近状态、游标和 600 秒 SQLite 租约。定时、手动和轮末任务使用独立的单工作线程 `dreamer_pool`，并共享同一条租约。Historian 与向量索引使用各自的线程池。
- `/ctx-status` 展示调度状态。`/ctx-dream [任务名|all] [--force]` 提交后台维护，默认 `consolidate`。可在 `pimc.dreamer.schedules` 按任务覆盖五字段 cron，空字符串或 `off` 关闭其自动调度。活跃记忆超过预算 1.5 倍时，`curate` 可额外在每日 04:00 窗口运行。

### 4.4 `pimc` 原生暴露工具集

- `ctx_expand(start: int = None, end: int = None, tag: int = None, verbose: bool | None = None)`：单标签 `tag=N` 默认还原原始工具输出，超过 `max(30000, 0.35 × 有效窗口)` token 时返回首尾预览和原始字节数；范围展开 `start..end` 施加 `15,000` token 硬预算与续读游标提示（范围 `verbose=True` 对超大原始工具输出提供字节预览），并对已在活跃桌面可见的未压缩范围返回防重提示。
- `ctx_search(query: str, limit: int = 5, sources=None, from_tag=None, to_tag=None, include_visible=False)`：跨历史 `compartments`、原始 `messages`、会话 `notes` 与 `<project-memory>` 执行 RRF 混合检索，默认自动过滤已在当前桌面或冻结 `<project-memory>` 中可见的重复项。
- `ctx_reduce(drop_tags: list[int], reason: str)`：兼容整数列表、`§N§` 字符串清洗及紧凑范围（如 `"3-5,8"`），将已消费工具输出排入 `pending_ops`；配合跨轮工具保护窗口（最新 3 个工具调用及尾部保护 token 窗口）与 Channel 1 阻尼/5 轮 Sticky 状态机、旧 `ctx_*` 管理输出自动回收和 `keep_reasoning_tokens` 思考链预算裁剪。
- `ctx_memory(action="write"|"update"|"get"|"archive"|"delete"|"list", ...)` 与 `ctx_note(action="read"|"write"|"update"|"dismiss", ...)`：`ctx_memory` 绑定稳定 `project` 跨会话/跨 `/new` 共享长期事实；`ctx_note` 绑定 `(session_id, note_epoch)` 会话级隔离，`<note-nudge>` 实施 15 分钟冷却与近期可见抑制。

## 五、L2 跨平台固定小本本 `objects.json` 与替代 `USER.md` 设计

### 5.1 三表分离防漂移机制（`$HERMES_HOME/memory/entity_registry/`）

1. **`objects.json`（权威主表）**：唯一允许进入 Slot 0 `system_invariants` 与 Slot 1 `<entity-directory>` 的数据源。**严禁任何定时总结任务自动覆写**，仅接受主人指令（`entity_admin` / `/小本本`）或提案审批写入。
2. **`objects.observed.json`（实时观测副表）**：各渠道入站或旁路摄取时自动刷新 `{ "qq:100000003": { "display_name": "Alice", "card": "蓝色风筝", "updated_at": ... }, "tg:100000004": { ... } }`。发现未收录的新群名片时，仅在当轮 **Slot 4** 补一行瞬态提示，绝不污染 Slot 1。
3. **`objects.proposals.json`（待审提案表）**：模型在聊天中识别到群友新固定马甲或明确雷区时，调用 `entity_propose` 写入此队列，由主人确认后合入主表。

### 5.2 跨平台聚合与承接 `USER.md` / 硬红线的 `objects.json` Schema

```json
{
  "schema_version": 2,
  "owner_person_id": "person:owner",
  "trusted_owner_scopes": [
    "qq:private:100000001",
    "tg:private:<OWNER_TG_USER_ID>",
    "cli:local"
  ],
  "system_invariants": [
    "示例项目使用公制单位。",
    "严禁在任何输出或日志中回显明文 API Key、Token 或网关敏感配置目录内容。"
  ],
  "slot1_max_pinned_per_scope": 25,
  "entities": {
    "person:owner": {
      "canonical_name": "owner",
      "is_owner": true,
      "accounts": [
        "qq:100000001",
        "tg:<OWNER_TG_USER_ID>",
        "cli:local"
      ],
      "aliases": ["管理员", "Owner"],
      "public_static": {
        "identity": "示例项目维护者",
        "taboos": ["群聊中严禁透露主人私聊未公开计划、私人日程与本机绝对路径细节"]
      },
      "scope_overlays": {
        "qq:group:100000002": {
          "pinned": true,
          "role_title": "群主 / 核心维护者",
          "local_aliases": ["群主"],
          "codes": ["温室=Orchid" ]
        },
        "tg:group:-100000005": {
          "pinned": true,
          "role_title": "Owner",
          "local_aliases": ["owner"],
          "codes": []
        }
      },
      "private_only": {
        "work_style": "示例记录按日期排序。",
        "workspace_overview": "示例工作区用于整理植物图鉴。",
        "private_directives": ["仅在授权范围内显示维护记录。"]
      }
    },
    "person:alice": {
      "canonical_name": "Alice",
      "is_owner": false,
      "accounts": ["qq:100000003", "tg:100000004"],
      "aliases": ["Kite"],
      "public_static": {
        "identity": "植物图鉴志愿者",
        "taboos": ["请勿公开未发布的草稿"]
      },
      "scope_overlays": {
        "qq:group:100000002": {
          "pinned": true,
          "role_title": "资深群友",
          "local_aliases": ["Alice"],
          "codes": []
        }
      }
    }
  }
}
```

### 5.3 双重隐私硬断言（物理裁剪 + 出站金丝雀守卫）

1. **第一重（反序列化层物理裁剪）**：
  `allow_owner_secrets` 仅在 `turn_actor.trusted_transport == True` 且 `turn_actor.chat_type in ("private", "cli")` 且 `turn_actor.scope_key in trusted_owner_scopes` 且 `resolve_person(turn_actor.sender_account) == owner_person_id` 四项同时为真时才置 `True`。否则在进入渲染器前直接从内存副本删除所有实体的 `private_only` 字段以及 `system_invariants` 中标记为私密开发态的条目。**主人在 QQ 群或 Telegram 群发言时，`chat_type == "group"`，`allow_owner_secrets` 必为 `False`**。
2. **第二重（`LLM_REQUEST_MIDDLEWARE` 出站防泄密断言）**：
  插件启动及重载 `objects.json` 时，提取所有 `private_only` 独有敏感指纹片段集；在 `LLM_REQUEST_MIDDLEWARE` 中，若当前轮 `allow_owner_secrets == False` 而发往 LLM 的序列化 `messages` 中命中任何私密指纹，立即阻断请求并抛出告警日志，构成数学级防线。

## 六、L3 `hindsight_hub`、替代 `MEMORY.md` 工具集与全量迁移方案

### 6.1 Windows 11 常驻部署与四类物理隔离 Bank 拓扑

采用 `local_external` 模式常驻运行 **`hindsight-api-slim`（`:<HINDSIGHT_PORT>` API / `:<HINDSIGHT_UI_PORT>` 管理 UI）**，彻底规避 `local_embedded` 300s 闲置自毁与冷启动超时问题：

- **向量服务**：按部署环境选择可信的 Embedding 与 Rerank 服务。远程服务会接收待处理文本。
- **四类物理隔离 Bank 拓扑**：
  1. **`hermes_env`（新增，专职替代 `MEMORY.md` 技术与环境记忆）**：存放本机服务端口表、仓库目录拓扑、长期架构决策、历史排障踩坑与验证经验。**仅在 `allow_owner_secrets == True`（主人 QQ 私聊 / TG 私聊 / 本地 CLI）时可读可写**，普通群聊 0 暴露。
  2. **`owner_private`（主人跨平台个人记忆库）**：存放主人跨 QQ 私聊、TG 私聊与 CLI 的个人行程、偏好演化、长期代办与跨群复盘结论。**仅在 `allow_owner_secrets == True` 时可读写**。
  3. **`<platform>_group_<chat_id>`（如 `qq_group_100000002`、`tg_group_-100xxx`）**：每个群/频道独立一个 Bank，记录群友日常经历、立下的 Flag、人际互动脉络与群内事件史。群聊回合**严格锁死单群 Bank 读写**；主人私聊回合通过 `recall_additional_banks` **单向只读联查**全部群 Bank。
  4. **`dm_<platform>_<uid>`**：非主人白名单好友私聊各自独立 Bank，互不串味。

### 6.2 全渠道统一 `HindsightIngestSpooler` 与多说话人防回音 `prefetch`

1. **写侧统一批处理与防重**：
  - 旁路静默消息（来自 Telegram Adapter 钩子、`pre_gateway_dispatch` 或 Bridge `/v1/memory/ingest`，`triggered_bot_reply=False`）与触发了回复的正式回合（来自 `MemoryProvider.sync_turn()`，含用户发言 + 助手回复）统一汇入 `HindsightIngestSpooler`，按 `event_id` 去重。
  - 入桶前统一查询 `objects.json` 的 `account_to_person` 反向索引，将多平台账号归一为同一自然人格式：
    `Alice [person:alice | tg:100000004] (2020-01-01T12:00:00+08:00): ...` 或 `Alice [person:alice | qq:100000003 | 名片:蓝色风筝] (...): ...`。
  - 群聊满 **25 条或 15 分钟**（私聊/CLI 满 **6 条或 5 分钟**）切分 Chunk，先写 `$HERMES_HOME/memory/hindsight_spool/pending.jsonl` 本地 WAL，再异步 `retain(async_=True)` 投递 `:<HINDSIGHT_PORT>`，投递成功推进游标，故障自动退避重放。
2. **读侧多说话人精准 `prefetch`（零回音）**：
  - 从 `CURRENT_TURN_ACTOR` 提取当前说话人 `canonical_name`、被 `@` 人 `canonical_name` 列表及洗净模板的纯文本构造查询词，并发检索目标 Bank（主人私聊/CLI 同时检索 `owner_private` + `hermes_env` + 按提及群号/人名联查群 Bank），预算上限 `900 tokens`。
  - 返回结果包装为 `<hindsight-memories>` 仅注入当轮 Slot 4 `<ephemeral-turn-context>`，绝不写入 `state.db`。

### 6.3 彻底取代原生 `memory(add/replace/remove)` 的新一代语义工具集

关闭 `memory.memory_enabled: false` 与 `memory.user_profile_enabled: false` 后，`tools/memory_tool.py` 下线，由 `hermes_3tier` 插件向模型提供以下零容量焦虑、权限自感知的工具组合：

| 新工具名称 | 开放范围 | 替代的原能力与精确行为逻辑 |
| --- | --- | --- |
| **`memory_remember(fact, category, subject, tags)`** | 全渠道（按权限自动路由） | **替代 `memory(action="add")`**：群聊调用强制写入当前群 `<plat>_group_<id>` Bank；主人私聊/CLI 调用按 `category`（`"env"` 进 `hermes_env`、`"personal"` 进 `owner_private`）直投 Hindsight `retain`，支持无限条数沉淀。 |
| **`memory_forget(target_query, correction)`** | 全渠道（群内仅限本群纠偏，私聊全权） | **替代 `memory(action="remove"\|"replace")`**：无需脆弱的精确子串匹配！先按语义定位 Hindsight 旧记忆条目并标记失效/删除，若附带 `correction` 则同步写入带最新时间戳的修正事实 `[SUPERSEDED] ...`。 |
| **`memory_search(query, domain, deep_reflect)`** | 全渠道（群聊锁死本群，主人私聊可跨全域） | **增强主动检索**：封装 Hindsight `recall`（`deep_reflect=False` 毫秒级混合检索）与 `reflect`（`deep_reflect=True` 跨时间线因果与人物关系深度推理）。 |
| **`entity_lookup(query)` / `entity_propose(...)`** | 全渠道 | 查询跨平台小本本身份与马甲；发现群友新称号/新雷区时提交变更提案入 `objects.proposals.json`（不破前缀）。 |
| **`entity_admin(action, person_id, patch)`** | **仅 `allow_owner_secrets == True` 暴露** | **替代 `USER.md` 编辑**：主人在 QQ 私聊、TG 私聊或 CLI 直接增改跨平台账号绑定、核心偏好、群常驻 `pinned` 名单或一键审批 `proposals`。 |

### 6.4 存量五源数据一次性拆迁流水线（`scripts/migrate_all_to_3tier.py`）

1. **`USER.md`（1,375 字）+ `MEMORY.md`（2,200 字）精准拆解**：
  - 混入其中的角色口癖/人设语句 → 归位合并至 `SOUL.md`；
  - 主人跨平台账号（`qq:100000001`、`tg:<id>`、`cli:local`）、核心协作铁律、隐私边界 → 写入 `objects.json` 的 `system_invariants` 与 `person:owner`（常驻总计压缩至 ~450 tokens，腾出近 80% 静态窗口）；
  - 本机端口映射、服务目录、历史排障记录、工具参数备忘 → 按主题切分为独立原子事实灌入 Hindsight **`hermes_env` Bank**；
  - 主人近期个人事项与动态上下文 → 灌入 Hindsight **`owner_private` Bank**；
  - 迁移校验通过后，将原 `MEMORY.md` 与 `USER.md` 归档备份为 `.bak.<date>` 并在 `config.yaml` 置 `memory_enabled: false, user_profile_enabled: false`。
2. **`profiles.json` + `livingmemory.db` 人物节点 → `objects.seed.json`**：剥除自动生成的虚构性格侧写，仅提取真实账号与高频昵称生成种子表，审定后发布为 `objects.json`。
3. **`livingmemory.db`（文档与高价值原子）**：
  - 严格过滤出 **指定数量的 `FriendMessage:<owner_id>` 主人私聊文档** 单独迁入 `owner_private` Bank；
  - 其余文档按 `GroupMessage:<gid>` 分群、套用 `objects.json` 实名化并保留原 `created_at` 时间戳灌入对应 `qq_group_<gid>` Bank。
4. **`conversations.db` 断档流水补齐**：抽取 `<MIGRATION_START>` 停写点至新架构切流时刻之间的白名单群聊增量消息，按 25 条一卷补齐至对应 `qq_group_<gid>` Bank。
5. **`Mem0`（`:<LEGACY_PORT>`）收口下线**：导出 `user_id="owner"` 全部存量条目去重并入 `owner_private` Bank，验收后永久停用 `:<LEGACY_PORT>`。

## 七、独立新仓库 `hermes-3tier-memory` 工程结构、`AGENTS.md` 与 Bridge 瘦身表

### 7.1 `<PLUGIN_REPO>` 目录结构

```plaintext
hermes-3tier-memory/
  AGENTS.md
  pyproject.toml
  docs/
    ARCHITECTURE.md
  plugins/
    context_engine/
      pimc/
        plugin.yaml
        __init__.py
        engine.py              # PiMagicContextEngine (双态缓存门禁 + select_context + state.db 联动)
        store.py               # pimc_context.db SQLite 存储层与 FTS5/向量 RRF 检索
        historian.py           # 后台异步章节提炼器 (P1..P4 生成 + expand_tools 截断模板)
        tools.py               # ctx_expand / ctx_search / ctx_reduce 工具实现
    memory/
      hermes_3tier/
        plugin.yaml
        __init__.py            # 注册 Hermes3TierMemoryProvider + LLM_REQUEST_MIDDLEWARE 金丝雀守卫
        entity_registry.py     # L2 objects.json / observed / proposals 三表管理与双因子隐私裁剪
        hindsight_hub.py       # L3 多 Bank 路由、多说话人精准 prefetch 与健康降级熔断
        spooler.py             # 全渠道统一旁路/回合攒批缓冲池 + pending.jsonl 本地防丢 WAL
        memory_tools.py        # memory_remember / memory_forget / memory_search / entity_* 工具集
        web_admin.py           # 轻量级小本本与提案审批 REST 处理器 (挂载 /api/memory/entities)
  patches/
    0001-turn-actor-meta.patch
    0002-passive-ingest-hooks.patch
    0003-statedb-inplace-archive.patch
    0004-ephemeral-turn-context.patch
    0005-extra-plugin-dirs-and-soft-reset.patch  # 以上仅为设计，未随本仓库分发
  scripts/
    migrate_all_to_3tier.py    # MEMORY.md/USER.md/livingmemory/conversations/Mem0 一站式幂等迁移
    verify_cache_stability.py  # 连续多轮 Prefix SHA-256 零漂移与隐私防泄露自动化门禁脚本
  tests/
    test_pimc_engine.py
    test_statedb_archival_pairing.py
    test_entity_privacy_isolation.py
    test_cross_channel_actor_meta.py
    test_hindsight_spooler_wal.py
```

### 7.2 新仓库 `AGENTS.md` 核心宪法条款

1. **线上零打断铁律**：开发、单测、历史迁移预演与沙箱联调期间，**严禁重启、停止或修改线上运行中的生产 Hermes 进程及其生产 `state.db` / `config.yaml`**；一切联调必须在隔离测试配置（`$HERMES_HOME_STAGE` + 独立测试端口 `:<SANDBOX_PORT>` + `state.db` 备份副本）上全绿通过后，由主人下令切流。
2. **内核最小补丁契约**：`<HERMES_HOST_REPO>` 仅允许打入 `patches/0001..0005` 五处薄钩子，严禁把业务逻辑塞进内核；每处补丁保持独立 Git Commit，且在未启用 `pimc` / `hermes_3tier` 插件时必须 100% 退化为原版行为。
3. **Prefix Cache 守恒门禁**：任何对 `Slot 0 ~ Slot 2` 渲染器的修改，必须通过 `test_pimc_engine.py` 连续 10 轮 `cache-stable pass` 字节哈希完全相等测试。
4. **隐私物理隔离门禁**：任何涉及 `entity_registry` 或 `hindsight_hub` Bank 路由的改动，必须通过“主人在群聊发言”、“Cron 投递至群聊”、“伪造未鉴权 HTTP 头”三项对抗测试，确保 `private_only`、`owner_private` 与 `hermes_env` 零字节流入非主人私聊上下文。
5. **工具配对完整性门禁**：`state.db` 软归档水位线切片测试必须覆盖多步连续 `tool_calls` 场景，断言归档后首条 `active = 1` 消息恒为 `role == "user"`。

### 7.3 `example_bridge` 退位瘦身精确对照表

| 文件路径 | 动作 | 瘦身改造说明 |
| --- | --- | --- |
| `src/adapters/model/openai-compatible.js:76-117, 179-187` | **改** | 停用 `getBusinessDateTag` 每日 `指定时间` 轮转，返回恒定 `qq_group_<gid>` / `qq_private_<uid>`（保留 `legacyDailyRotation` 开关）；请求头透传 `X-Hermes-Session-Key`、`X-Hermes-Platform: qq`、`X-Hermes-Chat-Type`、`X-Hermes-Sender-Id/Name/Card`、`X-Hermes-Mentioned-Ids`。 |
| `src/orchestration/command-flow.js:309-317` & `src/adapters/hermes/hermes-api.js` | **改** | `/new` 命令改为调用 `POST /api/sessions/{id}/soft-reset`，不再旋转会话号，`wake-flow.js` 异步通知永久直达同一会话。 |
| `src/orchestration/hermes-passive-forwarder.js` | **增** | 仅 ~60 行：监听 `EVENTS.MESSAGE_RECEIVED`，把白名单群 `ROUTES.IGNORE` 静默消息微批 POST 至 Hermes `POST /v1/memory/ingest`。 |
| 术语表渲染器 | **改** | 将静态术语的匹配结果放入当轮瞬态上下文。 |
| `handoff-coordinator.js` / `portrayal-worker.js` / `mem0-ingestor.js` / `livingmemory` | **停** | 配置置 `handoff.enabled=false`、`portrayal.enabled=false`、`mem0.enabled=false`；Shim 停用 `astrbot_plugin_livingmemory`。 |

## 八、Phase 1 → Phase 4 零中断实施路线、验收门禁与随时回退机制

### Phase 1：新建 `hermes-3tier-memory` 仓库与离线全绿单测（线上 0 触碰，1.5 天）

- **实施内容**：初始化 `<PLUGIN_REPO>`；完整实现 `entity_registry`、`pimc`（含 SQLite WAL、`P1..P4` 状态机、工具对切片保护、`ctx_*` 工具）与 `hindsight_hub`（`spooler`、多 Bank 路由、`memory_*` 工具）。
- **验收门禁（DoD）**：`pytest tests/` 全绿——覆盖 2,000 楼模拟对话压缩后 `active=1` 稳定在 `<=40` 行、10 轮热期 Prefix Hash 恒定、群聊主人发言隐私泄露为 0、工具调用边界无孤儿 `tool` 行。

### Phase 2：Hindsight `:<HINDSIGHT_PORT>` 独立上线与五源历史数据预迁移（线上 Hermes 0 重启，1.5 天）

- **实施内容**：在 Windows 11 启动常驻 `hindsight-api-slim`（`:<HINDSIGHT_PORT>`，连接 `自选服务` Embedding/Rerank）；只读扫描 `USER.md`、`MEMORY.md`、`profiles.json`、`livingmemory.db`、`conversations.db` 与 `Mem0` (`:<LEGACY_PORT>`)，运行 `migrate_all_to_3tier.py` 生成定稿 `objects.json` 并灌入 `hermes_env`、`owner_private` 及各群 `qq_group_<gid>` Bank。
- **验收门禁（DoD）**：在 `:<HINDSIGHT_UI_PORT>` UI 与脚本核验：① 指定数量的 `FriendMessage:<owner_id>` 仅存在于 `owner_private`，群 Bank 中检索主人私聊关键词命中数为 0；② `hermes_env` 能精准召回原 `MEMORY.md` 中的端口与目录知识；③ 各群 Bank 时间线连续覆盖至当日。

### Phase 3：隔离沙箱端口 `:<SANDBOX_PORT>` 打入 5 个内核补丁做全渠道端到端演练（线上 `:<GATEWAY_PORT>` 0 中断，1 天）

- **实施内容**：在 `<HERMES_HOST_REPO>` 切出独立分支 `feat/3tier-memory-hooks`（或 worktree `<HERMES_HOST_REPO>`）依次提交 `Patch 1 ~ Patch 5`；复制一份 `state.db` 快照到 `$HERMES_HOME_STAGE`，挂载 `HERMES_EXTRA_PLUGIN_DIRS=<PLUGIN_REPO>/plugins`，关闭沙箱配置中的 `memory_enabled` 与 `user_profile_enabled`，在 `:<SANDBOX_PORT>` 启动沙箱实例。
- **验收门禁（DoD）**：
  - 分别模拟 **Telegram 群聊（含未 `@bot` 静默流水 + 触发回复）**、**Telegram 主人私聊**、**QQ Bridge 请求头**、**本地 CLI** 四路流量打向沙箱：验证 `person:owner` 跨 TG/QQ/CLI 身份自动合一，`memory_remember` / `memory_forget` / `memory_search` 正常替代原 `memory` 工具，`/new` 原地软归档 `state.db` 秒级生效且 `session_id` 不变。

### Phase 4：生产 `< 10s` 原子切流、Bridge v2 瘦身切换与一键回滚预案（0.5 天）

- **实施内容**：
  1. 增量补跑一次 `migrate_all_to_3tier.py --incremental` 追平 Phase 2 至切流前最后一刻的新增流水；
  2. 生产 `<HERMES_HOST_REPO>` 合入 5 个补丁 Commit，生产 `$HERMES_HOME/config.yaml` 挂载新插件目录并置 `memory.memory_enabled: false`、`memory.user_profile_enabled: false`、`gateway.reset_policy.mode: "none"`，执行一次计划内平滑重启；
  3. `example_bridge` 启用瘦身配置（恒定 `sessionId`、开启 `hermes-passive-forwarder`、关闭 `handoff` / `portrayal` / `mem0` / `livingmemory`），跨越次日 `指定时间` 验收零切换平稳运行，随后停用 `:<LEGACY_PORT>` Mem0 进程。
- **三级秒级无损回滚机制**：
  1. **L3 局部熔断（无需重启）**：若 `:<HINDSIGHT_PORT>` Hindsight 维护，自动熔断 `prefetch`（超时阈值 `1200ms` fail-open），写入自动暂存本地 `pending.jsonl` WAL，主对话与 L1/L2 完全无感。
  2. **插件配置级回滚（10 秒恢复原状）**：在 `$HERMES_HOME/config.yaml` 注释 `extra_dirs`、切回 `context_engine: "default"` 并恢复 `memory_enabled: true, user_profile_enabled: true`（原 `.bak` 文件原地保留，且 `state.db` 历史消息仅被标 `active=0` 从未物理删除，一行 SQL 即可恢复任意区间 `active=1`）。
  3. **内核代码与 Bridge 双回滚（1 分钟级）**：`<HERMES_HOST_REPO>` 的 5 个独立补丁可随时 `git revert`；`example_bridge` 保留 `model.legacyDailyRotation: true` 与 `handoff.enabled: true` 配置开关，随时可退回旧日切模式。