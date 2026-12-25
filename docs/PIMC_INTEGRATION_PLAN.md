# PiMC 宿主集成设计记录

> 历史设计，不是可直接应用的补丁。宿主接口和安装边界以 [README](../README.md) 及当前代码为准。PiMC 可独立于 Hindsight、Mem0 和人物库使用。

## 1. pimc 完整落地的唯一解释路径

### 1.1 明确选择：折叠与软归档唯一由 `compress()`（及显式重置钩子 `on_session_reset()`）触发

在「`select_context` 只影响当次请求、绝不落库」的宿主铁律下，当前 `fbd4819` 把 `self._commit_page(...)` 和 `store.replay(sid)` 放在 `select_context()` 内部的做法必须拆出。**唯一合法的职责切分**如下：

1. **常规折叠（章节 `staged -> materialized` + `state.db` 原地软归档 + `ctx_reduce` stub 替换 + `agent.messages` 内存收窄）**：**唯一由宿主调用 `compress()` 触发**，而何时进入 `compress()` 由 `pimc.should_compress()` 统一门控。
2. **显式软重置折叠（`/new` / `/reset` 的 `fold` 与 `hard`）**：**唯一由 `on_session_reset()` 触发**。
3. **后台预提炼（仅写 `pimc_context.db` 的 `compartments(status='staged')`）**：由 **`on_turn_complete()`** 异步投递 `Historian` 线程池完成，绝不触碰 `frozen_session_history`、`agent.messages` 或 `state.db`。
4. **当次送模组装（5 段式上下文投影）**：由 **`select_context()`** 完成，对 `state.db` **100% 零写入**（仅在首次冷启动 `frozen_system IS NULL` 或冷期 `cut == 0` 无需归档时刷新 `pimc_context.db` 的 `frozen_*` 头与 `last_served_at`）。

### 1.2 为什么排除另外三条触发路径？

- **排除在 `select_context()` 内落库（当前 `fbd4819` 的隐患）**：
  1. `select_context()` 在 `agent/turn_request_assembly.py:142` 中于每次上游请求（含 HTTP 429/5xx 重试与单轮多步工具循环的每一步）都会执行；若在此处把 `state.db` 标为 `active=0`，一旦当次请求超时失败或取消，`state.db` 已被不可逆归档而本轮尚未完成。
  2. `agent/conversation_loop.py:1189-1235` 传给 `select_context` 的 `conversation_messages` 是 `_clone_message_for_send` 克隆副本，返回值只作用于当次 `api_messages`，**无法截断内存态 `agent.messages`**。在 CLI 或常驻内存会话（“一个会话用到底”）中，会导致 `state.db` 虽剩 40 行，但内存 `agent.messages` 无限膨胀到数千行，且宿主 `agent._last_compaction_in_place` 永不置位。
  3. `_apply_context_engine_selection` 是 **fail-open** 机制：若写库后组装抛异常，宿主静默回退发送原 `api_messages`，造成库内已翻篇而实际送模未翻篇的脑裂。
- **排除在 `on_turn_complete()` 内直接翻篇归档**：
  回合刚结束时距当轮 `last_served_at` 仅过去 1~5 秒（处于 `< 300s` 热缓存期内），此时**无法预知下一轮用户发言是在 10 秒后（热聊期，必须死锁 Slot 0~3 前缀）还是 10 分钟后（冷期，上游 KV Cache 已自然过期，可零成本翻篇）**。若在 `on_turn_complete()` 推进 `view_floor_tag` 并改写 `frozen_session_history`，下一轮 10 秒内到达的请求必然击穿 Prefix Cache，且 `on_turn_complete(...) -> None` 按契约不负责替换 `agent.messages`。
- **排除 `pimc` 自建后台定时器**：
  定时器运行在宿主回合生命周期之外，可能在单轮多步 `tool_calls -> tool` 循环中途异步改写 `state.db` 和 `frozen_session_history`，引发半轮前缀突变、孤立 `tool` 消息 `400` 报错，并与宿主落盘产生 SQLite 写锁竞争。

### 1.3 `should_compress()` 的双态门控条件与单进程多轮连续性

把折叠收口到 `compress()` 后，`should_compress(prompt_tokens=None)` 承担“双态缓存门禁”判定，仅在满足以下任一条件时返回 `True`：

1. **显式刷新**：`self.flush_requested == True`（用户执行 `/ctx-flush` 或 `/compress`）；
2. **硬水位压力（热期也强制折叠）**：当前上下文压力 `pressure >= 0.60`（覆盖 `60%` 强制翻篇线与 `90%` 紧急线）；
3. **冷缓存顺风车折叠（零缓存损失）**：`now - last_served_at >= cache_ttl (300s)`（或首次接管既有大快照 `last_served_at is None`），**且**存在实质待折叠工作（有 `status='staged'` 章节、或有未执行的 `pending_ops`、或当前持久化活跃行数 `> 40`、或 `pressure >= 0.45`）。

> **单例生命周期关键约束**：`hermes_cli/plugins.py:702` 注册的 `ContextEngine` 是进程级单例。在 `api_server` / `gateway` 每轮 `_build_fresh_agent` 模式下，每轮都会对同一 `session_id` 调用 `on_session_start`。`pimc.on_session_start` **严禁在 `db_path` 未变时关闭 `Store` / `Historian` 线程池，也严禁把同一 `session_id` 的 `last_prompt_tokens` 和 `flush_requested` 清零**（按 `session_id` 字典保留，仅在 `on_session_reset` 时清零）。

### 1.4 各钩子相对 `agent.messages` / `state.db` / `pimc_context.db` 的读写边界

| 宿主钩子 | 触发时机 | `agent.messages`（内存态） | `state.db`（宿主正文库） | `pimc_context.db`（pimc 索引库） |
| --- | --- | --- | --- | --- |
| `on_session_start` | 会话启动 / 每轮 Agent 装配 | 不触碰 | **只读**（绑定宿主 `session_db` 引用；重放崩溃遗留 `outbox`） | **读写**（幂等绑定 `scope_key <-> session_id`） |
| `should_compress` | 每轮请求组装前 | 不触碰 | **只读**（仅首次接管存量会话时 `COUNT(*)` 探活行数） | **只读**（查 `last_served_at`、`staged`、`pending_ops`、token 水位） |
| `compress` | `should_compress()==True` 或 `/compress` | **替换写**（返回 `[system] + 存活尾部`，原样保留 `_row_id` 与持久化标记，并同步替换 `stub` 文本） | **事务写**（`id <= cutoff` 标 `active=0, compacted=1`；被 `ctx_reduce` 命中的 `tool` 行写 `stub` 并置 `api_content=NULL`） | **事务写**（`staged -> materialized`、推进 `view_floor_tag`、刷新 `frozen_*`、写/删 `outbox`） |
| `select_context` | 每次 LLM 请求（含重试与多步工具步） | **只读**（读克隆副本中的 `_row_id`） | **绝对零写入** | **轻量写**（为未登记的新消息分配 `§N§`；冷期且 `cut==0` 时刷新 `frozen_*`；更新 `last_served_at`） |
| `on_turn_complete` | 回合结束且新消息落库后 | **只读**（读取刚落库的 `_row_id` 与 `usage`） | **绝对零写入** | **读写**（将本轮临时负 ID 升级为真实 `_row_id`；未覆盖区 `>=12k tokens` 时异步生成 `staged` 章节） |
| `on_session_reset` | `/new` 或 `/reset`（`fold` / `hard`） | 由宿主清空非 system 活跃消息 | **事务写**（当前会话全部 `active=1` 原地标 `active=0, compacted=1`） | **事务写**（全量归档章节，`fold` 推进 `fold_tag` 全降 P4，`hard` 推进 `history_floor_tag` 隐藏旧章） |

