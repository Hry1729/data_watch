# 中心后端 backend 设计文档
<!-- xiaohu-illustration:backend-readme-01-gatehouse -->
![小狐配图：中心后端门房](../../images/xiaohu-backend-readme-01-gatehouse.png)

> backend 是平台的中心数据服务：统一对接 MySQL / TDengine / Redis 三类数据源，向 Web 前端与桌面端提供 REST 接口与两条 WebSocket 实时通道，并承担鉴权、权限、系统日志、设备与点位管理等职责。本文覆盖其框架与分层、鉴权权限、实时与历史两条数据通路、对外契约、配置与扩展方式。
>
> 全局视图见《01-总体设计/系统架构总览》；接口与数据结构契约见《03-数据与契约》。

---

## 1. 概述

backend 是一个基于 **TurboAPI** 的 ASGI 服务（自定义增强层 `EnhancedASGITurboAPI`）。它是系统中扇入最高的核心模块，对外职责：

- **供数**：实时态（Redis）、历史时序（TDengine）、配置与权限（MySQL）三源统一服务；
- **实时**：两条 WebSocket 通道——设备实时监控（diff 推送）与历史数据快照（Perspective）；
- **安全**：自实现 JWT 鉴权 + RBAC 权限校验；
- **管理**：设备/点位目录、用户/角色/菜单、系统日志、仪表盘、模块监控。

入口：`backend/app/main.py` 的 `create_app()`。

---

## 2. 设计目标与范围

| 目标 | 实现要点 |
|------|----------|
| 三数据源统一服务 | MySQL（SQLAlchemy async）/ TDengine（WebSocket）/ Redis（async）分层封装 |
| 实时低延迟监控 | WebSocket 按设备分组订阅，Redis `rt:change` 事件驱动 diff 推送，1s 轮询兜底 |
| 大体量历史查询可控 | 降采样聚合 + 分页 + 查询配额（点数/范围/记录数）保护 |
| 安全可控 | JWT(HS256) + PBKDF2 口令哈希 + RBAC 权限码 |
| 可观测 | 系统日志落库、速率采样、模块运行指标 |

**不在本模块范围**：数据采集与入库（collector/writer）、边缘进程管控（agent）。

---

## 3. 核心概念与术语

| 术语 | 含义 |
|------|------|
| **TurboAPI / EnhancedASGITurboAPI** | Web 框架；后者是项目自定义的 ASGI 增强层，统一处理 HTTP/WebSocket/lifespan/CORS/异常 |
| **三数据源** | MySQL（配置/用户/权限/日志）、TDengine（历史时序）、Redis（实时态） |
| **实时监控通道** | `ws_push`：按 (device_code, group_code) 订阅，`rt:change` 唤醒后读取 Redis latest 做 diff 推送 |
| **历史快照通道** | Perspective：会话化管理，历史查询结果以 snapshot 经 WS 推送 |
| **RBAC** | 用户→角色→权限码；接口按所需权限码校验交集 |
| **降采样 interval** | 历史图表按时间桶聚合（avg/last 等），支持 auto 自适应 |
| **HistoryService 多层回退** | 当前 writer schema（device_data.<device_code> + 列）优先，legacy 子表/超级表回退 |

---

## 4. 架构与目录结构

```
backend/app/
├── main.py              # 应用装配、生命周期、ASGI 增强层、CORS、异常、WS 注册
├── api/
│   ├── router.py        # 聚合 11 个 HTTP 路由模块
│   ├── permissions.py   # RBAC 权限校验
│   └── routes/          # auth/system/system_manage/catalog/dashboard/
│                        #   history/log/monitor/module_monitor/perspective
├── services/            # 业务逻辑：auth/auth_bootstrap/perspective/history/
│                        #   dashboard/catalog/catalog_reconcile/monitor/module_monitor/
│                        #   system_manage/log/tdengine_log/health/ws_push/rate_sampler/task_manager
├── core/                # security/config/logging/log_writer/log_scheduler/
│                        #   audit/responses/exceptions/time_utils/status_thresholds
├── db/                  # mysql / redis / tdengine 连接封装
├── models/              # auth / log / base ORM 模型
└── schemas/             # auth 请求/响应模型
```

分层与数据源：

