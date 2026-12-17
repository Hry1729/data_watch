# Redis 流与点位分组
<!-- xiaohu-illustration:redis-schema-01-streams -->
![小狐配图：Redis 四格盒](../../images/xiaohu-redis-schema-01-streams.png)

> Redis 是采集端与入库端之间的缓冲层，同时承载后端读取的实时态。本文定义 Redis 中的键结构、字段契约、分片与点位分组规则，是 collector（生产）、writer（消费入库）、backend（读实时）三方共同遵守的契约。

---

## 1. 概述

collector 每个采集周期把结果写入 Redis 的四种结构：

| 结构 | 键 | 类型 | 用途 | 读取方 |
|------|-----|------|------|--------|
| latest | `rt:latest:{device_code}:{group_code}` | Hash | 各点位最新值 | backend 实时 WS / realtime-init |
| window | `rt:window:{device_code}:{group_code}:{scan_rate_ms}` | List | 最近 10 帧短历史 | backend realtime-window |
| stream | `rt:stream:{device_type}:{group_code}:{shard}` | Stream | 入库消费队列 | writer |
| dlq | `rt:dlq:{device_type}:{group_code}` | List | 死信 | 运维排查 |

Redis 是实时态和入库缓冲层，不是长期历史库。长期历史以 TDengine 为准。

---

## 2. 点位分组 group_code

点位按 `device_point_group.group_code`（如 `g001`）分组。分组是 Redis key、writer 映射和前端订阅的共同粒度。

```mermaid
flowchart LR
    PG[device_point_group<br/>group_code/config_version] --> COL[collector 分组写 Redis]
    PG --> WR[writer 永久 mapping 缓存（设备+分组）]
    PG --> BE[backend realtime 订阅维度]
    COL --> L[rt:latest:device:group]
    COL --> W[rt:window:device:group:scan_rate]
    COL --> S[rt:stream:type:group:shard]
```

分组的意义：

- 降低实时页订阅和 Redis 读写放大；
- 让 writer 以 `(device_code, group_code)` 选择永久 mapping；`config_version` 随消息传递，更高版本触发一次永久 mapping reload；
- 支撑不同扫描周期、不同业务页面按需读取；
- 为 TDengine 列位管理提供边界。

---

## 3. latest：当前实时态

### 3.1 key 与字段

```text
rt:latest:{device_code}:{group_code}
```

Hash 字段：

```text
field = var_id
value = {"v":"<值>","t":<时间戳ms>,"q":<质量>,"e":<assignment_epoch>}
```

**当前两种生产者都写 4 字段 `v/t/q/e`**（`data_watch_shared/stream_envelope.py::build_latest_updates`；
分布式侧 `ingest/app/redis_store.py` 的 Lua 同形状），差异只在 `e` 的来源：

| 生产者 | `e` 的来源 | 缺 `e` 时的兼容规则 |
|---|---|---|
| 中心式（collector `RedisWriter`）| 设备/分组的 `assignment_epoch` | — （总能给出，可能为 0）|
| 分布式（Ingest Lua）| 逐项的 `assignment_epoch` | 读取端按 `tonumber(current.e or 0)` 视为 `0` |

- `e` 用于**同时间戳下的防倒退**（`incoming.t == current.t and incoming.e > current_epoch` 才覆盖），
  不是业务时间；
- **缺 `e` 的历史帧按 `e=0` 兼容**，因此四字段与三字段都能被读取；
- `q`：帧质量映射里**没有该 var_id** 时，**latest 会补 `q=0`（GOOD）**。注意这与"质量窄表"不同——
  窄表按 `qualities` 条目数落行，缺 `qualities`（含 v1）**不落任何质量行**（见 §5 与 D2 说明）；
  即"latest 兜底 GOOD" ≠ "历史质量有 GOOD 行"。

示例（**四字段**，当前）：

```json
HGETALL rt:latest:QC100:g001
{
  "900001": {"v":"23.4","t":1718000000000,"q":0,"e":7},
  "900002": {"v":"1","t":1718000000000,"q":0,"e":7}
}
```