## 2. 落库到底走哪条路（A / B / C 评估与推荐方案）

### 2.1 三条路径风险对比

| 维度 | (A) pimc 自持 `state_path` 独立连库 | (B) 调宿主 `archive_and_compact(sid, compacted_messages)` | (C+) **推荐**：拿宿主 `SessionStore` 实例复用其锁/连接执行带水位线的 `_ARCHIVE_ACTIVE_SQL` 语义 |
| --- | --- | --- | --- |
| **尾部存活行 `_row_id` 稳定性** | 稳定（原地更新旧行，不重插尾部） | **致命破坏**（把保留尾部也标 `active=0` 并重新 `INSERT` 生成新 `id`） | **100% 稳定**（仅 `id <= cutoff` 标 `active=0, compacted=1`，尾部原行原 `id` 不动） |
| **进程内写锁与 WAL 并发** | **高危**：绕过宿主 `SessionStore` 线程锁，Windows 下双连接争抢单写者易出 `SQLITE_BUSY` 及 `-wal/-shm` 句柄残留 | 安全（走宿主单实例锁） | **安全**（100% 走宿主 `SessionStore` 同一连接、同一写锁与同一 PRAGMA 配置） |
| **冗余数据与 FTS5 膨胀** | 无冗余 | 每折叠一次就把 12~40 条尾部消息重复插入一遍，`messages_fts` 出现 3~5 倍重复命中 | **零冗余**（每条消息终身仅占 1 行 `id`） |
| **沙箱 / 多 Profile 路径一致性** | 靠 `Path(hermes_home)/'state.db'` 猜路径，自定义 `--db` 时脱节 | 一致 | **100% 一致**（直接使用 `self._session_db` 实例） |

### 2.2 正面回答：如果走 (B)，`compacted_messages` 该传什么？pimc 要不要插摘要消息入库？

如果强行调用原版 `archive_and_compact(session_id, compacted_messages, ...)`（`hermes_state_messages.py:696`）：

1. **pimc 绝对不能生成摘要消息插进 `state.db`！**
  - `pimc` 的 `<session-history>`（`P1..P4` 章节索引）不是静态文本，而是存储在 `pimc_context.db` `session_meta.frozen_session_history` 中、按章节年龄（`age >= 2/6/16` 及 `fold_tag`）动态降级的只读视图，仅在 `select_context()` 出站时作为 Slot 2（合成的 `user`/`assistant` 桥接消息对）瞬态挂载。
  - 一旦把摘要当作真实消息插入 `state.db`：① 下轮 `store.index()` 会给这条摘要本身分配一个 `§N§` 楼层号，破坏 `§N§` 与真实对话的一一映射；② 下次折叠时 `Historian` 会把旧摘要当成聊天记录再次摘要（“摘要套摘要”）；③ `ctx_expand` 回查原文走的是 `tags.tag_number -> tags.db_message_id -> state.db messages.id`（直接读 `active=0, compacted=1` 的原始行），完全不依赖 `state.db` 里有任何摘要行。
2. **为什么常规滑动折叠连传 `compacted_messages = tail_messages` 也不行？**
  - 原版 `archive_and_compact` 会先将当前会话全部既有活跃行（例如 `id=1..60`，对应 `§1§..§60§`）标为 `active=0, compacted=1`，再将传入的 40 条尾部消息作为**新行 `INSERT` 生成 `id=61..100`**。
  - 下一轮 `get_messages_as_conversation(include_row_ids=True)` 读出 `_row_id=61..100`，`pimc_context.db` 的 `tags` 表（原绑定 `db_message_id=21..60`）查不到 `61..100`，会把这 40 条旧消息全部当成新消息重新编号为 `§61§..§100§`——**当场击穿 Slot 3 全段 Prefix Cache，并令 `pending_ops` 中排队的 `ctx_reduce(drop_tags=[...])` 全部失效**。
  - 原版 `archive_and_compact` 唯一合法的调用场景只有 `/new` 全量归档（传 `compacted_messages=[]`，不插新行），而常规折叠必须保留尾部 `id > cutoff` 原行不动。

### 2.3 最终选型：方案 (C+) —— 宿主透传 `SessionStore` 实例 + 水位线软归档方法 + 跨库 `outbox` 幂等重放

1. 宿主在 `on_session_start(..., session_db=self._session_db)` 中把 `SessionStore` 实例直接传给插件，并在 `SessionStore`（`hermes_state_messages.py`）上提供极薄的水位线软归档与按主键单行读取方法，复用 `SessionStore` 自身的写锁和事务上下文。
2. **堵死宿主外层重复归档**：`PiMagicContextEngine` 声明类属性 `manages_own_persistence = True`；宿主在调用 `engine.compress()` 后检查该标志为 `True` 时，**跳过宿主默认面向 `ContextCompressor` 的 `archive_and_compact` 重插调用**，直接采用返回的尾部 `messages` 并置 `agent._last_compaction_in_place = True`。
3. **双库崩溃一致性**：保留 `pimc_context.db` 的 `outbox(session_id, cutoff, stubs)` 表。先在 `pimc_context.db` 事务内落盘章节状态与 `outbox` 意图，再调 `session_db.archive_active_up_to(...)` 改 `state.db`，成功后清 `outbox`；若两库提交间隙断电，下次 `on_session_start` 自动幂等重放 `outbox`。离线单测未传 `session_db` 时自动回退 `state_path` 直连适配器，现有 130 条单测零改动兼容。

## 3. 最小内核补丁清单（`<HERMES_HOST_REPO>`）

> **插件加载零补丁约定**：本轮无需修改 `hermes_cli/plugins.py` 增加 `HERMES_EXTRA_PLUGIN_DIRS`。直接在沙箱 `$HERMES_HOME_STAGE/plugins/pimc` 建立指向 `<PLUGIN_REPO>/plugins/context_engine/pimc` 的 Windows NTFS 目录联接（Directory Junction，免管理员权限）。**只挂载 `pimc`、不挂载 `hermes_3tier`**，从物理上保证零 Hindsight / `objects.json` 依赖。

宿主侧仅需 **3 个独立原子 Commit**（共约 75 行，每个可单独 `git revert`，未启用 `pimc` 时宿主行为 100% 原样）：

### Commit 1：开通 `_row_id` 恢复/落库回填 + 出站零泄漏核验

1. **`hermes_cli/cli_agent_setup_mixin.py:599`**（施工时同步执行 `rg -n "get_messages_as_conversation"` 核查 `gateway/run_turn_runner.py` 与 `gateway/platforms/api_server.py` 是否有独立恢复调用点；若有则一并加上 `include_row_ids=True`，但**保持 `hermes_state_messages.py:1099` 默认参数 `include_row_ids=False` 不变**）：

```diff
--- a/hermes_cli/cli_agent_setup_mixin.py
+++ b/hermes_cli/cli_agent_setup_mixin.py
@@ -596,7 +596,11 @@
-        restored = self._session_db.get_messages_as_conversation(self.session_id, repair_alternation=True)
+        restored = self._session_db.get_messages_as_conversation(
+            self.session_id,
+            repair_alternation=True,
+            include_row_ids=True,
+        )
```

2. **`hermes_state_messages.py`（消息持久化 `INSERT` 打 `_DB_PERSISTED_MARKER_KEY` 处回填 `_row_id`）**：
  确保 CLI 等单进程长驻 `AIAgent` 在不重跑 `get_messages_as_conversation` 的情况下，每轮新落盘的内存消息也立刻拥有正整数 `_row_id`（避免 `_db_id < 0` 阻塞归档水位线）：

