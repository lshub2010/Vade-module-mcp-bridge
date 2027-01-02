# mcp-bridge（M5）

把现成的 MCP server（stdio / HTTP）接进 Vade：启动时抓 `tools/list`、改名、定风险、
注册；上游工具变了就全量 `capabilities.update`；**一个上游一个实例**，故障互不影响。
上游 MCP server 不是 Vade 模块，不握手、不注册、不能被路由（D37/D39）。

## 目录

```
mcp_bridge/
├── manifest.json             零工具版本（无上游也能注册；由 --print-manifest 生成）
├── config.example.toml
├── src/mcp_bridge/
│   ├── tools.py              纯逻辑：改名、风险、schema 清理、结果转换（零 SDK import）
│   ├── config.py             TOML、实例选择、凭据名（不含凭据值）
│   ├── upstream.py           stdio / HTTP 的 MCP JSON-RPC 客户端
│   ├── manager.py            发现、变更检测、全量发布、重试、健康度
│   ├── diagnostics.py        可选 C-19 只读上游健康摘要
│   └── server.py             ModuleApp / ToolSpec / 启动接线
├── tests/fake_mcp_server.py  假上游（stdio + HTTP，同一张工具表）
├── tests/                    98 个测试，不需要 core / 外网
├── Dockerfile
└── .github/workflows/        CI（无 SDK 也能跑纯逻辑与传输测试）
```

## 快速开始

```bash
# 在模块仓库根目录执行，先将同一版 Vade 的 0.2.x SDK wheel 放到 ../wheels。
# 此目录只放一个对应版本的 SDK wheel。连接 Core 另需 C-01 的 vade_protocol
# Python 绑定和本机原生库；只用独立模式可省略 [core]。
python -m pip install ../wheels/vade_sdk-0.2.*.whl -e '.[core]'
cp config.example.toml bridge.toml       # 按需改上游；示例有 fake 与 kb 两个
export BRIDGE_CONFIG=$PWD/bridge.toml
export BRIDGE_UPSTREAM=fake              # 拆实例：这个进程只服务 fake
```

```bash
# 直接跑一个上游（五道门之「独立运行」）
PYTHONPATH=src python -m mcp_bridge --standalone s_fake_echo --args '{"text":"hi"}'
# {"ok": true, "result": {"text": "echo: hi", "parts": [], "is_error": false, "truncated": false}}

PYTHONPATH=src python -m mcp_bridge --standalone s_fake_delete_all --args '{}'
# stderr 会先打印：WARNING: tool s_fake_delete_all has risk=high; --standalone runs it
# without an approval gate. Under core the same call requires approval.
```

接 core（**不改 SDK 的 CLI**，拆实例靠环境变量）：

```bash
BRIDGE_UPSTREAM=fake python -m mcp_bridge --core wss://core:8443   # instance_id=mcp-bridge-fake
BRIDGE_UPSTREAM=kb   python -m mcp_bridge --core wss://core:8443   # instance_id=mcp-bridge-kb
BRIDGE_UPSTREAM=all  python -m mcp_bridge --core wss://core:8443   # 兼容模式：mcp-bridge-all
```

`bridge.split_instances = false` 等价于 `BRIDGE_UPSTREAM=all`；两者同时要求「只跑一个
上游」会启动报错，不静默忽略其中一个。

## 配置

```toml
[bridge]
split_instances = true          # 默认拆实例（D39）
instance_prefix = "mcp-bridge"  # instance_id = f"{prefix}-{upstream}"，"_" -> "-"
max_tools = 64                  # C-03 硬上限，不能调大
max_timeout_ms = 600000
poll_interval_s = 300           # tools/list 兜底轮询
retry_interval_s = 30           # 上游失败重试

[[servers]]
name = "kb"                     # ^[a-z][a-z0-9_-]{0,15}$，唯一
transport = "http"              # "stdio" | "http"
url = "https://kb.internal/mcp"
headers_env = { Authorization = "KB_MCP_AUTH" }   # header <- 环境变量名
risk_default = "high"           # 未知工具的风险（默认就是 high）
tool_risk = { recall = "low", remember = "medium", forget = "high" }
# critical = true               # 单实例聚合模式下，它挂 => degraded

[[servers]]
name = "fsmcp"
transport = "stdio"
command = ["uvx", "some-mcp-server", "--stdio"]
# cwd = "/srv/fsmcp"
# env_from = { API_KEY = "FS_MCP_API_KEY" }        # 子进程 env <- 父进程 env 名
```

