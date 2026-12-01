# Telegram → 115 网盘桥接服务

一个自托管的 Docker 服务，把 Telegram 里的文件转发上传到 115 网盘，并把磁力链 / 下载链接提交到 115 离线下载。专为绿联（UGREEN）Dx4600 等 NAS 场景设计：单容器、单进程、可走 v2ray 代理、重启后恢复任务状态。

服务包含两个 Telegram 机器人（需要两个不同的 Bot Token：同一 Token 会被两个连接同时消费更新，导致重复回复，配置文件会拒绝重复 Token）：

| 机器人 | 作用 | 默认示例名 |
| --- | --- | --- |
| 上传 Bot | 接收聊天里发来的视频/文档/图片/音频等文件 → 下载到本机 → 上传到 115 指定目录的“年/月”子目录 | `yusbot` |
| 离线 Bot | 接收磁力链（magnet）、ed2k、http(s)/ftp 下载链接 → 提交到 115 离线下载 | `yu_td115_bot` |

两个机器人共用 `/help`、`/id`、`/dir`、`/status`、`/files` 等命令，只有 `TG_ALLOWED_USER_IDS` 里的账号可以使用。

## 工作流程

```
Telegram 文件
   │  Telethon（MTProto，可上传/下载 2GB，绕开 Bot API 20MB 限制）
   ▼
/data/downloads/2026/11/12345_影片名.mkv
   │  p115client（Cookie 或开放平台 access_token，10MB 分片上传 + 秒传）
   ▼
115 目录：/Telegram/2026/11/影片名.mkv

Telegram 链接消息
   │  提取 magnet / ed2k / http(s) / ftp
   ▼
115 离线下载：/Telegram/Offline/年/月（或当前聊天的 /dir 目录 + 年/月）
```

- 文件按消息发送时间（`TIMEZONE`，默认 `Asia/Shanghai`）落到 `年/月` 子目录；上传和离线下载都会自动分年月。
- 默认忽略转发到 Bot 的图片（`SKIP_PHOTOS=true`），避免相册里的截图占空间。
- 115 上的文件名保留 Telegram 原始文件名（本地暂存文件会带消息 id 前缀，仅用于防重名）。
- 下载阶段的状态消息会实时刷新：进度条、百分比、已下载/总大小、速度、剩余时间（约每 2.5 秒一次）。115 上传接口不返回进度，上传阶段显示目录与大小。
- 上传成功后默认删除本地文件，`KEEP_LOCAL=true` 可保留。
- 任务状态存 SQLite（WAL），容器重启时进行中的任务标记为失败，已下载未上传的文件可在 `/files` 中看到记录。
- 内置健康检查 HTTP 端口（默认 8099），`GET /health` 返回排队任务数。
- 可选网页后台（`:8099/admin`）：查看任务、暂停/继续下载、删除任务、手动重新上传本地文件、同步 115 删除状态、浏览并删除 115 上的文件，设置 `ADMIN_PASSWORD` 启用。

## 目录结构

```
.
├── app/
│   ├── config.py          # 环境变量与校验
│   ├── paths.py           # 文件名清洗、年/月目录、115 路径拼接
│   ├── links.py           # magnet/ed2k/http 链接提取
│   ├── db.py              # SQLite 任务与聊天设置
│   ├── health.py          # 健康检查 HTTP（同时托管网页后台）
│   ├── webadmin.py        # 网页后台：任务、本地删除、115 浏览/删除
│   ├── p115_login.py      # 115 扫码授权助手（Cookie / access_token）
│   ├── main.py            # 启动、任务装配、优雅退出
│   ├── core/
│   │   ├── p115.py        # p115client 封装（目录/上传/离线）
│   │   ├── queue.py       # 上传任务队列
│   │   ├── downloader.py  # Telegram 文件下载
│   │   ├── ingest.py      # 下载 → 上传流水线
│   │   └── offline.py     # 离线下载提交
│   ├── tg/                # Telethon 机器人：上传 Bot、离线 Bot、命令与消息模板
│   └── tests/             # 纯标准库单元测试
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── .env.example
```

## 一、准备

### 1. Telegram API 与 Bot Token

