# DataWatch 诊断数据层 PR1 首次交接

First handoff for the quay-crane diagnosis data layer. DataWatch only collects data, emits fault events, and reserves temporary monitoring. It does not diagnose faults and it does not add a diagnosis UI.

Fox 诊断插件只通过 DataWatch Backend 的 HTTPS 和 WebSocket 访问。浏览器不保存 DataWatch 凭据。

相关实现：`backend/app/api/routes/diagnosis.py`、`backend/app/services/diagnosis_api.py`、`data_watch_shared/diagnosis_control.py`、`collector/collector/fault_events.py`。

## 1. 实际接口说明

### 1.1 `POST /api/device-monitor/diagnosis/batch-read`

权限：`device_monitor:diagnosis:batch_read`。只读。一次请求同时返回历史证据和触发后的实时值，两者不互相掩盖。

正式请求字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `deviceCode` | string | 设备编号，例如 `YS112` |
| `eventId` | string | 诊断侧故障事件号 |
| `alarmTime` | string | 带时区的 ISO 8601，例如 `2026-01-15T08:00:00Z` |
| `faultCodes` | string[] | 本次涉及的故障码 |
| `historyBeforeMs` | int | 报警时刻之前的历史窗口 |
| `historyAfterMs` | int | 报警时刻之后的历史窗口 |
| `points` | object[] | 见下表 |
| `liveReadMissing` | bool | 是否对缺失点做一次事后实时读 |

`points[]`：

| 字段 | 说明 |
| --- | --- |
| `pointId` | 诊断侧点号。响应里原样带回，同一物理地址的多个符号各自保留 |
| `address` | 只读 PLC 地址 |
| `symbol` | 符号名 |
| `dataType` | 数据类型 |
| `valueKind` | `normal_input`、`peripheral_direct`、`timer_done`，也可写空格形式 |

访问方式：

- 普通输入：`I...`，或 `valueKind=normal_input`
- 外设直接读：`PI...` / `PQ...` / 地址中的 `:P`，或 `valueKind=peripheral_direct`
- 定时器完成位：`T...`，或 `valueKind=timer_done`。驱动若返回 S5TIME / TIME 整数，接口记 `missing.reason=TIMER_DONE_UNAVAILABLE`，不会把该整数当成布尔值

物理读按 `(deviceCode, accessMode, address, dataType)` 去重。多个 `pointId` 共用一次读的结果，但各自保留自己的 `pointId`。不同读取块使用不同的 `batchId`；`sampledAt` 按块记录，不把拆包结果当成同一次 PLC 扫描。

历史窗口固定为 `[alarmTime - historyBeforeMs, alarmTime + historyAfterMs]`。是否盖住这段时间，看 Redis `rt:window` 里每一帧的真实 `ts`，不把 10 帧当成 10 秒。窗口盖不住时再查 TDengine。质量不是 good 的样本不拿来补齐覆盖，也不把窗口外的最新值当成历史。

正式响应字段：

| 字段 | 说明 |
| --- | --- |
| `taskTraceId` | 本次追踪号 |
| `eventId` | 请求里的事件号 |
| `historicalEvidence` | 历史样本数组。没有样本时 `value` 为 `null` |
| `postFaultLive` | 触发后实时读数组 |
| `missing` | 缺失清单。历史缺失在实时读成功时仍然保留 |
| `timings` | 分段耗时 |
| `mergeStats` | 请求点数、去重后的物理点数、合并块数、字节数、PDU 分布 |
| `historyCoverage` | 额外字段：`complete` / `partial` / `insufficient` |

`historicalEvidence[]` 与 `postFaultLive[]` 的每条记录：

`pointId`, `value`, `sampledAt`（带时区 ISO 8601）, `source`（`redis` / `tdengine` / `live_once`）, `quality`, `batchId`

`missing[]`：

`pointId`, `scope`（`history` 或 `live`）, `reason`

`timings`：`backend_accepted_at`, `control_dispatched_ms`, `scheduler_wait_ms`, `plc_read_ms`, `result_return_ms`, `total_ms`