```diff
--- a/hermes_state_messages.py
+++ b/hermes_state_messages.py
@@ -... (append_message / save_messages INSERT 成功后标记处)
         msg[_DB_PERSISTED_MARKER_KEY] = True
+        if row_id is not None:
+            msg["_row_id"] = int(row_id)
```

3. **`_row_id` 出站零泄漏必查函数清单与兜底防线**：
  - **必须逐一核查的宿主函数**：
    1. `hermes_state_messages.py:1140-1170`（`_rows_to_conversation`）：确认 `_row_id` 与既有 `_DB_PERSISTED_MARKER_KEY` 走同一套下划线内部键约定；
    2. `agent/conversation_loop.py:928-936`（`_clone_message_for_send`）与 `:1189-1235`（`_apply_context_engine_selection`）：确认克隆副本保留 `_row_id` 递交给 `select_context(conversation_messages=...)`；
    3. `agent/turn_request_assembly.py:142` 之后（cache-control 注入与消息清洗段）：核查**未启用 `pimc` 时**（默认 `select_context` 原样返回 `api_messages`），宿主清洗器是按 `not k.startswith("_")` 通配剥离，还是仅硬编码 `pop(_DB_PERSISTED_MARKER_KEY)`；
    4. `agent/turn_api_request.py:42, 139+` 及底层 Provider 传输层（OpenAI Chat Completions、OpenAI Responses、Anthropic Messages 适配器）：确认 `role` 为 `user` / `assistant(tool_calls)` / `tool` 及多模态 `list` 内容下，顶层 `_row_id` 均不会进入 HTTP JSON body（否则上游严格 Schema 会报 `400 Extra inputs are not permitted`）。
  - **一行式出站物理兜底（若复核发现任一分支仅按单键名剔除，则在 `agent/turn_api_request.py` 序列化送入 SDK 前追加）**：

```diff
--- a/agent/turn_api_request.py
+++ b/agent/turn_api_request.py
@@ -148,6 +148,9 @@
+    # Strip all underscore-prefixed internal tracking keys (_row_id, _db_persisted, etc.) on shallow wire copies
+    if isinstance(request_messages, list):
+        request_messages = [{k: v for k, v in m.items() if not k.startswith("_")} for m in request_messages]
```

### Commit 2：开放 `SessionStore` 水位线软归档接口、透传 `session_db` 并豁免重插

1. **`hermes_state_messages.py:696`（`archive_and_compact` 旁新增 3 个非侵入辅助方法，完全复用 `SessionStore` 自身连接与锁）**：

```diff
--- a/hermes_state_messages.py
+++ b/hermes_state_messages.py
@@ -760,6 +760,48 @@
+    def archive_active_up_to(
+        self,
+        session_id: str,
+        max_row_id: Optional[int] = None,
+        tool_stubs: Sequence[Tuple[int, str]] = (),
+    ) -> int:
+        """In-place soft archive active rows with id <= max_row_id and apply reduced tool stubs."""
+        with self._lock:  # 使用与 archive_and_compact 完全一致的内部连接/事务上下文
+            conn = self._get_conn()
+            cur = conn.cursor()
+            affected = 0
+            if max_row_id is not None:
+                cur.execute(
+                    f"{_ARCHIVE_ACTIVE_SQL} AND id <= ?",
+                    (session_id, int(max_row_id)),
+                )
+                affected = cur.rowcount
+            for mid, stub_text in tool_stubs:
+                cur.execute(
+                    "UPDATE messages SET content = ?, api_content = NULL "
+                    "WHERE session_id = ? AND id = ? AND role = 'tool'",
+                    (stub_text, session_id, int(mid)),
+                )
+            conn.commit()
+            return affected
+
+    def get_active_archive_boundary(self, session_id: str, cutoff_id: int) -> Tuple[List[int], Optional[str]]:
+        """Return (active_ids_up_to_cutoff, first_following_active_role) for safe boundary verification."""
+        conn = self._get_conn()
+        ids = [
+            r[0] for r in conn.execute(
+                "SELECT id FROM messages WHERE session_id = ? AND active = 1 AND id <= ? ORDER BY id",
+                (session_id, int(cutoff_id)),
+            ).fetchall()
+        ]
+        nxt = conn.execute(
+            "SELECT role FROM messages WHERE session_id = ? AND active = 1 AND id > ? ORDER BY id LIMIT 1",
+            (session_id, int(cutoff_id)),
+        ).fetchone()
+        return ids, (nxt[0] if nxt else None)
+
+    def get_message_by_row_id(self, session_id: str, row_id: int) -> Optional[Dict[str, Any]]:
+        """Fetch a single message by primary key regardless of active/compacted status (for ctx_expand)."""
+        conn = self._get_conn()
+        rows = conn.execute(
+            "SELECT * FROM messages WHERE session_id = ? AND id = ? LIMIT 1",
+            (session_id, int(row_id)),
+        ).fetchall()
+        if not rows:
+            return None
+        conv = self._rows_to_conversation(rows, include_row_ids=True)
+        return conv[0] if conv else None
```

2. **`hermes_cli/cli_agent_setup_mixin.py`（调用 `on_session_start` 处透传 `session_db=self._session_db`）**：

```diff
--- a/hermes_cli/cli_agent_setup_mixin.py
+++ b/hermes_cli/cli_agent_setup_mixin.py
@@ -... (on_session_start 调用点)
         engine.on_session_start(
             self.session_id,
             hermes_home=self._hermes_home,
+            session_db=self._session_db,
         )
```

3. **`agent/conversation_loop.py`（压缩触发处：① 不因 `last_prompt_tokens == 0` 跳过自定义引擎的 `should_compress`；② `manages_own_persistence` 为真时跳过宿主重插型 `archive_and_compact`）**：

```diff
--- a/agent/conversation_loop.py
+++ b/agent/conversation_loop.py
@@ -... (pre-request compression check & persistence block)
         if engine.should_compress(prompt_tokens):
             compressed = engine.compress(agent.messages, current_tokens=prompt_tokens)
             agent.messages = compressed
             agent._last_compaction_in_place = True
-            if agent._session_db and agent.session_id:
-                agent._session_db.archive_and_compact(agent.session_id, ...)
+            if (
+                agent._session_db
+                and agent.session_id
+                and not getattr(engine, "manages_own_persistence", False)
+            ):
+                agent._session_db.archive_and_compact(agent.session_id, ...)
```

### Commit 3：`/new` / `/reset` 的 `fold` 与 `hard` 语义无损传达到 `on_session_reset`

1. **`agent/context_engine.py:186`（扩展可选关键字参数 + 向后兼容旧无参插件的分发函数）**：

```diff
--- a/agent/context_engine.py
+++ b/agent/context_engine.py
@@ -183,5 +183,20 @@
     def on_session_end(self, session_id, messages) -> None:
         pass

-    def on_session_reset(self) -> None:
+    def on_session_reset(
+        self,
+        session_id: Optional[str] = None,
+        mode: str = "fold",
+        **kwargs,
+    ) -> None:
         pass
+
+
+def invoke_context_engine_reset(engine: Any, session_id: Optional[str] = None, mode: str = "fold") -> None:
+    fn = getattr(engine, "on_session_reset", None)
+    if fn is None:
+        return
+    params = inspect.signature(fn).parameters
+    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()) or "mode" in params:
+        fn(session_id=session_id, mode=mode)
+    else:
+        fn()
```

