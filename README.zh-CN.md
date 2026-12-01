# x-search-mcp

[English](README.md)

一个独立的 [MCP](https://modelcontextprotocol.io) 服务器。它让任何 MCP 客户端（Claude Code、Codex、Cursor、Orca 等）通过 xAI 服务端的 **X Search** 工具实时搜索 X（Twitter）。Grok 抓取并阅读帖子，然后回答，并附上所用帖子的引用。

- 单个 Python 文件，只用标准库，零依赖。
- stdio 传输，JSON-RPC 2.0。
- 两个工具：`x_search` 和 `x_search_status`。
- 每次调用可选三档深度：`standard`（单 agent）、`deep`（4 个 agent）、`deep_max`（16 个 agent）。
- 认证用 `XAI_API_KEY`，或可选的 xAI OAuth 登录（使用前先看[认证](#认证)一节的说明）。

## 为什么用它，而不是 Hermes 自带的 `x_search`

本项目最初是 [Hermes Agent](https://github.com/NousResearch/hermes-agent)（MIT 许可，Nous Research）里 `x_search` 工具的独立移植版，见 [NOTICE](NOTICE)。请求格式、过滤参数、校验逻辑和 `degraded` 标记都来自 Hermes。本项目新增的是：每次调用都能控制 Grok 搜得多深，并且可以脱离 Hermes 独立运行。

下面的对比基于 2026 年 11 月的 Hermes `tools/x_search_tool.py` 源码。Hermes 更新很快，依赖这些结论前请先看它的最新源码。

| | x-search-mcp | Hermes 自带 `x_search` |
|---|---|---|
| 每次调用选深度 | `depth`：`standard`（grok-4.7，单 agent）、`deep`（`grok-4.20-multi-agent`，4 个 agent）、`deep_max`（16 个 agent） | 不能按次选。所有调用用同一个模型，在配置里设（`x_search.model`，默认 `grok-4.5`）。也可以把多 agent 模型写进配置，但那样每次调用都用它。 |
| 推理强度 | 每次调用传 `reasoning_effort`（`low` / `medium` / `high` / `xhigh`），默认 `high` | 只能在配置里设（`x_search.reasoning_effort`），默认不设，用模型默认值 |
| 默认模型 | `grok-4.7`（可用 `X_SEARCH_MCP_MODEL` 覆盖） | `grok-4.5` |
| 账号过滤 | `allowed_x_handles` / `excluded_x_handles`，最多 20 个（xAI 文档上限） | 同样的过滤，上限 10 个 |
| 日期范围、图片 / 视频理解 | 有 | 有（相同） |
| 本地日期校验（格式、先后、不能是未来） | 有 | 有（相同） |
| `degraded` 标记 | 有 | 有（逻辑相同） |
| 运行位置 | 任何 MCP 客户端，独立进程 | 只能在 Hermes 里 |
| 依赖 | Python 标准库 | Hermes 运行时（`requests`、配置系统） |
| 工具描述对调用方 agent 的指导 | 写明何时升级深度、超时或没有引用时怎么办 | 较短，只说明只读用途 |

Hermes 有而本项目没有的：

- **优先用 API key。** 两种凭据都有时，Hermes 先用 `XAI_API_KEY`。它的源码注释说，订阅 OAuth token 调 `/v1/responses` 可能返回没有引用的回答。本项目先用 OAuth（见[认证](#认证)）。
- **配置文件。** Hermes 从配置读模型、推理强度、超时和重试次数；本项目用环境变量和工具参数。
- **更多重试。** Hermes 默认对 5xx 和超时重试 2 次；本项目重试 1 次。
- **更详细的 HTTP 错误信息**（Hermes 会带上 xAI 的错误码）。
- **更早刷新 OAuth token。** Hermes 最多提前 1 小时刷新；本项目提前 2 分钟。

两者都没有暴露 xAI 的 `max_turns`，也都不返回每次请求的抓取帖子数（`x_posts_fetched`）。

## 和在 grok.com 或 X App 里直接问 Grok 有什么不同

- 由你自己的 agent 调用：agent 决定查询词、过滤条件和深度，拿回 JSON（回答、引用、行内引用位置、`degraded`）。
- 可以把搜索限定在特定账号和日期范围。xAI 会把这些过滤条件应用到模型发起的每一次关键词搜索和语义搜索。
- API 按抓取的帖子数计费（见[费用](#费用)）。网页版和 App 里的 Grok 由订阅覆盖。
- 不保存对话：请求带 `store: false`。

## 安装

需要 Python 3.9+。本包没有发布到 PyPI，请从 GitHub 安装，不要只写包名。

```bash
# pipx
pipx install git+https://github.com/wousp112/x-search-mcp.git

# 或 uv
uv tool install git+https://github.com/wousp112/x-search-mcp.git
```

两种方式都会在 PATH 里加一个 `x-search-mcp` 命令。

也可以不安装，直接从 clone 下来的目录运行：

```bash
git clone https://github.com/wousp112/x-search-mcp.git
cd x-search-mcp
./bin/x-search-mcp --help          # 或：python3 x_search_mcp.py --help
```

## 认证

服务器按这个顺序找凭据：

1. `~/.x-search-mcp/auth.json` 里保存的 OAuth 登录（自动刷新）。
2. 环境变量 `XAI_API_KEY`（可选 `XAI_BASE_URL`，默认 `https://api.x.ai/v1`）。

只要存在 OAuth 登录，它就优先于 `XAI_API_KEY`。想用 API key 时，先运行 `x-search-mcp auth logout`。

### 方式 A：API key（推荐）

在 [console.x.ai](https://console.x.ai) 创建 key，用环境变量 `XAI_API_KEY` 传给服务器。这是 xAI 文档里的标准用法，费用记在你的 API 账户上，引用返回稳定。

### 方式 B：xAI OAuth 登录（先读这一段）

```bash
x-search-mcp auth login               # 打开浏览器
x-search-mcp auth login --no-browser  # 只打印登录网址
x-search-mcp auth status              # 加 --json 输出机器可读格式
x-search-mcp auth logout
```

它具体做了什么：

- 对 `auth.x.ai` 走 OAuth 2.0 授权码流程（带 PKCE），本地回调地址是 `127.0.0.1:56121`。
- **它用的不是为本项目注册的 client。** `client_id`（`b1a00492-073a-47ea-816f-4c329264a828`）和 scope（`openid profile email offline_access grok-cli:access api:access`）照搬自 Hermes Agent 的 xAI 登录。scope 里有 `grok-cli:access`，说明这个 client 可能是为某个 Grok CLI 集成签发的。
- Hermes 把这种登录描述为“用你的 SuperGrok 订阅登录”。所以你大概需要 SuperGrok（或类似的付费 Grok）订阅。具体哪些套餐可用，我们没有验证。
- 用订阅 token 调 X Search 时 xAI 怎么计费、是否占订阅额度，我们不清楚。
- Hermes 源码注释说，这种 token 可能返回**没有引用**的回答。如果你同时用了账号或日期过滤，结果会标 `degraded: true`。没用过滤时，没有引用的回答不会被标记，请自己检查 `citations` 字段。
- token 以明文 JSON 存在 `~/.x-search-mcp/auth.json`，文件权限 `0600`。

**使用方式 B 前，请自行确认是否符合 xAI 的服务条款。** 借用其他应用的 OAuth client 可能不被允许。拿不准就用 API key。

## 配置 MCP 客户端

下面的例子假设 `x-search-mcp` 已在 PATH 里。从 clone 目录运行时，把命令换成 `bin/x-search-mcp` 的绝对路径。服务器子命令始终是 `serve`。

### Claude Code

```bash
claude mcp add x-search -e XAI_API_KEY=xai-your-key -- x-search-mcp serve
# 想在所有项目里可用，加 --scope user
```

### Codex CLI

```bash
codex mcp add x-search --env XAI_API_KEY=xai-your-key -- x-search-mcp serve
```

或者编辑 `~/.codex/config.toml`：

```toml
[mcp_servers.x-search]
command = "x-search-mcp"
args = ["serve"]
env = { XAI_API_KEY = "xai-your-key" }
# deep_max 可能要跑几分钟：
tool_timeout_sec = 600
```

### Cursor

`~/.cursor/mcp.json`（全局）或 `.cursor/mcp.json`（项目）：

```json
{
  "mcpServers": {
    "x-search": {
      "command": "x-search-mcp",
      "args": ["serve"],
      "env": { "XAI_API_KEY": "xai-your-key" }
    }
  }
}
```

### Orca

把它作为某个 bot 自己的工具：

```bash
orca bot tools add "x-search-mcp serve" --name x-search --bot <bot-name>
```

服务器进程需要在环境里有 `XAI_API_KEY`，或者事先运行过 `x-search-mcp auth login`。

### 其他客户端

把 `x-search-mcp serve` 当作 stdio MCP 服务器运行即可。它使用按行分隔的 JSON-RPC 2.0，实现了 `initialize`、`tools/list` 和 `tools/call`。

## 工具

### `x_search`

| 参数 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `query` | string | 必填 | 要在 X 上查什么。用自然语言写，中文也可以。 |
| `depth` | `standard` \| `deep` \| `deep_max` | `standard` | `standard`：`grok-4.7`，单 agent，查事实和一般研究。`deep`：`grok-4.20-multi-agent`，4 个 agent 并行搜索、交叉核对。`deep_max`：16 个 agent，用于能拆成多个独立子问题的问题，或 `deep` 返回的说法互相矛盾、证据太少时。 |
| `reasoning_effort` | `low` \| `medium` \| `high` \| `xhigh` | `high` | 只在 `depth=standard` 时生效。deep 两档的强度是固定的（`medium` = 4 个 agent，`high` = 16 个 agent），因为在多 agent 模型上，推理强度决定 agent 数量。 |
| `allowed_x_handles` | string[] | — | 只看这些账号的帖子，不带 `@`，最多 20 个。 |
| `excluded_x_handles` | string[] | — | 排除这些账号的帖子，最多 20 个。不能和 `allowed_x_handles` 同时用。 |
| `from_date` | `YYYY-MM-DD` | — | 开始日期（UTC 0 点）。不能是未来日期。 |
| `to_date` | `YYYY-MM-DD` | — | 结束日期，不含当天。只查一天时，设成第二天。 |
| `enable_image_understanding` | bool | `false` | 让 Grok 看匹配帖子里的图片（按图片 token 计费）。 |
| `enable_video_understanding` | bool | `false` | 让 Grok 看匹配帖子里的视频。 |

日期格式错误、账号过滤冲突、未知深度，都会在发请求前被拒绝，不产生费用。

返回 JSON：

```json
{
  "success": true,
  "credential_source": "xai",
  "model": "grok-4.7",
  "depth": "standard",
  "reasoning_effort": "high",
  "query": "...",
  "answer": "...",
  "citations": ["https://x.com/..."],
  "inline_citations": [{"url": "...", "title": "...", "start_index": 0, "end_index": 42}],
  "degraded": false,
  "degraded_reason": null
}
```

`degraded: true` 表示你用了账号或日期过滤，但 xAI 一条引用都没返回。这时回答很可能来自模型自身知识，而不是 X 上的帖子。请当作未经核实。

失败时返回 `success: false`，带 `error`、`error_type`，HTTP 错误还带 `status_code`。

### `x_search_status`

没有参数。报告是否有可用凭据、当前用哪种来源、OAuth token 是否过期。token 和 key 只显示脱敏后的前 4 位和后 4 位。

### 环境变量

| 变量 | 默认值 | 含义 |
|---|---|---|
| `XAI_API_KEY` | — | xAI API key |
| `XAI_BASE_URL` | `https://api.x.ai/v1` | 配合 `XAI_API_KEY` 使用的 API 地址 |
| `X_SEARCH_MCP_MODEL` | `grok-4.7` | `depth=standard` 用的模型 |
| `X_SEARCH_MCP_DEEP_MODEL` | `grok-4.20-multi-agent` | `deep` 和 `deep_max` 用的模型 |
| `X_SEARCH_MCP_TIMEOUT_SECONDS` | `180` | 请求超时（deep 两档翻倍） |
| `X_SEARCH_MCP_RETRIES` | `1` | 遇到 5xx 和网络错误时的重试次数 |
| `X_SEARCH_MCP_XAI_BASE_URL` | — | OAuth 登录时保存的 API 地址（必须在 `x.ai` 域名下） |

## 费用

用 API key 时，xAI 收两部分钱（[价格页](https://docs.x.ai/developers/pricing)，2026 年 11 月核对）：

- **token 费**：按所用模型计（输入、推理、输出；开了图片或视频理解还有图片 token）。
- **X Search 抓取费**：每 1,000 条帖子 5 美元，每 1,000 个用户资料 10 美元。搜索或拉取线程返回的每条帖子都算，包括被回复和被引用的帖子。重复返回的帖子重复计费。

搜几次由模型自己决定，所以问题越复杂越贵。`deep` 和 `deep_max` 更贵，因为每个 agent 都会自己搜索和推理。xAI 文档说 16 个 agent 的配置比 4 个 agent “用的 token 明显多得多”。

省钱的办法：不需要交叉核对就用 `standard`；用账号和日期缩小范围；把大问题拆成小问题。

## 常见问题

**回答里没有引用。**
如果你用的是 OAuth 登录，换成 API key 试试：运行 `x-search-mcp auth logout`，再设置 `XAI_API_KEY`。同时把查询缩小。不要原样重发同一个查询。

**调用超时。**
`deep_max` 可能要跑几分钟。调高 MCP 客户端的工具超时和 `X_SEARCH_MCP_TIMEOUT_SECONDS`；或者改用 `deep`，或者把问题拆开。

**它能发帖、点赞或读私信吗？**
不能。它只通过 xAI 只读搜索 X 上的公开内容，不碰你的 X 账号。

**该用哪一档深度？**
大多数问题用 `standard`。答案很重要、想让 4 个 agent 交叉核对时用 `deep`。问题有 4 个以上独立部分，或者 `deep` 返回的说法互相矛盾、引用太少时，用 `deep_max`。问题本身很窄时，加 agent 帮助不大。

**凭据存在哪里？**
只有用了 `auth login` 才会存，位置是 `~/.x-search-mcp/auth.json`。API key 只从环境变量读取，从不写入磁盘。

**和 xAI、X 或 Nous Research 有关系吗？**
没有。

## Agent skill

[`skills/x-search/SKILL.md`](skills/x-search/SKILL.md) 是一个简短的 skill，适用于 Claude Code、Codex 等支持 skill 的 agent。它告诉 agent 何时调用这个工具、怎么选深度、怎么对待 `degraded` 结果。把 `skills/x-search` 文件夹复制到你的 agent 的 skills 目录即可（例如 `~/.claude/skills/`）。

## 开发

```bash
python3 -m unittest discover -s tests -v
```

测试会 mock 掉所有网络请求。

## 许可证

MIT。见 [LICENSE](LICENSE) 和 [NOTICE](NOTICE)。
