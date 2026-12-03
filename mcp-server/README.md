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
| `ai_ask(question, context?)` | 读 | ask | AI 路由问答：知识类查知识库，数据类由大模型写 SQL、经后端安全检查后用专用只读账号查库再解读（**消耗 token**；**需要先配置只读账号**，见下文） |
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
- 后端没配置只读数据库账号时，`ai_ask` 直接返回“AI 查询已停用：还没有配置只读数据库账号，请先运行 scripts/create-ai-readonly-user.sh”，
  不调用大模型、不花 token；账号配了但连不上（密码错、MySQL 没开）时返回“AI 查询的只读数据库账号连接失败…”，不会退回主账号。
- 被后端安全检查拦下的 SQL 不会执行，`ai_ask` 返回“AI 生成的 SQL 未通过安全检查，已拒绝执行：原因（SQL：…）”。

### AI 生成 SQL 的安全措施（后端，`SqlGuard` + `ReadOnlySqlExecutor`）

`ai_ask` 的数据类问题由大模型写 SQL，后端只用专用只读账号执行（**没配置就停用，绝不退回主数据源**），执行前后另有四层：

1. **语句检查**（JSqlParser，解析失败一律拒绝）：只允许一条普通 SELECT（可带非递归 CTE）；拒绝写语句/DDL/多语句、
   `WITH … DELETE/UPDATE`、`SELECT … INTO`（OUTFILE/DUMPFILE/变量）、`FOR UPDATE`/`LOCK IN SHARE MODE`、
   `/*! */` 可执行注释、`SLEEP`/`BENCHMARK`/`LOAD_FILE`/锁函数、变量；只能读 `work_order`，带库名的表、`user` 等其他表都拒绝。
2. **限定当前用户**：在 SQL 最前面加 `WITH work_order AS (SELECT * FROM 库.work_order WHERE user_id = 当前用户)`，
   语句里所有 `work_order` 都落到这个 CTE 上（带库名的引用在第 1 层已拒绝），看不到别人的工单。
3. **数据库只读**：在 `START TRANSACTION READ ONLY` 里执行、最后回滚，MySQL 自己拒绝任何写表（真实 MySQL 测试过：
   一个“看起来是 SELECT、实际会写表”的存储函数调用被 MySQL 以 READ ONLY 拒绝）。
4. **资源上限**：查询超时 10 秒、最多返回 200 行（`fininsight.ai.db.query-timeout-seconds` / `max-rows`）。

**必需：专用只读账号**（不配置时 `ai_ask` 停用，其他工具不受影响）。在虚拟机上运行一次：

```bash
~/projects/finance-java/scripts/create-ai-readonly-user.sh
```

脚本会问 MySQL 管理员密码和新账号 `workmind_ai` 的密码（各不回显，新密码输两次），只授予 `work_order` 的 SELECT
（不含存密码哈希的 `user` 表，也没有 FILE/PROCESS/SUPER 等任何其他权限，最多 5 个连接），把密码写进
`~/.config/workmind/ai-db.env`（权限 600）。之后在启动后端的命令前加一行 `set -a; . ~/.config/workmind/ai-db.env; set +a`
（例如加在 `~/start-finance.sh` 的 `nohup mvn spring-boot:run` 之前），重启后端；日志出现
`[AI-SQL] AI 生成的 SQL 使用专用只读账号 workmind_ai` 即生效。可重复运行（会问是否重置密码，并重新授权）。
不配置时后端照常启动、其他功能照常，日志里有一行 `[AI-SQL] 未配置 WORKMIND_AI_DB_PASSWORD：AI 生成 SQL 的查询…已停用`，
`ai_ask`（以及前端的智能问数）返回上面的“已停用”提示。专用账号是第 5 层：即使前四层都失效，这个账号也写不了、
读不到 `work_order` 以外的表。账号配了但连接失败时只报错，不会改用主账号。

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
