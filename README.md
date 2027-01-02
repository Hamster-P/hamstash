# HamStash（囤番鼠）

![version](https://img.shields.io/badge/version-1.0.0-orange)
![platform](https://img.shields.io/badge/platform-Windows%20%7C%20Docker(NAS)-blue)
![license](https://img.shields.io/badge/license-GPL--3.0-green)

个人使用的动漫媒体库管理工具。以 Bangumi 为数据源管理追番进度，把「订阅 → 资源匹配 → 整理归档 → 观看记录」这条链路自动化，让番剧库始终保持整齐、可续看。资源的实际获取通过 qBittorrent 完成。

**客户端是 Windows 桌面应用；后端既可以和客户端一起装在这台 Windows 上（一体版），也可以单独跑在 NAS 上（Docker），多台电脑连同一个后端共享媒体库与观看进度。**

## 截图

| 追更日历 | 本地媒体库 |
| :---: | :---: |
| ![追更日历](docs/img/tracking.png) | ![本地媒体库](docs/img/library.png) |
| 本季新番按星期几排布、可按番名筛选 | 已入库番剧封面墙，记录每集观看进度 |
| **番剧详情 / 续看** | **剧场版** |
| ![番剧详情](docs/img/detail.png) | ![剧场版](docs/img/movies.png) |
| 分季分集、一键续看（内置 mpv / 外部播放器） | 剧场版单独归类，区分已看 / 未看 |
| **下载详情** | **RSS 订阅自动追更** |
| ![下载详情](docs/img/download.png) | ![RSS 订阅](docs/img/rss.png) |
| 实时反映 qBittorrent 任务与整理状态 | 按番名 + 字幕组 + 画质规则自动追新 |

## 这是什么 / 不是什么

HamStash 解决的是「追一堆番、手动整理分类、手动记录看到哪、手动开播放器」这一整套体力活。

它不是资源站，也不是下载器，本身不托管、不提供、不分发任何影视资源。番剧的检索结果来自 dmhy / AnimeGarden / nyaa.si 等独立的第三方公开站点，实际下载由 qBittorrent 执行——HamStash 只是把这些你原本要手动完成的步骤串起来、自动化掉的中间调度层。你连接哪些站点、下载哪些内容，均由你自行决定并自行负责。

因为是按自己的使用习惯做的个人工具，界面和数据源目前只覆盖日语番剧，客户端只做了 Windows 桌面端。

## 功能

按「从追更到看上」的使用流程排列：

- **追更**：本季新番播出日历，按星期几分组展示，自动过滤掉非日本制作的条目；可按番名即时筛选。
- **搜索与下载**：关键词 / 年份 / 季度检索 Bangumi 番剧库；对接 dmhy / AnimeGarden / nyaa.si 等第三方公开站点做资源匹配，支持画质 / 字幕语言 / 文件格式筛选，提交下载前有改名预览可确认目标文件名，确认后交给 qBittorrent 执行。
- **RSS 订阅自动追更**：给某部番建一条订阅规则（关键词 + 字幕组 + 画质），后台按设定间隔自动轮询、命中就自动提交下载——完全自建的轮询引擎，不依赖 qBittorrent 自带的 RSS。
- **下载完成自动整理归档**：文件到位后自动按「番名 / 季度 / 集数」改名并归档进媒体库；也可以关闭自动改名，原样保留目录结构（应对 BD 原盘 / 合集这类不该被拆的资源）。
- **本地媒体库**：展示已入库番剧的封面、中文标题、简介，记录每集观看进度与「未看」角标；支持内置 mpv 连续播放（自动接播下一集），也可以呼出外部播放器（如 PotPlayer，通过窗口标题同步进度）。
- **手动字幕下载（测试）**：管理模式下可从季度或单集入口搜索免登录的迅雷字幕，整季批量匹配、按语言 / 发布组偏好保存。
- **手动匹配**：文件夹名字和 Bangumi 条目对不上时，可手动搜索绑定，不改动物理文件夹。
- **多端连接（本机 / NAS）**：客户端可添加、切换多个后端，每个后端单独记住地址、密钥和播放路径；后端在 NAS 时，视频由客户端通过你本机能访问的共享路径直接播放，切换后端后正在播放的进度仍记回它原本的后端。同一个媒体库同一时间只允许一个后端写入，另一个连上会自动只读并提示，避免互相写坏。
- **备份与迁移**：一键导出 / 导入**数据**（观看记录、订阅、媒体库条目、封面选择等），不含跟具体机器有关的设置，换机 / 重装 / 换后端只恢复数据；备份带版本标记，新版本的备份不能恢复到更旧版本的程序，避免弄坏库。

更详细的分页面操作说明见 [docs/MANUAL.md](docs/MANUAL.md)。

---

## 用法一：Windows 一体版（单机）

后端和客户端都装在这台 Windows 上，后端随系统自启（Windows 服务）。适合「就在自己这台电脑上用」。

**依赖**：一份正在运行、已开启 WebUI 的 [qBittorrent](https://www.qbittorrent.org/)。

**安装**：前往 [Releases](https://github.com/Hamster-P/hamstash/releases) 下载最新的 `HamStash_x.y.z_x64-setup.exe`，双击安装即可——安装程序会自动注册并启动后台服务（`HamStashServer`）。第一次启动会引导你填写本机 qBittorrent 的连接信息，并可一键应用推荐的 WebUI 设置。

![首次连接 qBittorrent](docs/img/qb-setup.png)

**升级 / 卸载**：直接装新版安装包即可覆盖升级；卸载不会删除数据库 / 设置，重装不影响已有数据。

---

## 用法二：后端跑 NAS（Docker）+ Windows 客户端连接

后端常驻 NAS、**自带一个 qBittorrent**，家里多台 Windows 客户端连上它，共享媒体库与观看进度。适合「片子放 NAS、多设备看」。

> 客户端仍是 Windows 桌面应用（用法一的安装包），只是连接到 NAS 上的后端，而不是本机。

### 1. 准备目录与源码

- 在 NAS 上建好两个目录：成品库（如 `/volume1/anime`）和下载暂存（如 `/volume1/downloads`）。
- 把本仓库的 **`server/` 目录**和根目录的 **`docker-compose.yml`** 放到 NAS 上同一个文件夹里（例如 `/volume1/docker/hamstash/`，保持 `docker-compose.yml` 和 `server/` 并排）。`server/` 里的 `venv/`、`data/`、`build/` 不用拷。

### 2. 配置 `.env`

复制 `.env.example` 为 `.env`，按实际修改：

```ini
# 宿主机上的成品库 / 下载暂存目录（后端和自带 qB 会挂成相同容器路径 /anime、/downloads）
LIBRARY_HOST_PATH=/volume1/anime
DOWNLOAD_HOST_PATH=/volume1/downloads

# 对外端口
SERVER_PORT=17420        # 后端
QBIT_WEBUI_PORT=8080     # qBittorrent WebUI

# 共享密钥：在局域网/公网暴露时强烈建议设置；客户端连接档要填同一串。留空=不启用鉴权。
API_KEY=

# qBittorrent WebUI 账号密码（见下一步）
QBIT_USERNAME=admin
QBIT_PASSWORD=

# 对齐文件权限（群晖常用）、时区
PUID=1000
PGID=100
TZ=Asia/Shanghai
```

### 3. 启动

```bash
docker compose up -d --build
```

> 群晖等 NAS 的图形界面（Container Manager）：新建「项目」，路径选到 `docker-compose.yml` 与 `server/` 所在的那个文件夹，它会读取 `.env` 并构建启动。

首次启动后，linuxserver 版 qBittorrent 会在容器日志里打印一个临时密码：

```bash
docker logs <项目名>-qbit | grep -i password
```

用 `admin` + 这个临时密码登录 `http://NAS_IP:8080`，在 qB 里改成你自己的密码，回填 `.env` 的 `QBIT_PASSWORD`，再 `docker compose up -d` 让后端用新密码重连。

### 4. 客户端连接

打开 Windows 客户端 → 设置 → **连接的服务端** → 新增：

- **后端地址**：`http://NAS_IP:17420`
- **共享密钥**：填 `.env` 里的 `API_KEY`（没设就会自动隐藏这一项）
- **本机播放前缀**：填这台 Windows 能访问到该媒体库的路径，推荐用 UNC（如 `\\NAS_IP\anime`）而不是映射盘符——后端是 Linux 路径时这一项必填，否则无法播放。

点「测试」通过即可切换使用。

> Docker 下，媒体库目录 / 下载目录 / 后端端口由容器固定，客户端里显示为只读、不可改；要改请调整容器的目录 / 端口映射。

详细的路径含义、多端连接与排错见 [docs/部署-NAS与多端连接.md](docs/部署-NAS与多端连接.md)。

### Docker 版的更新方式

更新 = **更新源码 + 重新构建镜像**（后端镜像是在 NAS 本地从源码构建的）：

1. 用新版本的 `server/` 覆盖 NAS 上的 `server/`（`docker-compose.yml` 有变动也一起覆盖）。
2. 重新构建并启动：

   ```bash
   docker compose build --no-cache
   docker compose up -d
   ```

   `--no-cache` 确保用新代码从头编译。数据不受影响——媒体库 / 下载目录是挂载目录，实例身份 / 缓存 / 设置在持久化卷里。

> **群晖 Container Manager 注意**：它的「构建」会复用缓存镜像、经常编不进新代码。可靠做法是：停止项目 → 清除 → 到「映像」里**删掉 `anime-server` 镜像** → 再「构建」。单纯点「重新启动」只是用旧镜像重开容器，不会更新代码。

---

## 技术架构

- **客户端**（`client/`）：Tauri 2 + React 19 + TypeScript + Tailwind CSS v4；内置 mpv 作为 Tauri sidecar 播放器，通过命名管道做播放列表 / 进度 IPC；Rust 侧用 Win32 API 监视 PotPlayer 窗口标题以支持外部播放器进度同步。连接档（后端地址 / 共享密钥 / 播放前缀）存在客户端本地。
- **后端**（`server/`）：Python + FastAPI + SQLite（SQLAlchemy），对接 qBittorrent WebUI API 和 Bangumi API，`anitopy` 做文件名解析，`beautifulsoup4` 解析站点页面。共享密钥鉴权、媒体库目录占用保护（同一库同一时间只允许一个写者）、跨后端连接身份校验均在后端实现。
- **路由约定**：`server/routers/` 下每个文件与 `client/src/pages/` 下的一个页面一一对应，`services/` 里放不依附于单个页面的后台逻辑（RSS 轮询、整理归档、占用锁等）。
- **两种部署**：Windows 下后端用 PyInstaller 打包成独立 exe，通过 NSSM 注册为本地 Windows 服务随系统自启；NAS 下后端与一个 qBittorrent 同一套 `docker-compose.yml` 起，媒体 / 下载目录挂成相同容器路径。

## 开发

```bash
# 前端
cd client
npm install
npm run tauri dev

# 后端
cd server
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

## 打包发布（Windows 安装包）

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build-release.ps1
```

会依次：用 PyInstaller 打包后端 → 准备 NSSM → 用 Tauri 打出 NSIS / MSI 安装包，产物在 `client\src-tauri\target\release\bundle\` 下。

## Fork 指南

**原仓库不需要为你开任何权限。** Fork 出去就是你自己的仓库，用你自己的 Actions 额度和 Secrets —— 原仓库的 Secrets 不会随 fork 带走（GitHub 的设计），必须自己配一份。

日常改动的 CI（`.github/workflows/ci.yml`，跑后端单元测试 + 前端类型检查 + Rust 编译检查）不依赖任何 Secret，fork 后开 PR 就能直接跑。真正需要自己动手的是**发版**这条链路：

1. **签名密钥（不配会直接构建失败）**
   `client/src-tauri/tauri.conf.json` 的 `createUpdaterArtifacts: true` 要求对安装包签名。
   自己生成一对：
   ```powershell
   cd client
   npm run tauri signer generate -- -w hamstash.key
   ```
   - 私钥文件的**完整内容** → 你仓库的 `Settings > Secrets and variables > Actions`，名为 `TAURI_SIGNING_PRIVATE_KEY`
   - 生成时设的密码 → 同处，名为 `TAURI_SIGNING_PRIVATE_KEY_PASSWORD`
   - 公钥 → 替换 `tauri.conf.json` 里 `plugins.updater.pubkey`
   - **私钥不要提交进仓库**

2. **更新端点**
   `client/src-tauri/tauri.conf.json` 的 `plugins.updater.endpoints` 默认指向本仓库的 Releases。
   不改的话，你 fork 构建出来的客户端会跑到**原仓库**去检查更新、并装上原仓库的包。

3. **更新日志源**
   `server/services/changelog.py` 的 `CHANGELOG_URL` 同理，默认拉的是原仓库的 `CHANGELOG.md`。

4. **TMDB API Key**
   `server/tmdb_client.py` 的 `TMDB_API_KEY` 是本项目申请的共享 key（用于背景图 / LOGO / 分级等）。
   建议去 [TMDB](https://www.themoviedb.org/settings/api) 免费申请一个换掉，避免大家共用一个配额被限流。

5. **客户端只支持 Windows**
   捆绑了 nssm（注册后台服务）、vulkan-1.dll、mpv，`release.yml` 固定 `windows-latest`，没有跨平台构建。（后端的 Docker 版可跑在任意 Linux/NAS 上。）

6. **GPL-3.0**
   衍生项目同样必须以 GPL-3.0 开源。

### 维护提醒：npm 的安装脚本白名单

npm 12 起，`npm install` 默认**不再执行**依赖的安装脚本，需要显式批准。本仓库 `client/package.json` 里的

```json
"allowScripts": { "esbuild@0.28.1": true }
```

就是这个白名单 —— esbuild 的平台二进制靠 postinstall 安装，不放行会导致前端构建产出坏包。

注意这个 key 是**精确版本号**。将来升级 vite / esbuild、重新生成 `package-lock.json` 之后版本号对不上，脚本会重新被拦，需要再跑一次：

```powershell
cd client
npm approve-scripts
```

CI 的 `npx esbuild --version` 那一步就是用来提前发现这种情况的。

## 数据存储

- **Windows 一体版**：数据库（观看记录、订阅规则、下载任务等）在配置媒体库目录前存于 `%ProgramData%\hamstash\`；配置媒体库目录后自动迁移到该目录下的隐藏文件 `.anime_hub.db`，换电脑 / 重装只要媒体库所在盘还在，数据就跟着找得回来。
- **Docker 版**：数据库跟随媒体库目录（落在 `/anime/.anime_hub.db`，即你挂载的宿主目录，持久保存）；实例身份 / 缓存 / 设置在持久化卷里，重建镜像不丢。

## 免责声明
- 本软件为个人开发的媒体库管理工具，仅供个人学习、研究与交流使用，任何人不得将其用于商业用途，亦不得用于任何违法违规活动。
- 本软件自身不托管、不提供、不分发任何影视资源。软件所对接的 dmhy、AnimeGarden、nyaa.si 等为独立的第三方公开站点，其内容与本项目无关，本项目对这些站点的可用性、合法性及内容不作任何担保、亦不承担任何责任。
- 用户通过本软件检索、下载、存储的一切内容，以及由此产生的一切后果，均由用户本人自行判断并承担全部责任，与本软件作者无关。请在使用前确认相关行为符合你所在国家或地区的法律法规，并尊重相关版权。
- 本软件代码基于 GPL-3.0 开源。任何人对代码进行修改、人为去除相关限制后再行分发、传播并造成责任事件的，由修改发布者自行承担全部责任。
- 若本软件无意中侵犯了您的合法权益，请通过 Issue 联系，我会及时处理。

## License

[GPL-3.0](LICENSE) —— 可以自由使用 / 修改 / 分发，但衍生项目也必须保持开源。