示例（**三字段**，历史帧/未提供 epoch 的写入者）——读取端按 `e=0` 处理：

```json
{
  "900001": {"v":"23.4","t":1718000000000,"q":0}
}
```

### 3.2 语义

- 每周期覆盖写，无 TTL。
- 后端实时 WebSocket 首帧 `snapshot` 与后续 `diff` 均来自 latest。
- latest 是“当前批次已完成 Redis 写入”的信号，因此必须最后写。
- 设备删除、停用或运维清理时由管理逻辑显式处理，不能依赖 TTL 自然过期。

### 3.3 控制状态键与通道（D5 补全）

除业务数据键（latest / window / stream / dlq）外，系统还使用以下**控制状态**。清理时必须与业务
容量分开处理——**删除这些键会破坏恢复能力**（幂等、session 围栏、可恢复性），因此：

| 用途 | 名称形态 | TTL / 所有者 | 清理注意 |
|---|---|---|---|
| Nonce（批次幂等） | `ingest:nonce:{node_uuid}:{nonce}` | 由 `nonce_ttl_seconds`（`INGEST_NONCE_TTL_SECONDS`）设定 | 不得在 TTL 前删除，否则重复批会被再次接纳 |
| 活跃 session 围栏 | `GET KEYS[2]` 读取的活跃 session id | 由 session 切换流程写入 | 不得视为业务数据清理对象 |
| 旧 session 高水位 | session 切换 Lua 中 `EXPIRE KEYS[3]` 的那个键 | 由 `INGEST_MAX_OFFLINE_RETENTION_DAYS` 决定 | **不得把控制高水位当成"历史完整性证明"**：它只用于去重/围栏，不代表历史已齐备 |
| 控制失效通道 | `ingest:control:invalidate`（Pub/Sub **通道**，非持久键）| 无（通道） | 不参与容量清理 |
| 实时变更通道 | `rt:change`（Pub/Sub **通道**，非持久键）| 无（通道） | 不作为持久状态备份 |

> 通道无 TTL、也不占用持久容量；把它们当作"键"去清理或统计会得出错误结论。

---

## 4. window：短窗口

```text
rt:window:{device_code}:{group_code}:{scan_rate_ms}
```

List 内容是完整帧 JSON，collector 执行：

```text
LPUSH frame
LTRIM 0 9
```

帧示例：

帧级 ts 取同一设备/分组内所有点 timestamp 的最大值；latest Hash 的每个点仍保留自身 t。驱动若提供 source_timestamp，先使用源时间，否则回落到本轮采集时刻。

```json
{
  "device_code": "QC100",
  "group_code": "g001",
  "ts": 1718000000000,
  "scan_rate": 100,
  "values": {
    "900001": "23.4",
    "900002": "1"
  }
}
```

用途：

- 实时页短历史回看；
- 调试 collector 是否连续产出完整帧；
- 和 latest 对照排查“当前值有但窗口缺失”的一致性问题。

---

## 5. stream：入库队列

### 5.1 key 与分片

```text
rt:stream:{device_type}:{group_code}:{shard}
shard = crc32(device_code) % stream_shard_count
```

必须使用 crc32，而不是 Python 内置 `hash()`，因为内置 hash 会受进程随机种子影响，导致 collector/writer 分片不一致。

`stream_shard_count` 必须在 collector 与 writer 保持一致。

### 5.2 条目字段（contract v2）

| 字段 | 含义 |
|------|------|
| `contract_version` | 契约版本，v2 起必须为 `2` |
| `device_code` | 设备编号 |
| `device_type` | 设备类型，映射 TDengine 超级表 `sd{device_type}` |
| `group_code` | 点位分组 |
| `scan_rate` | 扫描周期 ms |
| `ts` | 采集时间戳 ms |
| `config_version` | 点位分组配置版本 |
| `values` | JSON 数组 `[var_id, ...]`，与 qualities 一一对应 |
| `qualities` | JSON 数组 `[quality_code, ...]`，与 values 一一对应 |

**v2 示例**（含质量码）：

