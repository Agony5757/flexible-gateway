"""Single-page frontend for the built-in Flexgate config UI (``/config``).

Kept separate from :mod:`flexgate.configui` so the backend handlers stay
readable.  No build step: plain HTML/CSS/JS embedded in the package.  The
page is bilingual (中文 / English) and ships a light/dark theme switch; both
preferences are stored in ``localStorage``.
"""

HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:,">
<title>Flexgate 配置</title>
<style>
:root{color-scheme:light;--bg:#f4f5f7;--card:#fff;--text:#1f2328;--muted:#6b7280;--line:#e5e7eb;--accent:#2563eb;--accent-soft:#eff6ff;--ok:#16a34a;--warn:#d97706;--err:#dc2626;--radius:12px;--hover:#f9fafb;--code-bg:#f3f4f6;--chip-bg:#fafafa;--ok-soft:#dcfce7;--err-soft:#fee2e2;--danger-border:#fecaca;--primary-disabled:#93c5fd;--input-bg:#fff;--toast-bg:#111827;--log-bg:#0f172a;--log-text:#e2e8f0;--shadow:0 20px 50px rgba(0,0,0,.25)}
[data-theme="dark"]{color-scheme:dark;--bg:#0f1115;--card:#161a21;--text:#e6e9ef;--muted:#9aa4b2;--line:#2a313c;--accent:#3b82f6;--accent-soft:#1e293b;--ok:#4ade80;--warn:#fbbf24;--err:#f87171;--hover:#1e242d;--code-bg:#222832;--chip-bg:#1b2029;--ok-soft:#14331f;--err-soft:#3b1a1a;--danger-border:#7f1d1d;--primary-disabled:#1e3a5f;--input-bg:#11151b;--toast-bg:#1f2937;--log-bg:#0b0f17;--log-text:#cbd5e1;--shadow:0 20px 50px rgba(0,0,0,.6)}
*{box-sizing:border-box}
body{margin:0;font:14px/1.5 -apple-system,"Segoe UI","Microsoft YaHei",system-ui,sans-serif;background:var(--bg);color:var(--text)}
header{position:sticky;top:0;z-index:10;display:flex;align-items:center;gap:16px;padding:14px 24px;background:var(--card);border-bottom:1px solid var(--line)}
.brand{font-size:18px;font-weight:700}
.brand small{font-weight:400;color:var(--muted);margin-left:8px;font-size:12px}
.grow{flex:1}
button{font:inherit;border:1px solid var(--line);background:var(--card);color:var(--text);border-radius:8px;padding:6px 12px;cursor:pointer}
button:hover{background:var(--hover)}
button:disabled{opacity:.55;cursor:not-allowed}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
button.primary:hover{background:#1d4ed8}
button.primary:disabled{background:var(--primary-disabled);border-color:var(--primary-disabled)}
button.danger{color:var(--err);border-color:var(--danger-border)}
button.small{padding:2px 8px;font-size:12px}
nav.tabs{display:flex;gap:6px;padding:12px 24px 0;background:var(--card);border-bottom:1px solid var(--line)}
nav.tabs button{border:none;border-radius:8px 8px 0 0;padding:8px 16px;background:transparent;color:var(--muted);border-bottom:2px solid transparent}
nav.tabs button.active{color:var(--accent);border-bottom-color:var(--accent);font-weight:600}
main{padding:20px 24px 60px;max-width:1100px;margin:0 auto}
.tabpane{display:none}.tabpane.active{display:block}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);padding:16px;margin-bottom:14px}
.card h3{margin:0 0 6px;font-size:15px}
.muted{color:var(--muted)}
code{background:var(--code-bg);padding:1px 5px;border-radius:4px;font-size:12px}
.badge{display:inline-block;background:var(--accent-soft);color:var(--accent);border-radius:999px;padding:1px 8px;font-size:11px;margin-left:6px}
.badge.gray{background:var(--code-bg);color:var(--muted)}
.badge.ok{background:var(--ok-soft);color:var(--ok)}
.badge.err{background:var(--err-soft);color:var(--err)}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}
.chip{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--line);border-radius:999px;padding:2px 8px;font-size:12px;background:var(--chip-bg)}
.keyrow{display:flex;gap:8px;align-items:center;margin-top:4px;font-family:ui-monospace,Consolas,monospace;font-size:12px}
.provider-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:14px}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
input[type=text],input[type=number],select,textarea{font:inherit;border:1px solid var(--line);border-radius:8px;padding:6px 10px;background:var(--input-bg);color:var(--text)}
textarea{width:100%;font-family:ui-monospace,Consolas,monospace;font-size:12px}
label.field{display:block;margin-bottom:12px;font-size:13px}
label.field > span{display:block;margin-bottom:4px;color:var(--muted);font-size:12px}
label.field input[type=text],label.field select{width:100%}
.hint{font-size:12px;color:var(--muted);margin-top:4px}
.route-row{display:grid;grid-template-columns:34px minmax(200px,1.3fr) 150px minmax(180px,1.1fr) auto;gap:8px;align-items:center;padding:8px;border:1px solid var(--line);border-radius:10px;margin-bottom:8px;background:var(--card)}
.tier-row{display:grid;grid-template-columns:minmax(150px,180px) 1fr 1fr auto;gap:10px;align-items:center;padding:10px 0;border-bottom:1px solid var(--line)}
.tier-row:last-child{border-bottom:none}
.tier-row select{width:100%}
.tier-note{grid-column:1/-1;font-size:12px;color:var(--muted);margin-top:-4px}
.tier-warn{grid-column:1/-1;font-size:12px;color:var(--warn)}
details#advanced-routes{margin-top:14px}
details#advanced-routes summary{cursor:pointer;color:var(--muted);user-select:none}
.route-row .idx{color:var(--muted);text-align:center}
.route-row input[type=text],.route-row select{width:100%}
.route-row .acts{display:flex;gap:4px}
#modal-backdrop{position:fixed;inset:0;background:rgba(15,23,42,.45);display:none;align-items:flex-start;justify-content:center;padding:40px 16px;z-index:50;overflow:auto}
#modal-backdrop.open{display:flex}
.modal{background:var(--card);border-radius:14px;width:min(700px,100%);padding:20px;box-shadow:var(--shadow)}
.modal h2{margin:0 0 14px;font-size:17px}
.modal-actions{display:flex;justify-content:flex-end;gap:8px;margin-top:16px}
pre.log{background:var(--log-bg);color:var(--log-text);padding:14px;border-radius:10px;overflow:auto;max-height:62vh;font-size:12px;line-height:1.55;white-space:pre-wrap;word-break:break-all}
#toast{position:fixed;right:20px;bottom:20px;z-index:100;display:flex;flex-direction:column;gap:8px}
.toast{background:var(--toast-bg);color:#fff;padding:10px 14px;border-radius:10px;border:1px solid var(--line);box-shadow:0 8px 20px rgba(0,0,0,.2);max-width:440px;font-size:13px}
.toast.err{background:var(--err)} .toast.ok{background:#15803d}
table.kv{border-collapse:collapse;width:100%;font-size:13px}
table.kv td{padding:5px 8px;border-bottom:1px solid var(--line);vertical-align:top;word-break:break-all}
table.kv td:first-child{color:var(--muted);width:190px}
@media (max-width:760px){
  header{flex-wrap:wrap;padding:12px 12px;gap:8px}
  .brand{font-size:16px}
  .brand small{display:none}
  main{padding:12px 10px 50px}
  nav.tabs{padding:8px 10px 0;overflow-x:auto;white-space:nowrap}
  nav.tabs button{padding:8px 10px}
  .provider-grid{grid-template-columns:1fr}
  .route-row{grid-template-columns:1fr;gap:6px;padding:10px}
  .route-row .idx{text-align:left}
  .route-row .acts{justify-content:flex-end}
  .tier-row{grid-template-columns:1fr;gap:6px;padding:12px 0}
  .modal{padding:14px}
  #toast{left:10px;right:10px;top:8px;bottom:auto;z-index:200}
  .toast{max-width:none;text-align:center;box-shadow:0 8px 24px rgba(0,0,0,.35)}
  table.kv td:first-child{width:110px}
}
</style>
</head>
<body>
<header>
  <div class="brand"><span data-i18n="brand_title">Flexgate 配置</span> <small><span data-i18n="brand_sub">本地网关</span> · <span id="addr"></span></small></div>
  <div class="grow"></div>
  <span id="dirty-indicator" class="muted" style="font-size:12px"></span>
  <button id="lang-btn" title="切换语言 / Switch language">EN</button>
  <button id="theme-btn" title="切换白天/夜间主题">🌙 夜间</button>
  <button id="save-btn" class="primary" disabled data-i18n="save_apply">保存并应用</button>
</header>
<nav class="tabs" id="tabs">
  <button data-tab="providers" class="active" data-i18n="tab_providers">模型供应商</button>
  <button data-tab="routes" data-i18n="tab_routes">模型路由</button>
  <button data-tab="claude" data-i18n="tab_claude">Claude Code</button>
  <button data-tab="logs" data-i18n="tab_logs">运行日志</button>
</nav>
<main>
  <section id="pane-providers" class="tabpane active">
    <div class="row" style="margin-bottom:12px">
      <div class="muted" data-i18n="providers_intro">上游模型供应商（Anthropic 兼容端点）。API Key 只保存在本机配置文件中，页面里只显示打码值。</div>
      <div class="grow"></div>
      <button id="add-provider-btn" class="primary" data-i18n="add_provider">+ 新增供应商</button>
    </div>
    <div id="providers-list" class="provider-grid"></div>
  </section>

  <section id="pane-routes" class="tabpane">
    <div class="card">
      <div class="muted" data-i18n-html="routes_intro_html">给 Claude Code 的每个档位选好「供应商 + 模型」即可，<b>不需要懂正则</b>。每个档位对应一条独立的内置规则、互不重叠，改哪个都只影响它自己，不会打架。改完点右上角「保存并应用」。</div>
    </div>
    <div class="card">
      <h3><span data-i18n="tier_card_title">档位快捷设置</span> <span class="muted" style="font-weight:400;font-size:12px" data-i18n="tier_card_sub">Fable 是默认档；Opus 高质量；Sonnet 均衡；Haiku 快速</span></h3>
      <div id="tier-simple"></div>
      <div class="hint" data-i18n-html="routes_hint_html">点每行右侧「获取模型列表」可从供应商 API 拉取它当前提供的完整模型 ID（自动附带每个模型的 <code>[1M]</code> 后缀变体），再在下拉里选择。部分上游不识别带 <code>[1M]</code> 的名字时，选回不带后缀的 ID 即可。需要手动为某个档位追加专用模型名、或做“同一模型多家互备（池路由）”等高级玩法时，才展开下面的高级设置。</div>
    </div>
    <details id="advanced-routes">
      <summary data-i18n="advanced_summary">高级：自定义路由（正则）— 不懂正则不要改</summary>
      <div class="card" style="margin-top:10px">
        <div class="muted" data-i18n-html="advanced_desc_html">网关按从上到下的顺序用<b>正则</b>匹配请求里的 model 字段，<b>第一条命中生效</b>；<code>.*</code> 放最后兜底。上面的档位快捷设置会自动修改这里的对应规则。</div>
      </div>
      <div id="routes-list"></div>
      <button id="add-route-btn" data-i18n="add_route">+ 添加路由</button>
    </details>
  </section>

  <section id="pane-claude" class="tabpane">
    <div class="card">
      <h3><span data-i18n="claude_current_title">当前 Claude Code 设置</span> <span class="muted" id="claude-path" style="font-weight:400;font-size:12px"></span></h3>
      <table class="kv" id="claude-current"></table>
    </div>
    <div class="card">
      <h3 data-i18n="claude_write_title">网关写入 Claude Code 的默认模型</h3>
      <div class="hint" data-i18n-html="claude_hint_html">这些值会写入 <code>~/.claude/settings.json</code> 的 <code>ANTHROPIC_DEFAULT_*_MODEL</code>，需与“模型路由”里的正则匹配（例如 <code>claude-opus-4-7</code> 命中 <code>^claude-opus</code>）。在模型名后加 <code>[1m]</code> 可让 Claude Code 按 1M 上下文处理。</div>
      <div class="row" style="margin-top:12px">
        <label class="field" style="flex:1"><span data-i18n="label_opus_model">Opus 模型</span><input type="text" id="cs-opus"></label>
        <label class="field" style="flex:1"><span data-i18n="label_sonnet_model">Sonnet 模型</span><input type="text" id="cs-sonnet"></label>
      </div>
      <div class="row">
        <label class="field" style="flex:1"><span data-i18n="label_haiku_model">Haiku 模型</span><input type="text" id="cs-haiku"></label>
        <label class="field" style="flex:1"><span data-i18n="label_timeout">API 超时 (ms)</span><input type="number" id="cs-timeout"></label>
      </div>
      <div class="row">
        <label class="field" style="flex:1"><span data-i18n="label_subagent_model">Subagent 模型</span><select id="cs-subagent"></select></label>
      </div>
      <div class="hint" data-i18n-html="subagent_hint_html">Claude Code 的 Agent/Task 子代理使用的模型（写入 <code>~/.claude/settings.json</code> 的 <code>CLAUDE_CODE_SUBAGENT_MODEL</code>）。选好后点下方「保存并写入 Claude Code 设置」生效；选「跟随默认」则删除该 env，由 Claude Code 自身决定。</div>
      <div class="row">
        <button id="apply-claude-btn" class="primary" data-i18n="apply_claude_btn">保存并写入 Claude Code 设置</button>
        <span class="hint" id="apply-result"></span>
      </div>
      <div class="hint" data-i18n-html="claude_bottom_hint_html">提示：Fable 档位的 model 设置（<code>ANTHROPIC_DEFAULT_FABLE_MODEL</code> 等）由本机已有配置保留；这里只管理 opus / sonnet / haiku 三个档位。</div>
    </div>
  </section>

  <section id="pane-logs" class="tabpane">
    <div class="row" style="margin-bottom:10px">
      <span class="muted" id="log-path"></span>
      <div class="grow"></div>
      <button id="refresh-log-btn" data-i18n="refresh">刷新</button>
    </div>
    <pre class="log" id="log-box">加载中…</pre>
  </section>
</main>

<div id="modal-backdrop"><div class="modal">
  <h2 id="modal-title" data-i18n="modal_add_provider">新增供应商</h2>
  <label class="field"><span data-i18n="pf_name_label">名称（唯一标识，路由里引用它）</span><input type="text" id="pf-name"></label>
  <label class="field"><span data-i18n="pf_base_label">Base URL</span><input type="text" id="pf-base" placeholder="https://api.example.com/anthropic"></label>
  <div class="row">
    <label class="field" style="flex:1"><span data-i18n="pf_wire_label">协议 (wire)</span><select id="pf-wire"><option value="anthropic">anthropic (/v1/messages)</option><option value="responses">responses (/responses)</option></select></label>
    <label class="field" style="flex:1"><span data-i18n="pf_models_label">模型列表（每行一个）</span><textarea id="pf-models" rows="3"></textarea></label>
  </div>
  <label class="field"><span data-i18n-html="pf_keys_label_html">API Keys（每行一个：<code>key</code> 或 <code>key | 备注</code>；已保存的显示为打码值，保持原样即可）</span><textarea id="pf-keys" rows="4"></textarea></label>
  <label class="row" style="margin-top:-6px;margin-bottom:6px"><input type="checkbox" id="pf-proxy"> <span class="muted" data-i18n="pf_proxy_label">自动检测本地代理 (use_proxy)</span></label>
  <div class="row" style="margin-top:6px">
    <button id="pf-test-btn" data-i18n="pf_test_btn">测试连接</button>
    <span class="hint" id="pf-test-result"></span>
  </div>
  <div class="modal-actions">
    <button id="pf-cancel-btn" data-i18n="cancel">取消</button>
    <button id="pf-save-btn" class="primary" data-i18n="ok">确定</button>
  </div>
</div></div>

<div id="toast"></div>
<script>
const $ = (s, root) => (root || document).querySelector(s);
const $$ = (s, root) => Array.from((root || document).querySelectorAll(s));

const I18N = {
  zh: {
    doc_title: 'Flexgate 配置',
    brand_title: 'Flexgate 配置',
    brand_sub: '本地网关',
    save_apply: '保存并应用',
    theme_dark: '🌙 夜间',
    theme_light: '☀️ 白天',
    theme_title_to_dark: '切换到夜间主题',
    theme_title_to_light: '切换到白天主题',
    lang_title: '切换语言 / Switch language',
    dirty: '有未保存的修改',
    tab_providers: '模型供应商',
    tab_routes: '模型路由',
    tab_claude: 'Claude Code',
    tab_logs: '运行日志',
    providers_intro: '上游模型供应商（Anthropic 兼容端点）。API Key 只保存在本机配置文件中，页面里只显示打码值。',
    add_provider: '+ 新增供应商',
    providers_empty: '还没有供应商，点右上角“新增供应商”。',
    edit: '编辑',
    delete: '删除',
    test: '测试',
    testing: '测试中…',
    delete_in_use: '有路由正在引用供应商 “{0}”，请先修改路由再删除',
    delete_confirm: '确定删除供应商 “{0}”？',
    modal_add_provider: '新增供应商',
    modal_edit_provider: '编辑供应商 · {0}',
    pf_name_label: '名称（唯一标识，路由里引用它）',
    pf_base_label: 'Base URL',
    pf_wire_label: '协议 (wire)',
    pf_models_label: '模型列表（每行一个）',
    pf_keys_label_html: 'API Keys（每行一个：<code>key</code> 或 <code>key | 备注</code>；已保存的显示为打码值，保持原样即可）',
    pf_proxy_label: '自动检测本地代理 (use_proxy)',
    pf_test_btn: '测试连接',
    cancel: '取消',
    ok: '确定',
    err_name_chars: '供应商名称只能包含字母、数字、_ - .',
    err_base_url: 'Base URL 必须以 http:// 或 https:// 开头',
    err_models_required: '至少填写一个可用模型',
    err_keys_required: '至少填写一个 API Key',
    err_provider_exists: '已存在同名供应商：{0}',
    err_need_models: '请先填写模型列表',
    err_need_key: '请先填写 API Key',
    routes_intro_html: '给 Claude Code 的每个档位选好「供应商 + 模型」即可，<b>不需要懂正则</b>。每个档位对应一条独立的内置规则、互不重叠，改哪个都只影响它自己，不会打架。改完点右上角「保存并应用」。',
    tier_card_title: '档位快捷设置',
    tier_card_sub: 'Fable 是默认档；Opus 高质量；Sonnet 均衡；Haiku 快速',
    routes_hint_html: '点每行右侧「获取模型列表」可从供应商 API 拉取它当前提供的完整模型 ID（自动附带每个模型的 <code>[1M]</code> 后缀变体），再在下拉里选择。部分上游不识别带 <code>[1M]</code> 的名字时，选回不带后缀的 ID 即可。选中带 <code>[1M]</code> 的模型变体后，保存时会自动给 Claude Code 对应档位的模型名也加上 <code>[1m]</code>，让本地按 1M 上下文处理（这个后缀只给 Claude Code 看，网关发给供应商前会自动剥离）。需要手动为某个档位追加专用模型名、或做“同一模型多家互备（池路由）”等高级玩法时，才展开下面的高级设置。',
    advanced_summary: '高级：自定义路由（正则）— 不懂正则不要改',
    advanced_desc_html: '网关按从上到下的顺序用<b>正则</b>匹配请求里的 model 字段，<b>第一条命中生效</b>；<code>.*</code> 放最后兜底。上面的档位快捷设置会自动修改这里的对应规则。',
    add_route: '+ 添加路由',
    routes_empty: '还没有路由。',
    route_pattern_placeholder: '匹配 model 的正则，如 ^claude-opus',
    route_pattern_title: '正则表达式，匹配发给网关的 model 字段',
    route_model_placeholder: '上游模型名（留空用首个模型）',
    route_preserve: '原样转发模型名',
    move_up: '上移',
    move_down: '下移',
    badge_fallback: '兜底',
    badge_regex_error: '正则错误',
    badge_custom: '自定义',
    provider_missing_suffix: '（不存在）',
    tier_fable: 'Fable 档（默认）',
    tier_opus: 'Opus 档',
    tier_sonnet: 'Sonnet 档',
    tier_haiku: 'Haiku 档',
    tier_fable_desc: '默认模型档位',
    tier_opus_desc: '高质量任务',
    tier_sonnet_desc: '均衡通用',
    tier_haiku_desc: '快速轻量',
    select_provider_placeholder: '— 选择供应商 —',
    pick_provider_first: '（先选供应商）',
    custom_suffix: '（自定义）',
    provider_default_named: '（供应商默认：{0}）',
    provider_default: '（供应商默认）',
    fetch_models: '获取模型列表',
    fetch_models_title: '从供应商 API 获取当前可用模型完整 ID 列表（自动附带每个模型的 [1M] 后缀变体）',
    tier_not_set_rule: '未单独设置：当前请求会落到第 {0} 条规则（{1}）',
    tier_not_set_none: '未单独设置：当前没有规则匹配，将走兜底或报错',
    tier_shadow_warning: '⚠ 第 {0} 条规则（{1}）会先匹配这个档位，导致这条档位规则不生效',
    tier_need_provider: '请先为这个档位选择供应商',
    tier_fetching: '正在从 {0} 获取模型列表…',
    tier_fetched: '已获取 {0} 个模型（含 [1M] 后缀变体）',
    tier_fetch_failed: '获取失败：{0}',
    toast_models_updated: '已更新 {0} 的模型列表：{1} 个模型',
    claude_current_title: '当前 Claude Code 设置',
    claude_write_title: '网关写入 Claude Code 的默认模型',
    claude_hint_html: '这些值会写入 <code>~/.claude/settings.json</code> 的 <code>ANTHROPIC_DEFAULT_*_MODEL</code>，需与“模型路由”里的正则匹配（例如 <code>claude-opus-4-7</code> 命中 <code>^claude-opus</code>）。在模型名后加 <code>[1m]</code> 可让 Claude Code 按 1M 上下文处理；保存时 <code>[1m]</code> 会根据「模型路由」里所选模型是否带 <code>[1M]</code> 自动同步。',
    label_opus_model: 'Opus 模型',
    label_sonnet_model: 'Sonnet 模型',
    label_haiku_model: 'Haiku 模型',
    label_timeout: 'API 超时 (ms)',
    label_subagent_model: 'Subagent 模型',
    subagent_hint_html: 'Claude Code 的 Agent/Task 子代理使用的模型（写入 <code>~/.claude/settings.json</code> 的 <code>CLAUDE_CODE_SUBAGENT_MODEL</code>，并自动设置 <code>CLAUDE_CODE_SUBAGENT_MODEL_FORCE=1</code>，强制所有 subagent 都走这个档位，不被子代理定义里的 model 覆盖）。选好后点下方「保存并写入 Claude Code 设置」生效；选「跟随默认」会同时移除这两个 env。',
    subagent_default_option: '跟随默认（不设置）',
    subagent_tier_option: '{0} → {1}',
    subagent_not_set: '未单独设置',
    subagent_custom_suffix: '（自定义）',
    save_failed_alert: '保存失败：{0}',
    saving_status: '正在保存…',
    saved_status: '已保存并生效',
    apply_claude_btn: '保存并写入 Claude Code 设置',
    claude_bottom_hint_html: '提示：Fable 档位的 model 设置（<code>ANTHROPIC_DEFAULT_FABLE_MODEL</code> 等）由本机已有配置保留；这里只管理 opus / sonnet / haiku 三个档位。',
    kv_status: '状态',
    kv_no_settings: '未找到 settings.json',
    kv_empty: '(空)',
    kv_set: '已设置',
    kv_unset: '未设置',
    kv_default_model: '默认 model 设置',
    kv_display_name: '  → 显示名：',
    kv_tier: '{0} 档',
    kv_read_error: '读取错误',
    apply_writing: '正在写入…',
    apply_written: '已写入 {0}',
    backup_suffix: '（备份：{0}）',
    toast_claude_written: '已写入 Claude Code 设置',
    refresh: '刷新',
    loading: '加载中…',
    log_missing_suffix: '（文件不存在，可能未用启动脚本运行）',
    log_empty: '(暂无日志)',
    log_read_failed: '读取日志失败：{0}',
    toast_saved: '已保存并生效',
    toast_1m_synced: '已同步 Claude Code 的 1M 上下文标记（{0} 项）',
    toast_1m_sync_error: '同步 Claude Code 设置失败：{0}',
    server_error: '服务器返回异常 ({0})',
    request_failed: '请求失败 ({0})'
  },
  en: {
    doc_title: 'Flexgate Config',
    brand_title: 'Flexgate Config',
    brand_sub: 'local gateway',
    save_apply: 'Save & Apply',
    theme_dark: '🌙 Dark',
    theme_light: '☀️ Light',
    theme_title_to_dark: 'Switch to dark theme',
    theme_title_to_light: 'Switch to light theme',
    lang_title: 'Switch language / 切换语言',
    dirty: 'Unsaved changes',
    tab_providers: 'Providers',
    tab_routes: 'Routing',
    tab_claude: 'Claude Code',
    tab_logs: 'Logs',
    providers_intro: 'Upstream model providers (Anthropic-compatible endpoints). API keys live only in the local config file and are shown masked on this page.',
    add_provider: '+ Add provider',
    providers_empty: 'No providers yet. Click “+ Add provider” above.',
    edit: 'Edit',
    delete: 'Delete',
    test: 'Test',
    testing: 'Testing…',
    delete_in_use: 'Provider “{0}” is still referenced by a route. Update the route first.',
    delete_confirm: 'Delete provider “{0}”?',
    modal_add_provider: 'Add provider',
    modal_edit_provider: 'Edit provider · {0}',
    pf_name_label: 'Name (unique id, referenced by routes)',
    pf_base_label: 'Base URL',
    pf_wire_label: 'Protocol (wire)',
    pf_models_label: 'Models (one per line)',
    pf_keys_label_html: 'API Keys (one per line: <code>key</code> or <code>key | note</code>; saved keys are masked — leave them as-is)',
    pf_proxy_label: 'Auto-detect local proxy (use_proxy)',
    pf_test_btn: 'Test connection',
    cancel: 'Cancel',
    ok: 'OK',
    err_name_chars: 'Provider name may only contain letters, digits, _ - .',
    err_base_url: 'Base URL must start with http:// or https://',
    err_models_required: 'Add at least one model',
    err_keys_required: 'Add at least one API key',
    err_provider_exists: 'A provider named {0} already exists',
    err_need_models: 'Enter the model list first',
    err_need_key: 'Enter an API key first',
    routes_intro_html: 'Pick a provider + model for each Claude Code tier — <b>no regex needed</b>. Each tier has its own built-in, non-overlapping rule, so changing one never conflicts with the others. Click “Save &amp; Apply” when done.',
    tier_card_title: 'Tier shortcuts',
    tier_card_sub: 'Fable = default; Opus = high quality; Sonnet = balanced; Haiku = fast',
    routes_hint_html: 'Click “Fetch models” on a row to pull the provider\'s current model IDs from its API (each gets an automatic <code>[1M]</code> suffix variant), then pick one from the dropdown. If an upstream rejects the <code>[1M]</code> name, pick the plain ID instead. Choosing a <code>[1M]</code> variant also adds <code>[1m]</code> to the matching Claude Code tier model on save, so Claude Code uses a 1M context window (the suffix is only read by Claude Code and is stripped before calling providers). Only expand the advanced section below for manual regex rules or pooled multi-provider failover.',
    advanced_summary: "Advanced: custom routes (regex) — don't touch if you don't know regex",
    advanced_desc_html: "The gateway matches the request's model field against these <b>regex</b> patterns top to bottom; <b>the first match wins</b>; <code>.*</code> is the last-resort catch-all. The tier shortcuts above edit the matching rules here automatically.",
    add_route: '+ Add route',
    routes_empty: 'No routes yet.',
    route_pattern_placeholder: 'Regex matching model, e.g. ^claude-opus',
    route_pattern_title: 'Regex matched against the model field sent to the gateway',
    route_model_placeholder: 'Upstream model name (empty = first model)',
    route_preserve: 'Pass model name through',
    move_up: 'Move up',
    move_down: 'Move down',
    badge_fallback: 'Fallback',
    badge_regex_error: 'Bad regex',
    badge_custom: 'Custom',
    provider_missing_suffix: ' (missing)',
    tier_fable: 'Fable tier (default)',
    tier_opus: 'Opus tier',
    tier_sonnet: 'Sonnet tier',
    tier_haiku: 'Haiku tier',
    tier_fable_desc: 'Default model tier',
    tier_opus_desc: 'High-quality tasks',
    tier_sonnet_desc: 'Balanced general use',
    tier_haiku_desc: 'Fast & lightweight',
    select_provider_placeholder: '— Select provider —',
    pick_provider_first: '(pick a provider first)',
    custom_suffix: ' (custom)',
    provider_default_named: '(provider default: {0})',
    provider_default: '(provider default)',
    fetch_models: 'Fetch models',
    fetch_models_title: "Fetch the provider's full current model ID list from its API (each with an automatic [1M] suffix variant)",
    tier_not_set_rule: 'Not configured: requests currently fall through to rule #{0} ({1})',
    tier_not_set_none: 'Not configured: no rule matches; requests hit the fallback or fail',
    tier_shadow_warning: '⚠ Rule #{0} ({1}) matches this tier first, so the tier rule has no effect',
    tier_need_provider: 'Select a provider for this tier first',
    tier_fetching: 'Fetching model list from {0}…',
    tier_fetched: 'Fetched {0} models (including [1M] variants)',
    tier_fetch_failed: 'Fetch failed: {0}',
    toast_models_updated: 'Updated model list for {0}: {1} models',
    claude_current_title: 'Current Claude Code settings',
    claude_write_title: 'Default models written to Claude Code',
    claude_hint_html: 'These values are written to <code>ANTHROPIC_DEFAULT_*_MODEL</code> in <code>~/.claude/settings.json</code> and must match the rules on the “Routing” tab (e.g. <code>claude-opus-4-7</code> matches <code>^claude-opus</code>). Appending <code>[1m]</code> tells Claude Code to treat the model as 1M context; on save it is synced automatically from whether the chosen tier model has a <code>[1M]</code> variant.',
    label_opus_model: 'Opus model',
    label_sonnet_model: 'Sonnet model',
    label_haiku_model: 'Haiku model',
    label_timeout: 'API timeout (ms)',
    label_subagent_model: 'Subagent model',
    subagent_hint_html: 'Model used by Claude Code Agent/Task subagents (written to <code>CLAUDE_CODE_SUBAGENT_MODEL</code> in <code>~/.claude/settings.json</code> together with <code>CLAUDE_CODE_SUBAGENT_MODEL_FORCE=1</code>, so every subagent uses this tier and per-agent model overrides are ignored). Pick one and click “Save &amp; write Claude Code settings”; choosing “Follow default” removes both env keys and leaves it to Claude Code.',
    subagent_default_option: 'Follow default (unset)',
    subagent_tier_option: '{0} → {1}',
    subagent_not_set: 'not configured',
    subagent_custom_suffix: ' (custom)',
    save_failed_alert: 'Save failed: {0}',
    saving_status: 'Saving…',
    saved_status: 'Saved and applied',
    apply_claude_btn: 'Save & write Claude Code settings',
    claude_bottom_hint_html: 'Note: the Fable tier settings (e.g. <code>ANTHROPIC_DEFAULT_FABLE_MODEL</code>) stay as already configured on this machine; this section only manages the opus / sonnet / haiku tiers.',
    kv_status: 'Status',
    kv_no_settings: 'settings.json not found',
    kv_empty: '(empty)',
    kv_set: 'set',
    kv_unset: 'not set',
    kv_default_model: 'Default model setting',
    kv_display_name: '  → display name: ',
    kv_tier: '{0} tier',
    kv_read_error: 'Read error',
    apply_writing: 'Writing…',
    apply_written: 'Written to {0}',
    backup_suffix: ' (backup: {0})',
    toast_claude_written: 'Claude Code settings written',
    refresh: 'Refresh',
    loading: 'Loading…',
    log_missing_suffix: ' (file not found — gateway may not have been started by the launcher)',
    log_empty: '(no log yet)',
    log_read_failed: 'Failed to read log: {0}',
    toast_saved: 'Saved and applied',
    toast_1m_synced: 'Synced Claude Code 1M context markers ({0} items)',
    toast_1m_sync_error: 'Failed to sync Claude Code settings: {0}',
    server_error: 'Unexpected server response ({0})',
    request_failed: 'Request failed ({0})'
  }
};

let lang = 'zh';
let state = null;
let dirty = false;
let editingProvider = null;
let tierStatus = {};
let logsLoaded = false;

function t(key, ...args) {
  let s = (I18N[lang] && I18N[lang][key] !== undefined) ? I18N[lang][key]
        : (I18N.zh[key] !== undefined ? I18N.zh[key] : key);
  args.forEach((a, i) => { s = s.split('{' + i + '}').join(String(a)); });
  return s;
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}
function toast(msg, type) {
  const node = el('div', 'toast' + (type ? ' ' + type : ''), msg);
  $('#toast').appendChild(node);
  setTimeout(() => node.remove(), type === 'err' ? 8000 : 5000);
}
function setDirty(v) {
  dirty = v;
  $('#save-btn').disabled = !dirty;
  const ind = $('#dirty-indicator');
  if (dirty) {
    ind.textContent = t('dirty');
    ind.style.color = 'var(--warn)';
  } else {
    ind.textContent = '';
    ind.style.color = '';
  }
}
function setSaveStatus(text, color) {
  const ind = $('#dirty-indicator');
  ind.textContent = text || '';
  ind.style.color = color || '';
}
function markDirty() { setDirty(true); }

async function api(path, opts) {
  opts = opts || {};
  const headers = Object.assign({}, opts.headers || {}, {
    'Accept-Language': lang === 'zh' ? 'zh-CN' : 'en'
  });
  const res = await fetch(path, Object.assign({}, opts, { headers }));
  let data;
  try { data = await res.json(); }
  catch (e) { throw new Error(t('server_error', res.status)); }
  if (!data.ok) throw new Error(data.error || t('request_failed', res.status));
  return data;
}

function applyI18n() {
  document.documentElement.lang = lang === 'zh' ? 'zh-CN' : 'en';
  document.title = t('doc_title');
  $$('[data-i18n]').forEach(n => { n.textContent = t(n.getAttribute('data-i18n')); });
  $$('[data-i18n-html]').forEach(n => { n.innerHTML = t(n.getAttribute('data-i18n-html')); });
  const lb = $('#lang-btn');
  lb.textContent = lang === 'zh' ? 'EN' : '中文';
  lb.title = t('lang_title');
  applyTheme(currentTheme());
  if (state) {
    renderProviders();
    renderRoutes();
    renderClaude();
  }
  if ($('#modal-backdrop').classList.contains('open')) updateModalTitle();
  if (!logsLoaded) $('#log-box').textContent = t('loading');
}

function initLang() {
  let saved = null;
  try { saved = localStorage.getItem('flexgate-lang'); } catch (e) {}
  if (saved !== 'zh' && saved !== 'en') {
    saved = (navigator.language || 'zh').toLowerCase().startsWith('zh') ? 'zh' : 'en';
  }
  lang = saved;
  $('#lang-btn').onclick = () => {
    lang = lang === 'zh' ? 'en' : 'zh';
    try { localStorage.setItem('flexgate-lang', lang); } catch (e) {}
    applyI18n();
  };
  applyI18n();
}

function currentTheme() {
  return document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
}

function applyTheme(theme) {
  if (theme === 'dark') document.documentElement.setAttribute('data-theme', 'dark');
  else document.documentElement.removeAttribute('data-theme');
  const btn = $('#theme-btn');
  if (btn) {
    btn.textContent = theme === 'dark' ? t('theme_light') : t('theme_dark');
    btn.title = theme === 'dark' ? t('theme_title_to_light') : t('theme_title_to_dark');
  }
}

function initTheme() {
  let saved = null;
  try { saved = localStorage.getItem('flexgate-theme'); } catch (e) {}
  if (saved !== 'dark' && saved !== 'light') {
    saved = (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) ? 'dark' : 'light';
  }
  applyTheme(saved);
  $('#theme-btn').onclick = () => {
    const next = currentTheme() === 'dark' ? 'light' : 'dark';
    try { localStorage.setItem('flexgate-theme', next); } catch (e) {}
    applyTheme(next);
  };
}

async function loadState() {
  const data = await api('/config/api/state');
  state = data;
  state.providers = (state.providers || []).map(p => ({
    ...p,
    wire: p.wire || 'anthropic',
    api_keys: (p.api_keys || []).map(k => ({ value: k.masked, note: k.note || '' })),
    available_models: p.available_models || []
  }));
  state.routes = (state.routes || []).map(r => ({ ...r, model: r.model || '', preserve_model: !!r.preserve_model }));
  $('#addr').textContent = state.server.host + ':' + state.server.port;
  tierStatus = {};
  setDirty(false);
  renderProviders();
  renderRoutes();
  renderClaude();
}

/* ── providers ── */
function renderProviders() {
  const wrap = $('#providers-list');
  wrap.textContent = '';
  if (!state.providers.length) {
    wrap.appendChild(el('div', 'muted', t('providers_empty')));
    return;
  }
  for (const p of state.providers) {
    const card = el('div', 'card');
    const head = el('div', 'row');
    head.appendChild(el('h3', '', p.name));
    head.appendChild(el('span', 'badge gray', p.wire));
    head.appendChild(el('div', 'grow'));
    const editBtn = el('button', 'small', t('edit'));
    editBtn.onclick = () => openProviderModal(p);
    const delBtn = el('button', 'small danger', t('delete'));
    delBtn.onclick = () => deleteProvider(p.name);
    head.appendChild(editBtn);
    head.appendChild(delBtn);
    card.appendChild(head);
    card.appendChild(el('div', 'muted', p.base_url));
    for (const k of p.api_keys) {
      const kr = el('div', 'keyrow');
      kr.appendChild(el('span', '', k.value + (k.note ? '  [' + k.note + ']' : '')));
      card.appendChild(kr);
    }
    const chips = el('div', 'chips');
    for (const m of p.available_models) {
      const chip = el('span', 'chip');
      chip.appendChild(el('span', '', m));
      const out = el('span', 'hint', '');
      const btn = el('button', 'small', t('test'));
      btn.onclick = () => runTest({ provider_name: p.name, model: m }, out);
      chip.appendChild(btn);
      chip.appendChild(out);
      chips.appendChild(chip);
    }
    card.appendChild(chips);
    wrap.appendChild(card);
  }
}

function deleteProvider(name) {
  if (state.routes.some(r => r.provider === name)) {
    toast(t('delete_in_use', name), 'err');
    return;
  }
  if (!confirm(t('delete_confirm', name))) return;
  state.providers = state.providers.filter(p => p.name !== name);
  markDirty();
  renderProviders();
  renderRoutes();
}

function parseKeys(text) {
  return text.split(/\r?\n/).map(l => l.trim()).filter(Boolean).map(line => {
    const i = line.indexOf('|');
    if (i >= 0) return { value: line.slice(0, i).trim(), note: line.slice(i + 1).trim() };
    return { value: line, note: '' };
  }).filter(k => k.value);
}
function parseModels(text) {
  return text.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
}

function updateModalTitle() {
  $('#modal-title').textContent = editingProvider ? t('modal_edit_provider', editingProvider) : t('modal_add_provider');
}

function openProviderModal(p) {
  editingProvider = p ? p.name : null;
  updateModalTitle();
  $('#pf-name').value = p ? p.name : '';
  $('#pf-name').disabled = !!p;
  $('#pf-base').value = p ? p.base_url : '';
  $('#pf-wire').value = p ? (p.wire || 'anthropic') : 'anthropic';
  $('#pf-proxy').checked = p ? !!p.use_proxy : false;
  $('#pf-models').value = p ? p.available_models.join('\n') : '';
  $('#pf-keys').value = p ? p.api_keys.map(k => k.value + (k.note ? ' | ' + k.note : '')).join('\n') : '';
  $('#pf-test-result').textContent = '';
  $('#pf-test-result').style.color = '';
  $('#modal-backdrop').classList.add('open');
  $('#pf-name').focus();
}

function closeProviderModal() {
  $('#modal-backdrop').classList.remove('open');
  editingProvider = null;
}

function saveProviderFromModal() {
  const name = $('#pf-name').value.trim();
  const base = $('#pf-base').value.trim().replace(/\/+$/, '');
  const wire = $('#pf-wire').value;
  const models = parseModels($('#pf-models').value);
  const keys = parseKeys($('#pf-keys').value);
  if (!/^[A-Za-z0-9_.-]+$/.test(name)) { toast(t('err_name_chars'), 'err'); return; }
  if (!/^https?:\/\//.test(base)) { toast(t('err_base_url'), 'err'); return; }
  if (!models.length) { toast(t('err_models_required'), 'err'); return; }
  if (!keys.length) { toast(t('err_keys_required'), 'err'); return; }
  if (!editingProvider && state.providers.some(p => p.name === name)) {
    toast(t('err_provider_exists', name), 'err');
    return;
  }
  const obj = {
    name,
    base_url: base,
    wire,
    use_proxy: $('#pf-proxy').checked,
    available_models: models,
    api_keys: keys
  };
  if (editingProvider) {
    state.providers = state.providers.map(p => p.name === editingProvider ? obj : p);
  } else {
    state.providers.push(obj);
  }
  markDirty();
  closeProviderModal();
  renderProviders();
  renderRoutes();
}

async function runTest(payload, outEl) {
  outEl.textContent = t('testing');
  outEl.style.color = 'var(--muted)';
  try {
    const data = await api('/config/api/test', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    outEl.textContent = '✓ ' + data.ms + 'ms';
    outEl.style.color = 'var(--ok)';
  } catch (e) {
    outEl.textContent = '✗ ' + e.message;
    outEl.style.color = 'var(--err)';
  }
}

/* ── routes ── */
const TIERS = [
  { key: 'fable', labelKey: 'tier_fable', descKey: 'tier_fable_desc', pattern: '(?i)^(claude-)?fable', test: 'claude-fable-5-1' },
  { key: 'opus', labelKey: 'tier_opus', descKey: 'tier_opus_desc', pattern: '(?i)^claude-opus', test: 'claude-opus-4-7' },
  { key: 'sonnet', labelKey: 'tier_sonnet', descKey: 'tier_sonnet_desc', pattern: '(?i)^claude-sonnet', test: 'claude-sonnet-4-6' },
  { key: 'haiku', labelKey: 'tier_haiku', descKey: 'tier_haiku_desc', pattern: '(?i)^claude-haiku', test: 'claude-haiku-4-5' }
];
const SUBAGENT_TRIGGER = {
  fable: 'claude-fable-5-1',
  opus: 'claude-opus-4-7',
  sonnet: 'claude-sonnet-4-6',
  haiku: 'claude-haiku-4-5'
};

function regexMatches(pattern, text) {
  let src = pattern.trim();
  if (src.startsWith('(?i)')) src = src.slice(4);
  try { return new RegExp(src, 'i').test(text); }
  catch (e) { return false; }
}

function renderTierSimple() {
  const wrap = $('#tier-simple');
  if (!wrap) return;
  wrap.textContent = '';
  for (const tier of TIERS) {
    const idx = state.routes.findIndex(r => r.pattern === tier.pattern);
    const route = idx >= 0 ? state.routes[idx] : null;
    const row = el('div', 'tier-row');

    const nameBox = el('div');
    nameBox.appendChild(el('div', '', t(tier.labelKey)));
    nameBox.appendChild(el('div', 'hint', t(tier.descKey)));
    row.appendChild(nameBox);

    const provSel = el('select');
    const placeholder = el('option', '', t('select_provider_placeholder'));
    placeholder.value = '';
    provSel.appendChild(placeholder);
    for (const p of state.providers) {
      const opt = el('option', '', p.name);
      opt.value = p.name;
      if (route && route.provider === p.name) opt.selected = true;
      provSel.appendChild(opt);
    }
    if (route && route.provider && !state.providers.some(p => p.name === route.provider)) {
      const opt = el('option', '', route.provider + t('provider_missing_suffix'));
      opt.value = route.provider;
      opt.selected = true;
      provSel.appendChild(opt);
    }

    const modelSel = el('select');
    const curProv = route ? state.providers.find(p => p.name === route.provider) : null;
    const models = curProv ? (curProv.available_models || []) : [];
    if (!route) {
      const opt = el('option', '', t('pick_provider_first'));
      opt.value = '';
      modelSel.appendChild(opt);
      modelSel.disabled = true;
    } else {
      for (const m of models) {
        const opt = el('option', '', m);
        opt.value = m;
        if (route.model === m) opt.selected = true;
        modelSel.appendChild(opt);
      }
      if (route.model && !models.includes(route.model)) {
        const opt = el('option', '', route.model + t('custom_suffix'));
        opt.value = route.model;
        opt.selected = true;
        modelSel.appendChild(opt);
      }
      const defopt = el('option', '', models.length ? t('provider_default_named', models[0]) : t('provider_default'));
      defopt.value = '';
      if (!route.model) defopt.selected = true;
      modelSel.appendChild(defopt);
    }

    provSel.onchange = () => {
      const name = provSel.value;
      if (!name) return;
      const prov = state.providers.find(p => p.name === name);
      const firstModel = prov && prov.available_models.length ? prov.available_models[0] : '';
      let target = state.routes.find(r => r.pattern === tier.pattern);
      if (!target) {
        target = { pattern: tier.pattern, provider: name, model: firstModel, preserve_model: false };
        // dedicated tier rules go to the top so no broad rule can shadow them
        state.routes.unshift(target);
      } else {
        target.provider = name;
        if (!prov || !prov.available_models.includes(target.model)) target.model = firstModel;
      }
      markDirty();
      renderRoutes();
    };
    modelSel.onchange = () => {
      const target = state.routes.find(r => r.pattern === tier.pattern);
      if (!target) return;
      target.model = modelSel.value;
      markDirty();
      renderRoutes();
    };
    const fetchBtn = el('button', 'small', t('fetch_models'));
    fetchBtn.title = t('fetch_models_title');
    fetchBtn.disabled = !route || !route.provider;
    fetchBtn.onclick = () => fetchModelsForTier(tier);
    row.appendChild(provSel);
    row.appendChild(modelSel);
    row.appendChild(fetchBtn);

    let effIdx = -1;
    for (let i = 0; i < state.routes.length; i++) {
      if (regexMatches(state.routes[i].pattern, tier.test)) { effIdx = i; break; }
    }
    if (!route) {
      const note = el('div', 'tier-warn');
      note.textContent = effIdx >= 0
        ? t('tier_not_set_rule', effIdx + 1, state.routes[effIdx].pattern)
        : t('tier_not_set_none');
      row.appendChild(note);
    } else if (effIdx >= 0 && effIdx !== idx) {
      const note = el('div', 'tier-warn');
      note.textContent = t('tier_shadow_warning', effIdx + 1, state.routes[effIdx].pattern);
      row.appendChild(note);
    }
    if (tierStatus[tier.key]) {
      const st = el('div', tierStatus[tier.key].err ? 'tier-warn' : 'tier-note');
      st.textContent = tierStatus[tier.key].text;
      row.appendChild(st);
    }
    wrap.appendChild(row);
  }
}

async function fetchModelsForTier(tier) {
  const route = state.routes.find(r => r.pattern === tier.pattern);
  if (!route || !route.provider) { toast(t('tier_need_provider'), 'err'); return; }
  const provName = route.provider;
  tierStatus[tier.key] = { text: t('tier_fetching', provName) };
  renderRoutes();
  try {
    const data = await api('/config/api/fetch-models', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider_name: provName })
    });
    const prov = state.providers.find(p => p.name === provName);
    if (prov) {
      prov.available_models = data.models.slice();
      const cur = state.routes.find(r => r.pattern === tier.pattern);
      if (cur && !prov.available_models.includes(cur.model)) {
        cur.model = prov.available_models[0] || '';
      }
    }
    tierStatus[tier.key] = { text: t('tier_fetched', data.models.length) };
    markDirty();
    renderRoutes();
    renderProviders();
    toast(t('toast_models_updated', provName, data.models.length), 'ok');
  } catch (e) {
    tierStatus[tier.key] = { text: t('tier_fetch_failed', e.message), err: true };
    renderRoutes();
    toast(e.message, 'err');
  }
}

function tierBadge(pattern) {
  const p = pattern.trim();
  if (p === '.*' || p === '^.*$') return { text: t('badge_fallback'), cls: 'badge gray' };
  let src = p;
  if (src.startsWith('(?i)')) src = src.slice(4);
  let re;
  try { re = new RegExp(src, 'i'); }
  catch (e) { return { text: t('badge_regex_error'), cls: 'badge err' }; }
  if (re.test('claude-fable-5-1')) return { text: t('tier_fable'), cls: 'badge' };
  if (re.test('claude-opus-4-7')) return { text: t('tier_opus'), cls: 'badge' };
  if (re.test('claude-sonnet-4-6')) return { text: t('tier_sonnet'), cls: 'badge' };
  if (re.test('claude-haiku-4-5')) return { text: t('tier_haiku'), cls: 'badge' };
  return null;
}

function renderRoutes() {
  renderTierSimple();
  const wrap = $('#routes-list');
  wrap.textContent = '';
  if (!state.routes.length) {
    wrap.appendChild(el('div', 'card muted', t('routes_empty')));
  }
  state.routes.forEach((r, i) => {
    const row = el('div', 'route-row');
    row.appendChild(el('div', 'idx', String(i + 1)));

    const patWrap = el('div');
    const patInput = el('input');
    patInput.type = 'text';
    patInput.value = r.pattern;
    patInput.placeholder = t('route_pattern_placeholder');
    patInput.oninput = () => { r.pattern = patInput.value; markDirty(); updateBadge(); };
    const badge = el('span', 'badge', '');
    function updateBadge() {
      const b = tierBadge(r.pattern);
      badge.className = b ? b.cls : 'badge gray';
      badge.textContent = b ? b.text : t('badge_custom');
    }
    updateBadge();
    patInput.title = t('route_pattern_title');
    patWrap.appendChild(patInput);
    patWrap.appendChild(badge);
    row.appendChild(patWrap);

    const provSel = el('select');
    const names = state.providers.map(p => p.name);
    if (r.provider && !names.includes(r.provider)) names.push(r.provider);
    for (const n of names) {
      const opt = el('option', '', n + (state.providers.some(p => p.name === n) ? '' : t('provider_missing_suffix')));
      opt.value = n;
      if (n === r.provider) opt.selected = true;
      provSel.appendChild(opt);
    }
    if (!r.provider && names.length) {
      r.provider = names[0];
      provSel.value = r.provider;
    }
    provSel.onchange = () => { r.provider = provSel.value; markDirty(); renderRoutes(); };
    row.appendChild(provSel);

    const modelWrap = el('div');
    const modelInput = el('input');
    modelInput.type = 'text';
    modelInput.value = r.model || '';
    modelInput.placeholder = t('route_model_placeholder');
    modelInput.setAttribute('list', 'model-datalist-' + i);
    modelInput.oninput = () => { r.model = modelInput.value; markDirty(); };
    modelWrap.appendChild(modelInput);
    const dl = el('datalist');
    dl.id = 'model-datalist-' + i;
    const prov = state.providers.find(p => p.name === r.provider);
    if (prov) for (const m of prov.available_models) {
      const opt = el('option'); opt.value = m; dl.appendChild(opt);
    }
    modelWrap.appendChild(dl);
    const pmLabel = el('label', 'hint');
    pmLabel.style.display = 'inline-flex';
    pmLabel.style.alignItems = 'center';
    pmLabel.style.gap = '4px';
    const pm = el('input');
    pm.type = 'checkbox';
    pm.checked = !!r.preserve_model;
    pm.onchange = () => { r.preserve_model = pm.checked; markDirty(); };
    pmLabel.appendChild(pm);
    pmLabel.appendChild(el('span', '', t('route_preserve')));
    modelWrap.appendChild(pmLabel);
    row.appendChild(modelWrap);

    const acts = el('div', 'acts');
    const up = el('button', 'small', '↑');
    up.title = t('move_up');
    up.disabled = i === 0;
    up.onclick = () => { [state.routes[i - 1], state.routes[i]] = [state.routes[i], state.routes[i - 1]]; markDirty(); renderRoutes(); };
    const down = el('button', 'small', '↓');
    down.title = t('move_down');
    down.disabled = i === state.routes.length - 1;
    down.onclick = () => { [state.routes[i + 1], state.routes[i]] = [state.routes[i], state.routes[i + 1]]; markDirty(); renderRoutes(); };
    const del = el('button', 'small danger', '✕');
    del.title = t('delete');
    del.onclick = () => { state.routes.splice(i, 1); markDirty(); renderRoutes(); };
    acts.appendChild(up); acts.appendChild(down); acts.appendChild(del);
    row.appendChild(acts);
    wrap.appendChild(row);
  });
}

function addRoute() {
  const nr = { pattern: '^claude-', provider: state.providers.length ? state.providers[0].name : '', model: '', preserve_model: false };
  const last = state.routes[state.routes.length - 1];
  if (last && last.pattern === '.*') state.routes.splice(state.routes.length - 1, 0, nr);
  else state.routes.push(nr);
  markDirty();
  renderRoutes();
}

/* ── claude code ── */
function renderClaude() {
  const cs = state.claude_settings || {};
  $('#cs-opus').value = cs.default_opus_model || '';
  $('#cs-sonnet').value = cs.default_sonnet_model || '';
  $('#cs-haiku').value = cs.default_haiku_model || '';
  $('#cs-timeout').value = cs.api_timeout_ms || 3000000;

  const cf = state.claude_file || {};
  const subSel = $('#cs-subagent');
  if (subSel) {
    subSel.textContent = '';
    const curSub = cf.subagent || '';
    const defOpt = el('option', '', t('subagent_default_option'));
    defOpt.value = '';
    if (!curSub) defOpt.selected = true;
    subSel.appendChild(defOpt);
    for (const tier of TIERS) {
      const rt = state.routes.find(r => r.pattern === tier.pattern);
      const base = SUBAGENT_TRIGGER[tier.key];
      let trigger = base;
      if (rt && rt.model && rt.model.toLowerCase().endsWith('[1m]')) trigger = base + '[1m]';
      const target = rt ? (rt.provider + ' / ' + (rt.model || '?')) : t('subagent_not_set');
      const opt = el('option', '', t('subagent_tier_option', t(tier.labelKey), target));
      opt.value = trigger;
      if (trigger === curSub) opt.selected = true;
      subSel.appendChild(opt);
    }
    if (curSub && !Array.from(subSel.options).some(o => o.value === curSub)) {
      const opt = el('option', '', curSub + t('subagent_custom_suffix'));
      opt.value = curSub;
      opt.selected = true;
      subSel.appendChild(opt);
    }
  }
  $('#claude-path').textContent = cf.path || '';
  const tbl = $('#claude-current');
  tbl.textContent = '';
  function kv(k, v) {
    const tr = el('tr');
    tr.appendChild(el('td', '', k));
    const td = el('td'); td.textContent = v; tr.appendChild(td);
    tbl.appendChild(tr);
  }
  if (!cf.exists) { kv(t('kv_status'), t('kv_no_settings')); return; }
  kv('ANTHROPIC_BASE_URL', cf.base_url || t('kv_empty'));
  kv('ANTHROPIC_AUTH_TOKEN', cf.token_set ? t('kv_set') : t('kv_unset'));
  kv(t('kv_default_model'), cf.model || t('kv_unset'));
  kv('CLAUDE_CODE_SUBAGENT_MODEL', (cf.subagent || t('kv_unset')) + (cf.subagent_force ? '  [FORCE]' : ''));
  const tiers = cf.tiers || {};
  const names = cf.tier_names || {};
  for (const tr of ['fable', 'opus', 'sonnet', 'haiku']) {
    let v = tiers[tr] || t('kv_unset');
    if (names[tr]) v += t('kv_display_name') + names[tr];
    kv(t('kv_tier', tr), v);
  }
  if (cf.error) kv(t('kv_read_error'), cf.error);
}

async function saveConfig() {
  const payload = {
    providers: state.providers.map(p => ({
      name: p.name,
      base_url: p.base_url,
      wire: p.wire || 'anthropic',
      use_proxy: !!p.use_proxy,
      available_models: p.available_models || [],
      api_keys: p.api_keys || []
    })),
    routes: state.routes.map(r => ({
      pattern: r.pattern,
      provider: r.provider,
      model: r.model || '',
      preserve_model: !!r.preserve_model
    })),
    claude_settings: {
      default_opus_model: $('#cs-opus').value.trim(),
      default_sonnet_model: $('#cs-sonnet').value.trim(),
      default_haiku_model: $('#cs-haiku').value.trim(),
      api_timeout_ms: Number($('#cs-timeout').value)
    },
    subagent_model: $('#cs-subagent') ? $('#cs-subagent').value : ''
  };
  const data = await api('/config/api/save', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload)
  });
  try { await loadState(); } catch (e) { setDirty(false); }
  let msg = t('toast_saved') + (data.backup ? t('backup_suffix', data.backup) : '');
  const sync = data.claude_sync || {};
  if (sync.changed) msg += ' · ' + t('toast_1m_synced', Object.keys(sync.changes || {}).length);
  if (sync.error) msg += ' · ' + t('toast_1m_sync_error', sync.error);
  const subErr = data.subagent_sync && data.subagent_sync.error;
  const failed = !!(sync.error || subErr);
  toast(msg + (subErr ? ' · ' + subErr : ''), failed ? 'err' : 'ok');
  setSaveStatus(failed ? ('⚠ ' + t('toast_saved') + ' (' + (sync.error || subErr) + ')') : ('✓ ' + t('saved_status')), failed ? 'var(--err)' : 'var(--ok)');
  return data;
}

