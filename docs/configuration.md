# 配置文件

主要运行时资源：

| 文件 | 说明 |
|------|------|
| `~/.flexgate/config.yaml` | 主配置文件 |
| `~/.flexgate/service-state.json` | 最近一次成功启动所应用的 config 路径与 endpoint |
| `~/.flexgate/update-check.json` | PyPI 新版本检查的缓存（24h 有效期） |
| `~/.flexgate/usage-cache.json` | 用量查询失败缓存（key 指纹 + 错误文本；`usage --force` 重查后更新，见[用量查询](usage.md)） |
| `~/.config/systemd/user/flexgate.service` | 唯一的持久化服务 unit |
| systemd journal | 服务日志（`flexgate log`，即 `journalctl --user -u flexgate`） |

旧版本的 `~/.flexgate/flexgate.pid`、`flexgate.guardian.pid` 和
`flexgate.log` 不再属于当前运行架构；service 启动时会安全清理 PID 残留，
历史日志文件可按需手动删除。

## 完整示例

运行 `flexgate config init` 创建默认配置，或手动编辑：

```yaml
server:
  host: "127.0.0.1"
  port: 8765

providers:
  zhipu:                          # GLM 个人版 key（z.ai 端点同体系，base_url 可换）
    base_url: "https://open.bigmodel.cn/api/anthropic"
    api_keys:
      - "your-glm-personal-api-key"
  minimax:
    base_url: "https://api.minimaxi.com/anthropic"
    api_keys:                   # 同一上游可配多个 key，互为 fallback
      - key: "your-minimax-api-key"
        note: "主账号"          # 可选备注，存在配置里，status/日志中显示
      - key: "your-minimax-api-key-2"
        note: "备用账号"
      - "your-minimax-api-key-3"   # 纯字符串写法（无备注）
  zhipu-team:                     # GLM 团队版 key
    base_url: "https://open.bigmodel.cn/api/anthropic"
    api_keys:
      - key: "your-glm-team-api-key"
        note: "队友名"
        organization: "org-XXXXXXXX"  # GLM 团队版 key：组织/项目 ID
        project: "proj_XXXXXXXX"      # （flexgate usage 查团队套餐额度用）
  openai:                         # OpenAI / GPT 原生 Responses API
    base_url: "https://api.openai.com/v1"
    wire: responses
    use_proxy: true                # 自动检测本地代理，推理和 probe 共用
    api_keys:
      - key: "your-openai-api-key-1"
        note: "主账号"
        # admin_key: "your-openai-admin-key-1"  # 可选：组织消费/上限查询
      - key: "your-openai-api-key-2"
        note: "备用账号"
        # admin_key: "your-openai-admin-key-2"  # 可选：组织消费/上限查询
    available_models: ["gpt-6.3-astra", "gpt-6.2-sol"]

claude_settings:
  default_opus_model: "claude-opus-4-7"
  default_sonnet_model: "claude-sonnet-4-6"
  default_haiku_model: "claude-haiku-4-5"
  api_timeout_ms: 3000000

# 定时路由（可选）：按时间自动切换，首个时间窗口命中生效
# schedule:
#   - name: "night-shift"
#     start: "22:00"
#     end: "06:00"
#     routes:
#       - pattern: "^claude-sonnet"
#         provider: zhipu
#         model: "glm-5.1"

routes:                          # 从上到下匹配，首个命中生效
  - pattern: "^claude-opus"
    provider: zhipu
    model: "glm-5.1"            # 可选，发给 provider 的实际模型名
  - pattern: "^claude-sonnet"
    provider: minimax
    model: "MiniMax-M3"
    active_key: 2               # 可选：该路由从 minimax 的第 2 个 key 开始用（1 起始，默认 1）
  - pattern: "^claude-haiku"
    provider: minimax
    model: "MiniMax-M3"
  - pattern: "^gpt-"            # Codex 里的 GPT 模型名原样转发给 OpenAI
    provider: openai
    preserve_model: true
  - pattern: ".*"               # 兜底
    provider: minimax
    model: "MiniMax-M3"
```

## 配置字段说明

