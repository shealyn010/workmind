# WorkMind MCP 服务器

把 WorkMind 的工单接口（`finance-transaction` 的 `/api/work-order`）包装成一个 stdio MCP 服务器，
让 Wise 等 MCP 客户端可以直接查工单、看统计、改状态、建工单。状态机、参数校验和利润计算仍以 Java 后端为准，
这里只转发请求并精简结果。

## 工具

| 工具 | 读/写 | Wise 模式 | 作用 |
|---|---|---|---|
| `work_orders_list(status?, service_type?, page=1, size=20)` | 读 | read | 按状态、服务类型分页列出工单，按工单时间倒序；`size` ≤ 50，`page` ≤ 1000 |
| `work_order_stats(kind, start?, end?, limit=20)` | 读 | read | `by_type` 按服务类型 / `monthly` 按月（物化视图）/ `profit_by_location` 按地点（实时聚合，约 10 秒） |
| `inventory_list()` | 读 | read | 配件/优惠券库存，对比 MySQL 与 Redis 秒杀库存 |
| `system_status_get()` | 读 | read | JVM 内存线程、AI 限流熔断器状态、当前用户工单总量 |
| `knowledge_topics_list()` | 读 | read | 维修知识库（RAG）条目 |
| `project_docs_list()` / `project_doc_get(name, section?)` | 读 | read | 读仓库 `docs/*.md`（高并发压测、架构、事务一致性、需求） |
| `work_order_set_status(order_id, status)` | 写 | ask | 改工单状态；非法流转由后端状态机拒绝，错误原样返回 |
| `work_order_create(customer, total_revenue, ...)` | 写 | ask | 新建工单，初始 `pending`，成本/利润由后端计算；`order_time` 默认现在 |
| `work_order_ai_tag(order_id)` | 写 | ask | 按利润率打标签写回 `ai_category`（规则计算，不消耗 token） |
| `ai_ask(question, context?)` | 可能写 | ask | AI 路由问答：知识类查知识库，数据类由大模型写 SQL 查库再解读（**消耗 token**） |
| `ai_chat(message)` | 读 | ask | 助手“小福”基于工单汇总回答（只读数据库，**消耗 token**） |

- 服务类型：`安装` `维修` `巡检` `保养` `定制`
- 状态：`pending → assigned → accepted → arrived → in_progress → completed → confirmed → settled → closed`，
  另有 `in_progress ⇄ parts_needed`、`assigned → pending`、`accepted → assigned`、`closed → completed`（关单 7 天内）
- 返回紧凑 JSON；出错时返回人能看懂的错误，例如 `工单 xxx 不存在`、`状态流转不合法: [assigned] → [settled]，允许: [accepted, pending]`

### AI 是可选的

- 后端不需要 DeepSeek key 也能启动（`fininsight.ai.api-key` 默认空），工单、统计、库存等非 AI 工具照常可用。
- 没有 key 时，`ai_ask` 返回“WorkMind 的 AI 功能没配置 key（或 key 无效）”，`ai_chat` 返回“对话失败…最常见的是没配置 key”
  （后端把原因吞掉了，所以只能这样提示）。
- 设 `WORKMIND_AI=off` 时这两个工具不注册，助手根本看不到。`work_order_ai_tag` 是规则计算、不调用大模型，始终可用。
- `ai_ask` 标为“可能写”：后端把大模型生成的 SQL 用应用的数据库账号直接执行，只在提示词里要求 SELECT 和 `user_id` 过滤，
  代码里没有强制只读（MySQL 驱动会拒绝以 INSERT/UPDATE/DELETE 等开头的语句，但这不是严格保证）。

### 数据规模（210 万条工单）

- `monthly` 走物化视图 `work_order_report`（预计算，毫秒级），但它是一次性快照：之后新建或改动的工单不会反映进去，
  返回里的 `source` 会说明；用户没有快照数据时后端自动退回实时聚合（这时多一列 `loss_orders`）。
- `by_type` 是实时聚合（覆盖索引），`by_type`/`monthly` 结果都在后端 Redis 缓存 30 分钟。
- `profit_by_location` 没有物化视图，每次实时扫描；2026 年每月约 41 万单，区间落在 2026 年时约 10 秒，超过 3 秒会在
  `note` 里提示。
- 列表的 `total` 来自后端 60 秒的 COUNT 缓存；offset 分页越深越慢，所以 `page` 限制在 1000 以内。
- 不提供压测/造数接口（`/api/bench/generate`、`/api/inventory/stress-test`、`/refund-stress`、`/api/inventory/load`）：
  它们会写库或重置 Redis 库存，其中两个还是 GET。

## 配置（环境变量）

| 变量 | 默认值 | 说明 |
|---|---|---|
| `WORKMIND_URL` | `http://localhost:8082` | 后端地址（直连 finance-transaction，不经网关；8082 不需要鉴权头） |
| `WORKMIND_USER_ID` | `5` | 以哪个用户查询和建单。库里现有工单全部属于 `admin`（id 5）；`work_order.user_id` 有外键，必须是已存在的用户 |
| `WORKMIND_TIMEOUT` | `60` | 普通请求超时（秒） |
| `WORKMIND_AI` | `on` | `off` 时不提供 `ai_ask`、`ai_chat` |
| `WORKMIND_AI_TIMEOUT` | `90` | AI 请求超时（秒），一次问答后端最多调 4 次大模型 |
| `WORKMIND_DOCS_DIR` | `../docs` | 项目文档目录 |

## 安装与运行（虚拟机上）

```bash
cd ~/projects/finance-java/mcp-server
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q tests      # 用假后端（httpx.MockTransport）测试，不需要数据库
.venv/bin/python workmind_mcp.py         # stdio 服务器，一般由 MCP 客户端启动，不用手动运行
```

使用前要先启动 MySQL、Redis、RabbitMQ（可选：没有时后端日志报错，但工单接口可用）和后端（8082），见 `~/start-finance.sh`。

## 在 Wise 里添加

Wise 在 Windows 上，用 ssh 把虚拟机上的服务器当作本地命令启动。「连接 → 你的系统（MCP）」里填写：

- 名称：`workmind`
- 命令：`C:\Windows\System32\OpenSSH\ssh.exe`
- 参数（每行一个）：
  ```
  -o
  BatchMode=yes
  -i
  C:\Users\Shealyn\.ssh\id_ed25519_debianvm
  shealyn@192.168.245.129
  /home/shealyn/projects/finance-java/mcp-server/.venv/bin/python
  /home/shealyn/projects/finance-java/mcp-server/workmind_mcp.py
  ```
- 环境变量：`PROGRAMDATA=C:\ProgramData`（**必须**：MCP SDK 默认只传少数几个环境变量，缺了 `PROGRAMDATA`
  时 Windows 自带的 OpenSSH 会直接以 255 退出且不输出任何信息）
- 说明：`WorkMind 工单系统（虚拟机上）`

添加后把上表中模式为 read 的工具设为「只读：直接运行」；写入工具和两个 AI 工具（消耗 token）保持「需要你批准」。

要换用户或后端地址，把变量写在远端命令前面，例如在 `.venv/bin/python` 那一行之前加一行 `env`，再加一行
`WORKMIND_USER_ID=2`（ssh 会把这些参数拼成远端命令）。