```mermaid
flowchart TD
    CLIENT[Web 前端 / 桌面端] -->|REST + WS| APP[EnhancedASGITurboAPI]
    APP --> ROUTES[api/routes 路由层]
    ROUTES --> PERM[permissions RBAC]
    ROUTES --> SVC[services 业务层]
    SVC --> MYSQL[(MySQL<br/>配置/用户/权限/日志)]
    SVC --> TD[(TDengine<br/>历史时序)]
    SVC --> RDS[(Redis<br/>实时态)]
    APP -.WS ws_push.-> RDS
    APP -.WS perspective.-> SVC
```

---

## 5. 关键组件

### 5.1 应用装配与生命周期

`backend/app/main.py`。`create_app()` 构建 `EnhancedASGITurboAPI`，挂 CORS 中间件、注册异常处理器、挂载聚合路由、注册两个 WebSocket 端点（ws_push、perspective）。

- **EnhancedASGITurboAPI**（`main.py` 中同名类）：自定义 ASGI `__call__`，分发 lifespan / WebSocket / HTTP；自己实现 CORS 预检、路由匹配、参数绑定（路径/查询/头/体）、依赖解析、异常分发、响应编码。
- **lifespan**（`main.py` 中 `lifespan`）：启动时配置日志、（可选）bootstrap 鉴权 schema、启动日志调度器与速率采样器、启动配置自动校准任务 `start_catalog_reconcile()`，并对不安全的 `AUTH_SECRET_KEY` 告警；关闭时按序释放 Redis、采样器、日志调度、校准任务、TDengine、MySQL。

### 5.2 路由层

`backend/app/api/router.py` 聚合 11 个 HTTP 路由模块：`auth`、`system`、`cli_releases`、`catalog`、`dashboard`、`distributed_nodes`、`log`、`monitor`、`module_monitor`、`history`、`system_manage`。两个 WebSocket 端点（ws_push、Perspective）在 `create_app` 单独注册，不经 HTTP 路由表。

### 5.3 鉴权与权限

- **口令与令牌**（`backend/app/core/security.py`）：口令用 `pbkdf2_sha256`（600000 次迭代）哈希；令牌为自实现 JWT（HS256），签发时带 `Bearer ` 前缀，校验签名与过期。
- **有界密码 worker**（`backend/app/core/password_worker.py`）：哈希与校验不在事件循环里直接执行，登录、新建用户、重置密码与启动账号初始化（`_seed_users`）都经 `run_password_op` 投递到固定线程数 + 排队上限的线程池；满载抛 `PasswordWorkerBusy`，接口返回 503「认证服务繁忙，请稍后重试」且不写库。`backend/app/tests/test_system_manage_password_worker.py` 用 AST 扫描保证 `async def` 中没有直接调用 `hash_password` / `verify_password`。
- **权限校验**（`backend/app/api/permissions.py`）：`require_permissions` 经 `AuthService` 解析 principal 并取用户权限码集合，与接口所需权限码求交集，无交集抛 403（RBAC）。
- **安全自检**：`AUTH_SECRET_KEY` 命中不安全默认/占位值时启动告警（开发态不阻断，生产须配强随机值）。

### 5.4 三数据源

`backend/app/db/`：

- **MySQL**（`db/mysql.py`）：SQLAlchemy async session 工厂，承载配置、设备/点位目录、用户/角色/权限、系统日志。
- **TDengine**（`db/tdengine.py`）：`TDengineClient`，承载历史时序查询。
- **Redis**（`db/redis.py`）：async 客户端，读 collector 写入的实时态。

### 5.5 实时监控通道（ws_push）

`backend/app/services/ws_push.py`。`WsPushManager` 按 `(device_code, group_code)` 维护订阅：

- 全局只创建一个 Redis Pub/Sub 监听，订阅 `rt:change`；消息只唤醒匹配的 `(device_code, group_code)` 推送循环；
- 推送循环读取 `rt:latest:{device}:{group}` 计算 diff，并保留每 1 秒一次的兜底读取；
- 首次发 `snapshot`，之后只发**变化点的 diff**；
- 设备无数据时只在"在线→离线"跳变推一次 `offline`（去重防刷屏）；
- 附带 TDengine 健康标志（30s TTL 缓存）。

### 5.6 历史快照通道（Perspective）

`backend/app/services/perspective.py`。`PerspectiveSessionManager` 管理历史数据会话：