- 凭据**只从环境变量读**：配置里只有变量名。`manifest.json`、日志、错误消息、
  `repr(config)` 都不含值；HTTP 错误 body 不落日志；跳转（3xx）直接拒绝，
  避免把 `Authorization` 重放到另一个 URL。
- 上游连不上：模块仍注册（零工具），后台每 `retry_interval_s` 重试。
- 上游名转实例 id 后重名（`my_kb` 与 `my-kb` 都得到 `mcp-bridge-my-kb`）→ 启动报错，
  不静默改名。

## 上游健康（可选只读页）

在本模块的 `[bridge]` 中设置 `health_page = true` 后重启，默认关闭。启用后，
有权查看该实例页面的客户端可读取 **上游健康（自报）**。页面只展示上次观测的
健康等级（正常 / 降级 / 离线 / 待确认）与已连接数、总数。不传上游名称、地址、
错误原文、工具信息或凭据。页面无动作，不发起探测，也不改变 Core 的路由或拓扑。

状态来自已有 `BridgeManager.status()`，不是实时订阅。打开页面或重试时，
`ui/state.get` 可能命中 Core 缓存（默认 5 秒）；HTTP 变化还受自身轮询和重试周期限制。
相同摘要复用修订号。若模块重启同时系统时钟回拨，Core 可能继续保留较新修订的旧摘要，
不能据此判断工具一定可用。能力表逼近帧上限时优先保留工具、略去诊断页。
不带运行配置的 `--check` / `--print-manifest` 仍使用零工具、无页面的离线清单。

## 工具命名 / 风险 / 上限

```python
mangle("fake", "delete-all") == "s_fake_delete_all"
```

- 上游名里的 `-` `.` `/` 大小写等都清洗成 `[a-z0-9_]`；总长 ≤64。
- 冲突（清洗后同名、截断后同名）追加 `_2`、`_3`；100 次仍冲突则跳过并 warning。
- 单实例 ≤64 个工具；超出按 `(上游名, 工具名)` 排序截断，warning 写明被丢的尾巴。
- 风险优先级：`tool_risk` 显式声明 > 上游 annotation（只信布尔 `true`）> `risk_default`。
  **上游没声明风险 = high**；`destructiveHint=true` = high；`readOnlyHint=true` = low。
- `idempotent` 上游没声明就是 `false`。

## 调用代理与结果转换

`tools/call` 原名转发；超时取 `min(binding.timeout_ms, server.timeout_ms)`。结果：

```json
{"text": "first\nsecond", "parts": [{"type": "image", "mime": "image/png", "size": 300008}],
 "is_error": false, "truncated": false}
```

- `text` 累加；image/audio/resource/resource_link **只返回元数据**，绝不内联 base64；
  resource 的 text/blob 正文不出现（`size` 是解码后的字节数）。
- 序列化后总大小 ≤ 2 MB；超限截断并 `truncated: true`（UTF-8 边界安全）。
- 上游 JSON-RPC 错误映射到 C-04：`-32601 → NOT_FOUND`、`-32602 → INVALID_ARGUMENT`、
  `-32603 → INTERNAL`、`-32000..-32099 → UNAVAILABLE`；HTTP 401/403/404/429/5xx →
  `AUTH_FAILED`/`PERMISSION_DENIED`/`NOT_FOUND`/`OVERLOADED`/`UNAVAILABLE`。
  未知错误 `INTERNAL`，message 带上游 code，不带堆栈。
- 取消：stdio 发 `notifications/cancelled`；HTTP 的线程无法中止，结果直接作废。

## 动态能力更新（D27）