2. **CLI `/new` (`/reset`)、Gateway `/new` (`/reset`) 与 `gateway/platforms/api_server.py`**：
  - 命令参数解析：`/new`、`/new fold`、`/reset` →\rightarrow `mode = "fold"`；`/new hard`、`/new --hard`、`/reset --hard` →\rightarrow `mode = "hard"`。
  - 分支判断：
    - 若 `not getattr(engine, "supports_in_place_reset", False)`：**100% 走原版逻辑**（新建 `session_id`、清空 `messages`、无参调用 `on_session_reset`）。
    - 若 `getattr(engine, "supports_in_place_reset", False)` 为 `True`：**保持 `self.session_id` 不变**，调用 `invoke_context_engine_reset(engine, session_id=self.session_id, mode=mode)`，将内存 `agent.messages` 仅保留 `role == "system"` 头，并置 `agent._last_compaction_in_place = True`。
  - `gateway/platforms/api_server.py` 同步新增 Bearer 鉴权路由 `POST /api/sessions/{session_id}/soft-reset`（请求体 `{"mode": "fold" | "hard"}`，默认 `"fold"`），内部绑定 `session_db` 后调用 `invoke_context_engine_reset(engine, session_id=session_id, mode=mode)` 并返回 `{"ok": True, "session_id": session_id, "mode": mode, "in_place": True}`。

## 4. pimc 侧改造点（`store.py` / `engine.py` / `tools.py`）

### 4.1 `pimc_context.db` 的 `tags` 表如何与 `_row_id` 精确对齐

`tags(scope_key, tag_number, session_id, db_message_id INTEGER UNIQUE, role, sender_account, token_count, created_at, status)` 与宿主 `state.db` 的 `messages.id`（即 `_row_id`）遵循**两阶段单调绑定协议**：

1. **已落盘消息（`_row_id > 0`）**：
  - 从 `get_messages_as_conversation(include_row_ids=True)` 恢复或由 Commit 1 插入回填后，消息自带正整数 `_row_id`。
  - `store.index()` 提取 `mid = msg.get('_db_id') or msg.get('_row_id')`，直接以 `db_message_id = int(mid)` 查/插 `tags` 表，**不进入内存 `self.scratch`**（正文 100% 驻留 `state.db`，零内存双份缓存）。
2. **当轮送模瞬态尚未落盘消息（`_row_id is None`）**：
  - 若某条刚入站的消息在 `select_context()` 时还未写入 `state.db`，`store.index()` 为其分配递减负整数临时主键 `mid = self.next_id`（`-1, -2, ...`）并暂存 `self.scratch[mid]`，同时分配正式且永久的 `tag_number = last + 1`（`§N§`）。
  - **原地转正升级（修复 `fbd4819` 中 `None != ""` 失配漏洞）**：当本轮结束进入 `on_turn_complete(messages)`（或下一轮 `compress` / `select_context`）拿到带正整数 `_row_id` 的同一条消息时，按 `(scope_key, cursor)` 命中 `old['db_message_id'] < 0` 且角色匹配（`tool` 比对 `tool_call_id`；`assistant` 比对 `tool_calls` ID 序列或归一化 `(content or '')`；`user` 比对剥离瞬态块后的归一化文本），原地执行：
    `UPDATE tags SET db_message_id = ? WHERE scope_key = ? AND tag_number = ?` 并 `self.scratch.pop(old_neg_id)`。**`tag_number`（`§N§`）全程零跳号，Prefix Cache 100% 稳定**。
3. **异常中断遗留负 ID 自愈（修复 `/new` 与 `compress` 边界报错）**：
  - 若某轮请求在上游报错中断、消息从未落入 `state.db`，`tags` 尾部可能残留 `db_message_id < 0` 的未提交行。在 `compress()` 和 `on_session_reset()` 以 `state.db` 真实 `active=1` 行为权威对账前，自动清理不在当前内存/库内的尾部孤儿负 ID 行（`DELETE FROM tags WHERE scope_key = ? AND db_message_id < 0 AND tag_number > ?`），防止 `_commit_page` 因 `ids != actual` 卡死。

### 4.2 `store.py` 改造骨架（统一封装宿主 `SessionStore` 与离线 `state_path` 后端）

在 `store.py` 中引入轻量 `StateBackend` 适配器，使 `Store` 同时兼容宿主 `session_db` 实例与单测 `state_path`，并修复 `decode()` 对已反序列化字段的兼容：

```python
class HostStateBackend:
    """Wraps Hermes SessionStore (self._session_db) without opening a second SQLite connection."""
    def __init__(self, session_db):
        self.session_db = session_db

    def archive_up_to(self, sid, cutoff, stubs):
        self.session_db.archive_active_up_to(sid, cutoff if cutoff > 0 else None, stubs)

    def boundary(self, sid, cutoff):
        return self.session_db.get_active_archive_boundary(sid, cutoff)

    def get_message(self, sid, mid):
        msg = self.session_db.get_message_by_row_id(sid, mid)
        if msg is None:
            raise LookupError("message outside current session")
        msg["_db_id"] = int(msg.get("_row_id", mid))
        return msg

    def list_active(self, sid):
        rows = self.session_db.get_messages_as_conversation(sid, repair_alternation=False, include_row_ids=True)
        for r in rows:
            if "_row_id" in r:
                r["_db_id"] = int(r["_row_id"])
        return rows

    def count_active(self, sid):
        ids, _ = self.session_db.get_active_archive_boundary(sid, (1 << 62))
        return len(ids)

    def role_of(self, sid, mid):
        msg = self.session_db.get_message_by_row_id(sid, mid)
        return msg["role"] if msg else None

    def close(self):
        pass  # 生命周期归宿主 SessionStore 管理，pimc 绝不误关宿主连接
```

（当 `session_db is None` 且传入 `state_path` 时，使用 `SqlitePathStateBackend(state_path)` 实现上述同名 7 个方法，保持 130 条既有离线单测零修改通过；同时在 `decode()` 中将 `if msg.get(key): msg[key] = json.loads(...)` 改为 `if isinstance(msg.get(key), str): msg[key] = json.loads(...)`。）

### 4.3 `engine.py` 核心函数改造骨架

