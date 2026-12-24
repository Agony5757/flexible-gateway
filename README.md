# Flexgate

[![PyPI](https://img.shields.io/pypi/v/flexgate)](https://pypi.org/project/flexgate/)
[![Docs](https://img.shields.io/badge/docs-GitHub%20Pages-blue)](https://agony5757.github.io/flexible-gateway/)

本地 Anthropic API 网关，根据请求中的 model 名称自动路由到不同的 provider。同时提供 Claude Code settings.json 的自动管理功能，并通过 `/v1/responses` 支持 Codex CLI：Responses 兼容上游（OpenAI、z.ai、Kimi 等）直接透传，其余 anthropic wire 的 provider（智谱、MiniMax、小米、DeepSeek 等）由网关做协议转换。

完整文档见 **[agony5757.github.io/flexible-gateway](https://agony5757.github.io/flexible-gateway/)**（Sphinx 构建，源文件在 `docs/`，随 main 分支自动发布）。

## 用途

Claude Code 只能配置一个 `ANTHROPIC_BASE_URL`，所有 tier（opus/sonnet/haiku）都指向同一个 provider。Flexgate 在本地启动一个 Anthropic 兼容端点，按 model 名称路由到不同 provider。

```
Claude Code → localhost:8765 → opus  → z.ai (glm-5.1)
                           → sonnet → minimax (MiniMax-M3)
                           → haiku  → minimax (MiniMax-M3)

Codex CLI  → localhost:8765/v1/responses → gpt-6.3-astra   → OpenAI (Responses API，原生透传)
                                      → glm-5.3   → z.ai (Responses API，原生透传)
                                      → k3.1-pro  → kimi.com (Responses API，原生透传)
                                      → MiniMax-M4 → minimax (协议转换)
                                      → mimo-v2.6-pro → xiaomi (协议转换)
                                      → deepseek-flash → deepseek (协议转换)
```

### Codex CLI 支持

Codex CLI（≥0.84）只说 OpenAI Responses 协议（`wire_api = "chat"` 已被移除）。flexgate 的
`POST /v1/responses` 端点按同样的 model 正则路由，key 轮换/调度/热重载全部复用：

- 路由命中声明了 `wire: responses` 的 provider（OpenAI `https://api.openai.com/v1`、
  z.ai `https://api.z.ai/api/v1`、Kimi `https://api.kimi.com/coding/v1` 等）时**原样透传**，不做任何改写；
- 路由命中 anthropic wire 的 provider（智谱、MiniMax、小米 MiMo、DeepSeek 等只提供
  `{base_url}/v1/messages` 的上游）时，网关做**协议转换**：Responses 请求 → Anthropic
  Messages 请求，Anthropic 回答（JSON 与 SSE）→ Responses 回答。因此 Codex CLI 可以直接
  用这些 provider 的模型，无需它们自己支持 Responses。

转换覆盖：`instructions`/system 消息 → `system`；input items（消息、`function_call`、
`function_call_output`、`input_image`、`input_file`）→ `messages`；`max_output_tokens` →
`max_tokens`（缺省时 MiniMax-M4 为 65,536，GLM-5.4 / 5.3 / 5.3-Flash 为 32,768，其他模型为 8,192）；`tools`（`function` / `local_shell` / `custom`）→ Anthropic
`tools`；`tool_choice` / `parallel_tool_calls` → Anthropic `tool_choice`；上游 `text` /
`thinking` / `tool_use` 块 → `message` / `reasoning` / `function_call`（custom 工具为
`custom_tool_call`）item；`stop_reason: max_tokens` → `status: incomplete`；usage 含缓存
token 折算进 `input_tokens` / `input_tokens_details.cached_tokens`。流式按
`response.created` → 逐 item 的 added/delta/done → `response.completed` 重新成帧，上游
流被截断时也会发出终止事件。MiniMax-M4 将 `reasoning.effort` 转为 `output_config.effort`；省略时由上游选择强度。其他模型沿用原有的强度处理。`include`、`store`、
`previous_response_id` 等字段被忽略（上游无对应能力）。

`~/.codex/config.toml` 接入方式（配合 `~/.codex/models.json` 模型目录）：

```toml
model_provider = "flexgate"
model = "glm-5.3"
model_catalog_json = "~/.codex/models.json"

[model_providers.flexgate]
name = "Flexgate"
base_url = "http://127.0.0.1:8765/v1"
wire_api = "responses"
experimental_bearer_token = "gateway"   # 占位符，网关替换为真实 key
```

对应 `config.yaml` 片段（原生透传 + 协议转换两种 provider 混用）：

```yaml
providers:
  openai:                        # OpenAI / GPT：原生 Responses 上游
    base_url: "https://api.openai.com/v1"
    wire: responses
    use_proxy: true               # 自动检测本地代理，推理和 probe 共用
    api_keys:
      - key: "your-openai-api-key-1"
        # admin_key: "your-openai-admin-key-1"  # 可选：组织消费/上限查询
      - key: "your-openai-api-key-2"
        # admin_key: "your-openai-admin-key-2"  # 可选：组织消费/上限查询
    available_models: ["gpt-6.3-astra", "gpt-6.2-sol"]

  zai-responses:                 # 原生 Responses 上游：透传
    base_url: "https://api.z.ai/api/v1"
    wire: responses
    api_keys:
      - "your-glm-api-key"
    available_models: ["glm-5.3", "glm-5.3-flash"]

  minimax:                       # anthropic wire：/v1/responses 走协议转换
    base_url: "https://api.minimaxi.com/anthropic"
    api_keys:
      - "your-minimax-api-key"
    available_models: ["MiniMax-M4"]

routes:
  - pattern: "^gpt-"
    provider: openai
    preserve_model: true       # GPT 模型名原样转发，两个 key 自动 fallback
  - pattern: "^glm-5\\.3-flash"
    provider: zai-responses
    model: "glm-5.3-flash"
  - pattern: "^glm-"
    provider: zai-responses
    model: "glm-5.3"
  - pattern: "^MiniMax"
    provider: minimax          # Codex 里用 MiniMax-M4 即可
```

> **运行原则：持久化只走 service。** Linux 上的持久化 serve 只由 systemd 用户服务
> `flexgate.service` 管理。`flexgate run` 仅用于前台调试，不再创建第二套
> PID/guardian 后台进程，因此不会再与 service 抢占同一端口。

## 安装

```bash
cd flexible-gateway
uv sync
```

源码开发时可以前台运行：

```bash
uv run flexgate config init
uv run flexgate run
```

日常使用推荐从 PyPI 全局安装，并交给 systemd 用户服务管理：

```bash
pipx install flexgate        # 或: uv tool install flexgate / pip install flexgate
flexgate config init
flexgate service install
```

从源码安装则用：`uv tool install -e .`

## 快速开始

```bash
# 1. 初始化配置文件（~/.flexgate/config.yaml）
flexgate config init
# 编辑 ~/.flexgate/config.yaml 填入你的 API key

# 2. 从已有 Claude Code 配置自动导入（可选）
flexgate settings import         # 读取 ~/.claude/settings.json* 中的凭证

# 3. 安装并启动唯一的持久化服务
# install 会询问是否将 Claude Code settings.json 指向本地网关
flexgate service install

# 4. 如果安装时跳过了 settings 修改，可稍后手动应用
flexgate settings apply
```

请把真实密钥留在本机配置中。配置文件、备份和测试抓包都可能包含敏感信息，
不要提交到仓库。Flexgate 在 Linux 和 macOS 上写入配置及备份时将权限设为
`0600`，已有的旧备份需要单独检查。`settings apply --json` 只报告 Flexgate
管理的环境变量，并遮盖认证令牌。

手动运行 `test_multimodal.py` 会使用 `FLEXGATE_CONFIG` 指定的配置（默认
`~/.flexgate/config.yaml`），向匹配的上游发送真实请求。离线回归测试使用
`python -m unittest discover -s tests`，不需要真实密钥。

## 配置管理 Web UI（`/config`）

网关内置一个单页配置管理界面，不需要额外服务或前端构建，随网关一起启动：

```bash
flexgate service start        # 或前台调试：flexgate run
# 浏览器打开 http://127.0.0.1:8765/config（端口以 config.yaml 的 server.port 为准）
```

- **模型供应商**：卡片式添加 / 编辑 / 删除 provider（名称、Base URL、wire、API Keys、可用模型），每个模型可单独测试连通性；API Key 在页面中只显示打码值，不修改则原样保留
- **从 cc-switch 导入（只读）**：读取本机 cc-switch 的 `~/.cc-switch/cc-switch.db`（可用 `FLEXGATE_CCSWITCH_DB` 覆盖路径；兼容旧版 `config.json` 与不同 SQLite schema，缺失列会按版本降级读取），把 Claude 供应商的 Base URL、API Key、`apiFormat`、默认档位模型映射和 `provider_endpoints` 预览后导入。导入的 provider 统一加 `ccs-` 前缀；已存在的手动 provider 不会被覆盖，之前导入但已在 Flexgate 手动修改过的 provider 也会跳过更新并提示冲突/已修改。每次导入/切换前自动在 `~/.flexgate/ccswitch-history/` 保存完整配置快照并记录来源 schema 版本、provider 列表和增删摘要；页面「导入历史与版本切换」可一键切换或回退到任意快照（当前未快照的手动修改也会先自动保存）
- **模型路由**：默认是「档位快捷设置」——给 Fable / Opus / Sonnet / Haiku 各选一个供应商和模型即可，无需懂正则（正则规则由页面自动维护，互不重叠）；每个档位右侧「获取模型列表」可从供应商 `/v1/models` 拉取最新模型 ID，并自动附带 `[1M]` 后缀变体。正则编辑器收在「高级」折叠区，并会提示宽规则遮挡
- **Claude Code**：查看当前 `~/.claude/settings.json` 关键项，编辑并一键写入 opus / sonnet / haiku 默认模型
- **运行日志**：查看网关日志末尾
- 右上角支持 **中文 / English** 语言切换和 **白天 / 夜间** 主题切换（偏好保存在浏览器 localStorage）
- 保存时先用正常配置加载器校验，通过后自动备份 `config.yaml`（保留最近 5 份）并原子替换，约 2 秒热加载生效；校验失败不会改动线上配置
- 页面仅面向本机（监听 127.0.0.1、无鉴权），不要将 `/config` 暴露到公网

路由 `model` 支持 Claude Code 约定的 `[1M]` 后缀（如 `MiniMax-M4[1M]`）：发往 anthropic 协议上游前会剥离后缀并补上 `context-1m-2025-08-07` beta 头，与 Claude Code 自身行为一致。在 Web UI 保存配置时，还会把档位路由里是否带 `[1M]` 同步为 `~/.claude/settings.json` 对应档位模型名后的 `[1m]` 标记（含 `CLAUDE_CODE_SUBAGENT_MODEL` 等引用同一模型的 env），确保本地 Claude Code 按 1M 上下文窗口处理。

## 命令参考

### 服务管理（默认持久化模式）

systemd **用户服务**是 Linux 上唯一推荐的持久化运行方式，负责开机/登录自启、崩溃重启、日志和进程生命周期。

```bash
flexgate service install             # 安装、启用并立即启动
flexgate service install --no-start  # 仅安装并启用，不立即启动
flexgate service install --no-claude-settings  # 跳过修改 ~/.claude/settings.json 的交互询问
flexgate service start               # 启动；自动修复旧格式或失效的 unit
flexgate service stop                # 停止
flexgate service restart             # 重启
flexgate service reload              # 热重载；host/port 变化时自动安全重启
flexgate service status              # 查看 systemd 状态和当前路由表
flexgate service uninstall           # 停止、禁用并删除 unit
```

说明：
- unit 写入 `~/.config/systemd/user/flexgate.service`，直接运行前台 server，由 systemd 监督（`Type=simple`、`Restart=on-failure`）。
- `install` 会执行 `loginctl enable-linger`，使服务在未登录时仍保持运行并随开机启动。
- `install --no-start` 不会修改 Claude Code settings，避免把客户端指向尚未运行的 endpoint。
- unit 只能引用持久化配置路径；为避免重启后失效，`/tmp` 下的配置会被拒绝。
- `start`/`restart` 会清理旧 PID/guardian 残留、修复旧 unit 或已失效的配置路径，并在端口被其他进程占用时拒绝启动。
- 若升级时检测到旧版后台 gateway 仍在运行，会先准备好 systemd unit，但不会强杀正在服务的进程；按提示手动 `kill <PID>` 停掉旧进程，再执行 `flexgate service start` 完成切换。
- unit 设置了启动速率限制，永久配置错误不会再无限快速重启。
- `service reload` 和 `config set/edit` 会在仅路由变化时发送 SIGUSR1；如果 endpoint 变化，则先检查再 restart。若只改 host、仍复用当前 port，为避免误停服务会要求先执行 `service stop`，再执行 `service start`。
- 查看日志：`flexgate log`（`-f` 跟随、`--since`/`--grep` 过滤、`-r` 只看路由决策行）。

### 版本与升级

```bash
flexgate --version               # 打印版本号（service status / 裸 flexgate 也会显示）
flexgate doctor                  # 只读体检：Python、PyPI 新版、配置 schema、端口、systemd、Claude settings、上游连通性
flexgate doctor --offline        # 跳过全部网络检查（PyPI 新版检查 + 上游探测）
flexgate update                  # 一键升级：pip/pipx/uv 升级包 + 迁移配置 schema + 热重载服务
flexgate update --check          # 只报告将要做什么，不改动
flexgate update --config-only    # 只迁移配置，不升级包
```

升级策略：

- **包升级**：版本号唯一来源是 `flexgate/__init__.py`；发布到 PyPI 后，`flexgate update`
  自动检测安装方式（pipx / uv tool / pip）并升级到最新 release。
- **新版本自动提示**：裸 `flexgate` 和 `flexgate service status` 会自动比对 PyPI 上的
  最新版本，有新版时打印一行升级提示。检查结果缓存在
  `~/.flexgate/update-check.json`，每 24 小时最多访问一次 PyPI，离线时静默跳过。
- **配置迁移**：`config.yaml` 带 `config_version` 标记。每次 schema 变化在
  `flexgate/migrate.py` 的 `MIGRATIONS` 中登记一条 N → N+1 规则，升级时逐级走完整个迁移链。
  迁移前自动备份为 `config.yaml.bak-<时间戳>`；配置比当前 flexgate 更新时会被拒绝并提示先升级。
- **自检**：发版或排障时跑 `flexgate doctor`，有 FAIL 项时退出码为 1，可直接用于 CI 门禁。

### 发布流程（维护者）

仓库托管在 <https://github.com/Agony5757/flexible-gateway>，通过 GitHub Actions
自动发布到 PyPI（trusted publishing，无需 API token）：

```bash
# 1. 修改 flexgate/__init__.py 中的 __version__（唯一版本来源）
# 2. 提交后打 tag，tag 必须与 __version__ 一致（CI 会校验）
git tag v0.2.0
git push origin main --tags
```

推送 `v*` tag 触发 `.github/workflows/release.yml`：校验 tag 与 `__version__` 一致 →
构建 sdist/wheel → 发布到 PyPI。首次发布前需在 PyPI 项目设置中配置
Trusted Publisher（repo: `Agony5757/flexible-gateway`，workflow: `release.yml`）。

### 上游连通性预检

运行 `flexgate doctor` 会向每个 **被路由引用的 `(provider, model)` 组合**
发送一次 `POST /v1/messages`（`max_tokens=1`，消耗约 1~2 token），用于主动检查：

- DNS / TCP / TLS 不可达（`base_url` 写错、网络不通）
- API key 无效或过期（HTTP 401 / 403）
- 仍是默认占位符（如 `your-glm-personal-api-key`）
- Provider 侧 5xx 故障

可通过 `--verify-timeout N` 调整每个 provider 的超时时间（默认 15 秒），
`--offline` 跳过全部网络检查（PyPI 新版检查 + 上游探测）。
旧的 `flexgate check` 命令仍可用，但已弃用：它会打印提示并委托给 `doctor`
（注意 doctor 还检查本地安装，退出码语义更宽）。

### 状态总览与用量查询（`flexgate status` / `flexgate usage`）

```bash
flexgate status                  # providers + fallback 链 + 每个 key 的用量摘要 + 当前路由
flexgate status --no-usage       # 跳过用量查询，只看配置
flexgate status --usage-timeout 30
flexgate usage                   # 只看有用量接口的 key 的用量/额度（统一摘要，剩余量）
flexgate usage --usage-timeout 30
flexgate usage --provider xxx    # 只查指定 provider
flexgate usage --provider xxx --key main  # 只查该 provider 下 note 为 main 的 key（--key 需配 --provider）
flexgate usage --every 1h30m     # 循环查询（支持 30s / 30m / 1h30m，最小 30s，Ctrl-C 停止）
flexgate usage --used            # 窗口百分比显示为已用量（默认 --remain 显示剩余量）
flexgate usage --force           # 额外 probe 无用量接口的 key + 重查上次失败的 key
flexgate usage --verbose         # 显示各适配器的原始明细（旧行为）
flexgate usage --time-format hours  # 倒计时格式：dhm（默认）/ hours / minutes
```

`flexgate status` 展示当前配置中的所有 provider、每个 provider 的 key 及
fallback 链、当前生效的路由，并逐一查询**每个 key** 的用量/额度；
`flexgate usage` 只输出用量部分，且默认只查询有用量接口的 key（无接口的
小米 MiMo、未知平台、未配 `admin_key` 的 OpenAI key 只在加 `--force` 时才
通过 minimal probe 查询）。`--every` 支持 `d`/`h`/`m`/`s` 组合（纯数字按秒），
第一轮立即执行，最小间隔 30s，每轮重读配置，按 `Ctrl-C` 退出；
`--every` 搭配 `--json` 时每轮输出一行紧凑 JSON（NDJSON，含 `"every"` 字段）。

用量默认输出**统一摘要**——每个 key 一行的套餐名、带 `remaining`/`used`
标签的 5h 与周窗口百分比、5h 剩余时间、周用量剩余时间（百分比是剩余
还是已用不再有歧义；`--used` 与 `--remain` 互斥，切换显示方向）：

```text
Usage (timeout 15s per key)
  zai
    ✓ #1 cbc4***sL7n [main]  plan pro   5h remaining 88% · 4h 36m   weekly remaining 81% · 6d 16h 15m
    ✓ #2 302b***RLBh [gsj]   plan max   5h remaining 100% · —   weekly remaining 99% · 6d 17h 46m
```

平台未返回的数据（明细里的 `?`）有固定语义：余额 `?` → `0%`；重置
时间 `?` → `—`（无倒计时，窗口未计数）。`--verbose` 显示原始明细；
`--json` 输出结构化数据（见下）。

**同一个 key 只查一次、只显示一次**：一个 key 同时挂在两个 provider 下时
（典型场景：原生 Responses 的 `zai-responses` 与 anthropic wire 的 `zhipu`
共用同一批 key），查询会归到一个「归属」provider（优先有专用用量接口的、
再优先 anthropic wire 的），另一个 provider 不再重复查询，也不在终端输出中显示；
`--json` 里仍保留对应的 `duplicates` 字段。显式用 `--provider` / `--key` 指定范围时，
去重只在该范围内进行，确保指定的 provider/key 本身被查询。

各平台的用量查询方式差异很大，flexgate 按 `base_url` 自动选择适配器
（GLM 平台还按 key 条目是否配置 `organization`/`project` 区分个人版/团队版）：

| 平台 | 查询方式 | 说明 |
|------|----------|------|
| MiniMax（api.minimaxi.com / api.minimax.io） | `GET /v1/api/openplatform/coding_plan/remains`（Bearer 认证，复用 provider key） | 官方 token plan 接口，返回 5 小时窗口和周窗口的**剩余**次数（注意响应里 `*_usage_count` 字段实际是剩余量） |
| Kimi Code（api.kimi.com） | `GET {base}/v1/usages`（Bearer 认证，复用 provider key） | 未公开文档、与 Kimi Code CLI `/usage` 相同的接口。周限额已取消：5h 读 `usages.limit_5h`，长周期取 `limit_month_code` / `limit_month_total` 中剩余更少者并显示为 `monthly`（JSON 同时含 `monthly` 与兼容的 `weekly`） |
| GLM 个人版（api.z.ai / open.bigmodel.cn） | `GET /api/monitor/usage/quota/limit`（Authorization 直接带 key） | 未公开文档、但 z.ai 官方 coding 插件在用的接口，返回各窗口已用百分比与重置时间。z.ai 和智谱是同一账号体系，**两个端点都响应**；仅对个人版 coding plan 订阅有效，按量付费 key 退化为 probe |
| GLM 团队版（api.z.ai / open.bigmodel.cn） | `GET /api/monitor/usage/quota/limit?type=2`，带 `bigmodel-organization`/`bigmodel-project` 头（取自 key 条目的 `organization`/`project` 字段） | 同一接口的团队版变体，返回 5 小时/每周窗口的积分用量；另查 `querySubscribeDetail` 显示套餐名与有效期，**两个端点都响应** |
| USTC（api.llm.ustc.edu.cn，LiteLLM） | `GET /key/info`（Bearer 认证） | LiteLLM proxy 自带的 key 信息接口，返回 spend / max_budget / 限速等 |
| DeepSeek（api.deepseek.com） | `GET /user/balance`（Bearer 认证） | 官方文档接口，返回预付费账户余额（总额 = 充值余额 + 未过期赠金，CNY/USD）；查询不消耗余额，统一摘要直接显示总额（如 `balance 489.61 CNY`），明细见 `flexgate usage --verbose` |
| OpenAI（api.openai.com） | `GET /v1/organization/costs` + `GET /v1/organization/spend_limit`（使用条目里的 `admin_key`） | 官方组织管理接口，显示组织本月消费、月度硬性消费上限及剩余量。`admin_key` 是可选的 OpenAI Admin API key，仅用于查询；普通推理 key 仍放在 `key`。未配置时使用原生 Responses probe。普通推理 API 不直接暴露预付费账户余额 |
| 小米 MiMo（token-plan-cn.xiaomimimo.com） | **无 key 可用的官方接口**（控制台内部接口需要浏览器 cookie，不采用） | 退化为 minimal probe |
| 其他/未知平台 | minimal probe | anthropic wire 发 `/v1/messages`（输入 `"hi"`、`max_tokens=128`）；`wire: responses` 发 `/responses`（`max_output_tokens=128`），验证 key 是否还能正常服务（会消耗极少量额度） |

如果某平台的专用接口调用失败，flexgate 会自动退化为 minimal probe 再试一次。
用量查询接口多为平台内部接口，可能随时变动；查询结果仅供参考。

**查询失败缓存**：用量查询中报错的 key（彻底失败，或专用接口报错但 probe
证明 key 仍可用，例如智谱的按量付费 key）会记入
`~/.flexgate/usage-cache.json`（只存 key 指纹，不存明文），此后 `status` /
`usage` 默认跳过这些 key 并显示缓存错误与提示（`cached failure`）；
`flexgate usage --force` 强制重查并更新缓存（同时包含无用量接口 key 的
probe），干净成功后自动恢复实时查询。

### HTTP API（图像生成与结构化错误）

除 `POST /v1/messages` 和 `POST /v1/responses`（OpenAI Responses，Codex CLI 用；原生透传或协议转换）外，网关还提供 OpenAI 兼容的图像生成端点
`POST /v1/images/generations`：自动发现配置中的 MiniMax provider，把请求
翻译为 MiniMax `image-01` 文生图（模型名提示如 `gpt-image`/`dall-e` 均可，
`size` 钳制到 512–2048 的 8 倍数，响应为 `data[].b64_json`）。
`/v1/images/edits` 固定返回 501（上游仅支持文生图）。

所有未支持的路径（如 `/v1/chat/completions`、`/v1/embeddings`、`count_tokens`）
返回 Anthropic/OpenAI 双兼容的结构化 JSON 错误（404/405/501），而不是裸
404。详见[HTTP API 文档](https://agony5757.github.io/flexible-gateway/api.html)。

### 前台调试

`run` 是独立的顶层调试命令，不属于持久化服务模式：

```bash
flexgate run                       # 单个前台进程，仅用于开发/调试
```

非 systemd 环境只能使用 `flexgate run` 前台运行。`--port PORT` 也只对
`run` 生效；持久化服务的端口必须写入 `server.port`。

### 配置管理

```bash
flexgate config init             # 创建默认配置（~/.flexgate/config.yaml）
flexgate config show             # 查看当前配置（providers、路由、定时规则）
flexgate config edit             # 交互式选择每个 tier（opus/sonnet/haiku）的 provider/model
flexgate config path             # 打印配置文件路径
flexgate config set <tier> <target> [model]  # 快速设置路由（tier 可为 all/opus/sonnet/haiku）
```

`config set` 支持按 provider 名或 model 名设置路由：

```bash
# 批量切换所有 tier（opus/sonnet/haiku）到同一个 provider
flexgate config set all xiaomi

# 用逗号组合多个 tier
flexgate config set opus,sonnet xiaomi

# 按 provider 名 + model 名
flexgate config set sonnet minimax MiniMax-M3

# 按 provider 名（不改写 model）
flexgate config set opus zai

# 按 model 名自动查找 provider
flexgate config set haiku MiniMax-M3
# → 自动解析为 minimax / MiniMax-M3

# 如果 model 名在多个 provider 中存在，会提示歧义：
# Ambiguous: 'xxx' found in multiple providers:
#   flexgate config set haiku providerA xxx
#   flexgate config set haiku providerB xxx
```

> **注意**：`config set` 不会修改 API key。如需添加新 provider 或修改密钥，请手动编辑配置文件。

#### 交互式编辑（`config edit`）

运行 `flexgate config edit` 进入全屏交互界面，用 **↑/↓ 方向键移动、回车选择**，无需记忆 provider/model 名称：

```text
Flexgate config  —  ~/.flexgate/config.yaml
↑/↓ move · Enter edit · s save · q quit

▶ opus      ustc / deepseek-v4-pro
  sonnet    ustc / deepseek-v4-pro
  haiku     ustc / deepseek-v4-pro
  fallback  ustc / deepseek-v4-pro
  api keys  select the active key per route

○ no unsaved changes
```

- 方向键选中某个 tier（opus/sonnet/haiku）或 `fallback`（兜底路由 `.*`，未命中任何 tier 的请求走它），回车进入：先从候选 **provider** 列表选择，再从该 provider 的候选 **model** 列表选择。
- 选中 `api keys` 回车进入：先选一条**路由**，再选它的 **active key**；key 列表会实时查询每个 key 的用量/有效性（与 `flexgate status` 相同），并标注当前 active 的 key。
- model 列表包含：`available_models` 中的各个模型、「使用 provider 默认（首个可用模型，不写死 model）」、以及「自定义模型…」（手动输入）。
- 按 `s` 保存（并向运行中的网关发送 SIGUSR1 热重载，**无需重启即生效**），按 `q` 退出（有未保存改动时会询问 "Config changed — activate now?"：选 Yes 立即保存并热重载生效，选 No 放弃改动）；子菜单中按 `Esc`/`←` 返回上一级。
- 需要交互式终端（TTY）；非交互场景请改用 `flexgate config set`。

### Settings 管理

```bash
flexgate settings import         # 从 ~/.claude/settings.json* 导入凭证到 config.yaml（多 key 追加）
flexgate settings apply          # 将网关 env 写入 ~/.claude/settings.json（非破坏性）
flexgate settings apply --dry-run  # 预览将要修改的 env 键，不写文件
```

`apply` 只重写 flexgate 托管的 6 个 env 键（BASE_URL、AUTH_TOKEN、
API_TIMEOUT_MS、三个 `ANTHROPIC_DEFAULT_*_MODEL`），settings.json 中的
其他字段（hooks、permissions、自定义 env 等）全部保留；写入前自动备份。
`import` 会把新 key 追加到 provider 的 `api_keys` 列表（已存在则跳过），
不会覆盖已有 key。

### 全局参数

- `--config PATH` 指定配置文件（默认 `~/.flexgate/config.yaml`）
- `--port PORT` 覆盖配置文件中的端口（仅 `flexgate run`）

### `--json`：机器可读输出

除 `run`（前台服务器日志流）、`config edit`（交互 TUI）和 `help` 外，
所有数据型子命令都支持 `--json`（如 `flexgate usage --json`），输出
`{"ok": true, ...}` 结构化 JSON；命令失败时输出 `{"ok": false, "error": ...}`
并以非零退出码结束。key/凭证一律掩码。各命令的 JSON 字段说明见
[CLI 文档](https://agony5757.github.io/flexible-gateway/cli.html)；
`usage --json` 的结构见[用量查询文档](https://agony5757.github.io/flexible-gateway/usage.html)。

## 配置文件

主要运行时资源：

| 文件 | 说明 |
|------|------|
| `~/.flexgate/config.yaml` | 主配置文件 |
| `~/.flexgate/service-state.json` | 最近一次成功启动所应用的 config 路径与 endpoint |
| `~/.flexgate/update-check.json` | PyPI 新版本检查的缓存（24h 有效期） |
| `~/.flexgate/usage-cache.json` | 用量查询失败缓存（key 指纹 + 错误文本；`usage --force` 重查后更新） |
| `~/.config/systemd/user/flexgate.service` | 唯一的持久化服务 unit |
| systemd journal | 服务日志（`flexgate log`，即 `journalctl --user -u flexgate`） |

旧版本的 `~/.flexgate/flexgate.pid`、`flexgate.guardian.pid` 和
`flexgate.log` 不再属于当前运行架构；service 启动时会安全清理 PID 残留，
历史日志文件可按需手动删除。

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
  - pattern: ".*"               # 兜底
    provider: minimax
    model: "MiniMax-M3"
```

### 配置字段说明

| 字段 | 说明 |
|------|------|
| `server.host/port` | 网关监听地址 |
| `providers.<name>.base_url` | Provider 的 API 地址 |
| `providers.<name>.wire` | 上游协议：`anthropic`（默认，`{base_url}/v1/messages` + x-api-key）或 `responses`（`{base_url}/responses` + Bearer，原生 Responses 上游）。`/v1/responses` 请求命中 anthropic wire 的 provider 时由网关做协议转换 |
| `providers.<name>.use_proxy` | 默认 `false`。设为 `true` 后自动检测环境变量和常见本地代理端口（HTTP/SOCKS），推理、healthcheck、usage probe 共用选中的代理；选择缓存 5 分钟，检测不到时回退直连 |
| `providers.<name>.api_keys` | API key 列表（一个或多个，互为 fallback）；每项为 key 字符串或 `{key, note}`（`note` 是备注）。智谱团队版 key 还可加 `organization`/`project`，供 `flexgate usage` 查询团队套餐额度；OpenAI 条目可加 `admin_key`（可选 Admin API key），仅供组织消费/硬性上限查询，推理仍使用 `key` |
| `providers.<name>.available_models` | 该 provider 的可用模型列表，首个条目作为路由省略 `model` 时的回退模型 |
| `claude_settings.*` | 写入 settings.json 的模型和超时配置 |
| `routes[].pattern` | 正则匹配请求中的 model 字段（匹配前归一化裸别名 `sonnet`/`opus`/`haiku`/`default` 与旧编号名） |
| `routes[].provider` | 路由到的 provider 名称 |
| `routes[].model` | 可选，替换发给 provider 的模型名 |
| `routes[].active_key` | 可选，1 起始的 provider api_keys 序号，该路由的请求从哪个 key 开始（默认 1，即第一个 key） |
| `schedule[].name` | 定时规则名称 |
| `schedule[].start/end` | 时间窗口（HH:MM 格式，支持跨夜如 22:00-06:00） |
| `schedule[].routes` | 该时间窗口内生效的路由（格式同 `routes`） |

### Key fallback

同一上游有多个账号/key 时（例如多个 MiniMax 订阅），在 `api_keys` 里配
多个 key，而不是拆成多个 provider。每项可以是纯 key 字符串，也可以写成
`{key, note}` 加一个存在配置里的备注（`flexgate status` 和 fallback 日志
都会显示 note，方便分辨是哪个账号的 key）：

- 每条路由有一个「当前 key」指针（路由上的 `active_key`，默认指向
  provider 的第一个 key）：该路由的请求从指针指向的 key 开始；key 失败
  时自动换用下一个 key（循环一圈），指针也随之自动前进——后续请求直接
  从能用的 key 开始。**所有 key 轮换一圈都失败时，请求返回最后一次的
  错误**。指针的运行时前进只存在于网关进程内存中，不写回配置文件；
  可通过 `flexgate config edit` → "api keys" 交互切换。
- 请求先走 active key；失败时按列表顺序自动重试后续 key，直到某个 key
  成功或返回不可重试的错误。
- 触发切换的条件：HTTP **401 / 402 / 403 / 429 / 500 / 502 / 503 / 529**
  （key 失效、余额/额度耗尽、限流、平台过载）以及连接错误、超时。
  其他 4xx（如 400 请求格式错误）不会触发切换。
- 流式请求只有在上游返回非 200 状态码之前才能切换 key；一旦开始吐
  token，响应已提交，无法再 fallback。
- 每次切换都会在服务日志中留下记录（key 只显示前后各 4 位）。
- 用 `flexgate status` 可以查看每个 provider 的 fallback 链和每个 key 的
  实时用量。
- GLM Coding Plan **团队版** key 在条目上配 `organization`/`project`
  （团队组织/项目 ID）后，`flexgate status`/`usage` 会用团队版接口查询
  套餐名、有效期和 5 小时/每周积分窗口；未配置这两个字段的 key 按个人版
  coding plan key 查询（z.ai 和智谱两个端点同属一个账号体系，个人版与
  团队版接口在两个端点上都可用）。
- 旧版 `api_key` + `fallback_keys` 写法仍然兼容，`flexgate update` 会
  自动迁移为 `api_keys` 列表（config_version 3 → 4）。

## Settings Import

`flexgate settings import` 会扫描 `~/.claude/settings.json*`，从每个文件中提取 `ANTHROPIC_BASE_URL` 和 `ANTHROPIC_AUTH_TOKEN`，自动写入 config.yaml 的 providers 部分。

文件名与 provider 名称的映射规则：
- `settings.json` → 根据域名自动推断（如含 `z.ai` → `zai`、含 `bigmodel` → `zhipu`）
- `settings.json.zai` → provider 名 `zai`
- `settings.json.minimax` → provider 名 `minimax`
- `settings.json.bak.*` → 跳过（备份文件）

适合场景：你有多套 Claude Code 配置文件，想要快速将凭证合并到网关中统一管理。

## Settings Apply

`flexgate settings apply` 会：
1. 读取 config.yaml 中的 `server` 和 `claude_settings`
2. 备份当前 `~/.claude/settings.json` 为 `settings.json.bak.{timestamp}`
3. 生成新的 settings.json，将 `ANTHROPIC_BASE_URL` 指向本地网关
4. 保留原有的 `permissions` 等非 env 字段

生成的 settings.json 示例：

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:8765",
    "ANTHROPIC_AUTH_TOKEN": "gateway",
    "API_TIMEOUT_MS": "3000000",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-4-7",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-4-6",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "claude-haiku-4-5"
  },
  "permissions": {
    "defaultMode": "bypassPermissions"
  }
}
```

`ANTHROPIC_AUTH_TOKEN` 值任意但不能为空，网关会替换为对应 provider 的 key。

## 环境变量

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `FLEXGATE_CONFIG` | `~/.flexgate/config.yaml` | 覆盖配置文件路径 |

## 注意事项

- 配置默认存放在 `~/.flexgate/`，全局安装后可在任意目录管理 systemd 用户服务
- Linux 持久化运行统一使用 `flexgate service`；不要额外启动独立后台进程
- `config.yaml` 已加入 `.gitignore`，不会被提交到 Git
- 请使用 `config.yaml.template` 作为参考模板
- 如果 API 密钥曾经被推送到远程仓库，请立即轮换（rotate）该密钥