```json
XADD rt:stream:qc:g001:0 *
{
  "contract_version": "2",
  "device_code": "QC100",
  "device_type": "qc",
  "group_code": "g001",
  "scan_rate": "100",
  "ts": "1718000000000",
  "config_version": "12",
  "values": "[23.4, 1]",
  "qualities": "[0, 0]"
}
```

- **v1 不产生质量行，也不会被补成 GOOD**：writer 的质量行数 = `qualities` 条目数（`writer/consumer.py` 的 `quality_rows_count += sum(len(row.qualities))`），因此缺 `qualities`（含 v1）时**不落任何质量行**。契约层 `data_watch_shared/stream_envelope.py::validate_envelope` 还规定：`contract_version=1` **不得**携带 `qualities`（带则报错）、`contract_version` 只接受 1/2（其它值报错）。

### 5.3 写入过滤

collector 只把需要历史入库的点位写入 stream：

- `is_storage=1`；
- 非 `STRING` 类型；
- 能被 writer 归一成数值。

latest/window 可以承载实时展示所需值；stream 只承载 TDengine 入库候选。

---

## 6. 写序不变式
<!-- xiaohu-illustration:redis-schema-02-belt -->
![小狐配图：写序传送带](../../images/xiaohu-redis-schema-02-belt.png)

collector 每周期必须按以下顺序：

```text
1. 写 window
2. 写 stream
3. 写 latest
```

实际实现中 window + stream 可合并为 pipeline，但 latest 必须最后。

```mermaid
sequenceDiagram
    participant COL as collector
    participant R as Redis
    COL->>R: LPUSH/LTRIM window
    COL->>R: XADD stream
    alt window/stream 成功
        COL->>R: HSET latest
    else window/stream 失败
        COL->>COL: 不刷新 latest，记录错误
    end
```

原因：backend 读 latest 推实时。如果 latest 先写成功而 stream 失败，前端会看到新值，但 writer 永远收不到这批历史入库消息。

---

## 7. writer 消费组语义

writer 以 Redis consumer group 消费 stream：

```text
XGROUP CREATE rt:stream:qc:g001:0 writer_cg $ MKSTREAM
XREADGROUP GROUP writer_cg writer-1 STREAMS rt:stream:qc:g001:0 >
```

可靠性约定：

| 状态 | Redis 表现 | writer 动作 |
|------|------------|-------------|
| 新消息 | Stream 中未投递 | `XREADGROUP >` 读取 |
| 已投递未确认 | PEL 中 | 成功写 TDengine 后 `XACK` |
| 消费者崩溃 | PEL idle 增长 | `XAUTOCLAIM` / `XCLAIM` 重认领 |
| 投递过多仍失败 | delivery count 超阈值 | push DLQ 成功后 `XACK` |

---

## 8. dlq：死信队列

```text
rt:dlq:{device_type}:{group_code}
```

Writer 默认只执行 `LPUSH`，不裁剪死信（`dlq_max_size=0`），并在
`dlq_warn_entries` 阈值告警。只有部署方显式配置正数上限时才执行
`LTRIM`；该模式会淘汰最旧死信，属于有损保留策略。

载荷示例：

```json
{
  "entry_id": "1718000000000-0",
  "stream_key": "rt:stream:qc:g001:0",
  "retry_count": 5,
  "last_error": "TDengine bad data",
  "failed_at": 1782000000000,  // epoch 毫秒（生产构造器: int(time.time() * 1000)）
  "data": {
    "device_code": "QC100",
    "device_type": "qc",
    "group_code": "g001",
    "values": "{\"900001\":\"bad\"}"
  }
}
```

DLQ 是人工排查入口，不是自动重放机制。**它不按投递次数收集**——进入 DLQ 的原因只有"已确认的坏数据"：

- TDengine 确认坏数据错误，二分后定位到单行（`BAD_DATA`）；
- 数据类型无法安全落入 DOUBLE；
- 永久类别的 `RETRY`（见下方终结策略，目前仅 `size`）。