### 1.2 与草案的差异

| 草案 | 实现 | 是否一致 |
| --- | --- | --- |
| `deviceCode` | 正式字段。兼容别名 `deviceId` / `device_code` | 正式名一致 |
| `alarmTime` 必须带时区 | 无偏移的 ISO 字符串返回 `NAIVE_TIMESTAMP`。纯数字毫秒仍接受，作为兼容别名 | 正式规则一致，多一个数字别名 |
| `points[]` | 正式字段。没有 `points` 时，`addresses` / `variables` 字符串会转成 `pointId=address` 的点 | 正式名一致，保留旧别名 |
| `liveReadMissing` | 正式字段。未提供时回退到旧名 `liveRead` | 正式名一致 |
| 响应 camelCase | `historicalEvidence` / `postFaultLive` / `mergeStats` 已给出。同时保留上一版 snake_case 别名，避免已有测试和调用方直接失效 | 正式名一致，多了别名 |
| `historyCoverage` | 草案未单列。覆盖结论放在这个额外字段，样本数组本身不混入汇总 | 额外字段 |
| `missing.tag` | 草案未要求。便于旧调用方按地址查看，正式字段仍是 `pointId` / `scope` / `reason` | 额外字段 |

### 1.3 故障事件订阅与补拉

实时推送复用现有 WebSocket：

`GET /api/device-monitor/ws/realtime-push`（升级为 WebSocket）

权限与现有实时订阅相同，并要求调用方已通过 JWT。故障消息类型是 `diagnosis.alarm`，正文是事件本身，不回读 `rt:latest` 来猜测报警。

```json
{
  "type": "diagnosis.alarm",
  "event": {
    "deviceCode": "YS112",
    "eventId": "fe-example",
    "eventType": "alarm"
  }
}
```

断线补拉：

`GET /api/device-monitor/diagnosis/fault-events`

权限：`device_monitor:diagnosis:alarm_subscribe`

查询参数：`deviceCode`（兼容 `deviceId`）、`sinceSequence`、`sinceEventId`、`startTime`、`endTime`。

`sinceEventId` 找不到时 `cursor_found=false`，不把全量历史再推一遍。

### 1.4 PR2 `temp-monitor` 预留

同一前缀，运行时尚未执行。三个路由现在返回 HTTP 501，消息为 `NOT_IMPLEMENTED: temp-monitor runtime is reserved for PR2`。

| 方法 | 路径 |
| --- | --- |
| POST | `/api/device-monitor/diagnosis/temp-monitor` |
| GET | `/api/device-monitor/diagnosis/temp-monitor/{taskId}` |
| POST | `/api/device-monitor/diagnosis/temp-monitor/{taskId}/stop` |

权限：`device_monitor:diagnosis:temp_monitor`。默认不授给 `R_USER`。

创建请求预留字段：`requestId`, `operator`, `deviceCode`, `eventId`, `points`, `ttlSeconds`, `expiresAt`, `intervalMs`, `preWindowMs`, `postWindowMs`, `trigger`。

状态：`accepted`, `collecting`, `active`, `degraded`, `stopping`, `stopped`, `expired`, `failed`, `completed`。

约定：

- `accepted`：请求已可靠入队，还没有采到有效值
- `collecting`：已开始采集，关键点尚未全部有效
- `active`：所需点都有启动之后、质量为 good、时间对齐的样本。旧值或质量坏的样本不算就绪
- `accepted` 之后就可以停止。重复停止是幂等的
- 停止或过期之后到达的迟到结果不能把任务重新变成 `active`
- 多个任务共用的点，停止其中一个不影响其他任务
- 已经为 1 的故障位不是新触发。再次出现使用新的 `eventId`，并用 `initialEventId` 指回第一次报警
- 全程只读

Redis 命令名已经预留：`temp_monitor_create`、`temp_monitor_stop`。Collector 收到后记 `failed` / `temp_monitor_execution_is_pr2`，不读 PLC。

## 2. 鉴权与用户授权