- 会话按 owner（身份 hash）+ session_id 组织，绑定 WebSocket 传输；
- **会话保护**：每 owner / 全局会话数上限、空闲 TTL、断连重存 TTL、查询点数/时间范围/记录数上限；
- 历史查询结果存为 snapshot 并 `publish_snapshot` 推送给该会话的连接；
- Perspective runtime（perspective-python）为可选依赖，`runtime_available()` 探测。

### 5.7 历史查询（HistoryService）

`backend/app/services/history.py`。基于 TDengine 的历史数据服务：

- `query_history`：多点位时间对齐的原始表；
- `get_chart_data`：按 interval 降采样聚合（avg/max/min/last…，bool 强制 last），支持 auto 自适应间隔；
- `get_raw_data`：游标分页原始数据；
- `get_raw_matrix_data`：按 100ms/500ms/1s 对齐的分桶矩阵（范围 ≤24h）；
- `export_history_csv` / `create_export_task`：同步导出与异步分块导出任务。
- **schema 多层回退**：优先当前 writer schema（`device_data.<device_code>` 的 `td_column_name` 列），失败回退 legacy 的按点子表与超级表，兼容历史数据。

### 5.8 其他服务

| 服务 | 职责 |
|------|------|
| `auth_bootstrap` | 启动时初始化鉴权 schema 与菜单/权限种子 |
| `rate_sampler` | 采集/入库速率与趋势的内存滚动采样 |
| `module_monitor` | collector/writer 等模块运行指标（供桌面端 `module-monitor` 接口） |
| `log` / `tdengine_log` / `core.log_scheduler` | 系统日志查询、写入与定时清理 |
| `dashboard` / `catalog` / `system_manage` | 仪表盘聚合、设备点位目录、用户角色菜单管理 |
| `point_resync` | 直接改库后按 `device_variable` 校准一台设备的 `point_storage_mapping`、列名与测点组计数，并递增配置版本（`/point/resync`，见《API 契约》） |
| `device_activity` | 设备采集活动时间：按设备编码缓存 Redis 最新采集 key 的索引并在并发调用间共享，key 超过 5 万时回退到原过滤扫描而不返回残缺索引；类型活动只查询调用方已解析的子表 |
| `task_manager` | 异步导出任务的状态管理 |
| `catalog_reconcile` | 后台配置校准任务：每 10s 扫描设备配置摘要（`device_config_digest`），对直接 SQL 新增/修改的设备自动补齐派生存储配置并递增 `config_version`；MySQL `GET_LOCK` 多实例互斥，每轮最多校准 20 台，单设备失败日志 60s 限速 |

### 5.9 配置自动校准（直接改库后的派生配置补齐）

`backend/app/services/catalog_reconcile.py` + `backend/app/services/point_resync.py`。

- **触发**：backend 启动 5s 后开始，此后每 10s 一轮。逐设备计算配置内容摘要（设备类型/启用、点位地址/类型/周期/存储/组/列名/启用/删除、分组容量、永久映射），与 `device_config_digest` 中上次校准后的摘要不同才进入校准；摘要不含 `update_time`、在线状态、计数器和 `next_column_index`，避免自增死循环。
- **校准内容**（auto 模式，只补缺失）：为有效点位补测点组与合法列名、补齐 `point_storage_mapping`、按实际行重算分组计数与 `next_column_index`；有任何变更就递增受影响分组的 `config_version` 与 `device.variable_config_version`。不改共享 `device_type.type_code`、不裁剪列名、不删除/覆盖已有永久映射，冲突只报告。不写 `device_assignment`，未分配节点的新设备仍显示待分配。
- **并发**：每个设备在事务内 `SELECT ... FOR UPDATE` 锁设备行后复查摘要；写回的是校准前摘要，校准期间 App 的新提交会在下一轮再校准一次。多实例通过 MySQL 命名锁（`datawatch:catalog_reconcile:<database>`）保证同一时刻只有一个扫描器。
- **联动**：校准有实际写入时发布 `ingest:control:invalidate`（`assignments`、`mappings` 两个 scope）失效 Ingest 控制缓存；collector 由 `config_version` 变化在约 10s 内热加载并产出新流；writer 收到更高 `config_version` 时重载永久映射，新 `(device_type, group_code)` scope 由 60s 周期发现接入。
- **手动校准**：`GET /api/device-monitor/point/resync?deviceCode=X`（只检查不改库）与 `POST /api/device-monitor/point/resync`（`{"deviceCode": "X"}`，manual 模式：额外去空格、清理孤儿映射，并在有变更时失效 Ingest 控制缓存），均需 `device_monitor:point:update`；CLI 对应 `data-watch points resync --device X [--check]`。
- 直接 SQL 链路验收见[2026-11-09 直接 SQL 自动补齐验收](../../06-验证记录/2026-11/2026-11-09-直接SQL自动补齐验收.md)。