```python
class PiMagicContextEngine(ContextEngine):
    name = "pimc"
    supports_in_place_reset = True
    manages_own_persistence = True
    threshold_percent = 0.60
    protect_last_n = 12
    protect_first_n = 0

    def __init__(self, db_path=None, state_path=None, *, session_db=None, session_id="local",
                 scope_key=None, cache_ttl=300, context_length=128000, registry=None, clock=time.time):
        self.db_path, self.state_path, self.session_db = db_path, state_path, session_db
        self.session_id, self.scope = session_id, scope_key or session_id
        self.cache_ttl, self.clock, self.registry = cache_ttl, clock, registry
        self.store = None
        self.flush_requested = False
        self._usage_by_session = {}
        self.update_model("", context_length)
        self._reset_usage()

    def on_session_start(self, session_id, **kwargs):
        new_db_path = self.db_path
        if home := kwargs.get("hermes_home"):
            root = Path(home) / "memory"
            root.mkdir(parents=True, exist_ok=True)
            new_db_path = root / "pimc_context.db"
            if kwargs.get("session_db") is None:
                state = Path(home) / "state.db"
                self.state_path = state if state.is_file() else None
        if kwargs.get("session_db") is not None:
            self.session_db = kwargs["session_db"]

        # 单例跨轮复用：同一 db_path 绝不反复销毁连接池，同一 session_id 保留 usage 与 flush_requested
        if self.store is not None and new_db_path != self.db_path:
            self.close()
        self.db_path = new_db_path
        prev_sid = self.session_id
        self.session_id = session_id
        self.scope = kwargs.get("scope_key") or kwargs.get("conversation_id") or session_id
        if session_id in self._usage_by_session:
            u = self._usage_by_session[session_id]
            self.last_prompt_tokens, self.last_completion_tokens, self.last_total_tokens = u
        elif session_id != prev_sid:
            self._reset_usage()
        self._open()  # 内部若 store 已开，仅更新 store.bind_backend(session_db) 与 store.bind(scope, sid)

    def on_session_end(self, session_id, messages):
        # 单例模式下 _build_fresh_agent 每轮结束可能触发，仅刷完 outbox，不销毁共享线程池与 SQLite 连接
        if self.store is not None:
            self.store.replay(session_id)

    def should_compress(self, prompt_tokens=None):
        self._open()
        if self.flush_requested:
            return True
        budget = self.context_length or 128000
        tokens_now = self.last_prompt_tokens if prompt_tokens is None else prompt_tokens
        with self.store.lock:
            meta = self.store.meta(self.scope)
            active_cost, active_cnt = self.store.db.execute(
                "SELECT COALESCE(SUM(token_count),0), COUNT(*) FROM tags WHERE scope_key=? AND tag_number>=?",
                (self.scope, meta["view_floor_tag"]),
            ).fetchone()
            # 首次接管存量大快照（tags 尚未建索引但 state.db 已有 2000 行 active=1）
            if active_cnt == 0 and self.store.backend is not None and meta["last_served_at"] is None:
                if self.store.backend.count_active(self.session_id) > 40:
                    return True
            pressure = max(tokens_now, active_cost + tokens(meta["frozen_session_history"] or "")) / budget
            if pressure >= self.threshold_percent:
                return True
            now = self.clock()
            cold = meta["last_served_at"] is None or (now - meta["last_served_at"] >= self.cache_ttl)
            if not cold:
                return False
            has_staged = bool(self.store.db.execute(
                "SELECT 1 FROM compartments WHERE scope_key=? AND status='staged' LIMIT 1", (self.scope,)
            ).fetchone())
            has_pending = bool(self.store.db.execute(
                "SELECT 1 FROM pending_ops WHERE scope_key=? AND executed_at IS NULL LIMIT 1", (self.scope,)
            ).fetchone())
            return has_staged or has_pending or active_cnt > 40 or pressure >= 0.45

    def _commit_page(self, rows, cut, now, reset=None):
        """必须在 store.lock 与 store.db 事务内调用；只被 compress() 与 on_session_reset() 调用。"""
        store, scope, sid = self.store, self.scope, self.session_id
        db = store.db
        meta = store.meta(scope)
        top = rows[cut - 1]["_tag"] if cut else meta["materialized_up_to_tag"]
        cutoff = max([meta["materialized_up_to_db_id"]] + [m["_db_id"] for m in rows[:cut] if m["_db_id"] > 0])
        if cut and store.backend is not None:
            ids = [r["_db_id"] for r in rows[:cut]]
            actual, following_role = store.backend.boundary(sid, cutoff)
            if ids != actual or (following_role is not None and following_role != "user"):
                raise ValueError("incomplete or unsafe state archive boundary")
        if cut:
            self.historian.fill(scope, rows[:cut])
            db.execute("UPDATE compartments SET status='materialized' WHERE scope_key=? AND end_tag<=?", (scope, top))
            db.execute("UPDATE tags SET status='archived' WHERE scope_key=? AND tag_number<=?", (scope, top))
            db.execute(
                "UPDATE session_meta SET materialized_up_to_tag=?, materialized_up_to_db_id=?, view_floor_tag=? WHERE scope_key=?",
                (top, cutoff, top + 1, scope),
            )
            self.compression_count += 1
        if reset:
            floor = top + 1 if reset == "hard" else meta["history_floor_tag"]
            db.execute(
                "UPDATE session_meta SET fold_tag=?, history_floor_tag=?, last_served_at=NULL WHERE scope_key=?",
                (top, floor, scope),
            )
        stubs = tools.prepare_stubs(store, scope, now)
        db.execute(
            "UPDATE session_meta SET frozen_session_history=? WHERE scope_key=?",
            (self.historian.render(scope), scope),
        )
        if (cut and cutoff > 0) or stubs:
            db.execute(
                "INSERT OR REPLACE INTO outbox(session_id, cutoff, stubs) VALUES(?,?,?)",
                (sid, cutoff if cut else 0, dump(stubs)),
            )
        return dict(stubs)

    def compress(self, messages, current_tokens=None, focus_topic=None, force=False, memory_context="", **kwargs):
        """唯一常规折叠与软归档入口：同步推进 pimc_context.db + state.db 并返回收窄后的 agent.messages。"""
        self._open()
        store, scope, sid = self.store, self.scope, self.session_id
        now = self.clock()
        system_msgs = [clean_message(m)[0] for m in messages if m["role"] == "system"]
        non_system = [clean_message(m)[0] for m in messages if m["role"] != "system"]

        with store.lock:
            with store.db:
                store.prune_orphan_negative_tags(scope, non_system)
                rows = store.index(scope, sid, non_system, now)
                meta = store.meta(scope)
                explicit = force or self.flush_requested
                budget = self.context_length or 128000
                used = sum(m["_cost"] for m in rows) + tokens(system_msgs) + tokens(meta["frozen_session_history"] or "")
                pressure = max(used, current_tokens or self.last_prompt_tokens) / budget

                cut = tail_cut(rows)
                if not explicit and pressure < 0.45 and len(rows) <= 40:
                    staged = store.db.execute(
                        "SELECT COALESCE(MAX(end_tag), 0) FROM compartments WHERE scope_key=? AND status='staged'",
                        (scope,),
                    ).fetchone()[0]
                    cut = safe_cut_index(rows, sum(r["_tag"] <= staged for r in rows[:cut]))
                if store.backend is not None:
                    durable = next((i for i, r in enumerate(rows[:cut]) if r["_db_id"] < 0), cut)
                    cut = safe_cut_index(rows, durable)

                stubs = self._commit_page(rows, cut, now)
                # 标记下次 select_context 必须同步刷新 frozen_system / frozen_date_str
                store.db.execute("UPDATE session_meta SET last_served_at=NULL WHERE scope_key=?", (scope,))
                self.flush_requested = False

            store.replay(sid)  # 通过宿主 SessionStore 执行 archive_active_up_to + tool_stubs 并清 outbox
            floor = store.meta(scope)["view_floor_tag"]
            n = store.db.execute(
                "SELECT COUNT(*) FROM tags WHERE scope_key=? AND tag_number>=?", (scope, floor)
            ).fetchone()[0]

        kept = non_system[-n:] if n else []
        for m in kept:
            mid = m.get("_db_id") or m.get("_row_id")
            if mid in stubs:
                m["content"] = stubs[mid]
                m.pop("api_content", None)
        return system_msgs + kept

    def select_context(self, request_messages, *, conversation_messages=None, incoming_message=None,
                       budget_tokens=0, turn_actor=None, ephemeral_blocks=(), tool_schemas=(),
                       entity_directory="", system_invariants="", force=False):
        """纯送模组装路径：绝不归档 state.db，绝不裁切 rows（裁切只由前置 compress 完成）。"""
        actor = self._bind_actor(turn_actor)
        self._open()
        store, scope, sid = self.store, self.scope, self.session_id
        system, clean, blocks = [], [], list(ephemeral_blocks)
        for i, original in enumerate(request_messages):
            msg, transient = clean_message(original)
            if msg["role"] in ("system", "developer"):
                system.append(msg.get("content", ""))
                continue
            if i == len(request_messages) - 1 and msg["role"] == "user":
                blocks.extend(transient)
            msg.pop("api_content", None)
            clean.append(msg)

        # 从 conversation_messages 精确继承 _row_id（增加 tool_call_id 校验防错位）
        if conversation_messages:
            ref = [m for m in conversation_messages if m["role"] not in ("system", "developer")]
            for msg, source in zip(clean, ref):
                if msg["role"] != source["role"]:
                    break
                if msg["role"] == "tool" and msg.get("tool_call_id") != source.get("tool_call_id"):
                    break
                for key in ("_db_id", "_row_id", "_created_at", "timestamp", "_sender_account"):
                    if key in source:
                        msg.setdefault(key, source[key])

        private = bool(actor and self.registry and self.registry.allow_owner_secrets(actor))
        audience = dump([scope, private, getattr(actor, "trusted_transport", None)])
        now = self.clock()

        with store.lock:
            with store.db:
                rows = store.index(scope, sid, clean, now)
                meta = store.meta(scope)
                used = (sum(m["_cost"] for m in rows) + tokens(system)
                        + tokens(tool_schemas) + tokens(meta["frozen_session_history"] or ""))
                pressure = max(used, self.last_prompt_tokens) / (budget_tokens or self.context_length)
                cold = meta["last_served_at"] is None or (now - meta["last_served_at"] >= self.cache_ttl)
                refresh_header = cold or force or meta["frozen_system"] is None or meta["audience"] != audience
                self.last_pass = "emergency" if pressure >= 0.90 else "busting" if refresh_header else "stable"

                if refresh_header:
                    if actor and self.registry:
                        entity_directory = self.registry.render_directory(actor)
                        system_invariants = self.registry.render_invariants(actor)
                    date = datetime.fromtimestamp(now).date().isoformat()
                    text = "\n".join(str(x) for x in [*system, date, system_invariants, f"[{scope}]", entity_directory] if x)
                    history_xml = meta["frozen_session_history"] or self.historian.render(scope)
                    store.db.execute(
                        """UPDATE session_meta SET frozen_date_str=?, frozen_system=?, frozen_tools=?,
                           frozen_entity_hash=?, frozen_session_history=?, audience=? WHERE scope_key=?""",
                        (date, text, dump(tool_schemas),
                         hashlib.sha256(entity_directory.encode()).hexdigest(), history_xml, audience, scope),
                    )
                store.db.execute("UPDATE session_meta SET last_served_at=? WHERE scope_key=?", (now, scope))

            meta = store.meta(scope)
            self.frozen_tools = json.loads(meta["frozen_tools"] or "[]")
            result = [
                dict(role="system", content=meta["frozen_system"]),
                dict(role="user", content=meta["frozen_session_history"]),
                dict(role="assistant", content="History indexed."),
            ]
            previous = rows[0]["_created_at"] if rows else now
            for row in rows:
                attach = (row is rows[-1]) and row["role"] == "user"
                result.append(wire(row, previous, blocks if attach else ()))
                previous = row["_created_at"]
            return result

    def on_session_reset(self, session_id=None, mode="fold", **kwargs):
        if mode not in ("fold", "hard") or session_id not in (None, self.session_id):
            raise ValueError("invalid reset target")
        self._open()
        store, sid = self.store, self.session_id
        with store.lock:
            with store.db:
                if store.backend is not None:
                    # 清理任何因上游报错未入 state.db 的悬空负 ID 标签，再同步全部真实 active=1 行
                    store.db.execute("DELETE FROM tags WHERE scope_key=? AND db_message_id < 0", (self.scope,))
                    live = [clean_message(m)[0] for m in store.backend.list_active(sid)]
                    store.index(self.scope, sid, live, self.clock())
                rows = [
                    dict(store.body(sid, r["db_message_id"]), _tag=r["tag_number"], _cost=r["token_count"],
                         _db_id=r["db_message_id"], _created_at=r["created_at"])
                    for r in store.db.execute(
                        "SELECT * FROM tags WHERE scope_key=? AND status!='archived' ORDER BY tag_number",
                        (self.scope,),
                    )
                ]
                self._commit_page(rows, len(rows), self.clock(), reset=mode)
            store.replay(sid)
            self._reset_usage()
            self._usage_by_session.pop(sid, None)
```