- 传输：HTTPS + `Authorization: Bearer <JWT>`。WebSocket 走现有实时通道的同一套令牌校验。
- 权限：沿用 `require_permissions`。批量读、历史证据、报警订阅、临时监控是四条独立权限码。
- 设备范围：批量读会查 `sys_data_permission`。`scope_type=all` 或 `scope_value` 为 `*` / `all` 时不限制设备。`scope_type` 为 `device` 或 `device_code` 时，`deviceCode` 必须落在范围内，否则 HTTP 403，`DEVICE_SCOPE_DENIED`。没有范围记录也拒绝。
- 浏览器不持有 DataWatch 账号、密码或长期令牌。诊断插件在 Fox 服务端用已登录用户的令牌调用 Backend。
- PR2 临时监控还要绑定 `operator`、`deviceCode`、`eventId`、`points`、`ttlSeconds` 或 `expiresAt`。同一 `requestId` 重试必须回到原来的任务，不能新建第二个任务。
- 地址只读白名单见第 5 节。写操作和畸形地址在进入 PLC 之前被拒绝。

## 3. 模拟请求及响应

以下样例来自 `backend/app/tests/test_yangshan_112.py`，使用模拟采集结果，不是真机。

### 3.1 洋山 112 号 `FLT_0833` 单报，8 个点

两个符号共用 `I0.0`。`T10` 的实时结果是整数 `5000`，因此不会出现在 `postFaultLive`。`PQW10` 没有实时值。历史窗口没有样本，所以 8 个点都有 `scope=history` 的缺失，同时实时读成功的点仍然返回。

请求：

```json
{
  "deviceCode": "YS112",
  "eventId": "FLT_0833-20260115T080000Z",
  "alarmTime": "2026-01-15T08:00:00Z",
  "faultCodes": ["FLT_0833"],
  "historyBeforeMs": 5000,
  "historyAfterMs": 2000,
  "liveReadMissing": true,
  "points": [
    {"pointId": "p-hoist-cmd", "address": "I0.0", "symbol": "HoistUp", "dataType": "BOOL", "valueKind": "normal_input"},
    {"pointId": "p-hoist-fb", "address": "I0.0", "symbol": "HoistUpFeedback", "dataType": "BOOL", "valueKind": "normal_input"},
    {"pointId": "p-speed", "address": "PIW256", "symbol": "HoistSpeed", "dataType": "INT", "valueKind": "peripheral_direct"},
    {"pointId": "p-brake", "address": "PQW10", "symbol": "BrakeCommand", "dataType": "INT", "valueKind": "peripheral_direct"},
    {"pointId": "p-timer", "address": "T10", "symbol": "HoistTimerDone", "dataType": "BOOL", "valueKind": "timer_done"},
    {"pointId": "p-limit", "address": "I1.0", "symbol": "UpperLimit", "dataType": "BOOL", "valueKind": "normal_input"},
    {"pointId": "p-slack", "address": "I1.1", "symbol": "Slack", "dataType": "BOOL", "valueKind": "normal_input"},
    {"pointId": "p-flt833", "address": "DB833.DBX0.0", "symbol": "FLT_0833", "dataType": "BOOL", "valueKind": "normal_input"}
  ]
}
```

响应节选（`taskTraceId` 每次不同）：

```json
{
  "eventId": "FLT_0833-20260115T080000Z",
  "historyCoverage": "insufficient",
  "postFaultLive": [
    {"pointId": "p-hoist-cmd", "value": true, "sampledAt": "2026-01-15T08:00:00.100000Z", "source": "live_once", "quality": 0, "batchId": "batch-a"},
    {"pointId": "p-hoist-fb", "value": true, "sampledAt": "2026-01-15T08:00:00.100000Z", "source": "live_once", "quality": 0, "batchId": "batch-a"},
    {"pointId": "p-speed", "value": 42, "sampledAt": "2026-01-15T08:00:00.250000Z", "source": "live_once", "quality": 0, "batchId": "batch-b"}
  ],
  "missing": [
    {"pointId": "p-hoist-cmd", "scope": "history", "reason": "HISTORY_MISSING"},
    {"pointId": "p-timer", "scope": "history", "reason": "HISTORY_MISSING"},
    {"pointId": "p-brake", "scope": "live", "reason": "LIVE_NOT_RETURNED"},
    {"pointId": "p-timer", "scope": "live", "reason": "TIMER_DONE_UNAVAILABLE"}
  ]
}
```

