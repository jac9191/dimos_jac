# DimOS L0 MCP 端点加固 — 实施与云测试


> 日期：2026-08-25/26；实施环境：云端测试机 `49.51.203.194`（Ubuntu 24.04，dimos 0.0.14b1）。


## 1. 背景与问题

DimOS 的 MCP server（`/mcp` HTTP 端点，FastAPI）加固前：

| 问题 | 现状代码 | 后果 |
|---|---|---|
| CORS 全open | `allow_origins=["*"], allow_headers=["*"]` | 任何网页可跨域调用 |
| 无调用方认证 | `_handle_tools_call` 无身份concept | 同网段任何cu用户rl 即可调用机器人技能 |
| 监听无防护 | `listen_host` 默认非回环 | 端点直接暴露到局域网 |
| `agent_send` 无防护 | 普通 skill，任意调用 | 任何人可向 `/human_input` 塞文本，伪装成用户给 Agent 下指令 |
| 请求体无限制 | `await request.body()` 无限读 | 内存 DoS 面 |

## 2. Principles

Most import rules，fail-closed：

- `listen_host` loop（`127.0.0.1`）：no token，本机进程默认可信；
- `listen_host` no-loop ip：must set `mcp_auth_token`，It'd be rejected when starts。


## 3. changes lists（4 py running files + 1 test file  + md）

### 3.1 `dimos/core/global_config.py`

`GlobalConfig` 新增两个字段：

| 字段 | env | 默认 | 说明 |
|---|---|---|---|
| `mcp_auth_token` | `DIMOS_MCP_AUTH_TOKEN` | `None` | 不设 = only localhost 可访问 |
| `mcp_allowed_origins` | `DIMOS_MCP_ALLOWED_ORIGINS` | `[]` | CORS 白名单，','分隔 |



- 沿用项目惯例 `validation_alias=AliasChoices("DIMOS_MCP_AUTH_TOKEN", "mcp_auth_token")` 支持带前缀的 env 名；
- `mcp_allowed_origins` 用 `Annotated[list[str], NoDecode]` + `@field_validator(mode="before")` split the env ',' to list（pydantic-settings 默认按 JSON 解析，必须用 `NoDecode` 关掉）；
- `global_config.update(...)` 原生的变更接口对两个新字段依旧生效，测试里用它做设置和恢复。

### 3.2 `dimos/agents/mcp/mcp_server.py`

四处改动：

1. Bearer 认证中间件（`/mcp` 的 POST 与 GET/SSE 同规则）：

```python
@app.middleware("http")
async def _mcp_auth_middleware(request, call_next):
    if request.url.path != "/mcp":
        return await call_next(request)
    client_host = request.client.host if request.client else ""
    if _is_loopback(client_host):
        return await call_next(request)
    expected = global_config.mcp_auth_token
    got = request.headers.get("authorization", "").removeprefix("Bearer ")
    if not expected or not hmac.compare_digest(got, expected):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return await call_next(request)
```

- 比较用 `hmac.compare_digest` 防时序侧信道；
- token 缺失与 token 错误都 返回 401 ；
- token 在请求时从 `global_config` read，保证测试和运行时 `update()` 生效。

2. CORS 收紧：

```python
app.add_middleware(
    CORSMiddleware,
    allow_origins=global_config.mcp_allowed_origins,   # 默认空 = 浏览器跨域全拒
    allow_methods=["POST", "GET"],
    allow_headers=["authorization", "content-type"],
)
```

CORS 只管浏览器，本机 curl/cli 不受影响；

3. `agent_send` loop restriction：`client_host` 从 `mcp_endpoint` → `handle_request` → `_handle_tools_call` 逐级传，新增参数默认 `""`

```python
# TODO(L2): remove once RiskLevel.EXTERNAL lands
if name == "agent_send" and not _is_loopback(client_host):
    return _jsonrpc_result_text(req_id, "Tool 'agent_send' is restricted to loopback callers")
```

4. 请求体上限 + 启动保护：

```python
_MAX_BODY_BYTES = 1 * 1024 * 1024   # /mcp request lager than  1MB return 413

# McpServer._start_server 内，fail-closed：
if not _is_loopback(_host) and not global_config.mcp_auth_token:
    raise RuntimeError("MCP server refuses to start: ...")
```

 `_is_loopback(host)`：`localhost` view as loop；能解析成 IP 的用 `ipaddress.is_loopback` 判定；无法解析的一律fail-closed