```
启动 → 并发连所有上游 → tools/list → 合并去重 → add_tool（首轮注册就带工具）
运行中：启动完成后、notifications/tools/list_changed、每 5 分钟轮询
     → 全量 build → app.replace_tools(specs)
     → SDK 发 module/capabilities.update → core 全量校验 → 原子替换 / 拒绝保留旧表
```

- **永远全量提交**，不做增量。
- core 拒绝（`MANIFEST_INVALID`）→ 本地旧表继续服务，`pending_retry=true`，下个 tick 重试。
- 所有上游掉线、或“在线但工具表为空” → **不提交空表**，保留旧表并返回 `UNAVAILABLE`。
- 部分上游掉线（聚合模式）→ 复用该上游上一次成功的工具表，工具不消失；调用它们返回
  `UNAVAILABLE`，恢复后表不变就不产生 `cap_epoch`。
- 表没变不重复提交，避免 `cap_epoch` 空转；日志只记 `cap_epoch`、工具数、`+N/-M`，不记参数。

一次真实的请求/响应（脱敏，来自测试中的 fake transport；真实 core 的 `result` 同形）：

```json
{"jsonrpc":"2.0","id":7,"method":"module/capabilities.update","params":{
  "module_id":"com.example.mcp-bridge","instance_id":"mcp-bridge-fake",
  "version":"1.0.0","protocol":"vade/v1","role":"tool","concurrency":"pooled","priority":0,
  "capabilities":{"tools":[
    {"name":"s_fake_delete_all","description":"Delete every record. Has no annotations and no risk hint.",
     "input_schema":{"type":"object","properties":{},"additionalProperties":false},
     "risk":"high","timeout_ms":30000,"idempotent":false},
    {"name":"s_fake_echo","description":"Echo the given text back.",
     "input_schema":{"type":"object","properties":{"text":{"type":"string"}},"required":["text"],
                     "additionalProperties":false},
     "risk":"high","timeout_ms":30000,"idempotent":false}]},
  "limits":{"max_concurrency":8,"max_payload":65519},"display_name":"MCP 桥接"}}
{"jsonrpc":"2.0","id":7,"result":{"accepted":true,"cap_epoch":3}}
```

> `input_schema` 来自上游原文。SDK 0.1 的 `ToolSpec` 只能从函数签名推导 schema，
> 这里用 `object.__setattr__` 替换 `fn` 与 `input_schema`（README 与 `server.py`
> 都注明）。若按签名重建，enum/嵌套/描述会丢，模型拿到的参数契约就是错的。

## 健康度与审计（D39）

`python -m mcp_bridge --health --health-port 0` 是独立的回环探活模式。
仅报告离线模块清单状态，不加载桥接配置、不启动上游，也不表示真实上游可用。

- 拆实例：按当前上游的连接证据判断，和保留的工具表分开。未探测、预检后主动关闭、
  正常停止为 `unknown`；明确断线或连接不可达为 `offline`，即使仍有旧表。
  孤立的探测超时或活连接上的查询失败为 `degraded`，不冒充断线；
  已确认离线则等待重新连接且探测成功后才回到 `ok`。
- 聚合模式：仍有在线上游时按关键上游判定；全断时沿用原聚合规则。可在
  `upstreams[name].health` 和 `reason` 中分别核对每个上游。
- `bridge.status()` 只返回状态/工具数/错误，不含 URL、凭据、上游 schema。
- 日志：SDK 的 `tool ok` 行带 `module_id`/`instance_id`/`tool`/`duration_ms`；
  bridge 再加 `upstream=<name>`。工具名本身带 `s_<upstream>_` 前缀，可双重归因。

断线重连实测（HTTP 上游先停后起）：

```json
{"level":"warning","instance_id":"mcp-bridge-kb","msg":"upstream unavailable","upstream":"kb","code":"UNAVAILABLE","error":"kb: HTTP transport failed (ConnectionRefusedError)"}
{"level":"warning","instance_id":"mcp-bridge-kb","msg":"all upstreams offline; keeping the old tool table","tools":7,"reason":"poll"}
{"level":"info","instance_id":"mcp-bridge-kb","msg":"upstream connected","transport":"http","upstream":"kb"}
```