物理读是 7 次，不是 8 次：`p-hoist-cmd` 与 `p-hoist-fb` 共用 `I0.0`。`batch-a` 与 `batch-b` 的 `sampledAt` 不同。

### 3.2 `FLT_0833` 与 `FLT_0832` 同报，12 个点

在上一组 8 个点之外再加：

```json
[
  {"pointId": "p-flt832", "address": "DB832.DBX0.0", "symbol": "FLT_0832", "dataType": "BOOL", "valueKind": "normal_input"},
  {"pointId": "p-trolley", "address": "I2.0", "symbol": "TrolleyForward", "dataType": "BOOL", "valueKind": "normal_input"},
  {"pointId": "p-gantry", "address": "I2.1", "symbol": "GantryLeft", "dataType": "BOOL", "valueKind": "normal_input"},
  {"pointId": "p-wind", "address": "PIW300", "symbol": "WindSpeed", "dataType": "INT", "valueKind": "peripheral_direct"}
]
```

`faultCodes` 为 `["FLT_0833", "FLT_0832"]`。12 个逻辑点去重后是 11 个物理地址，`I0.0` 只下发一次，两个 `pointId` 仍各有一条 `postFaultLive`，并且 `batchId` 相同。

## 4. 报警与恢复事件样例

Collector 只在 0→1 时发 `alarm`，在 1→0 时发 `recovery`。启动时已经是 1 的位只做基线，不发新报警。同一 `(deviceCode, eventId)` 不重复入库。再次报警使用新的 `eventId`，`initialEventId` 指回该地址的第一次报警。恢复的 `relatedAlarmEventId` 指回被恢复的那次报警。

```json
{
  "deviceCode": "YS112",
  "eventId": "fe-alarm-1",
  "eventType": "alarm",
  "alarmTime": "2026-01-15T08:00:00.100000Z",
  "faultCode": "FLT_0833",
  "address": "DB833.DBX0.0",
  "previousValue": 0,
  "currentValue": 1,
  "quality": 0,
  "sequence": 1,
  "relatedAlarmEventId": null,
  "initialEventId": null
}
```

```json
{
  "deviceCode": "YS112",
  "eventId": "fe-recovery-1",
  "eventType": "recovery",
  "alarmTime": "2026-01-15T08:00:02.100000Z",
  "faultCode": "FLT_0833",
  "address": "DB833.DBX0.0",
  "previousValue": 1,
  "currentValue": 0,
  "quality": 0,
  "sequence": 2,
  "relatedAlarmEventId": "fe-alarm-1",
  "initialEventId": "fe-alarm-1"
}
```

报警推送不经过诊断计算。固定采集正在读 PLC 时，新的报警仍由采集循环在该拍结束后发出，不会为了诊断把固定采集取消掉。

## 5. 错误码清单

