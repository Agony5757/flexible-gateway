# 用量查询

`flexgate usage` 默认查询所有**有用量查询接口（专用适配器）**的 key；
没有 key 可用用量接口的平台/key（小米 MiMo、未知平台、未配 `admin_key` 的
OpenAI 普通推理 key）默认**不发起查询**（终端只打印一行说明，`--json` 里
列入 `no_api_providers`），只有加 `--force` 才会用 minimal probe 去查它们。
`flexgate status` 的用量段仍查询每个 key（含 probe）。
两者的第一行都会显示本地系统时间（`usage` 单独一行；`status` 附在首行
版本号旁），标注本次快照的生成时刻。
默认输出**统一摘要**：每个 key 一行，包含套餐名、5 小时窗口余额百分比、
周窗口余额百分比、5 小时窗口剩余时间（距重置的倒计时）和周用量剩余时间。
窗口百分比一律带 **`remaining` / `used` 标签**，不再需要猜数字是剩余还是
已用：默认显示剩余量（`--remain`），`flexgate usage --used` 改为显示已用量
（= 100 − 剩余）。`--verbose` 才显示各适配器的原始明细。

各平台的查询方式差异很大（有的平台根本没有可用的接口），flexgate 按
`base_url` 自动选择适配器；GLM 平台（z.ai / bigmodel.cn）还结合 key 条目
是否配置 `organization`/`project` 区分个人版和团队版：

| 平台 | 查询方式 | 说明 |
|------|----------|------|
| MiniMax（api.minimaxi.com / api.minimax.io） | `GET /v1/api/openplatform/coding_plan/remains`（Bearer 认证，复用 provider key） | 优先读取文本池 `general` 的五小时和周剩余百分比；兼容旧池 `MiniMax-M*`。仅有次数时按 `*_usage_count / *_total_count` 算剩余比例，已用次数为总数减剩余次数。 |
| Kimi Code（api.kimi.com） | `GET {base}/v1/usages`（Bearer 认证，复用 provider key） | 未公开文档、与 Kimi Code CLI `/usage` 相同的接口。Kimi 已取消周限额：5 小时窗口读 `usages.limit_5h` 的 `used_ratio`/`reset_time`（计数文本取 `limits[]`），长周期窗口取 `limit_month_code`（Code 月度）与 `limit_month_total`（会员月度总额）中**剩余更少**者作为月度配额，摘要标签显示为 `monthly`（任一额度到顶都会限制使用）。仅无 `usages` 字段的旧版响应才把外层 `usage` 当周配额解析 |
| GLM 个人版（api.z.ai / open.bigmodel.cn） | `GET /api/monitor/usage/quota/limit`（Authorization 直接带 key） | 未公开文档、但 z.ai 官方 coding 插件在用的接口，返回各窗口已用百分比与重置时间。z.ai 和智谱（bigmodel.cn）是同一账号体系，**两个端点都响应**此接口。仅对 GLM Coding Plan 个人订阅有效：按量付费 key 或团队 key 会返回"当前用户不存在coding plan"并退化为 probe（团队 key 需在条目上配 `organization`/`project`） |
| GLM 团队版（api.z.ai / open.bigmodel.cn） | `GET /api/monitor/usage/quota/limit?type=2`，带 `bigmodel-organization`/`bigmodel-project` 头（取自 key 条目的 `organization`/`project` 字段） | 同一 monitor 接口的团队版变体，返回 5 小时/每周窗口的积分用量（绝对值 + 百分比 + 重置时间）；另查 `querySubscribeDetail` 显示套餐名与有效期。**两个端点都响应**；key 条目未配 `organization`/`project` 时按个人版 key 处理 |
| USTC（api.llm.ustc.edu.cn，LiteLLM） | `GET /key/info`（Bearer 认证） | LiteLLM proxy 自带的 key 信息接口，返回 spend / max_budget / 限速等 |
| DeepSeek（api.deepseek.com） | `GET /user/balance`（Bearer 认证） | 官方文档接口，返回预付费账户余额（总额 = 充值余额 + 未过期赠金，按 CNY/USD 分别列出）；查询本身不消耗余额。余额不属于窗口配额，统一摘要在 key 旁直接显示总额（如 `balance 489.61 CNY`），充值/赠金明细见 `--verbose` |
| OpenAI（api.openai.com） | `GET /v1/organization/costs` + `GET /v1/organization/spend_limit`（Bearer 认证，使用 key 条目可选的 `admin_key`） | 官方组织管理接口，显示本月至今的组织消费、月度硬性消费上限及距离上限的剩余量。普通推理 key 与 Admin API key 分开保存；`admin_key` 只用于查询，不参与推理。未配置时退化为原生 Responses probe。OpenAI 普通推理 API 不直接暴露预付费账户余额，因此这里显示的是组织消费/上限信息 |
| 小米 MiMo（token-plan-cn.xiaomimimo.com） | **无 key 可用的官方接口**（控制台内部接口需要浏览器 cookie，不采用） | 退化为 minimal probe |
| 其他/未知平台 | minimal probe | anthropic wire 发一条输入 `"hi"`、`max_tokens=128` 的 `/v1/messages` 请求；`wire: responses` 发对应的 `/responses` 请求（`max_output_tokens=128`），验证 key 是否还能正常服务（会消耗极少量额度） |

