# 租约调度网关

接收执行请求，按任务类型分配带过期时间的租约并核对抗体回执与超时回收。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 接收端点 | `endpoint` | 接收端点 | 端点地址、协议类型、认证方式 |
| 租约分配 | `lease` | 租约 | 租约编号、任务类型、分配时间 |
| 回执核验 | `callback` | 回执 | 回执编号、关联租约、回执状态 |
| 超时回收 | `timeout` | 超时回收 | 租约编号、超时时长、回收时间 |
| 队列管理 | `queue` | 队列 | 队列名称、最大长度、当前积压 |
| 重试策略 | `retry` | 重试策略 | 策略名称、最大次数、退避间隔 |
| 流量控制 | `throttle` | 流量控制 | 控制名称、窗口时长、请求上限 |
| 执行器状态 | `worker` | 执行器 | 执行器编号、运行状态、当前任务 |
| 路由规则 | `routing` | 路由规则 | 规则名称、匹配条件、目标队列 |
| 审计日志 | `audit` | 审计日志 | 事件时间、事件类型、租约编号 |
| 黑名单 | `blacklist` | 黑名单 | 来源标识、封禁原因、封禁时间 |
| 配额配置 | `quota` | 配额 | 配额名称、周期类型、最大调用 |
| 定时任务 | `schedule` | 定时任务 | 任务名称、cron表达式、上次执行 |
| 依赖检查 | `dependency` | 依赖检查 | 检查名称、前置任务、超时阈值 |
| 优雅停服 | `drain` | 优雅停服 | 停服时间、排空窗口、未完成任务 |
| 告警规则 | `alert` | 告警规则 | 规则名称、监控指标、告警阈值 |
| 检查点 | `checkpoint` | 检查点 | 检查点名称、快照时间、恢复位置 |
| 死信队列 | `deadletter` | 死信 | 死信编号、原始队列、失败原因 |
| 熔断规则 | `circuit` | 熔断规则 | 规则名称、关联端点、失败阈值、半开探测、恢复窗口 |
| 命名空间 | `namespace` | 命名空间 | 空间名称、隔离级别、资源限制 |

## 熔断半开探测许可

熔断规则在通用登记/确认骨架之外实现完整状态机，运行时状态随记录持久化，
网关重启后同轮许可与熔断待办仍然有效：

- **闭合 → 隔离**：`登记失败` 累计连续失败次数，超过「失败阈值」即开启隔离，
  普通受理暂停一个「恢复窗口」（如阈值 3、窗口 10 秒）。
- **隔离 → 半开**：恢复窗口到期后惰性进入半开，开启新一轮探测窗口（窗口序号递增）。
- **单许可领取**：`领取探测许可` 在同一轮窗口只发放一份有效许可；
  并发领取的第二位调用方拿到拒绝回执，不能再次触发同轮探测。
- **端点确认核对**：接收端点执行「端点确认」时，半开窗口必须携带匹配的
  半开探测许可编号，伪造编号或旧窗口许可一律不放行。
- **结果回写**：探测结果回写熔断待办；本轮成功才恢复闭合并清零失败计数，
  本轮失败重新隔离并开启下一个恢复窗口。
- **旧窗口结果隔离**：迟到的旧窗口许可结果不能结束新窗口，但留存在探测历史中可追查。
- **租约受理联动**：下一份租约登记按目标端点本轮熔断结论决定受理，
  不同端点（如 E8/E9）的熔断规则互相独立、可单独恢复。

专用流程接口（固定路径优先于动态资源路由注册）：

| 接口 | 说明 |
| --- | --- |
| `POST /api/circuit/rules/{id}/failures` | 登记一次普通调用失败 |
| `POST /api/circuit/rules/{id}/permits` | 半开窗口领取探测许可 |
| `POST /api/circuit/permits/verify` | 接收端点核对探测许可 |
| `POST /api/circuit/rules/{id}/probe-results` | 回写探测结果（成功/失败） |
| `GET /api/circuit/rules/{id}/probe-history` | 探测历史（含旧窗口迟到结果） |
| `POST /api/circuit/admission` | 核对端点当前普通受理资格 |
| `POST /api/circuit/endpoints/{id}/verify` | 端点确认入口核对许可 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。