| 错误码 | 何时出现 |
| --- | --- |
| HTTP 401 | JWT 缺失或无效 |
| HTTP 403 / 业务码 403 | 没有对应权限码 |
| `DEVICE_SCOPE_DENIED` | `deviceCode` 不在用户设备范围内，或范围表不可用、没有范围记录。越权时 HTTP 403 |
| `DEVICE_REQUIRED` | 没有 `deviceCode` |
| `POINTS_REQUIRED` | 没有点 |
| `NAIVE_TIMESTAMP` | `alarmTime` 是没有偏移或 `Z` 的时间字符串 |
| `ALARM_TIME_INVALID` | `alarmTime` 无法解析 |
| `ADDRESS_MALFORMED` | 地址为空或无法识别 |
| `ADDRESS_NOT_ALLOWED` | 不在只读白名单 |
| `ADDRESS_WRITE_FORBIDDEN` | 地址含 `:=`、`WRITE` 或 `OUTPUT_FORCE` |
| `HISTORY_MISSING` | 该 `pointId` 在报警窗口内没有质量为 good 的历史样本 |
| `STALE_OR_BAD_QUALITY` | 样本质量不是 good，不能当作有效历史或实时值 |
| `TIMER_DONE_UNAVAILABLE` | 定时器完成位没有直接的布尔量。原始时间整数不会被转换成布尔 |
| `LIVE_NOT_RETURNED` | 实时读没有返回这个地址 |
| `LIVE_READ_FAILED` | 实时读失败 |
| `CONTROL_TIMEOUT` | Collector 或 Backend 等待超时 |
| `COMMAND_EXPIRED` | 命令在执行前已过 `expires_at` |
| `NOT_IMPLEMENTED` | PR2 临时监控路由。HTTP 501 |
| `VALIDATION_ERROR` | 其他请求体错误 |

## 6. 测试命令与结果

开发环境，模拟驱动和内存中的 Redis / TDengine 替身。没有连接真实 PLC，也没有改生产配置。

```bash
PYTHONPATH=backend:. python3 -m pytest \
  backend/app/tests/test_diagnosis_pr1.py \
  backend/app/tests/test_yangshan_112.py \
  collector/tests/test_diagnosis_pr1.py \
  cli/tests/test_plc_batch_get.py \
  -q --tb=short -p no:cacheprovider
```

本次本地结果：36 passed。覆盖：

- 洋山 112 号 `FLT_0833` 单报 8 点，以及与 `FLT_0832` 同报 12 点
- 6 / 14 / 89 点的连续与分散地址合并
- 0 个、1 个、多个固定任务设备上的调度唤醒，唤醒不取消正在进行的 PLC 读
- Redis 控制通道的重复 `request_id`、过期丢弃、采集超时后的下一条命令
- 故障位基线为 1 时不误报，恢复关联原报警，去重和断线补拉
- 10 帧 Redis 窗口不按 10 秒计算，盖不住时查 TDengine
- 历史缺失与实时读成功同时出现

CLI：

```bash
data-watch plc batch-get \
  --device YS112 \
  --address I0.0 \
  --event-id FLT_0833-20260115T080000Z \
  --alarm-time 2026-01-15T08:00:00Z \
  --history-before-ms 5000 \
  --history-after-ms 2000
```

命令走 Backend HTTP，输出 JSON，不打开本机 PLC 连接。

仍待真机验收，不能把模拟结果当成现场指标：

- 接口接受 `<100ms`
- 首帧有效读 `<500ms`
- P95 `<1s`
- 真 PLC 上定时器完成位是否有独立布尔地址
- 洋山 112 号现场地址表与本样例地址是否一致

`main` 上的 `cli` / `cli-windows` 仍会失败：`cli/schema.py` 读取 Typer 参数的 `.type`，当前 Typer 的 `TyperOption` 没有这个属性。这与本次诊断契约无关，`main` 的同名检查已经是这个错误。

## 7. 待确认项

请桥吊诊断插件和 Fox Agent 在联调前确认：

1. 洋山 112 号 `FLT_0833` / `FLT_0832` 的现场地址、符号和 `pointId` 是否就是第 3 节的样例，还是只借用这个结构。
2. 定时器完成位在 S7 上如果只有 S5TIME，诊断侧是否接受 `TIMER_DONE_UNAVAILABLE`，还是会提供单独的完成位地址。
3. 设备范围除了 `all` / `*` 和 `device` / `device_code`，是否还要按设备类型或分组限制。
4. WebSocket 是否继续复用 `/api/device-monitor/ws/realtime-push` 的 `diagnosis.alarm`，还是要单独的诊断订阅参数。
5. `alarmTime` 的数字毫秒别名是否在联调窗口后删除，只留带时区的 ISO 8601。
6. PR2 临时监控的 `trigger`、前后波形窗口和配额，以哪一方的字段表为准。
7. 真机延迟指标由哪一次现场验收填写。模拟测试不代替该项。