如果某平台的专用接口调用失败，flexgate 会自动退化为 minimal probe 再试
一次。

## 同一个 key 只查一次

一个 key 同时挂在两个 provider 下时（典型场景：原生 Responses 的
`zai-responses` 与 anthropic wire 的 `zhipu` 共用同一批 key），两个 provider
查询的是同一个账号，会打印两遍同样的额度。flexgate 因此给每个 key 指定
唯一「归属」provider，按以下顺序挑选：

1. 有专用用量接口的 provider 优先于只能 probe 的；
2. anthropic wire 的 provider 优先于 `wire: responses` 的；
3. 配置文件中的先后顺序。

未被归属的 provider 不再查询，也不在终端输出中显示。
`flexgate usage --json` / `status --json` 的 `usage.duplicates` 字段仍给出
同样的映射（provider → 已展示这些 key 的 provider 列表）。占位符 key 不参与
去重（本地状态，不发请求）。

显式指定 `--provider` / `--key` 时，去重只在本次筛选范围内进行：因此即使某
provider 的 key 平时归属另一个 provider（如 `zai-resp` 与 `zhipu` 共用 key），
`flexgate usage --provider zai-resp` 也仍会直接查询 `zai-resp` 本身。

## 按 provider / key 筛选与循环查询

```bash
flexgate usage --provider zhipu                 # 只查 zhipu 这个 provider
flexgate usage --provider zhipu --key main      # 只查 zhipu 下 note 为 main 的 key
flexgate usage --provider xiaomi --force        # 该 provider 无用量接口，加 --force 才发 probe
flexgate usage --every 30m                      # 立即查一次，之后每 30 分钟查一次，Ctrl-C 停止
flexgate usage --provider zhipu --every 1h30m   # 筛选与循环可组合
flexgate usage --every 1h30m --json             # 循环模式配合 --json 输出 NDJSON
```

- **`--provider NAME`**：按配置文件里的 provider 名精确筛选；provider 不存在时报错退出
  （exit 1，`--json` 输出 `{"ok": false, "error": ...}`），不发任何请求。
- **`--key NOTE`**：必须与 `--provider` 一起使用，匹配该 provider 下 `api_keys` 条目里
  `note` **完全相等**的 key（不是 key 明文、也不是序号）。找不到对应 note 或只给 `--key`
  不给 `--provider` 都会报错退出（exit 1），不发请求。若多把 key 写了同一个 note，会全部匹配。
- **`--every DURATION`**：支持 `d` / `h` / `m` / `s` 组合（如 `45s`、`30m`、`1h30m`），
  纯数字按秒计（如 `90` = 90 秒）；**最小间隔为 30s**，小于 30s 或格式错误时 argparse
  直接报错退出（exit 2）。
  - 第一轮**立即执行**，之后每轮查询结束后休眠指定间隔再查下一轮（不会并发重叠）。
  - 每轮开始前会重新读取并校验 `config.yaml`，因此循环过程中改配置下一轮即可生效；
    某次重读失败时向 stderr（或 JSON 错误行）打印错误并沿用上次配置继续循环。
  - 按 `Ctrl-C` 干净退出（退出码 0）。
  - 与 `--json` 同用时不输出多行缩进的大 JSON 数组，而是每轮输出**一行紧凑 JSON 对象**
    （NDJSON，并附带 `"every": <秒数>` 字段），方便接 `jq` 或写入日志管道。

