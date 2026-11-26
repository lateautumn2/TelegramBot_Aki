# Telegram AI Bot

自托管的 Telegram AI 机器人：通过 Base URL + API Key 接入任意 OpenAI 兼容服务（OpenAI、DeepSeek、OpenRouter、One-API / New-API 中转、Ollama 等），支持私聊和群聊对话、用户 / 群组白名单，管理员在 Telegram 里就能切换模型、管理 Key 和参数。

产品设计见 [docs/PRD.md](docs/PRD.md)。

## 功能

- 多轮对话，流式输出（私聊使用 Telegram 原生草稿流），Markdown 渲染，长回复自动分段
- 原生支持 **OpenAI Chat Completions**、**OpenAI Responses**、**Anthropic Messages** 三种接口协议，支持按模型配置思考等级
- 同一会话连续发送的消息按顺序处理，最多等待 20 条；停止当前回复后继续处理下一条。队列保存在运行内存中，重启会丢失待处理消息；`/new` 会立即开启新会话，等待中的消息将在处理时使用当前会话。
- **联网搜索**：支持 `/search <问题>` 主动搜索与 `/settings` 开启自动联网；双模式路由——Responses / Anthropic 支持原生 `web_search` 工具，其他接入自动支持免 Key 的 DuckDuckGo、可选 Tavily（Key 加密存储）或自建 SearXNG
- **网页链接摘要**：自动识别消息中的 `http(s)://` 链接并抓取正文供 AI 总结（单次最多 3 个链接，含内网/本地地址 SSRF 防护，抓取失败时自动降级，可在 `/settings` 开关）
- **附件与多图相册**：支持图片（JPG/PNG/WebP）、PDF、TXT、Markdown、DOCX，并支持私聊和群聊**多图/多文件相册自动合并**（单次最多 10 个，总计不超过 25 MB）
- 支持独立图片模型生成和编辑图片、兼容聊天模型返回图片，或通过 Responses 图片工具生成图片（可能产生额外费用）
- 生成中可随时点「停止」，已生成的部分保留并计入上下文
- 白名单用户、白名单群组（群内所有成员可用）、管理员 / 超级管理员
- 群里通过 @Bot、回复 Bot 或 `/ask`、`/search` 提问，每人上下文独立；可引用他人消息提问
- 多组接入配置（URL + Key），自动拉取模型列表，`/model` 一键切换
- `/settings` 调整系统提示词、temperature、上下文长度、搜索与网页抓取等参数，即时生效
- API Key 加密存储，日志自动隐藏 Key 和 Token

---

## 1. 准备 Telegram Bot

