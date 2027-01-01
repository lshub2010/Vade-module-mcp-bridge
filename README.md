# mcp-bridge（M5）

[主项目](https://github.com/lshub2010/Vade) · [配对与部署](https://github.com/lshub2010/Vade/blob/dev_gingshan/docs/DEPLOYMENT.zh-CN.md) · [下载与校验](https://github.com/lshub2010/Vade/releases)

本分支面向 **Vade 0.10.0**。安装同次构建的 `vade-sdk==0.10.0` 和
`mcp-bridge-module==1.0.0+sdk0100`，再运行 `python -m mcp_bridge --check` 核对清单。
清单中的模块功能版本仍为 `1.0.0`。连接 Core 还需要匹配的协议库和 SDK 的 `core` 可选依赖。

把现成的 MCP server（stdio / HTTP）接进 Vade：启动时抓 `tools/list`、改名、定风险、
注册；上游工具变了就全量 `capabilities.update`；**一个上游一个实例**，故障互不影响。
上游 MCP server 不是 Vade 模块，不握手、不注册、不能被路由（D37/D39）。

本模块独立开发、测试和部署。业务实现只在本仓，跨模块协作由 Core 路由，不直接调用其他模块。
`--check` 是本地清单检查，不证明联网或审批已通过；`--standalone` **不经过 Core 审批**，仅对受信输入使用。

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
├── tests/                    离线测试（部分适配器用例需要 SDK）
├── Dockerfile
└── .github/workflows/        CI（无 SDK 也能跑纯逻辑与传输测试）
```

## Core 本机安装：先验证接入（D112 格式 2 候选）

如果只需检验本机安装、自动连接和客户端页面发现，运维可预审一个**接入验证实例**。
它不读取上游配置，不连接 MCP 服务，也不提供工具。要实际使用 MCP 工具，直接跳到下方独立部署。

1. 按 Core 的 RFC-0031 在受控环境核对模块、SDK、绑定、依赖和目标，锁定安装清单及独立的
   `public-profiles.json`。仅限受信包和非 root 专用服务账户，**不是 OS 沙箱**。
   模块 `com.example.mcp-bridge`、实例 `main`、版本 `1.0.0`、入口 `mcp_bridge`；
   建议来源标签 `public-profile-bridge-setup-only`，来源本身不证明授权。
2. `com.example.mcp-bridge/main/launch.json` 只接受下列精确字节，可多一个末尾 LF。
   取值表为 `{"format":[1],"mode":["setup-only"]}`。锁定摘要时包含实际换行。
   不支持路径、命令、网址或凭据；格式 1 和未配套旧版本不提供这个验证入口。

   ```json
   {"format":1,"mode":"setup-only"}
   ```

3. 在受信原生设备的管理页进入「安装模块与查看状态」，核对目标、实例和整项 SHA-256，
   确认安装。看到「已认证连接」仅表示登记和连接成功。在模块页面查找
   「接入说明（无上游）」，确认这个实例的工具数为 0；这不是上游健康报告。
4. 完成验证后可停用或撤销此实例。不要在其数据目录放配置或复用登记密钥；
   正式接入须在独立受信环境按下文为每个上游配置和登记不同实例。
   本模块不在客户端接收凭据、不自动切换上游，也不改变工具审批。

## 快速开始（独立部署）

```bash
# 在本模块独立仓内用自己的 Python 3.12 虚拟环境。../wheels 只放一个
# 经校验且符合 pyproject.toml 版本约束的 SDK wheel，不能用 Core 的 venv。
python -m pip install ../wheels/vade_sdk-*.whl -e '.[core]'
python -m pip check
python -m pip install pytest pytest-asyncio
cp -n config.example.toml bridge.toml       # 按需改上游；示例有 fake 与 kb 两个
export BRIDGE_CONFIG=$PWD/bridge.toml
export BRIDGE_UPSTREAM=fake              # 拆实例：这个进程只服务 fake
```

```bash
# 直接跑一个上游（五道门之「独立运行」）
PYTHONPATH=src python -m mcp_bridge --standalone s_fake_echo --args '{"text":"hi"}'
# {"ok": true, "result": {"text": "echo: hi", "parts": [], "is_error": false, "truncated": false}}

```

连接 Core 还需要同构建、同平台的 C-01 绑定目录（`vade_protocol.py` 与配套原生库）在 `PYTHONPATH`。
先将**本实例**公钥加入 Core 白名单，妥善保存对应的 `MODULE_KEY_PATH`；设置可信的 `CORE_PUBLIC_KEY`
（Noise 公钥，64 位十六进制）及 `VADE_CORE_URL`（证书受信、主机名匹配的 `wss://` 地址）。
不要用浏览器配对码、管理员令牌或 TLS 指纹替代公钥。

拆实例使用独立的工作目录、私钥和 `BRIDGE_UPSTREAM`，下列命令择一：

```bash
BRIDGE_UPSTREAM=fake python -m mcp_bridge --core "${VADE_CORE_URL:?}"   # instance_id=mcp-bridge-fake
BRIDGE_UPSTREAM=kb   python -m mcp_bridge --core "${VADE_CORE_URL:?}"   # instance_id=mcp-bridge-kb
BRIDGE_UPSTREAM=all  python -m mcp_bridge --core "${VADE_CORE_URL:?}"   # 兼容模式：mcp-bridge-all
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
- 单实例 ≤64 个工具；超出按 `(上游名, 工具名)` 排序截断，warning 说明裁减情况。
  首次注册和后续能力更新还须满足 C-01 的单帧预算。即便不到 64 个，也可能按相同顺序
  剔除末尾工具；不会为了塞入更多工具而放宽参数 schema。如果第一个工具也放不下，发布失败。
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
- 独立格式转换的默认上限为 2 MiB，不是可传输结果大小。经 Bridge 返回给 Core 的工具结果
  按实际 JSON（含转义与元数据）限制在 **48 KiB** 以内，超限标 `truncated: true`。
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

> `input_schema` 来自上游原文。SDK 的 `ToolSpec` 只能从函数签名推导 schema，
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

## 容器

在**本模块仓库根目录**构建，不依赖 Core 的源码树。使用全新的 `dist/container`，只放一个
满足 `pyproject.toml` 约束且已核验的 SDK wheel，以及经审核的目标 Linux 架构依赖。
下例在目标架构的 Linux Docker 主机上执行（POSIX shell）：

```bash
set -eu
mkdir -p dist
mkdir dist/container
cp ../wheels/vade_sdk-*.whl dist/container/
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD/dist/container:/wheels" \
  python:3.12-slim python -m pip download --no-cache-dir --only-binary=:all: \
  -d /wheels 'setuptools>=68' wheel packaging 'websockets>=13' 'cryptography>=42'
docker build -t vade-mcp-bridge:local .
docker run --rm --network=none vade-mcp-bridge:local --check
```

**可选：用已核验的一对发行 wheel 构建。** 默认源码构建仍遵守 `pyproject.toml`，不能仅替换为不兼容的新版 SDK。
如已有配套发行制品，用全新的 `dist/container`，放入上述依赖 wheel，以及同批的一个 `vade_sdk-*.whl`
和一个 `mcp_bridge_module-*.whl`。当前检出的 `manifest.json` 必须与发行模块一致。
从独立可信的核验记录取得两份小写 SHA-256，不要把待验证文件的自算值当作信任依据。
此模式直接安装这对 wheel，不修改源码版本或跳过依赖检查。摘要缺失/错误、依赖不匹配、清单不一致都会停止构建。

```bash
docker build --build-arg VADE_SDK_SHA256="${VADE_SDK_SHA256:?}" \
  --build-arg VADE_MODULE_SHA256="${VADE_MODULE_SHA256:?}" -t vade-mcp-bridge:pair .
docker run --rm --network=none vade-mcp-bridge:pair --check
```

下载步骤要访问软件源；镜像中的 pip **只使用本地 wheel**。镜像自带 SDK，入口直接接收模块参数。
联机时给每个实例挂独立持久卷 `/data`（uid 10001 可写，保留 `/data/module.key`），将匹配的 Linux
C-01 绑定目录只读挂到 `/opt/vade-protocol`。运行时传入 `CORE_PUBLIC_KEY` 和 `--core wss://…`，
不要在构建上下文放 Core 配置、实例私钥或凭据。裸进程与容器的真实调用一致性须另验。

实际连接需将审核过的 `bridge.toml` 挂到 `/data/bridge.toml`，分别选择 `BRIDGE_UPSTREAM` 和数据卷。
示例的 `tests/fake_mcp_server.py` 是开发夹具，不在运行镜像内；stdio 上游必须另行提供受信可执行文件。
`--check` 只验证无上游的静态清单，不探测上游健康。

## 五道门 / 验证

```bash
python -m pytest tests -q -rs
PYTHONPATH=src python -m mcp_bridge --check        # exit 0（零工具是合法状态）
BRIDGE_UPSTREAM=fake PYTHONPATH=src python -m mcp_bridge --standalone s_fake_echo --args '{"text":"hi"}'
```

- **独立运行**：上面的 standalone 命令（测试 `tests/test_cli.py` 用子进程跑同一命令）。
- **独立测试**：`tests/` 不启 core、不访问外网；stdio 用真子进程，HTTP 用 127.0.0.1。
- **独立部署**：见上文。以实际镜像构建、启动及调用对照为准。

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
- 容器使用本地提供的 SDK wheel；上游进程及其依赖不自动安装。
- 在提供 `ModuleApp.set_service_health` 的配套 SDK 上，桥接器只把本实例的聚合状态
  （`ok/degraded/offline/unknown`）附到常规 `module/heartbeat`，不附带错误正文或上游信息，
  不新增 RPC 或额外探测，也不靠主动断开模拟掉线。分实例时只报告本实例。
  使用旧 SDK 时保留本地状态，不假定 Core 能显示。可选 C-19 页面独立于心跳；
  状态能上报不等于工具已摘除或拓扑端到端验收通过。
- SDK 通用 `check()` 把「零工具」当错误；本模块在 `BridgeApp.check()` 中只放行这一条
  （core registry 接受零工具，M5 §四明确允许零工具启动），其余校验照旧。

## 安全边界（必须说清）

mcp-bridge 是加密边界的终点：上游 MCP → bridge 这一段是上游自己的传输（stdio 或它自己的
HTTPS，明文在 bridge 进程内可见）；bridge → core 才进 Noise。接知识库不等于
“知识库内容全程加密”。

## 测试

```bash
python -m pytest tests -q
```

SDK 不在时，`tests/test_server.py` 与 `tests/test_cli.py` 自动 skip；纯逻辑、配置、
stdio/HTTP 传输、manager 的测试全部可跑（与 echo 的门禁一致）。