:::{caution}
用量查询接口多为平台内部接口，可能随时变动；查询结果仅供参考。
:::

## 统一摘要（默认输出）

```text
2026-10-07 19:59:42

Usage (timeout 15s per key)
  zhipu
    ✓ #1 cbc4***sL7n [main]  plan pro   5h remaining 88% · 4h 36m   weekly remaining 81% · 6d 16h 15m
    ✓ #2 302b***RLBh [gsj]   plan max   5h remaining 100% · —   weekly remaining 99% · 6d 17h 46m
  deepseek
    ✓ #1 sk-c***9e13 [official]  balance 489.61 CNY
  ustc
    ✗ #1 sk-G***jJYg  LiteLLM /key/info failed (ConnectError: ); probe: ConnectError:
```

- **plan**：套餐名（GLM 个人版的 pro/max、GLM 团队版的套餐名、Kimi 的会员等级）；
  平台不提供时显示 `—`。
- **5h / weekly 百分比**：带 `remaining`（剩余）标签的窗口百分比
  （Kimi Code 因周限额已取消，第二列标签为 `monthly`，显示月度配额）；
  `flexgate usage --used` 换成带 `used` 标签的已用百分比（= 100 − 剩余），
  `--remain`（默认）与 `--used` 互斥。颜色始终按**剩余**量警示：
  剩余 ≤25% 黄色、≤10% 红色（`--used` 视图下即已用 ≥75% / ≥90%）。
- **倒计时**：距窗口重置的剩余时间。`--time-format` 控制格式：
  - `dhm`（默认）：`4d 4h 23m` / `2h 47m` / `23m`
  - `hours`：`52.1h`
  - `minutes`：`3125m`
- 无窗口配额的 key 只显示一行文本：probe / 缓存失败 / LiteLLM 显示方法
  或错误摘要；余额型平台（DeepSeek）显示 `balance 489.61 CNY`；OpenAI 显示
  `org monthly spend … USD · hard-limit remaining … USD`（有硬性上限时）。

### "?" 值的语义

平台有时不返回某项数据（verbose 明细里显示 `?`）。统一摘要按如下处理：

- **余额 `?` → `0%`**：平台没有报余额时按 0 计（如窗口配额字段缺失时）；
  `--used` 视图下相应显示 `100%`。
- **重置时间 `?` → `—`（无倒计时）**：平台没有返回重置时间通常表示
  窗口未激活、没有正在进行的计数（如 z.ai / 智谱 5h 窗口用量为 0 时）。
  JSON 输出中对应字段为 `null`。

## `--verbose`：原始明细

`flexgate usage --verbose`（`flexgate status --verbose` 同理）输出各适配器
的原始逐行信息，与旧版输出一致：

```text
2026-10-07 20:01:15

Usage (timeout 15s per key)
  kimi:
    ✓ key #1 (sk-k***66N6) [ywj]  Kimi Code usages API (unofficial)
        5h window remaining 43/100 (reset 12-24 12:17)
        monthly (code) remaining 29.27% (reset 01-17 22:17)
        monthly (total) remaining 28.07% (reset 01-17 22:17)
  zhipu-team:
    ✓ key #2 (ddb6***oZoj) [zhangsiyi]  zhipu team quota API (unofficial)
        plan: 团队套餐高级版 (until 2026-10-14, auto-renew off)
        5h window: used 264/35000 credits (1%), reset 09-25 14:00
        weekly window: used 93043/155000 credits (60%), reset 09-28 16:17
```

## `--json`：结构化输出

`flexgate usage --json`（以及 `flexgate status --json` 的 `usage` 字段）输出
结构化数据；`--json --verbose` 额外附带每个 key 的 `raw_lines`：