async function applyClaude() {
  const out = $('#apply-result');
  out.textContent = t('apply_writing');
  out.style.color = 'var(--muted)';
  try {
    if (dirty) await saveConfig();
    const data = await api('/config/api/apply-claude', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ subagent_model: $('#cs-subagent') ? $('#cs-subagent').value : '' })
    });
    out.textContent = t('apply_written', data.settings_file) + (data.backup ? t('backup_suffix', data.backup) : '');
    out.style.color = 'var(--ok)';
    toast(t('toast_claude_written'), 'ok');
    await loadState();
    setSaveStatus('✓ ' + t('toast_claude_written'), 'var(--ok)');
  } catch (e) {
    out.textContent = '✗ ' + e.message;
    out.style.color = 'var(--err)';
    toast(e.message, 'err');
  }
}

/* ── logs ── */
async function loadLogs() {
  const box = $('#log-box');
  try {
    const data = await api('/config/api/logs?lines=200');
    logsLoaded = true;
    $('#log-path').textContent = data.log_path + (data.exists ? '' : t('log_missing_suffix'));
    box.textContent = data.lines.length ? data.lines.join('\n') : t('log_empty');
    box.scrollTop = box.scrollHeight;
  } catch (e) {
    logsLoaded = true;
    box.textContent = t('log_read_failed', e.message);
  }
}