### 4.4 `tools.py` 中 `ctx_expand` 与既有单测迁移说明

- **`ctx_expand` 骨架（`tools.py:21-34`）**：无需改动对外参数签名（`start` / `end` / `tag` / `verbose`），只需让 `store.body(row['session_id'], row['db_message_id'])` 走 `store.backend.get_message(sid, mid)`（底层调用 `SessionStore.get_message_by_row_id` 无视 `active=0` 按主键直取），当 `verbose=True` 且 `archived_tool_blobs.raw_content IS NOT NULL` 时用 `json.loads(row['raw_content'])` 还原完整工具原始输出，并用 `{k: v for k, v in msg.items() if not k.startswith('_')}` 过滤掉 `_row_id` / `_db_id` / `_DB_PERSISTED_MARKER_KEY`。
- **既有单测对齐说明**：`tests/test_statedb_archival_pairing.py` 中 `test_2000_rows_and_two_resets` 等 4 个用例在 Phase 1 是在 `select_context` 直接写库的旧假设下编写的；拆分后应更新为真实宿主两步调用（`if e.should_compress(): rows = e.compress(rows)` →\rightarrow `e.select_context(rows)`），并**新增一条反证单测 `test_select_context_never_mutates_statedb`** 锁死宿主铁律。

## 5. 验证方案（`:<SANDBOX_PORT>` 沙箱端到端 + 自动化硬门禁）

### 5.1 沙箱 `:<SANDBOX_PORT>` 零干扰端到端联调步骤

> **安全前置检查**：仅使用独立沙箱与合成数据；严禁触碰生产配置、数据库和运行中的服务。

1. **初始化隔离沙箱目录 `$HERMES_HOME_STAGE`**（如 `<HERMES_HOME_STAGE>`）：
  - 使用合成会话创建独立的 `state.db`，不要复制用户聊天记录。
  - 创建插件目录联接（仅挂载 `pimc`）：
    `New-Item -ItemType Junction -Path "$env:HERMES_HOME_STAGE\plugins\pimc" -Target "$env:PLUGIN_REPO\plugins\context_engine\pimc"`。
  - 沙箱 `config.yaml` 设定：`gateway.reset_policy.mode: "none"`，端口绑定 `127.0.0.1:<SANDBOX_PORT>`，不启用任何外部记忆服务。