**与"次数"有关的是隔离区，不是 DLQ**（`writer/consumer.py`）：某行连续 `RETRY`（连接故障、结果
未知、schema 未就绪等**可恢复**原因）达到 `max_row_retry`（默认 3）后，会被移入**有界隔离区**
（容量 `max(64, max_buffer_rows // 4)`），按 `retry_backoff_base_s … retry_backoff_max_s`
（默认 1–30s）退避，并以每轮 `retry_budget_per_cycle`（默认 64）行公平重入；**隔离区满时恢复
背压，而不是丢弃或按次数 ACK**。被隔离的行**仍留在 Redis PEL 中**，因此未确认的原始帧始终可恢复。

> **术语纠正**：**不存在 `pending_max_retry` 这个配置项**（旧文档遗留）。按行重试上限的真实键是
> `max_row_retry`；待处理消息的回收由 `pending_min_idle_ms` / `pending_drain_interval_s` /
> `pending_cycle_budget_ms` 控制。
>
> **终结策略契约（B8，按错误类别）**：
>
> | 项 | 约定 |
> |---|---|
> | 判定依据 | **错误类别**，不看次数。永久类别集合 `writer/consumer.py::_PERMANENT_RETRY_REASONS`，目前只有 `size`：单个逻辑帧的 SQL 超出语句上限（本地 ~3MB 预算放不下单行，或单行仍报 `0x0219`），由帧内容决定，重试不可能成功 |
> | 非永久类别 | `connection` / `unknown` / `schema` / `bisect_depth` 可能自愈，继续重试、隔离与背压，**不进 DLQ** |
> | 归档位置 | 同一 DLQ `rt:dlq:{device_type}:{group_code}`；`last_error` 以 `permanent size:` 开头，附 `segment_evidence`（`overall_status=permanent_size`，单帧分段状态 `unknown`，因为同帧其它分段可能已落库） |
> | ACK | DLQ 写入被 Redis 接受后才 XACK + XDEL；写入失败则不 ACK，留主缓冲与 PEL |
> | 可恢复方式 | 人工从 DLQ 取原始 `data` 处理（如拆分点位分组后重放）；无自动重放 |
> | 容量与告警 | 沿用 DLQ 的 `dlq_max_size` / `dlq_warn_entries` / `dlq_alert_threshold`，并按 60s 限流写系统日志 |
>
> 新增永久类别属契约变更，须先在此表登记依据。**不得以"次数到了就 ACK/丢弃"实现。**

---

## 9. 运维检查点

| 检查目标 | 命令/指标 |
|----------|-----------|
| Stream 是否增长 | `XLEN rt:stream:{type}:{group}:{shard}` |
| 消费组状态 | `XINFO GROUPS rt:stream:{type}:{group}:{shard}` |
| pending 是否积压 | `XPENDING rt:stream:{type}:{group}:{shard} writer_cg` |
| DLQ 是否增长 | `LLEN rt:dlq:{type}:{group}` |
| latest 是否有值 | `HGETALL rt:latest:{device}:{group}` |
| window 是否连续 | `LRANGE rt:window:{device}:{group}:{scan_rate} 0 9` |

注意：生产环境不要随意 `DEL` Stream 或 PEL 相关 key。需要清理时先确认 writer 停止、数据可丢或已有备份。

---

## 10. 配置一致性要求

| 参数/字段 | 一致性要求 |
|-----------|------------|
| `stream_shard_count` | collector 与 writer 必须相同 |
| `group_code` | MySQL、Redis key、前端订阅必须一致 |
| `config_version` | collector 写入 stream；writer 用于日志上下文，收到高于已见版本时触发一次永久 mapping reload（旧版本消息仍可解码） |
| `device_type` | Redis stream key 与 TDengine stable `sd{device_type}` 对齐 |
| `device_code` | Redis key、TDengine 子表、MySQL 设备编号对齐 |

---

## 相关文档

- [采集 collector](../../02-模块设计/collector/README.md)
- [collector 调用链与协议设计](../../02-模块设计/collector/调用链与协议设计.md)
- [入库 writer](../../02-模块设计/writer/README.md)
- [writer 可靠入库与 TDengine 写入](../../02-模块设计/writer/可靠入库与TDengine写入.md)
- [WebSocket 协议](../契约/WebSocket协议.md)


