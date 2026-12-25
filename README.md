# Hermes 3-tier Memory + PiMC

**这不是原版 Hermes 的即装即用插件。** 需要配套的 Hermes Agent 宿主接口；直接装到缺少这些接口的版本会遇到模块导入失败或无法使用身份、归档等功能。本仓库不含宿主代码或可应用的 `patches/`，也不提供用户数据库。`docs/ARCHITECTURE.md` 和 `docs/PIMC_INTEGRATION_PLAN.md` 是设计记录，不是补丁包。

| 层 | 组件 | 职责 |
|---|---|---|
| L1 | `plugins/context_engine/pimc` | PiMC Context Engine：按会话索引、生成章节、管理上下文预算，提供 `ctx_*` 检索与展开。可独立于 L2/L3 启用。 |
| L2 | `plugins/memory/hermes_3tier/entity_registry.py` | 管理跨平台实体、账号绑定与私有字段；仅在可信身份及授权范围内提供私有内容。 |
| L3 | `plugins/memory/hermes_3tier/hindsight_hub.py`、`spooler.py` | 按群聊、私聊和管理员权限分库，提供 Hindsight 检索与持久化投递。 |

只想体验界面？[PiMC Memory Console](https://github.com/a398276230-debug/hermes-pimc-console) 提供独立合成演示库，不需要 Hermes。

## 前置条件与宿主接口

Python **3.11+**（同时满足所用 Hermes 版本要求）、带 FTS5 的 SQLite、已安装依赖的配套 Hermes 源码环境。必须核对以下接口，不能仅凭分支名称判断兼容性：

- `gateway.turn_identity`：`TurnActorMeta`、`CURRENT_TURN_ACTOR`、`from_api_headers`、`from_cli`、`from_cron`、`from_gateway_source`、`parse_scope`、`resolve_ambient_turn_actor`。
- `gateway.api_actor`：`TurnAuthorityPort`、`register_turn_authority`、`unregister_turn_authority`、`turn_authority_for`、`direct_api_actor_scope`；`gateway.session_context.bound_session_env`。API 入口须先验证凭据，再绑定身份，不能把会话 ID 当作身份凭证。
- 会话存储：`get_messages_as_conversation(..., include_row_ids=True)`，或 `messages.read_conversation(..., ConversationRequest(include_row_ids=True))`；还需 `archive_active_up_to`、`get_active_archive_boundary`、`get_message_by_row_id`。适配层见 `plugins/context_engine/pimc/host_backends.py`。
- 插件生命周期：`register_context_engine`、上下文选择、压缩和回合落库回调；L2/L3 另需 `agent.memory_provider.MemoryProvider`、`register_memory_provider`、`llm_request` / `llm_execution` 中间件和 `pre_gateway_dispatch` 钩子。

开发时验证的宿主修订为 `3d7647751c5`，其中身份接口相关提交包括 `38197c4a7f0`、`c5671ab39c7`。这些是宿主侧溯源标识，不是本库提交或公开下载承诺。`feat/pimc-hooks` 的 `d51cb3c3f87` 缺少上述身份模块，不能作为完整宿主。

## 在配套宿主中安装

先使用独立测试 profile，以下 POSIX 示例在本仓库根目录执行。把 `PIMC_HOST_ROOT` 换成你的宿主源码目录；它仅供测试及验证脚本定位宿主，不负责安装插件。

```sh
export PIMC_HOST_ROOT=/path/to/patched-hermes
export HERMES_HOME="$HOME/.hermes-pimc-test"
mkdir -p "$HERMES_HOME/plugins"
ln -s "$PWD/plugins/context_engine/pimc" "$HERMES_HOME/plugins/pimc"
# 需要 L2/L3 时再挂载：
# ln -s "$PWD/plugins/memory/hermes_3tier" "$HERMES_HOME/plugins/hermes_3tier"
```

Windows 可在 PowerShell 用 `New-Item -ItemType Junction -Path "$env:HERMES_HOME\plugins\pimc" -Target "$PWD\plugins\context_engine\pimc"` 代替软链接（先设置变量并创建父目录）。也可复制插件子目录。**仅当宿主加载器明确支持** `HERMES_EXTRA_PLUGIN_DIRS` 时，才可改用 `export HERMES_EXTRA_PLUGIN_DIRS="$PWD/plugins"`；验证版本使用 profile 的 `plugins/`，不依赖这个变量。不要重复挂载。

在测试 profile 的 `config.yaml` 中合并以下键（保留已有插件和其他配置）：

```yaml
plugins:
  enabled: [pimc]
context:
  engine: pimc
```

启用 L2/L3 时把 `hermes_3tier` 也加入 `plugins.enabled`，并选择 `memory.provider: hermes_3tier`。启动该 profile 的宿主，检查加载日志及 `/ctx-status`。仅用 PiMC 时不需要 Hindsight；L3 客户端默认访问本机 `http://127.0.0.1:8888`，需另行部署兼容服务。向量检索可选；配置远程模型前先确认数据传输权限。配置、用量账本、重启与维护见 [运维说明](docs/PIMC_MAINTENANCE.md)。

## 离线迁移与测试

`scripts/migrate_all_to_3tier.py --help` 列出离线输入和门禁。只能在忽略的 `scratch/` 下使用独立快照，先用 `--dry-run`，明确给出 `--since`、`--until`、`--allow-group` 和 `--expected-private`，不要直接处理在线库。运行前设置下表中的环境变量，切勿把示例账号当作真实授权。人工核对生成的 `objects.seed.json` 后再部署。

| 变量 | 用途 / 示例默认值 |
|---|---|
| `PIMC_OWNER_QQ` | 迁移用管理员数字 ID，`100000001` 是虚构示例 |
| `PIMC_OWNER_NAME` | 迁移用实体名及 Mem0 用户名，`owner` → `person:owner` |
| `PIMC_PRIVATE_BANK` | 迁移、运行及验证共用的私有库名，默认 `owner_private`，不可与自动路由的库冲突 |
| `PIMC_MIGRATION_START` | 迁移时间下界及默认起点，默认 `2020-01-01T00:00:00+08:00` |

在配套宿主的 Python 环境中，使用默认测试身份和隔离的 profile 运行：

```sh
python -m pip install pytest
python -B -m pytest -ra
python -B scripts/verify_cache_stability.py --turns 10
```

可选重编码测试需要通过 `PIMC_REENCODE_SCRIPT` 指定自行审核过的外部 Python 脚本，未提供时跳过。不要提交配置、密钥、迁移导出或真实聊天记录。