2. **在独立 worktree（如 `<HERMES_HOST_REPO>`）打入第 3 节的 3 个原子补丁 Commit**，以 `HERMES_HOME=<HERMES_HOME_STAGE>` 启动 `:<SANDBOX_PORT>` API Server。
3. **执行五步实弹演练**：
  - **Step A（存量长会话首次接管折叠）**：选取快照中历史消息 `> 100` 条的真实 `session_id` 发第 1 轮消息，检查 `state.db` 归档水位、`pimc_context.db` 生成的 `compartments(status='materialized')` 及返回 `_compressed == True`。
  - **Step B（连续 10 轮热聊 Prefix 零漂移 + 工具调用）**：在 300s 内连续发 10 轮（其中第 3 轮触发一次大输出工具并让模型调 `ctx_reduce`），验证 `pending_ops` 仅入队不改库、前 3 槽 SHA-256 恒定。
  - **Step C（冷期翻篇与 `ctx_expand` 回捞）**：等待 `> 300s`（或调 `/ctx-flush`）发第 12 轮，验证 `pending_ops` stub 生效、`staged` 章节转正，随后提问第 1 楼细节迫使模型调用 `ctx_expand(tag=1)` 与 `ctx_expand(tag=..., verbose=True)` 精确答出原文。
  - **Step D（`/new` `fold` 与 `hard` 原地软重置）**：调用 `POST [http://127.0.0.1:<SANDBOX_PORT>/api/sessions/](http://127.0.0.1:<SANDBOX_PORT>/api/sessions/){sid}/soft-reset {"mode":"fold"}` 发一轮，验证 `session_id` 不变、`active=1` 仅剩新回合且 Slot 2 旧章节全降为 `P4`；再调 `{"mode":"hard"}`，验证 Slot 2 `<session-history>` 清空但 `ctx_expand(tag=1)` 仍能回查。
  - **Step E（进程重启持久性）**：重启 `:<SANDBOX_PORT>` 沙箱进程，对同一 `session_id` 再发一轮，验证 `tags` 编号连续接续（不从 `§1§` 重排）、`scratch` 为空。

### 5.2 必须新增/锁死的 5 项自动化门禁与可执行断言思路

1. **门禁 1：连续 10 轮热期 Slot 0~2 SHA-256 完全一致**
  - **可执行断言**：构造含 `state.db` 的 `PiMagicContextEngine(cache_ttl=300)`，首轮建锚后记录 `anchor = sha256(canonical_json([out[0], out[1], out[2], engine.frozen_tools]))`；随后每轮推进模拟时钟 `+20s`（累计 `200s < 300s`）、中间插入 `on_turn_complete` 触发 `Historian` 产出 `status='staged'` 章节并调用 `ctx_reduce` 写入 `pending_ops`；每轮断言 `engine.should_compress() is False`、`engine.last_pass == 'stable'`，且 `sha256(...) == anchor`（10 轮集合基数 `len(hashes) == 1`）。
2. **门禁 2：2,000 楼压缩后 `active=1` ≤40\le 40 行（且总行数零膨胀）**
  - **可执行断言**：向真实 `SessionStore` 插入同一 `session_id` 的 2,000 条交替 `user`/`assistant`（穿插多步 `tool_calls`/`tool`）消息，断言初始 `COUNT(*) == 2000`；执行 `assert engine.should_compress() is True` →\rightarrow `kept = engine.compress(msgs)` →\rightarrow `out = engine.select_context(kept)`；直接查 SQLite 断言：
    - `SELECT COUNT(*) FROM messages WHERE session_id=?` **仍严格等于 `2000`**（证明零重插膨胀！）；
    - `SELECT SUM(active), SUM(compacted) FROM messages WHERE session_id=?` 满足 `12 <= active <= 40` 且 `active + compacted == 2000`；
    - `len([m for m in kept if m['role'] != 'system']) == active`。
3. **门禁 3：归档后留存首行恒为 `role == 'user'`（零孤儿 `tool`）**
  - **可执行断言**：使用参数化测试遍历候选切点恰好落在 `user -> assistant(tool_calls:[a,b]) -> tool(a) -> tool(b) -> assistant(tool_calls:[c]) -> tool(c) -> assistant` 7 个内部位置的全部情形；每次执行 `engine.compress(msgs)` 后查库：
    `first_role = db.execute("SELECT role FROM messages WHERE session_id=? AND active=1 ORDER BY id ASC LIMIT 1", (sid,)).fetchone()[0]`，断言 `first_role == 'user'`，且 `select_context(kept)[3]['role'] == 'user'`。
4. **门禁 4：`ctx_expand` 无损回读被归档原文与被瘦身工具输出**
  - **可执行断言**：在 2,000 楼压缩后（前 1,960+ 楼在 `state.db` 中已 `active=0, compacted=1`），调用 `engine.handle_tool_call('ctx_expand', {'start': 1, 'end': 5})` 断言返回内容与入库前原始文本逐字相等且不含 `_row_id` 等私有键；对被 `ctx_reduce` 替换为 `[reduced §k§; ...]` 的 10KB 工具行，断言 `verbose=False` 返回短 stub、`verbose=True` 100% 还原 10KB 原始字符串。
5. **门禁 5：`_row_id` 出站零泄漏 & `select_context` 零写库双反证门禁**
  - **可执行断言**：
    - 拦截宿主 `turn_api_request` 最终喂给 mock LLM client 的序列化请求字典 `wire_payload`，分别在 `pimc` **启用**与未启用（默认 `ContextCompressor`）两种模式下跑完含 `user` + `assistant(tool_calls)` + `tool` + 多模态图片的两轮对话，断言 `"_row_id" not in json.dumps(wire_payload)` 且 `"_db_persisted" not in json.dumps(wire_payload)`，同时断言内存 `agent.messages[0]["_row_id"] > 0` 未被误删；
    - 在 `state.db` 上挂载 `sqlite3` `set_authorizer`（拒绝一切 `SQLITE_UPDATE / SQLITE_INSERT / SQLITE_DELETE`）后直接调用 `engine.select_context(...)`，断言零异常返回（数学级证明 `select_context` 对 `state.db` 绝对零写入）。

## 6. 风险与回退

| 最坏故障场景 | 触发诱因与事前防线 | 出现征兆 | 一键回退 / 无损修复手段 |
| --- | --- | --- | --- |
| **1. `archive` 误标或切在工具链中间** | 事前由 `_commit_page` 双重校验 `ids == actual` 且下一条活跃行 `role == 'user'` 拦截（不满足直接 `raise ValueError` 回滚事务）。 | 模型突然丢失近期上下文，或上游报 `400 tool_call_id not found`。 | **数据零丢失秒级恢复**：软归档从未物理删行！停进程后执行一条 SQL 即可把指定水位恢复活跃： `sqlite3 state.db "UPDATE messages SET active=1, compacted=0 WHERE session_id='<sid>' AND id >= <restore_id>;"`（注意 `<restore_id>` 取某条 `role='user'` 的主键）。 |
| **2. Prefix Cache 热期意外击穿** | `audience` 变化、系统时间跳变或每轮误清 `last_served_at`。事前由门禁 1 锁死 `stable` pass。 | 上游 `usage.prompt_tokens_details.cached_tokens` 命中率在 5 分钟连续对话内跌至接近 0。 | 在 `$HERMES_HOME/plugins/` 移除 `pimc` 目录联接（`rmdir "$HERMES_HOME\plugins\pimc"`）并重启实例，10 秒退回宿主默认 `ContextCompressor`，无需回滚代码。 |
| **3. `_row_id` 泄漏到上游 Provider** | 某个冷门 Provider Adapter 绕过了通用消息清洗直传原始 dict。事前由 Commit 1 `turn_api_request.py` 统一剥离 `k.startswith("_")` 拦截。 | 上游 API 返回 `400 Bad Request: Extra inputs are not permitted ('_row_id')`。 | `git revert <Commit-1-SHA>` 即可单独撤回 `include_row_ids=True` 与 `_row_id` 回填，其余功能互不牵连。 |
| **4. `state.db` 并发写锁或双库崩溃半提交** | 事前已废除 `pimc` 独立 `sqlite3.connect`，100% 走宿主 `SessionStore._lock` 单连接串行化；双库间隙崩溃由 `pimc_context.db` `outbox` 表启动自动重放收敛。 | 日志出现 `sqlite3.OperationalError: database is locked` 或 `pimc` 报边界不一致。 | 1. 若仅 `pimc_context.db` 索引异常：移走 `memory/pimc_context.db*`，`state.db` 原文毫发无损，`pimc` 重启后基于当前 `active=1` 行自动重建干净索引； 2. 若需彻底回退内核：按 `Commit 3 -> Commit 2 -> Commit 1` 顺序执行 `git revert` 并移除 `plugins\pimc` 联接，宿主 100% 还原至打补丁前状态。 |