---

## 6. 主要流程
<!-- xiaohu-illustration:backend-readme-02-funnel -->
![小狐配图：三数据源漏斗](../../images/xiaohu-backend-readme-02-funnel.png)

### 6.1 实时监控订阅推送

```mermaid
sequenceDiagram
    participant FE as 前端
    participant WS as ws_push
    participant RDS as Redis
    FE->>WS: connect（URL 不含 token）
    FE->>WS: auth {token}
    WS->>WS: 校验 realtime:view
    FE->>WS: subscribe(device, group)
    WS->>WS: 校验 realtime:subscribe + device/group
    WS->>RDS: HGETALL rt:latest:device:group
    WS-->>FE: snapshot
    loop 每 0.1s
        WS->>RDS: 读 latest
        WS->>WS: 与上次快照 diff
        alt 有变化
            WS-->>FE: diff（仅变化点）
        else 无数据且跳变离线
            WS-->>FE: offline（一次）
        end
    end
```

### 6.2 历史查询 + 快照推送

```mermaid
sequenceDiagram
    participant FE as 前端
    participant H as HistoryService
    participant MY as MySQL
    participant TD as TDengine
    participant P as PerspectiveManager
    FE->>H: query_history(device, varSeqs, 时间段)
    H->>MY: 取设备/点位元数据
    H->>TD: 按点查询（当前schema→legacy回退）
    H->>H: 时间对齐 + 配额校验
    opt 带 perspective_session_id
        H->>P: store_snapshot + publish
        P-->>FE: snapshot (WS)
    end
    H-->>FE: 对齐表 (REST)
```

---

## 7. 对外接口与契约

| 类别 | 接口 |
|------|------|
| 鉴权 | `/api/auth/login`、`/logout`、`/api/user/password/change` |
| 用户/角色/菜单 | `/api/user/list`、`/api/role/list`、`/api/v3/system/menus`（system_manage） |
| 设备/点位目录 | `/api/device-monitor/device/list`、`/device/summary`、`/point/list`、`/point/latest`、`/point/next-seq`、`/point/resync`、`/import`（catalog） |
| 仪表盘 | `/api/device-monitor/dashboard/*` |
| 历史 | `/api/device-monitor/history/*`、`/export` |
| 日志 | `/api/device-monitor/log/*` |
| 模块监控 | `/api/device-monitor/module-monitor/{collector\|writer\|rates}`（桌面端消费） |
| 实时 WS | ws_push 端点（设备实时 diff） |
| 历史 WS | perspective 端点（历史快照） |

响应统一经 `core/responses.py` 包装；异常经 `core/exceptions.py` 的 `ApiError` 与注册的处理器转标准错误体。完整字段见《03-数据与契约/契约/API契约》《WebSocket协议》。

设备列表可先返回当前页，统计摘要另取；点位目录在 MySQL 侧计数与分页，当前页实时值由 Redis 批量接口单独读取。关键页面请求的 `x-request-id` 与 `server-timing` 响应头、MySQL/Redis/TDengine 分段耗时写入后端请求日志。趋势请求设总超时，并区分数据服务失败与真实零值。

---

## 8. 配置说明

配置来自 `backend/.env`（经 `app/core/config.py` 的 `get_settings()` 读取）：