/* ── tabs / init ── */
function switchTab(name) {
  $$('#tabs button').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  $$('.tabpane').forEach(s => s.classList.toggle('active', s.id === 'pane-' + name));
  if (name === 'logs') loadLogs();
}

function bindEvents() {
  $('#tabs').addEventListener('click', e => {
    const b = e.target.closest('button[data-tab]');
    if (b) switchTab(b.dataset.tab);
  });
  $('#add-provider-btn').onclick = () => openProviderModal(null);
  $('#pf-cancel-btn').onclick = closeProviderModal;
  $('#pf-save-btn').onclick = saveProviderFromModal;
  $('#modal-backdrop').addEventListener('click', e => { if (e.target.id === 'modal-backdrop') closeProviderModal(); });
  document.addEventListener('keydown', e => { if (e.key === 'Escape') closeProviderModal(); });
  $('#pf-test-btn').onclick = () => {
    const keys = parseKeys($('#pf-keys').value);
    const models = parseModels($('#pf-models').value);
    if (!models.length) { toast(t('err_need_models'), 'err'); return; }
    if (!keys.length) { toast(t('err_need_key'), 'err'); return; }
    runTest({
      provider_name: editingProvider || '',
      base_url: $('#pf-base').value.trim(),
      wire: $('#pf-wire').value,
      api_key: keys[0].value,
      model: models[0]
    }, $('#pf-test-result'));
  };
  $('#add-route-btn').onclick = addRoute;
  $('#save-btn').onclick = async () => {
    $('#save-btn').disabled = true;
    setSaveStatus(t('saving_status'), 'var(--muted)');
    try { await saveConfig(); }
    catch (e) {
      toast(e.message, 'err');
      setSaveStatus('✗ ' + e.message, 'var(--err)');
      $('#save-btn').disabled = !dirty;
      try { window.alert(t('save_failed_alert', e.message)); } catch (_) {}
    }
  };
  for (const id of ['cs-opus', 'cs-sonnet', 'cs-haiku', 'cs-timeout']) {
    $('#' + id).addEventListener('input', markDirty);
  }
  if ($('#cs-subagent')) $('#cs-subagent').addEventListener('change', markDirty);
  $('#apply-claude-btn').onclick = applyClaude;
  $('#refresh-log-btn').onclick = loadLogs;
  window.addEventListener('beforeunload', e => {
    if (dirty) { e.preventDefault(); e.returnValue = ''; }
  });
}

window.addEventListener('DOMContentLoaded', async () => {
  initLang();
  initTheme();
  bindEvents();
  try { await loadState(); }
  catch (e) { toast(e.message, 'err'); }
});
</script>
</body>
</html>
"""