### 3.3 `dimos/agents/mcp/mcp_client.py`

`_mcp_request` 发送前经 `_mcp_headers()` 注入认证head：服务器 URL 为非回环且配置了 token 时自动带 `Authorization: Bearer <token>`。client/server 读同一份 `GlobalConfig`，不用各配一遍。SSE 由 LCM 直连订阅，不走 `GET /mcp`，无需额外处理。

### 3.4 `dimos/agents/mcp/test_mcp_security.py`

starlette `TestClient(app, client=("10.0.9.9", 50000))` simluate non-loop 

### 3.5 

`dimos mcp` add "Remote access to the MCP endpoint "：token setttings、client attachment、CORS 白名单、401 、agent_send 、restriction , 1MB maxline。

## 4. 不变量

| 不变量 | 内容 | 结果 |
|---|---|---|
| 1 | non-loop + 无/错 token 一律 401 且响应体一致 | ✅ `test_remote_wrong_token_rejected_same_body` 等 |
| 2 | non-loop + 未配 token → 启动失败 | ✅ `test_start_refuses_non_loopback_without_token` |
| 3 | loop与加固前完全一致 | ✅ `test_mcp_server.py`  |
| 4 | CORS 默认全拒，白名单只放名单内 origin | ✅ `test_cors_default_deny` |

## 5. 测试结果

| 用例 | 做法 | 期望 | 结果 |
|---|---|---|---|
| loop免 token | 127.0.0.1 POST /mcp 无 header | 200 | ✅ |
| nonloop无 token | client=10.0.9.9 | 401 | ✅ |
| wrong token | with wrong Bearer | 401 and same as non-token 相同 | ✅ |
| right token | with right Bearer | 200 | ✅ |
| 未配 token 时nonloop | `mcp_auth_token=None` | 401（不存在空 token 放行） | ✅ |
| 启动保护 | listen_host=0.0.0.0 + 无 token | `RuntimeError("refuses to start")` | ✅ |
| 启动保护放行面 | nonloop + 有 token | guard 不拦截 | ✅ |
| SSE 同规则 | GET /mcp 无 token（nonloop） | 401 | ✅ |
| agent_send non-loop | with right token 调 agent_send | 拒绝且不执行 RPC | ✅ |
| agent_send loop | 127.0.0.1 调 agent_send | 正常执行 | ✅ |
| body 超限 | POST 2MB | 413 | ✅ |
| body 正常 | 小请求 | 200 | ✅ |
| CORS 默认 | 带 Origin 预检 | 无 allow-origin  | ✅ |
| 存量回归 | `test_mcp_server.py`  | ✅ |

```text
$ pytest dimos/agents/mcp/test_mcp_security.py dimos/agents/mcp/test_mcp_server.py -q
21 passed
```

## 6. Real-test process（no mock）

云上用 uvicorn 加固后的 app（`DIMOS_MCP_AUTH_TOKEN=live-l0-token`，绑 `0.0.0.0:9991`），curl 实测：

| 请求 | 结果 |
|---|---|
| 回环 `127.0.0.1` 无 token | `200` |
| 非回环 `10.4.0.6` 无 token | `401 {"error":"unauthorized"}` |
| 非回环 + 正确 token | `200` |
| 非回环 GET /mcp（SSE）无 token | `401` |
| CORS 预检（Origin: evil.example） | 响应no `access-control-allow-origin`  |

## 7. mypy 与依赖

- 改动文件 `mypy --strict`：0 错误 （仓库的错误存量分布在 `blueprints.py` 等未触及的文件）；
- `hmac`、`ipaddress` 均为标准库

## 8. 实施过程中修复的环境

云端部署 dimos（`49.51.203.194:/home/ubuntu/dimos`）时顺带处理的非 L0 问题：

1. langchain version conflict：无约束安装拉到 langchain 1.3.15，与 langgraph-prebuilt 1.0.8 不兼容 `ToolCallTransformer` 缺失，`mcp_client` 无法 import 
2. cockpit 前端：源码安装默认要求先构建 `web/cockpit`，用 `DIMOS_ALLOW_MISSING_COCKPIT=1` 装无 UI 版。
3. 系统依赖：pyaudio、Open3D、libturbojpeg、git-lfs

云端（`dimos --replay --viewer none run unitree-go2`）通过：8 模块部署、60 秒真实录制片段, 全过程跑完零报错。