## 五道门 / 验证

```bash
python -m pytest tests -q          # 98 passed（本机 Python 3.14；3.12 CI 同）
PYTHONPATH=src python -m mcp_bridge --check        # exit 0（零工具是合法状态）
BRIDGE_UPSTREAM=fake PYTHONPATH=src python -m mcp_bridge --standalone s_fake_echo --args '{"text":"hi"}'
```

- **独立运行**：上面的 standalone 命令（测试 `tests/test_cli.py` 用子进程跑同一命令）。
- **独立测试**：`tests/` 不启 core、不访问外网；stdio 用真子进程，HTTP 用 127.0.0.1。
- **独立部署**：`Dockerfile`（不依赖本地 SDK 源码；SDK 从部署索引安装）；本环境没有
  vade-sdk 的公网索引，未实际 `docker build`。
- **独立失败**：`tests/test_manager.py::test_split_instances_are_isolated`——kb 掉线时
  gh 调用不受影响；测试里一个上游掉线/重连不改变另一个上游的工具表。
- **独立观测**：每行 JSON 带 `module_id` / `instance_id`；调用行带 `tool` /
  `upstream` / `duration_ms`；能力更新行带 `cap_epoch` / `tools`。

凭据 grep（把 `KB_MCP_AUTH` 设为随机值，跑 standalone，再 grep 仓库 + stdout/stderr）：

```bash
grep -R -F "$TOKEN" . /tmp/bridge_grep/stdout.txt /tmp/bridge_grep/stderr.txt \
  --exclude-dir=.git --exclude-dir=__pycache__ | wc -l   # 0
```

假上游工具表（stdio/HTTP 同一张）：

| 工具 | 结果 | 风险/annotation |
|---|---|---|
| `echo` | text | 无 annotation → high（config 可映射 low） |
| `delete-all` | text | 无 annotation → **high** |
| `safe_read` | text | `readOnlyHint=true` → low |
| `picture` | image（~300 KB PNG，base64） | 结果只留 `size` |
| `read_notes` | embedded resource（正文 “TOP-SECRET-RESOURCE-BODY”） | 正文不出现 |
| `slow` | sleep | 超时/取消 |
| `trigger_change` | 增加 `extra` 并发 `notifications/tools/list_changed` | 动态更新 |

## 已知边界

- **HTTP 的 server-initiated SSE 流没有打开**：POST 的 `text/event-stream` 响应会解析，
  但不会额外 `GET` 一条长连接；HTTP 上游的 `tools/list_changed` 依赖 5 分钟轮询。
  stdio 的 `notifications/tools/list_changed` 是实时触发的。
- `structuredContent` 不单独回传（多数上游同时给 text；避免一份结果两倍上下文）。
- 单个上游 `inputSchema` > 16 KB 时降级为宽松 object schema 并 warning（否则整个上游
  的注册都会被一帧 manifest 上限拖死）。
- Docker 镜像假设 `vade-sdk==0.2.*` 可从部署用索引安装；本仓库不带 SDK 源码。
- `BridgeManager.status()` 和 `bridge upstream health changed` 是进程内观测，
  不会伪造 Core 的 `module.status`。现行冻结 C‑05 心跳只有负载与并发量，
  `module/event` 尚未实现。Core 拓扑不能据此自动反映独立的上游断线。
- SDK 通用 `check()` 把「零工具」当错误；本模块在 `BridgeApp.check()` 中只放行这一条
  （core registry 接受零工具，M5 §四明确允许零工具启动），其余校验照旧。

## 安全边界（必须说清）

mcp-bridge 是加密边界的终点：上游 MCP → bridge 这一段是上游自己的传输（stdio 或它自己的
HTTPS，明文在 bridge 进程内可见）；bridge → core 才进 Noise。接知识库不等于
“知识库内容全程加密”。

## 测试

```bash
python -m pytest tests -q
# 98 passed
```

SDK 不在时，`tests/test_server.py` 与 `tests/test_cli.py` 自动 skip；纯逻辑、配置、
stdio/HTTP 传输、manager 的测试全部可跑（与 echo 的门禁一致）。