1. 打开 <https://my.telegram.org>，用你的 Telegram 账号登录，创建应用，得到 `api_id` 和 `api_hash`。
2. 找 [@BotFather](https://t.me/BotFather) 创建两个机器人，分别得到两个 `Bot Token`（不能相同）。
3. 给机器人发一条消息后，访问 `https://api.telegram.org/bot<TOKEN>/getUpdates` 查看自己的 `from.id`，填入 `TG_ALLOWED_USER_IDS`。

> 注意：服务使用 Telethon 以“机器人身份”通过 MTProto 连接，不是 Bot API HTTP 轮询。因此不需要公网 IP、webhook 或端口映射，但仍需要能访问 Telegram（国内网络需要代理）。

### 2. 115 授权：开放平台 Access Token（推荐）或网页 Cookie

服务支持两种 115 授权方式，用 `P115_AUTH` 选择（`cookie` / `open`）。

**方式 A：用 api.oplist.org 生成 token（免审核，最快）**

不想等开放平台审核时，可以用 OpenList 的令牌工具直接用 115 App 扫码，拿到标准的开放平台 token：

1. 打开 <https://api.oplist.org/>（国内备用：<https://api.oplist.org.cn/>）。
2. 下拉框选择「115 验证网盘」，勾选「使用 OpenList 提供的参数」，点「获取 Token」，用 115 App 扫码。
3. 页面会显示 `access_token` 和 `refresh_token`，复制它们。
4. 在 NAS 上写入令牌文件（容器已启动时）：

```bash
docker exec -it tg115-bridge python -m app.p115_login --open \
  --access-token "粘贴 access_token" \
  --refresh-token "粘贴 refresh_token"
```

5. `.env` 设置：

```dotenv
P115_AUTH=open
P115_APP_ID=
```

`P115_APP_ID` 可以留空：自动刷新只需要 `refresh_token`，不需要 app_id。

> 这组 token 属于 OpenList 的 115 应用，权限与稳定性取决于该应用，115 也可能随时调整；长期使用建议还是走方式 B 自己申请应用。

**方式 B：自己申请 115 开放平台应用（官方推荐长期使用）**

1. 打开 <https://open.115.com> 注册开发者（个人开发者需实名信息与用途说明），创建应用并等待审核（官方说明最长 7 个工作日）。
2. 审核通过后拿到应用的 `client_id`（即 `app_id`），在 `.env` 中设置：

```dotenv
P115_AUTH=open
P115_APP_ID=你的 client_id
P115_TOKEN_FILE=/data/state/p115-token.json
```

3. 首次授权（二维码会打印在终端，用 115 App 扫码）：

```bash
# 服务还没启动时
docker compose run --rm -it tg115 python -m app.p115_login
# 服务已在运行
docker exec -it <容器名> python -m app.p115_login
```

4. 令牌保存到 `data/state/p115-token.json`。服务会在 access_token 过期前自动刷新，并把 115 轮换后的新 refresh_token 写回该文件，容器重启后无需再次扫码。

> 115 的 refresh_token 是一次性的：每刷新一次就换新，旧值立即作废。请只让本服务读写该文件，不要复制到别处同时使用。
> 若不想申请开放平台应用，用下面的 Cookie 方式，上传/离线功能相同。

**方式 C：网页 Cookie（临时方案，会过期）**

在浏览器登录 <https://115.com>，从开发者工具（Application → Cookies）或 Cookie 导出插件取得 `UID`、`CID`、`SEID`、`KID`，写成一行保存为 `data/state/115-cookies.txt`（路径可用 `P115_COOKIE_FILE` 修改）：

```
UID=12345678; CID=xxxxxxxx; SEID=xxxxxxxx; KID=xxxxxxxx
```

`.env` 中保持 `P115_AUTH=cookie`。Cookie 过期后上传/离线会报鉴权错误，可以运行 `docker exec -it <容器名> python -m app.p115_login --cookie` 扫码刷新，或重新导出覆盖文件。

> Cookie 等同于账号密码，请只放在 NAS 本地，不要提交到 Git。`.gitignore` 已忽略 Cookie 与令牌文件。

### 3. 代理（可选但国内必配）

Telegram 的 MTProto 端口在中国大陆通常会被重置（日志表现为 `Server closed the connection: 0 bytes read ...` 或 `IncompleteReadError`），此时必须让容器走代理。镜像内已装好 `python-socks`，支持 SOCKS5 / SOCKS4 / HTTP 代理。

在 `.env` 里写：

```dotenv
TG_PROXY=socks5://host.docker.internal:1080
# 或 http://host.docker.internal:10809
# 带认证：socks5://user:password@192.168.1.10:1080
```

`docker-compose.yml` 已加 `host.docker.internal:host-gateway`，所以代理跑在 NAS 宿主机上时可以直接用 `host.docker.internal`。常见端口：

| 代理程序 | 地址写法 |
| --- | --- |
| v2rayN（Windows 电脑） | 需勾选“允许来自局域网的连接”，`socks5://电脑局域网IP:10808` 或 `http://电脑局域网IP:10809` |
| v2rayA（NAS 上） | `socks5://host.docker.internal:20170` 或 `http://host.docker.internal:20171` |
| Xray / v2ray 默认入站 | `socks5://host.docker.internal:10808` / `http://host.docker.internal:10809` |
| v2ray 服务端 | `socks5://host.docker.internal:1080` |
| Clash / mihomo | `http://host.docker.internal:7890`（mixed 端口同时支持 socks5） |

代理跑在另一个 Docker 容器里时，给它映射宿主机端口（如 `1080:1080`），再写 `host.docker.internal:1080`；或把两个容器放进同一网络用容器名。

启动日志会打印 `telegram proxy: socks5://...`，可确认配置是否生效。115 的上传与离线提交仍走 NAS 直连网络，不经过该代理。若启动时报“无法连接 Telegram”，按提示检查代理地址/端口是否可达。

## 二、配置

复制示例配置并填写：

```bash
cp .env.example .env
vi .env
```

关键变量：

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `TG_API_ID` / `TG_API_HASH` | 是 | my.telegram.org 创建应用所得 |
| `TG_BOT_INGEST_TOKEN` | 是 | 上传 Bot 的 Token |
| `TG_BOT_OFFLINE_TOKEN` | 是 | 离线 Bot 的 Token；必须与上传 Bot 不同 |
| `TG_ALLOWED_USER_IDS` | 是 | 允许使用的 Telegram 用户 ID，逗号分隔 |
| `ALLOW_ANY_USER` | 否 | `true` 时允许任何人（不建议公网机器人开启） |
| `P115_AUTH` | 否 | `cookie`（默认）或 `open`（开放平台 access_token） |
| `P115_APP_ID` | 否 | 自有开放平台应用的 `client_id`；仅扫码授权时需要，用 api.oplist.org 的 token 时可留空 |
| `P115_TOKEN_FILE` | 否 | 开放平台令牌文件，默认 `STATE_DIR/p115-token.json` |
| `P115_COOKIE_FILE` | 否 | Cookie 文件，默认 `STATE_DIR/115-cookies.txt` |
| `P115_UPLOAD_BASE` | 否 | 上传根目录，默认 `/Telegram`，实际落在 `/Telegram/年/月` |
| `P115_OFFLINE_DIR` | 否 | 离线下载默认目录，默认 `/Telegram/Offline`，实际落在 `/Telegram/Offline/年/月` |
| `TG_PROXY` | 否 | Telegram 出站代理，如 `socks5://host.docker.internal:1080` |
| `TIMEZONE` | 否 | 决定“年/月”归档的时区，默认 `Asia/Shanghai` |
| `WORKERS` | 否 | 同时下载/上传任务数，默认 2 |
| `MAX_FILE_GB` | 否 | 单个文件上限，默认 2（Telegram MTProto 单文件上限） |
| `MAX_OFFLINE_URLS` | 否 | 单条消息最多提交的链接数，默认 10 |
| `SKIP_PHOTOS` | 否 | 默认 `true`：忽略转发到上传 Bot 的图片；设为 `false` 则图片也下载上传 |
| `KEEP_LOCAL` | 否 | `true` 上传成功后保留本地文件，默认删除 |
| `HEALTH_PORT` | 否 | 健康检查端口，默认 8099 |
| `ADMIN_PASSWORD` | 否 | 网页后台密码；留空 = 关闭后台，设置后访问 `:8099/admin` |
| `OFFLINE_QUALITY_PREFERENCE` | 否 | 同一消息多个画质磁链时的优先级，默认 `1080p,2160p,720p,480p`（`4k` 等同 `2160p`） |

## 三、部署（绿联 Dx4600 / 通用 Docker）

### 方式 A：docker compose（推荐）

把本目录放到 NAS（例如 `/volume1/docker/tg115`），确保已安装 Docker 与 Compose 插件，然后：

```bash
cd /volume1/docker/tg115
docker compose up -d --build
docker compose logs -f
```

首次启动会拉取 `python:3.12-slim` 并安装依赖（telethon、p115client 等），需要能访问 Docker Hub / PyPI；国内 NAS 可先给 Docker 配置镜像加速。PyPI 慢时可在构建时指定镜像：

```bash
PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple docker compose up -d --build
```

### 方式 B：绿联 Docker 图形界面

1. 在“项目 / Compose”中新建项目，粘贴 `docker-compose.yml` 内容（或选择本目录）。
2. 将 `.env` 里的变量填到环境变量列表中，或把 `.env` 一起上传。
3. 映射两个目录：
   - `./data/downloads` → `/data/downloads`
   - `./data/state` → `/data/state`（Cookie、SQLite、Telethon session 都在这里）
4. 启动后查看日志，出现 `service ready` 即成功。

### 方式 C：GitHub + GHCR 拉取镜像（推荐长期使用）

这套方式不需要在 NAS 上构建，NAS 只拉镜像，升级也只要 `pull`。仓库里已带好 `.github/workflows/docker-image.yml`（推送到 GitHub 自动构建并推送 `ghcr.io/<用户名>/<仓库名>:latest`）和 `docker-compose.ghcr.yml`。

**电脑上（已装 Git）：**

```bash
cd "本目录"
git init -b main
git add -A
git -c user.name="你的名字" -c user.email="你的邮箱" commit -m "tg115 bridge"
git remote add origin https://github.com/<用户名>/<仓库名>.git
git push -u origin main
```

然后打开 GitHub 仓库的 **Actions**，等 `build-image` 变绿；在仓库右侧 **Packages** 里把包设为 Public（Private 则需要 NAS 先 `docker login ghcr.io`）。

**NAS 上：**

```bash
mkdir -p /volume1/docker/tg115 && cd /volume1/docker/tg115
# 只需要这两个文件，不需要整份源码
curl -fsSLO https://raw.githubusercontent.com/<用户名>/<仓库名>/main/docker-compose.ghcr.yml
curl -fsSL  https://raw.githubusercontent.com/<用户名>/<仓库名>/main/.env.example -o .env.example
cp .env.example .env
vi .env    # 填 TG_* 和 115_*，并加一行 TG115_IMAGE=ghcr.io/<用户名>/<仓库名>:latest
docker compose -f docker-compose.ghcr.yml pull
docker compose -f docker-compose.ghcr.yml up -d
docker compose -f docker-compose.ghcr.yml logs -f
```

以后的升级流程：

```bash
docker compose -f docker-compose.ghcr.yml pull
docker compose -f docker-compose.ghcr.yml up -d
```

说明与注意：

- 仓库名建议全小写（GHCR 镜像名不允许大写字母）。
- 国内访问 `ghcr.io` 可能很慢；如果拉取超时，可以继续用方式 A（NAS 本地构建），或把 Action 改成推送到阿里云 ACR。
- 如果仓库是 Private，NAS 上先执行 `echo <GitHub token> | docker login ghcr.io -u <用户名> --password-stdin`，再 `pull`。

### 验证

- 给上传 Bot 发 `/help`，应收到中文帮助。
- 给上传 Bot 发一个文件，应收到“收到任务”回执，随后状态消息更新为下载中 → 上传中 → 已完成。
- 给离线 Bot 发一条 magnet，应收到“已提交”回执；到 115 客户端查看离线任务。
- `curl http://NAS_IP:8099/health` 返回类似 `{"ok": true, "pending": {"downloads": 0, "uploads": 0}}`。

## 五、网页后台

在 `.env` 设置 `ADMIN_PASSWORD=一个强密码`，重新部署后浏览器打开：

```
http://NAS_IP:8099/admin
```

功能：

- **数据统计**：顶部卡片显示「今日」和「历史总计」：直接下载文件数、代理流量（Telegram 下载字节数，走代理，按 GB/MB 显示）、离线下载数量（1 个磁链/种子算 1 个），并附最近 7 天趋势柱图（固定显示连续 7 天，包含没有数据的日期；全部为 0 时显示“近 7 天暂无记录”）。统计独立存储，清空任务记录不会清掉历史统计。
- **版本信息**：页面右上角显示当前构建的提交号与 Actions 构建号（如 `构建 c92f3f5 · #42`），悬停可看完整 SHA，便于确认 NAS 拉到的镜像是否为最新版本。
- **任务列表**：查看最近的下载/上传任务、状态、本地文件是否还在、115 是否已上传；条目多时列表内部滚动，不撑高整页。
- **一键暂停 / 恢复**：「暂停全部」停止正在下载的任务、把所有排队任务置为已暂停，并且新转发/新磁链也会停在已暂停状态；「恢复全部」重新排队，本地文件不完整的会尝试从 Telegram 重新下载。注意：已经开始向 115 传输的上传无法中途打断，会等当前文件传完。
- **清空失败 / 清空已完成 / 清空全部**：「清空失败」只删失败记录，「清空已完成」只删成功记录，「清空全部」会先取消正在下载的任务再删记录。三者都**不会**删除本地暂存文件。
- **手动重新上传**：任务失败但本地暂存文件还在时，点“上传115”重新排队上传，适合 token 过期、临时网络错误后的补救。
- **暂停 / 继续**：下载中的任务可暂停（停止下载并删除未完成的临时文件），暂停后可继续（有完整本地文件则直接上传，否则重新下载）。
- **删除任务**：删除任务记录和本地暂存文件；下载中的任务会先被停止。
- **删除本地文件**：只允许删除 `DOWNLOAD_DIR` 目录内的文件，并同步删掉任务记录，释放 NAS 空间。
- **删除 115 文件**：任务已上传时，可一键删除 115 上对应的文件（按上传时记录的文件 ID）。
- **同步 115 状态**：如果你在 115 客户端手动删除了文件，点“同步 115 状态”（或单行“同步”），后台会重新检查并标记「115 已删除」；本地文件还在时会显示“上传115”按钮，可一键补传。
- **浏览 115**：输入或点击目录逐级浏览，勾选文件/文件夹后可删除。

说明与安全：

- 不设置 `ADMIN_PASSWORD` 时后台完全关闭（访问返回 503），`/health` 不受影响。
- 后台是普通 HTTP，密码和 Cookie 不加密传输；请只在局域网使用，或放到反向代理 / VPN 后面。
- 登录 Cookie 使用 HMAC 签名，改密码后旧会话自动失效。

## 六、机器人命令

| 命令 | 说明 |
| --- | --- |
| `/start` / `/help` | 帮助与当前配置 |
| `/id` | 显示你的 Telegram 用户 ID 和当前聊天 ID |
| `/dir` | 查看当前聊天的 115 目标目录 |
| `/dir /Telegram/电影` | 设置当前聊天的 115 目标目录（上传 Bot 的“年/月”会加在该目录下；离线 Bot 也加“年/月”） |
| `/status` | 查看当前聊天的任务统计与默认目录 |
| `/files` | 查看最近 10 个任务 |

- 上传 Bot：直接发送文件即可，支持单文件、相册（多图/多视频）。单文件超过 `MAX_FILE_GB` 会被拒绝。默认忽略图片；115 上沿用 Telegram 原始文件名。
- 离线 Bot：直接发送文本消息，自动提取链接；不以 `/` 开头的消息才视为链接消息。支持一条消息多个链接（上限 `MAX_OFFLINE_URLS`），提交到 `目录/年/月`。同一条消息里带多个画质标签（如 `4K:`、`1080P:`）时，只提交 `OFFLINE_QUALITY_PREFERENCE` 里优先级最高的一个，避免重复离线任务。

## 七、常见问题

**我在 115 客户端手动删了文件，网页后台还显示“已完成”？** 点任务上方的「同步 115 状态」（单行也可以点「同步」）。后台会按任务记录的文件 ID 重新检查，标记「115 已删除」；如果本地暂存文件还在，会出现「上传115」按钮，可一键补传。

**为什么转发图片没有反应？** 默认 `SKIP_PHOTOS=true`，上传 Bot 会忽略纯图片和相册里的图片；需要图片也上传时设为 `false`。视频、文件、语音不受影响。

**上传时报 `cannot import name 'DirNode' from partially initialized module 'p115client.type'`？** 这是 p115client 0.0.9.7.8.3 的循环导入缺陷（`const` 与 `type` 互相 import）。镜像构建阶段已自动打补丁，拉取 2026-11-30 之后的镜像即可；旧镜像会复现。

**为什么不用 Bot API？** Bot API 的 `getFile` 限制 20MB，且需要公网 webhook。Telethon 以 MTProto 连接，机器人账号可下载/上传最大 2GB，更适合 NAS 内网部署。

**上传速度慢 / 分片大小？** p115client 单次上传分片 10MB，这是 115 网页上传的常用分片；大文件会顺序上传，受 NAS 上行带宽与 115 服务器限制。秒传命中时会很快完成。

**Cookie 总是过期，能用 115 的 Access Token 吗？** 可以。最快的方式是用 <https://api.oplist.org/> 扫码拿到 access_token/refresh_token，用 `python -m app.p115_login --open --access-token ... --refresh-token ...` 保存，然后设 `P115_AUTH=open`。也可以自己申请开放平台应用：把 `P115_AUTH` 设为 `open` 并配置开放平台 `P115_APP_ID`，用 `python -m app.p115_login` 扫码一次，服务会保存 access_token + refresh_token 并在过期前自动续期，不需要再管 Cookie。代价是要在 <https://open.115.com> 注册开发者、创建应用并通过审核。如果暂时不想申请，继续用 Cookie 模式，过期后用 `python -m app.p115_login --cookie` 扫码刷新即可，无需重新 build。

**上传有进度条吗？** 下载阶段有（百分比、速度、剩余时间，约 2.5 秒刷新一次）。115 的上传/离线接口不返回进度回调，所以上传阶段只显示目录和文件大小，完成后直接给结果。

**Telegram 报 FloodWait？** Telethon 默认会自动等待；本项目把 `flood_sleep_threshold` 设为 0（全部由库里等待），任务会暂停而不是失败。频繁重启或大量消息时可能触发。

**容器重启后任务丢失？** 任务在 SQLite 里；重启时未完成的任务会标记为“失败（服务重启，任务中断）”。已下载未上传的文件仍在 `/data/downloads/年/月` 下，可重新发送或手动补传。

**115 离线下载没有速度？** 那是 115 侧的离线任务状态，与桥接服务无关；115 会员与资源热度决定速度。离线任务可在 115 客户端或网页查看。

**NAS 时间不对导致“年/月”错乱？** 设置 `TIMEZONE`，并确保容器未覆盖 TZ（compose 已传 `TZ`）。

**日志在哪？** `docker compose logs -f`；日志为单行 JSON 风格文本，包含任务 ID、用户 ID 与错误原因。

## 八、开发与测试

项目不依赖第三方包即可运行单元测试（测试用标准库 + 假对象）：

```bash
python -m compileall -q app
PYTHONPATH=. python -m unittest discover -s app/tests -t .
```

Docker 内验证：

```bash
docker compose run --rm tg115 python -m unittest discover -s app/tests -t .
```

依赖版本固定在 `requirements.txt`：`telethon==1.46.0`、`p115client==0.0.9.7.8.3`、`cryptg`、`PySocks`、`tzdata`。

## 七、安全与合规

- Cookie 模式使用非官方的网页接口，存在被 115 判定异常、限速或封禁的风险；开放平台（`P115_AUTH=open`）走官方授权接口，建议优先使用。请使用自己的账号并控制频率。
- Cookie、Bot Token、session 文件都在 `data/state`，请限制 NAS 目录权限，不要分享该目录。
- 仅限个人备份自己的文件；请遵守 Telegram、115 的服务条款及当地法律。