## 7. PiMC 提示词、工具描述与瞬态 `<system-reminder>` 迁移对齐说明

1. **Slot 0 冻结主提示词（`plugins/context_engine/pimc/prompt.py`）**：
   - 将 `@cortexkit/pi-magic-context` 的 `## Magic Context` 主指导段（长期伙伴框架 `LONG_TERM_PARTNER_FRAME`、`### Your desk` / `§N§` 标签操作模型、`TOOL_HISTORY_GUIDANCE` 反幻觉契约、`<session-history>` 与内部标记禁复述铁律）迁移至 `select_context()` 的 Slot 0（`session_meta.frozen_system`）。
   - **条件分支与预设（`prompt_surface`）**：支持 `full`（默认）、`light`、`off` 及按 `provider/model` / `provider/*` / `model` 路由映射（`magic-context.jsonc`、`config.yaml` `pimc.prompt_surface`、`PIMC_PROMPT_SURFACE`）。当 `memory.enabled=false` 时自动裁剪 `<project-memory>`、`ctx_memory` 与 `ctx_note` 说明，避免模型调用未暴露工具；当上游 `system` 已含 `## Magic Context` 时自动去重。
   - **缓存前缀守恒**：`preset` 与 `dreamer_on` 纳入 `session_meta.audience`；在 `cache_ttl` 热期内 `frozen_system` 100% 逐字节冻结，仅在冷期 / `force` / 越过压缩阈值或 `audience` 变更时刷新。
2. **Hermes / Bridge 回复标签规则适配（`REPLY_TAG_GUIDANCE` 替代原版 `SELF_TAG_GUIDANCE`）**：
   - 原版 Pi 要求模型在每次文本回复开头手写 `§N§ ` 并由 Pi TUI 剥离；而 Hermes 各渠道（CLI / Telegram / Discord / `example_bridge`）均直接向用户透传模型回复正文，且 `pimc.engine.wire()` 已在每轮 `select_context()` 出站时按 `tags.tag_number` 自动为所有消息补齐 `§N§ ` 前缀。
   - 因此 `REPLY_TAG_GUIDANCE` 明确禁止模型在回复正文或工具参数中输出 `§N§`，工具调用统一传裸整数标签（如 `drop_tags=[12]`、`tag=12`、`start=10, end=15`），既杜绝聊天渠道泄漏 `§N§` 标记，又防止入库后跨轮 `wire()` 双重打标。
3. **工具 Schema 与描述对齐（`plugins/context_engine/pimc/tools.py`）**：
   - 保持现有参数签名完全兼容（`ctx_reduce(drop_tags: list[int], reason: str)`、`ctx_expand(start, end, tag, verbose)`、`ctx_search(query, limit)`、`ctx_memory(action=write|delete|list, ...)`、`ctx_note(action=read|write|update|dismiss, ...)`），在工具与字段 `description` 中补齐何时盖章（stamp）、展开（expand）与混合检索（search）的操作准则，彻底剔除原版不存在的字符串 `drop="3-5"` 示例。
4. **Slot 4 瞬态 `<system-reminder>` 瘦身提醒**：
   - 仅当本轮尾消息为 `role == "user"`，且活跃窗口内存在**已被后续 `assistant` 回合消费、`tags.status == 'active'`、尚未进入 `pending_ops` 队列、且体积大于 stub** 的工具输出时，由 `tools.reduce_nudge()` 生成分级 `<system-reminder>`（`Housekeeping:` → `Still unstamped:` → `Your next step:`，附带最多 4 个最旧可回收 `§N§ <tool_name>` 提示）。
   - 该提醒与 `<note-nudge>` 走同一 Slot 4 `ephemeral_blocks`（`<ephemeral-turn-context>`）瞬态挂载路径：对 `state.db` 零写入、不改变消息条数、不触碰 Slot 0~3 缓存前缀哈希；模型调用 `ctx_reduce` 入队或宿主执行 `compress()` 后立即降级或消失。

## 8. 第一波审计差距闭环说明（2026-12-16）

1. **配置与多 Profile 生命周期对齐（`GAP-01`、`GAP-03..06`、`HOST-01`、`HOST-02`、`HOST-05`）**：
   - `config.py` 完整支持共享 `~/.config/cortexkit/magic-context.jsonc` 的时长字符串/按模型 `cache_ttl`（含 `gpt-5.6*`/`gpt-6*` 默认 30m TTL）、`embedding.provider: "off"|"synapse"`、`embedding.endpoint` 别名、`*.disable` 开关、`prompt_surface` 的 `light` 精简工具 Schema、`guidance_override_path`、`tool_descriptions`、`system_prompt_injection.skip_signatures`、`temporal_awareness`、`language` 与 `caveman_text_compression`。
   - Windows 默认 `hermes_home` 对齐 `%LOCALAPPDATA%\hermes` / `hermes_constants.get_hermes_home()`；绑定 `hermes_home` 时 `{hermes_home}/.env` 优先于进程 `os.environ`（防 `multiplex_profiles` 跨 Profile 串密钥）；宿主 `agent_init._inject_context_engine_tools` 调整为先执行 `on_session_start` 再冻结 `get_tool_schemas()`；克隆实例 `close()` 安全解绑不误关共享连接池。
2. **工具防爆、会话笔记隔离与阻尼提醒闭环（`GAP-07..16`、`GAP-20`、`HOST-06`）**：
   - `ctx_expand`：单 `tag=N` 默认展开完整原文，范围展开强制 `15,000` token 上限与续读游标，拦截已在桌面可见的活跃区间。
   - `ctx_note`：按 `(session_id, note_epoch)` 严格会话隔离，并在 `/new`（`on_session_reset`）时推进 `note_epoch`（保留共享 `<project-memory>` 的同时隔离旧笔记），`<note-nudge>` 施加 15 分钟冷却与可见期抑制。
   - Channel 1 & 保护窗口：支持长工具循环中途（末尾 `role == "tool"` 且达 `firm/urgent/channel2`）挂载提醒、保护最新 3 次工具调用与尾部 token 窗口、实现同档增长步进/`postReduceGrace`/5 轮 Sticky `Still unstamped:` 状态机；同时在 `wire()` / `clean_message()` 与宿主落库/出站边界剥离模仿的前导 `§N§` 前缀。
3. **重要性衰减、自动收敛与短命 `SessionDB` 解耦（`GAP-17..26`、`HOST-03`、`HOST-04`、`HOST-08`）**：
   - `<session-history>` 启用 `importance` 指数半衰期衰减、Tier 5 省略提示与 XML 转义；冷刷新无内容变更时保持冻结日期与前缀字节不变。
   - `Historian` 应急切片标记 `is_fallback=1` 并自动后台异步升级为 LLM 摘要；`Dreamer` 基于 `last_dreamed_tag` 游标自动增量调度。
   - `Store` 维护独立长生命周期只读 `state.db` 回退连接（`?mode=ro` + `busy_timeout=15000`），彻底消除 `api_server` 请求销毁 `SessionDB` 后后台线程 `was used after close()` 警告与只读崩溃；宿主 `gateway/run_inbound_hooks.py` 补齐无驻留 Agent 时的临时引擎 `/ctx-*` 命令分发。