1. 在 Telegram 找 [@BotFather](https://t.me/BotFather)，发送 `/newbot` 按提示创建，得到 **Bot Token**。
2. **要在群里用**：对 @BotFather 发送 `/setprivacy` → 选择你的 Bot → **Disable**。否则 Bot 看不到群里 @ 它的消息（或者把 Bot 设为群管理员）。改完要把 Bot 移出群再重新拉入才生效。
3. 你的 user_id：先把 `ADMIN_IDS` 留空启动一次，私聊 Bot 发送 `/id` 即可看到，填好后重启。

## 2. 配置 `.env`

复制 `.env.example` 为 `.env` 并填写：

| 配置 | 必填 | 说明 |
|---|---|---|
| `BOT_TOKEN` | ✅ | @BotFather 给的 Token |
| `ADMIN_IDS` | ✅ | 超级管理员 user_id，逗号分隔 |
| `SECRET_KEY` | ✅ | 加密 API Key 用的随机字符串（≥16 位）。**设置后不要修改**，否则已保存的 Key 无法解密 |
| `DEFAULT_BASE_URL` / `DEFAULT_API_KEY` / `DEFAULT_MODEL` | | 首次启动时自动创建一组接入配置；之后在 Bot 内用 `/provider` 管理 |
| `ALLOWED_USER_IDS` / `ALLOWED_CHAT_IDS` | | 首次启动时导入的白名单；之后用 `/allow_user`、`/allow_group` 管理 |
| `PROXY_URL` | | 代理，同时用于 Telegram 和 AI 请求，支持 `http://`、`socks5://` |
| `DATA_DIR` | | 本地运行时的数据目录，默认 `./data`（Docker 下固定为 `/data`） |
| `LOG_LEVEL` | | 默认 `INFO` |
| `TGBOT_IMAGE` | Docker | 镜像地址，例如 `ghcr.io/your-name/tgbot:latest` |

生成 `SECRET_KEY`：

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

---

## 3. 运行方式 A：本地 / Windows

需要 Python 3.10+。

```bash
python -m venv .venv
```

```bash
.venv/Scripts/python -m pip install -e ".[dev]"
```

```bash
.venv/Scripts/python -m bot
```

（Linux / macOS 把 `.venv/Scripts/python` 换成 `.venv/bin/python`。）看到 `Starting @你的bot名` 即启动成功，按 Ctrl+C 停止。必须在项目目录下运行，程序从当前目录读取 `.env`。

## 4. 运行方式 B：Docker（GitHub Actions 构建，GHCR 托管）

### 4.1 发布镜像

1. 把项目推送到 GitHub（`.env`、`data/` 已在 `.gitignore` 中，不会被提交）。
2. 打一个**版本 tag** 并推送，就会触发 [.github/workflows/release.yml](.github/workflows/release.yml)：

   ```bash
   git tag v1.0.0
   ```

   ```bash
   git push origin v1.0.0
   ```

3. 流程：先跑全部测试，测试通过后构建 `linux/amd64` + `linux/arm64` 镜像，推送到 `ghcr.io/<你的用户名>/<仓库名>`，打上 `1.0.0`、`1.0`、`latest` 三个标签。
   - tag 必须是 `vX.Y.Z` 格式；`v1.1.0-rc1` 这样的预发布版本不会更新 `latest`。
   - 在仓库的 **Actions** 页面查看进度；镜像出现在仓库主页右侧的 **Packages**。
4. GHCR 包默认**私有**。二选一：
   - 在包页面 **Package settings → Change visibility** 设为 Public，服务器可以直接拉取；
   - 保持私有，在服务器上用一个有 `read:packages` 权限的 Personal Access Token 登录：

     ```bash
     docker login ghcr.io -u 你的GitHub用户名
     ```

### 4.2 在服务器上部署

准备一个目录，放入仓库里的 [docker-compose.yml](docker-compose.yml) 和你的 `.env`（记得设置 `TGBOT_IMAGE`，镜像名必须是**小写**），然后：

```bash
docker compose pull
```

```bash
docker compose up -d
```

查看日志：

```bash
docker compose logs -f
```

- 数据库在该目录下的 `./data/bot.db`，容器重建不会丢失。
- 容器以非 root 用户运行，启动时会自动修正 `./data` 的权限。
- 容器异常退出会自动重启；日志单个文件最大 10 MB，保留 3 个。
- 代理在宿主机上时，`PROXY_URL` 写 `http://host.docker.internal:端口`，不要写 `127.0.0.1`。

### 4.3 升级

发布新 tag 后，在服务器上：

```bash
docker compose pull && docker compose up -d
```

想固定版本，把 `TGBOT_IMAGE` 写成具体版本号，例如 `ghcr.io/your-name/tgbot:1.0.0`。数据库会在启动时自动补齐新版本需要的表，无需手动迁移。

---

## 5. 使用

### 接口格式与图片生成

添加 `/provider` 时先选择该接入使用的协议：**Chat Completions**、**Responses** 或 **Anthropic Messages**；详情页也可修改格式。URL 可以填服务根地址、`/v1` 或对应完整接口地址。每个接入独立保存格式，不会随模型切换而使用其他接入的协议。旧配置若此前开启「CPA 订阅账号出图」，默认沿用 Responses；否则默认 Chat Completions，请在详情页检查并按服务实际协议修改。环境变量创建的默认接入默认为 Chat Completions。

- **独立图片模型**：管理员发送 `/image` 选择接入和模型，可从模型列表选择或手动输入。发送 `画图：一只坐在月亮上的猫` 调用 `/images/generations`；附带一张图片并发送 `改图：把背景改成蓝天`，或回复一张图片发送同样的指令，调用 `/images/edits`。两种指令均支持英文冒号，不切换聊天模型、不携带聊天历史或引用文字。改图每次一张，支持 JPG、PNG、WebP（最大 10 MiB），不支持相册；直接附图优先于回复的图片。图片只在请求中传送，不写入对话历史。群聊仍须按群触发规则 @Bot、回复 Bot 或使用 `/ask`。配置时不会调用图片服务；接入、账号和选定模型必须支持相应的 OpenAI 图片接口。
- **Responses 出图**：管理员可在 `/image` 为各 Responses 接入从已启用模型中选择或手动指定工具图片模型，也可使用服务默认。明确要求画图时，机器人根据问题中的常见出图词自动提供 `image_generation` 工具，由当前聊天模型决定是否调用；普通文本和阅读图片请求不携带该工具。关键词判断可能漏判或误判，请明确说“生成一张图片”等；服务、模型和账号必须支持该工具及所选图片模型。

图片模型选择列表会从所选接入获取模型，并合并 `/provider` →「管理模型」中已启用的模型；获取失败时仍可选择本地已启用模型或手动输入。列表不保证所列模型支持出图，选择图片模型不会自动将其加入聊天模型列表。
- **Chat Completions 出图**：若模型直接返回图片，机器人可接收图片或 Markdown 图片。部分服务要求在 `/settings` 开启「聊天模型图片输出」以请求 `modalities: ["image", "text"]`；不支持时请关闭。该开关仍是全局设置。
- **Anthropic Messages**：使用 `x-api-key` 和 `anthropic-version` 请求 `/messages`；支持文本、图片及 PDF 输入，具体能力取决于服务和模型。Anthropic 要求 `max_tokens`，未设置时使用 4096；temperature 超过 1 时按 1 发送。

旧的「图片生成模型」「CPA 订阅账号出图」全局开关不再使用；新图片配置与聊天模型分开保存。图片 URL 由 Telegram 获取，不由机器人主动下载。图片生成和编辑可能单独计费；请求超时或停止后服务端仍可能完成并计费，重试前请确认。不会自动重试图片请求或切换出图渠道。

### 阅读图片、相册与文件

私聊可直接上传或转发图片（支持多图相册）、PDF、TXT、Markdown、DOCX，并在附件说明中写问题；不写说明时默认请求总结或描述。也可以回复一条含附件的消息提问。群聊中请在附件说明中 @Bot，或通过回复 Bot 的消息触发（相册只需在其中一张图上 @Bot 即可合并整组图片）；也可回复附件并 @Bot 提问。单次相册最多 10 个附件，单个文件最大 10 MB，相册总大小不超过 25 MB。

- 图片支持 JPG、PNG、WebP；作为图片而非纯文本发送给模型，需当前模型和接入服务支持图片输入。
- PDF 原文件可使用 Responses 文件输入或 Anthropic document 输入发送，需模型和接入服务支持；Chat Completions 格式不发送 PDF。TXT/Markdown 需为 UTF-8 编码；DOCX 提取正文和表格中的文字，不提取图片或复杂排版。
- 提取的文本总计最多 3 万字。文件内容会发送给配置的 AI 服务，可能产生费用；机器人历史记录只保存附件标记和问题，不保存文件本身或提取内容，之后追问时如需重新阅读请再次提供附件。

### 联网搜索与网页链接摘要

- **联网搜索**：
  - 所有已授权用户可通过 `/search <问题>` 主动联网搜索（也可回复某条消息发送 `/search` 搜索引用内容）；管理员可在 `/settings` 中切换「联网搜索模式」（`关闭` / `仅 /search` / `自动联网`）。
  - 支持双模式路由（「搜索引擎」默认为**自动（原生优先）**）：
    - 当当前接入为 **Responses** 或 **Anthropic Messages** 时，自动透传上游原生 `web_search` 工具（可能产生上游搜索工具费用）；
    - 其他接入（如 Chat Completions / DeepSeek / Ollama）自动使用外部搜索：若管理员在 `/settings` 配置了 **Tavily API Key**（消息立即删除并加密存储）则优先使用 Tavily，其次 **SearXNG**，否则默认使用免 Key 的 **DuckDuckGo**。
    - 也可在 `/settings` 强制指定 `仅原生工具`、`DuckDuckGo`、`Tavily` 或 `SearXNG`。
  - 外部搜索结果仅注入当轮提示词，不写入数据库对话历史。
- **网页链接摘要**：
  - 在 `/settings` 中「自动抓取网页链接」默认开启。发送消息（或引用消息）中包含 `http(s)://` 链接时，机器人会自动抓取最多 3 个公开网页正文交给 AI 总结；仅发送链接时会自动提示 AI 总结网页内容。
  - 内置 SSRF 防护（拦截本地/内网 IP、非 HTTP(S) 协议和危险重定向），单页上限 2 MB、正文上限 1.2 万字；抓取失败时自动降级，不影响正常对话。网页正文不写入数据库对话历史。

### 权限

| 角色 | 来源 | 能做什么 |
|---|---|---|
| 超级管理员 | `.env` 的 `ADMIN_IDS` | 全部功能，包括增删管理员 |
| 管理员 | 超级管理员用 `/add_admin` 添加 | 切换模型、管理接入配置和参数、管理白名单；在任何私聊、任何群里都能对话 |
| 白名单用户 | `/allow_user` | 私聊对话 |
| 白名单群组 | `/allow_group` | 群里**所有成员**都能对话 |

不在白名单的人私聊 Bot 会收到自己的 ID（方便转给管理员）；未授权的群里 Bot 完全不响应。

### 在群里使用

1. 按第 1 节关闭隐私模式，把 Bot 拉进群，管理员在群里发送 `/allow_group`。
2. 群成员通过以下方式提问（可在 `/settings` → 群聊触发方式里分别开关）：
   - `@你的Bot 问题`
   - 回复 Bot 的消息继续追问
   - `/ask 问题`
3. 每个人的上下文互相独立。@Bot 时如果同时回复了别人的消息，被回复的内容会作为引用一起发给 AI，例如回复一条英文并 `@Bot 翻译一下`。
4. 回复生成中，消息下方有「⏹ 停止」按钮，只有提问的人和管理员能点。

### 管理模型与配置

以下命令仅管理员可用；涉及 Key 和参数的只能在私聊里操作。

- **`/model`**：列出所有已启用的模型，点一下即切换，对所有人生效。也可以直接 `/model deepseek-chat`。点击「🧠 修改当前模型思考等级」可为该接入下的模型单独选择等级，默认「服务默认」（不发送参数）；设置对所有人及后续请求生效。
  - Responses 使用 `reasoning.effort`，Chat Completions 使用 `reasoning_effort`；Anthropic Messages 使用 `thinking: adaptive` 和 `output_config.effort`（此时不发送 temperature）。
  - 不同模型和中转服务的支持范围不同；Anthropic 的 adaptive 模式也并非所有模型支持。不支持时请求可能失败，请改回「服务默认」。更高等级可能增加响应耗时及费用。
- **`/provider`**：管理接入配置（一组 名称 + Base URL + API Key）。
  - **添加**：选择接口格式后，按提示依次发送名称、URL、Key，你发出的 Key 消息会被立刻删除。随后自动测试连接、拉取模型列表，点选要启用的模型（支持搜索）。
  - 服务商不提供模型列表时，可手动添加模型名；测试连接可能发送极短的模型请求并产生费用。
  - 详情页可以改接口格式 / 名称 / URL / Key、测试连接、管理模型、删除。正在使用的模型不能取消勾选，它所属的接入配置也不能删除，需先用 `/model` 切走。
- **`/settings`**：系统提示词、temperature、回复上限、历史条数、上下文预算、闲置超时、请求超时、流式开关、群聊触发方式、访问模式（白名单 / 对所有人开放）等，每项都能一键恢复默认。
- **`/status`**：版本、运行时长、当前模型、今日请求数（成功 / 停止 / 失败，按服务器时区计算）、白名单和管理员数量、数据库大小、最近一次失败原因。
- **`/cancel`**：输入到一半想放弃时使用。

### 命令一览

| 命令 | 谁可以用 | 说明 |
|---|---|---|
| `/start` | 所有人 | 欢迎语；未授权用户显示自己的 user_id |
| `/new`（`/reset`） | 已授权 | 开启新对话 |
| `/ask <问题>` | 已授权 | 群里提问 |
| `/search <问题>` | 已授权 | 联网搜索并回答（支持回复消息） |
| `/id` | 所有人 | 查看 user_id / chat_id |
| `/help` | 已授权 | 帮助（按角色显示） |
| `/model [模型名]` | 管理员 | 切换模型 |
| `/image` | 管理员（仅私聊） | 配置独立图片模型与 Responses 图片工具模型 |
| `/provider` | 管理员（仅私聊） | 管理接入配置与启用的模型 |
| `/settings` | 管理员（仅私聊） | 参数配置（含联网搜索与网页抓取） |
| `/status` | 管理员（仅私聊） | 运行状态 |
| `/cancel` | 管理员 | 取消正在进行的输入 |
| `/allow_user <id>` | 管理员 | 添加白名单用户；也可以**回复某人的消息**发送 |
| `/deny_user <id>` | 管理员 | 移除白名单用户，同样支持回复 |
| `/allow_group [chat_id]` | 管理员 | 在群里发送则授权当前群；私聊时带上群 ID |
| `/deny_group [chat_id]` | 管理员 | 取消授权群组 |
| `/whitelist` | 管理员（仅私聊） | 查看白名单，点按钮直接移除 |
| `/add_admin <id>` | 超级管理员 | 添加管理员，同样支持回复 |
| `/remove_admin <id>` | 超级管理员 | 移除管理员；不带参数则列出所有管理员 |

---

## 6. 备份与迁移

所有数据都在 `DATA_DIR/bot.db` 一个文件里（接入配置、白名单、参数、对话记录）。

- **备份**：停止 Bot 后复制 `bot.db`，**同时保存好 `.env` 里的 `SECRET_KEY`**。没有原来的 `SECRET_KEY`，数据库里的 API Key 无法解密。
- **迁移到新服务器**：把 `bot.db` 放到新目录的 `data/` 下，`.env` 使用同一个 `SECRET_KEY`，启动即可。

## 7. 常见问题

**启动报 `Telegram rejected BOT_TOKEN`**
Token 填错了，或者该 Bot 已被 @BotFather 重置过 Token。

**连不上 Telegram / AI 服务（timeout、connection 错误）**
检查网络和 `PROXY_URL`。Docker 部署时代理地址不能写 `127.0.0.1`，见 4.2。

**群里 @ Bot 没反应**
1. 是否已关闭隐私模式，并在修改后把 Bot 移出群重新拉入；
2. 群是否已 `/allow_group`（群里发 `/id` 可以看到 chat_id）；
3. `/settings` 里群聊触发方式是否关掉了 @Bot。
未授权的群里 Bot 不会有任何回复，这是预期行为。

**接入配置显示「无法解密」**
`SECRET_KEY` 和保存 Key 时用的不一样。改回原来的值；如果找不回，只能在 `/provider` 里重新填写各个 Key。

**换了 `DEFAULT_*` 不生效**
`DEFAULT_*` 只在首次启动时使用，之后请用 `/provider` 修改。

**GitHub Actions 推送镜像失败（403 / denied）**
工作流已自行声明了 `packages: write` 权限，常见原因有两个：
1. 同名的镜像包之前被手动创建过：在包页面 **Package settings → Manage Actions access** 里给这个仓库加上 Write 权限；
2. 仓库属于某个组织，组织策略限制了 Actions 的权限：需要组织管理员放开。

---

## 8. 开发

```bash
.venv/Scripts/python -m pytest
```

- 运行时依赖锁定在 `requirements.lock`，Docker 镜像和 CI 都用它安装，保证和测试时的版本一致。
- 升级依赖时：修改 `pyproject.toml`，在一个干净的虚拟环境里 `pip install .`，再用 `pip freeze --exclude tgbot > requirements.lock` 重新生成，跑一遍测试后提交。