| 字段 | 说明 |
|------|------|
| `server.host/port` | 网关监听地址 |
| `providers.<name>.base_url` | Provider 的 API 地址 |
| `providers.<name>.wire` | 上游协议：`anthropic`（默认，`{base_url}/v1/messages` + x-api-key）或 `responses`（`{base_url}/responses` + Bearer，原生 Responses 上游，Codex CLI 用）。`POST /v1/responses` 命中 anthropic wire 的 provider 时由网关做协议转换，见 [HTTP API](api.md#post-v1responses) |
| `providers.<name>.use_proxy` | 默认 `false`。设为 `true` 后自动检测环境变量和常见本地代理端口（HTTP/SOCKS），推理、healthcheck、usage probe 共用选中的代理；选择缓存 5 分钟，检测不到时回退直连 |
| `providers.<name>.api_keys` | API key 列表（一个或多个，互为 fallback）；每项为 key 字符串或 `{key, note}`（`note` 是备注）。GLM 团队版 key 还可加 `organization`/`project`（团队组织/项目 ID），供 `flexgate usage` 查询团队套餐额度；未配置时按个人版 coding plan key 处理。OpenAI 条目可加 `admin_key`（可选 Admin API key），仅供组织本月消费/硬性上限查询，推理始终使用 `key`；未配置时走 Responses 可用性探测 |
| `providers.<name>.available_models` | 该 provider 的可用模型列表，首个条目作为路由省略 `model` 时的回退模型。请求里的模型名与列表条目按大小写不敏感匹配，命中时以列表里的写法为准（MiniMax 把 DeepSeek 写作 `DeepSeek-Flash`，官方 API 用 `deepseek-flash`） |
| `claude_settings.*` | 写入 settings.json 的模型和超时配置 |
| `routes[].pattern` | 正则匹配请求中的 model 字段（大小写敏感；需要同时匹配 `DeepSeek-Flash` 和 `deepseek-flash` 时写 `(?i)^deepseek`） |
| `routes[].provider` | 路由到的 provider 名称 |
| `routes[].model` | 可选，替换发给 provider 的模型名 |
| `routes[].active_key` | 可选，1 起始的 provider api_keys 序号，该路由的请求从哪个 key 开始（默认 1，即第一个 key） |
| `schedule[].name` | 定时规则名称 |
| `schedule[].start/end` | 时间窗口（HH:MM 格式，支持跨夜如 22:00-06:00） |
| `schedule[].routes` | 该时间窗口内生效的路由（格式同 `routes`） |

## Key fallback

同一上游有多个账号/key 时（例如多个 MiniMax 订阅），在 `api_keys` 里配
多个 key，而不是拆成多个 provider。每项可以是纯 key 字符串，也可以写成
`{key, note}` 加一个存在配置里的备注（`flexgate status` 和 fallback 日志
都会显示 note，方便分辨是哪个账号的 key）：

- 每条路由有一个「当前 key」指针（路由上的 `active_key`，默认指向
  provider 的第一个 key）：该路由的请求从指针指向的 key 开始；key 失败
  时自动换用下一个 key（循环一圈），指针也随之自动前进——后续请求直接
  从能用的 key 开始。**所有 key 轮换一圈都失败时，请求返回最后一次的
  错误**。指针在运行时的前进只存在于网关进程内存中，不写回配置文件。
- 触发切换的条件：HTTP **401 / 402 / 403 / 429 / 500 / 502 / 503 / 529**
  （key 失效、余额/额度耗尽、限流、平台过载）以及连接错误、超时。
  其他 4xx（如 400 请求格式错误）不会触发切换。
- 流式请求只有在上游返回非 200 状态码之前才能切换 key；一旦开始吐
  token，响应已提交，无法再 fallback。
- 每次切换都会在服务日志中留下记录（key 只显示前后各 4 位）。
- 用 `flexgate status` 可以查看每个 provider 的 fallback 链、每条路由
  当前使用的 key 和每个 key 的实时用量；在 `flexgate config edit` 交互
  界面的「api keys」入口可以按路由查看各 key 的实时用量/有效性并切换
  active key。
- 智谱 GLM Coding Plan **团队版** key 在条目上配 `organization`/`project`
  （团队组织/项目 ID）后，`flexgate status`/`usage` 会用团队版接口查询
  套餐名、有效期和 5 小时/每周积分窗口；未配置这两个字段的 key 只做
  连通性探测（团队 key 不适用个人版查询接口）。
- 旧版 `api_key` + `fallback_keys` 写法仍然兼容，`flexgate update` 会
  自动迁移为 `api_keys` 列表（config_version 3 → 4）；路由上的
  `active_key` 字段在 config_version 5 引入，旧配置的每条路由默认指向
  第一个 key。

## 环境变量

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `FLEXGATE_CONFIG` | `~/.flexgate/config.yaml` | 覆盖配置文件路径 |

:::{warning}
`config.yaml` 已加入 `.gitignore`，不会被提交到 Git。如果 API 密钥曾经
被推送到远程仓库，请立即轮换（rotate）该密钥。
:::