```json
{
  "ok": true,
  "version": "0.10.0",
  "timeout": 15.0,
  "skipped": 0,
  "providers": [
    {
      "provider": "minimax",
      "keys": [
        {
          "index": 1,
          "key": "sk-c***jbgk",
          "note": "main",
          "ok": true,
          "skipped": false,
          "method": "MiniMax coding_plan API",
          "adapter_error": null,
          "plan": null,
          "five_hour": {
            "remaining_percent": 100.0,
            "used_percent": 0.0,
            "remaining_seconds": 9241,
            "reset_at": "2026-10-07T20:00:00+08:00",
            "window_hours": 5.0
          },
          "weekly": {
            "remaining_percent": 99.0,
            "used_percent": 1.0,
            "remaining_seconds": 369241,
            "reset_at": "2026-10-12T00:00:00+08:00"
          }
        }
      ]
    }
  ]
}
```

- 字段语义与统一摘要一致：余额未知 → `remaining_percent: 0.0`
  （`used_percent` 相应为 `100.0`）；重置时间未知 →
  `remaining_seconds`/`reset_at` 为 `null`。
- `used_percent` 恒等于 `100 − remaining_percent`，两个方向都不用再猜。
- DeepSeek 的余额在顶层 `balance` 字段（如 `"487.77 CNY"`，多币种以
  ` · ` 连接）。OpenAI 的组织本月消费/硬性上限剩余量在顶层 `summary`
  字段；它不表示预付费账户余额，`balance` 仍为 `null`。
- 平台额外信息保留在 `window_hours`（如 5.0）和 `used`（已用/总量文本，
  如 `"264/35000 credits"` 或 `"37/100"`）。
- 长周期窗口默认放在 `weekly`；当平台的长周期不是周配额时（如 Kimi 的月度
  配额），该窗口带有 `"label": "monthly"`，并同时镜像到顶层 `monthly` 字段
  （此时其他平台的 `monthly` 为 `null`），`weekly` 字段保留以兼容旧消费者。
- `flexgate usage --json` 顶层另有 `"force"` 和 `"no_api_providers"` 字段：
  后者列出因无专用用量接口且未加 `--force` 而整体未查询的 provider 名
  （`--every` + `--json` 的 NDJSON 行里还含 `"every"`）。
- key 一律掩码显示，永不输出明文。

## 查询失败缓存与 `--force`

用量查询中**报错的 key**（彻底失败，或专用接口报错但 probe 证明 key 仍
可用）会记录到 `~/.flexgate/usage-cache.json`（只存按 `base_url` 作用域
的 sha256 指纹和结果文本，不存 key 明文——同一把 key 配在多个端点
provider 下时缓存互不影响），此后 `flexgate status` / `flexgate usage`
默认**跳过**这些 key——不再发起任何网络请求，直接显示缓存的错误和一行
提示：

```text
2026-10-07 20:02:33

Usage (timeout 15s per key)
  2 key(s) skipped — last check failed (recheck with: flexgate usage --force)
  zai
    ✓ key #1 (9f2c***abCD)  cached (15s ago)
        z.ai coding-plan quota API (unofficial) failed (platform error: 当前用户不存在coding plan); probe: key can serve glm-5.3
        recheck with: flexgate usage --force
  ustc
    ✗ key #1 (sk-G***jJYg)  cached failure (8s ago)
        LiteLLM /key/info failed (ConnectError: ); probe: ConnectError:
        recheck with: flexgate usage --force
```

- 跳过的 key 按**上次结果**显示状态：key 仍可用的显示暗色 ✓ +
  `cached (… ago)`，彻底失败的显示暗色 ✗ + `cached failure (… ago)`。
- `flexgate usage --force` 忽略缓存、重新查询并更新缓存；同时它还会包含
  默认跳过的**无用量接口 key**（用 minimal probe 查询），即 `--force` =
  重查缓存失败 + 探测无接口平台。重查干净成功（无任何报错）的 key 会自动
  清除缓存条目，恢复默认实时查询。
- 占位符 key（未填写的默认值）不会进入缓存。

## 新增平台适配器

平台适配器登记在 `flexgate/usage.py` 的 `_ADAPTERS` 列表中：每条是
`(url 子串, 适配器协程, 方法标签)`，首个命中生效。GLM（z.ai /
bigmodel.cn）单独登记在 `_GLM_MARKERS`：按 key 条目是否配置
`organization`/`project` 选择个人版（`_usage_glm_personal`）或团队版
（`_usage_glm_team`）适配器，两个端点共用。已知没有 key 可用接口的平台
放入 `_PROBE_ONLY_MARKERS`，直接走 probe，避免浪费一次失败的 HTTP 请求。
