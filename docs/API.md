# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 停查月报动作

| 动作 | 关键入参 | 说明 |
| --- | --- | --- |
| `flag-evidence` | `incident`、`record`、`month`（可选，`YYYY-MM`，缺省当前月） | 记录停查开始；已冻结月份返回 409 `month_closed` |
| `clear-evidence` | `incident`、`cause`、`month`（可选） | 记录解封；早于停查月返回 422 `month_out_of_order`；原停查月已冻结时在解封月生成补差 |
| `suspension-monthly-report` | `month` | 月报：起停、解封、月底仍停查宗数，报障员/复通员两份对账视图及补差明细 |
| `close-suspension-month` | `month` | 冻结该月口径，重复调用幂等返回同一条记录 |

月报口径：一宗读数从停查到解封算一次，续封跨月只算一次并归入停查开始月。
报障员按停查月对账，复通员按解封月对账。已冻结月份的计数与
`frozen_incident_sequence` 不随后到事件改变；晚到解封只在其后开放月的
`late_corrections` 中补差。读动作不写回执，重试不新增月报或宗案。