- HTTP 监听与契约：`BACKEND_HOST`、`BACKEND_PORT`、`BACKEND_API_PREFIX`、`BACKEND_MAX_BODY_BYTES`（默认 4 MiB；也兼容 `DATAWATCH_MAX_HTTP_BODY_BYTES`）。
- 数据源：`MYSQL_*`、`TDENGINE_*`、`REDIS_*`、`WRITER_REDIS_GROUP_NAME`；生产环境应配置 Redis 密码，跨主机 TDengine 按需启用 `TDENGINE_USE_SSL`。
- 鉴权：`AUTH_SECRET_KEY`（生产必配强随机值）、访问/刷新令牌有效期和 `AUTH_AUTO_BOOTSTRAP`；首装 Super 密码策略见《04-运维部署》。
- CORS：`BACKEND_CORS_ORIGINS`；只列出实际 Web/App 来源，不要使用任意来源。
- Perspective 保护：`PERSPECTIVE_*` 会话数、TTL、查询点数、时间范围、记录数和超时等上限。
- 实时与导出：`REALTIME_WS_MAX_SUBSCRIPTIONS_PER_CONNECTION`（默认 20）、`EXPORT_MAX_*` 任务/记录上限。
- Agent 与 CLI：`DATAWATCH_AGENT_BASE_URL`、`DATAWATCH_AGENT_SERVICE_TOKEN`，以及 `CLI_API_VERSION`、`CLI_MIN_VERSION`、`CLI_MAX_VERSION`、`CLI_RELEASE_DIR`。
- 运行：`BACKEND_APP_NAME`、`BACKEND_APP_VERSION`、`BACKEND_ENV`、`BACKEND_LOG_LEVEL`。

运行时为 free-threaded Python 3.14t，`PYTHONPATH` 含 `.py314t-site`，经 uvicorn 启动。详见《04-运维部署》。

---

## 9. 设计决策与权衡

| 决策 | 理由 / 权衡 |
|------|-------------|
| TurboAPI + 自定义 ASGI 增强层 | 贴合性能与定制需求；代价是偏离标准生态，维护成本higher |
| 三数据源按特征分工 | 实时读 Redis、历史读 TDengine、配置读 MySQL，各取所长 |
| 两条独立 WS 通道 | 实时 diff 与历史快照诉求不同，分离更清晰 |
| 自实现 JWT/PBKDF2 | 无重依赖、可控；需自行保证算法与密钥安全 |
| 历史降采样 + 查询配额 | 大范围查询可控，防止超大结果拖垮服务 |
| 历史 schema 多层回退 | 兼容 writer schema 演进与历史遗留数据 |

---

## 10. 已知问题与技术债

> 仅记录，供技术债清理阶段评估。

- **自定义 ASGI 增强层**：`EnhancedASGITurboAPI` 自行实现路由/参数绑定/CORS/异常，逻辑集中且与框架耦合深，是维护与升级的重点。
- **历史查询多层回退复杂**：当前 + 多个 legacy 命名/表结构分支并存，SQL 以字符串拼接（已做标识符 sanitize/quote），可读性与维护成本偏高。
- **ws_push 每订阅独立轮询**：每个 (device, group) 0.1s 轮询 Redis，订阅量大时轮询循环数线性增长。
- **Perspective runtime 可选**：perspective-python 未安装时仅会话管理可用，运行能力降级。
- **AUTH_SECRET_KEY 弱值仅告警**：开发态不阻断启动，依赖运维在生产正确配置。

---

## 11. 扩展方式

- **新增 REST 接口**：在 `api/routes/` 下新增/扩展路由模块，业务写入对应 `services/`，在 `api/router.py` 注册；需鉴权的接口用 `permissions.require_permissions` 声明所需权限码。
- **新增数据源访问**：在 `db/` 下封装连接，经 services 调用，避免路由层直连。
- **扩展历史查询能力**：在 `HistoryService` 增加聚合/分页方法，复用 `_fetch_*` 与时间/标识符工具。
- **新增 WebSocket 通道**：实现处理器并在 `create_app` 注册（参考 `register_ws_push_websocket`）。

---

## 相关文档

- 《01-总体设计/系统架构总览》
- 《02-模块设计/backend-服务分层与实时历史通道》（ASGI 分层、三数据源、RBAC、WS、HistoryService）
- [分布式节点控制面实现说明](分布式节点控制面实现说明.md)（节点注册、设备分配与控制缓存失效）
- 《02-模块设计/采集-collector》《入库-writer》（数据生产侧）
- 《02-模块设计/Web前端-frontend》《桌面端-app》（消费侧）
- 《03-数据与契约/契约/API契约》《WebSocket协议》《数据库设计》
