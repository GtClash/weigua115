# Jellyfin 配合 115 网盘搭建影视库

把 115 网盘里的影视变成 Jellyfin 影视库：新片存进 115 的「未刮」文件夹，
几分钟后自动刮削（TMDB 海报/剧情/演员/集缩略图）、自动分类、入库播放，
元数据还会回传到 115 对应文件夹备份。日常以轻量 count 探测为主
（每 2 分钟 1 个小请求）、低频全量兜底（每 6 小时一次），
请求量低、不易触发 115 风控。

> 本项目不提供任何影视资源，不含账号凭据。使用者仅管理本人拥有或获授权
> 的文件，并遵守 115、TMDB 等服务条款。出处与许可证见 [NOTICE.md](NOTICE.md)。

## 原理（先看懂再动手）

```
你在 115 存新片
      │  只存进「未刮」收件箱（文件夹或裸文件都行）
      ▼
inc115（每 2 分钟跑一次，systemd timer）
      │  ① 1 个请求查「未刮」文件数（category/get 的 count）
      │     没变化 → 立刻退出，这一轮只花了 1 个请求
      │  ② 有新片 → 列出新片 → TMDB 刮削 → 本地生成
      │     STRM + NFO + poster/fanart/clearlogo/季海报/集缩略图
      │  ③ 按 TMDB 类型/题材/语言/出品地自动分类，
      │     把 115 里的文件夹挪进对应分类（裸文件先建
      │     「片名 (年份)」子文件夹再挪，元数据不散落）
      │  ④ 元数据回传队列：把 NFO/图片传回 115 对应片名
      │     文件夹（传新 → 回读校验 → 删旧同名，串行慢速）
      │  ⑤ 定向通知 Jellyfin 只扫新路径（不全库扫描；
      │     临时 API Key 由程序写进 Jellyfin 数据库、用完即删，
      │     你不需要手动创建，见第 5 步说明）
      ▼
Jellyfin（只读本地 NFO，刮削器全关）
      │  库里只有 STRM（文本文件，里面是一条本地解析地址）
      ▼
play115（局域网小服务，端口 12366）
      │  播放时把 STRM 里的 pickcode 换成 115 直链（缓存 10 分钟），
      │  再以 Range 流式转发给客户端，拖进度条不卡；
      │  直链失效（401/403/410）自动重新解析重试
      ▼
客户端经 play115 转发播放 115 CDN 的视频流，视频不落本地硬盘
```

注意播放链路的准确表述：**不是 302 跳转**。客户端连的是局域网里的
play115，play115 解析出 115 直链后把视频流转发给客户端。所以播放流量
会经过 play115 所在机器的网卡（只转发、不存盘），这台机器的局域网
带宽要够（千兆起步，见「硬件与环境要求」）；在家播放不占宽带上行，
下行从 115 CDN 拉流。

关键设计（和全量扫描方案的区别）：

- **检测靠 count，不靠扫目录**：115 文件夹的更新时间不可靠（子文件变了
  父文件夹时间不变），但 `category/get` 返回的真实文件数可靠。所以
  「未刮」每 2 分钟查 1 次 count；分类区每 10 分钟查 1 次父目录 count，
  变了才全列；每 6 小时一次全量兜底（防删一加一净零、纯改名漏检）。
- **Jellyfin 不刮削**：元数据全部由 inc115 写成本地 NFO/图片，Jellyfin
  只读。避免两边刮削打架、海报被覆盖。
- **STRM 不写死直链**：直链会过期。STRM 里写的是本地 play115 地址 +
  pickcode，播放瞬间才解析，起播快、拖进度顺。
- **元数据双份**：本地一份 + 回传 115 片名文件夹一份。本地盘坏了，
  115 里还有全套 NFO/图片，重新生成 STRM 即可恢复。再加每周第三份
  独立备份（见「备份恢复」）才算容灾。
- **不覆盖原则**：已有 NFO/海报/季海报/集缩略图不覆写，只补缺失，
  你手动换过的图不会被冲掉。
- **慢就是安全**：所有 115 请求串行、间隔 ≥1 秒，上传 ≥2 秒；
  遇到 401/403/429 立刻停并退避 1 小时，绝不重试刷接口。

## 前置条件

1. **115 网盘账号**（建议会员，直链速度与空间都靠它），影视文件已在 115 里
   或准备往里存。
2. **一台常开的 Linux 机器**：NAS、软路由虚拟机、旧电脑都行。需要能跑
   Docker（Jellyfin）+ Python 3.10+（inc115/play115，纯标准库，
   回传上传部分另需 py115 库，见第 5 步）。内存 4GB 起（8GB 更从容），
   本地只存元数据，几千集也就 1–2GB。详见下「硬件与环境要求」。
3. **局域网固定 IP**：给这台机器在路由器里绑静态 IP（下文
   `192.168.1.10`、备份脚本里的 `192.168.1.11` 等都是**示例 IP**，
   全部换成你自己的）。STRM 里写死这个 IP，IP 变了全库播不了。
   顺手在路由器里核对：关掉 UPnP 自动端口映射、确认没有把
   8096（Jellyfin）/12366（play115）做端口转发到公网。
4. **TMDB 账号 + API Key**（免费，见第 3 步）。
5. 能访问 TMDB 的网络：`api.themoviedb.org`、`image.tmdb.org` 在国内
   通常需要代理。115 请求则必须直连（走代理易触发风控），本方案两者
   分开走：TMDB 走你配置的代理，115 永远直连。

## 硬件与环境要求

这套方案的负载很轻：视频本体在 115，本地机器只跑 Jellyfin 界面、
元数据刮削、直链解析与播放流转发，不转码、不存视频。实测一台
**Intel N100 + 8GB 内存**的软路由虚拟机同时跑 Jellyfin + inc115
绰绰有余，日常 CPU 几乎无感。

### 115 账号

- **建议 115 会员**：空间容量和直链下载速度都靠它。影视库动辄几 TB，
  免费空间装不下；直链限速则直接决定 4K 原盘能不能流畅播。
- 账号只给自己用。cookie 登录态互踢（见第 2 步），别在多台机器上
  高频共用同一份 cookie。

### 本地机器（跑 Jellyfin / inc115 / play115）

| 项目 | 下限（能跑） | 推荐（实测口径） |
|---|---|---|
| CPU | 双核 x86_64 或同级 ARM | N100 级别四核小主机 / NAS / 软路由虚拟机 |
| 内存 | 4GB（只跑 Jellyfin+inc115） | 8GB（还能同机跑其他小服务） |
| 本地磁盘 | 10GB 空闲 | 20GB+，另有一块盘放每周备份 |
| 系统 | 带 systemd 的 Linux（Debian/Ubuntu 等） | 同左，常开 |

- **不需要显卡/核显**：转码是关掉的（见第 4 步），没有硬件转码需求。
  客户端必须能直放你的片源格式（见下「客户端」）。
- **本地磁盘只存元数据**，不存视频。粗略估算：

  ```
  本地占用 ≈ 视频数 × 0.5MB（STRM/NFO/海报/集缩略图）
             + Jellyfin 配置/数据库（几百 MB）
  备份占用 ≈ 本地占用 × 保留份数（默认 8 份，压缩后更小）
  ```

  几千集的库预留 10GB 空闲足够；集缩略图多的剧集库按上式放大预留。
- **同机还是分机都可以**：Jellyfin、inc115、play115 三个组件可以全放
  一台机器（单机合并最简单，STRM 里的 IP 指向本机即可）。也可以拆开：
  实测部署是 play115 放在更稳的宿主机上、Jellyfin+inc115 放在虚拟机里，
  任一组件重启不影响其他。拆分时注意 STRM 里的 IP 必须指向 play115
  所在机器，且该 IP 要固定（路由器绑静态 IP）；分机部署的具体改法
  见第 6 步末尾。

### 网络

- **局域网千兆起步**：播放流量经 play115 转发（客户端 ← play115 ←
  115 CDN），play115 所在机器的网卡和客户端链路都要够。4K 原盘码率
  常在 50–100Mbps，千兆有线最稳；Wi-Fi 用 5GHz 且信号好，
  2.5G 局域网更从容（多台设备同时播原盘时）。
- **宽带下行决定播放上限**：片子从 115 CDN 拉，下行不够 4K 原盘会卡，
  和本地机器无关。115 直链速度还受会员等级影响。
- **宽带上行只影响出门观看**：在家看不占上行。出门用 VPN/Tailscale
  回家看时，流量要从家里上行出去——上行 30Mbps 就别指望流畅播
  4K 原盘，1080p 更现实；且运营商 CGNAT（无公网 IPv4）下 Tailscale
  可能走境外中继、速度极慢，这不是本方案能解决的。Tailscale 的
  具体边界见「出门观看（Tailscale）边界」一节。
- **115 必须直连，不走代理**：走代理出口易触发 115 风控（异地登录）。
  **TMDB 则相反**：`api.themoviedb.org` / `image.tmdb.org` 在国内
  通常需要代理才能访问。两者分开走是硬要求（见前置条件第 5 条）。

### 客户端

客户端要支持两件事：**识别 STRM 文件**、**播放 play115 转发的
HTTP 视频流并支持 Range 请求**拖进度。实测可用的：

- **Apple TV / iOS**：Infuse、SenPlayer、VidHub（ISO 原盘支持程度
  各家不同，VidHub/SenPlayer 对 ISO 更友好，以各自版本实测为准）。
- **Jellyfin 官方客户端**：能播，但部分格式可能触发转码（本方案转码
  已关，触发即播不了），优先用上面这类直放型播放器。
- 不支持 STRM 的播放器（多数电视自带播放器）用不了这套方案。

### 软件版本（实测）

- **Jellyfin 12.4.0** 实测通过，Docker 镜像锁定 `jellyfin/jellyfin:12.4.0`。
  不要无脑 `latest` 跟随大版本升级；升级前先做全备份（见「备份恢复」）。
- **FastSTRM 插件 3.2.1.0** 与上述 Jellyfin 版本配套实测，
  探测间隔 5000ms。
- **Python 3.10+**（inc115/play115 纯标准库；回传上传另需 py115）。
- **Docker**（Jellyfin 容器部署）+ **systemd**（inc115 定时器、
  play115 服务）。不用 Docker 也可以原生装 Jellyfin，路径对应改即可。

### 不需要的东西

- **不需要公网 IP**：全套只在局域网内工作，play115 只监听局域网。
- **不需要域名、不需要 VPS**：没有对外服务，不要把 Jellyfin 或
  play115 端口映射到公网（等于公开你的 115 直链）。
- **不需要大硬盘存视频**：视频在 115，本地只有元数据。

### ⚠️ 首次全量刮削别在弱机器上跑

日常增量极轻，但**首次全量是另一回事**：几千集存量一口气刮削会
长时间高频请求 115（风控风险）+ 本地大量图片下载与写盘，弱机器
（低内存软路由/虚拟机）实测会被拖到卡死。存量按「首次全量 vs
日常增量」一节，先放暂存文件夹、再分批挪进「未刮」消化。
增量跑起来之后，
N100 级别机器完全够用。

## 第 0 步：拿到代码并装好环境

在你准备部署的 Linux 机器上执行（下文所有命令默认在这台机器上、
以能 sudo 的用户运行；仓库目录记作 `~/inc115`，后续步骤的相对路径
都以它为前提）：

```bash
# 1) 拿代码（把 <仓库地址> 换成本仓库的实际地址；
#    如果你是下载的压缩包，解压后 cd 进去效果一样）
git clone <仓库地址> ~/inc115
cd ~/inc115
ls   # 应能看到 inc115.py、play115-proxy.py、README.md 等文件

# 2) Python 3.10+（Debian/Ubuntu）
python3 --version
sudo apt update && sudo apt install -y python3 python3-pip git curl

# 3) Docker Engine + Compose 插件（已装可跳过）
#    按官方文档安装：https://docs.docker.com/engine/install/
#    装完验证两条都输出版本号：
docker --version
docker compose version
```

验证标准：`python3 --version` ≥ 3.10，`docker compose version`
有输出。任何一条报错先解决再往下走，后面步骤默认它们可用。

依赖口径（和第 5 步一致，别装错）：inc115/play115 本体只用
Python 标准库；`python3-pip` 只是第 5 步把 py115 装进 vendor
目录时用（`pip3 install --target ...`），**不要**全局
`pip install py115`，新版 Debian/Ubuntu 也会因
externally-managed-environment 拦下。


## 第 1 步：在 115 建文件夹结构

在 115 网盘里建一个总文件夹（名字随意，下文叫「影视库」），里面建
9 个分类 + 1 个收件箱：

```
影视库/
├── 未刮/          ← 收件箱：新片只往这里存
├── 国语电影/
├── 电影/          ← 外语电影
├── 国语电视剧/
├── 电视剧/        ← 外语剧
├── TVB 剧集/      ← 港剧
├── 台剧/
├── 动漫/
├── 纪录片/
└── 综艺/
```

分类名必须和代码里 `CATS` 的键一致（可以改代码里的名字，但两边要对齐）。
每部片子在分类里是一个子文件夹，如 `国语电影/某电影 (2024)/某电影….mkv`；
电视剧一个文件夹装全部集，文件名带集号（`S01E01` 或裸 `E01` 都能识别）。

**拿到每个文件夹的 cid**（115 内部编号，代码靠它定位）：浏览器登录
115 网页版，点进文件夹，看地址栏 URL 里的 `cid=` 后面那串数字就是。
把 9 个分类 + 未刮 + 影视库父文件夹共 11 个 cid 记下来，第 5 步填进代码。

核对方法（填错一个分类就会挪错地方，值得多花一分钟）：

- 地址栏形如 `https://115.com/?cid=1234567890123456789&...`，
  只取 `cid=` 后面的纯数字，不要把 `cid=` 前缀一起抄进去。
- 父文件夹和子文件夹 cid 不同：站在「影视库」里看到的是父 cid，
  点进「国语电影」看到的才是国语电影的 cid，别抄串行。
- 11 个 cid 互不重复；抄完在纸上/备忘录里逐个对一遍文件夹名。
- ⚠️ 这里的文件夹 cid 和第 2 步 cookie 里的 `CID` 字段是两回事：
  前者是文件夹编号，后者是登录态字段，名字像但别混。

## 第 2 步：取 115 cookie

inc115 和 play115 用 cookie 调 115 接口。取法：

1. 浏览器登录 115 网页版（建议用一个不常用的浏览器/无痕窗口，
   避免之后在别处登录把这个登录态踢掉——115 登录态互踢，
   cookie 失效是最常见的故障）。
2. 按 F12 打开开发者工具 → 网络（Network）→ 刷新页面 →
   点任意一个发往 `115.com` 的请求 → 请求头里找 `Cookie:` 一行，
   形如 `UID=xxx; CID=xxx; SEID=xxx; KID=xxx; ...`（可能还有别的字段，
   只需要这四个）。
3. 把四个值逐个填进 `examples/cookie.json.example` 的格式，
   存为仓库目录下的 `cookie.json`：

   ```json
   {"cookie": {"UID": "你的UID", "CID": "你的CID", "SEID": "你的SEID", "KID": "你的KID"}}
   ```

   ⚠️ 不要把整行 Cookie 请求头直接复制进 JSON，要拆成上面四个字段。
   存好后 `chmod 600 cookie.json`。

验证 cookie 是否有效（可选，部署后也能从日志看）：第 5 步手动跑
inc115 时，日志出现 count 检查记录而不是 401，说明 cookie 可用。
cookie 过期和被踢的区别：过期是时间到了自然失效、被踢是你在别处
登录挤掉了这个登录态——处理方法一样，重新取一份即可。

⚠️ cookie 等于你的账号登录态：绝不提交到 Git、绝不发给任何人。
本仓库 `.gitignore` 已排除 `cookie.json`、`tmdb_key.txt`、`proxy.txt`
（proxy 里可能有代理账号密码，同样别提交；备份包里含这些凭据，
也不要公开分享）。cookie 失效时重新取一份，两处
（inc115 目录、play115 的 cookie 文件）同步替换，命令见故障排查。

## 第 3 步：申请 TMDB API Key

1. 注册 https://www.themoviedb.org 账号（免费）。
2. 头像菜单 → 设置 → API → 创建 → 选「开发者」→ 填应用名和简介
   （个人自用如实填即可）→ 提交。
3. 页面上会给两个凭据：**API 密钥（v3 auth）**和
   **API 读访问令牌（v4 Read Access Token）**。本项目用的是
   **v3 API 密钥**（短的那串），不要填 v4 令牌。
4. 把 v3 密钥存成一行文本文件 `tmdb_key.txt`（放在仓库目录），
   `chmod 600 tmdb_key.txt`。⚠️ TMDB Key 是你个人的，禁止分发/
   共享给他人、禁止提交到 Git 或写进公开仓库/截图；泄露了去
   TMDB 后台重置。

验证 Key 与网络（在部署机器上跑；国内直连不通时加
`--proxy http://你的代理地址:端口` 再试）。密钥从文件读进环境
变量、不要明文敲进命令（避免留在 shell 历史里），用完 unset：

```bash
TMDB_KEY=$(cat tmdb_key.txt)
curl -s "https://api.themoviedb.org/3/configuration?api_key=$TMDB_KEY" | head -c 200
unset TMDB_KEY
# 返回 JSON（含 images 配置）= Key 有效且网络通；
# 返回 401 = Key 填错（多半填成了 v4 令牌）；超时/连不上 = 需要代理
```

## 第 4 步：装 Jellyfin 并逐项设置

先建本地媒体目录（第 5 步 inc115 也往这里写，先建好 Jellyfin
建库时才能选）：

```bash
sudo mkdir -p /opt/jellyfin/config /opt/jellyfin/media/movies /opt/jellyfin/media/tvshows
```

把下面内容存为 `/opt/jellyfin/docker-compose.yml`（路径按你的机器改；
镜像锁定实测版本，不要用 `latest`）。`/opt` 下普通用户无写权限，
用 `sudo nano /opt/jellyfin/docker-compose.yml` 编辑粘贴：

```yaml
services:
  jellyfin:
    image: jellyfin/jellyfin:12.4.0
    container_name: jellyfin
    network_mode: host
    volumes:
      - /opt/jellyfin/config:/config
      - /opt/jellyfin/media:/media
    restart: unless-stopped
```

启动并确认在跑：

```bash
cd /opt/jellyfin
sudo docker compose up -d
sudo docker ps        # jellyfin 容器状态为 Up
sudo docker logs jellyfin --tail 20   # 无反复报错
```

浏览器打开 `http://192.168.1.10:8096`（换成你机器的局域网 IP），
走首次初始化向导：选语言 → 创建管理员账号（自己记好密码）→
添加媒体库这一步可以先跳过、进后台再建（下面逐项设置第 1 条）→
完成向导进入控制台。注意容器要能读 `/opt/jellyfin/media`：
上面的 compose 用 root 身份挂载默认可读；若你改了运行用户，
确保该用户对 media 目录有读权限，否则库里是空的。同时 inc115
（systemd 以 root 跑）要能写 media 目录、Jellyfin 要能读——
两边用户不一致是最常见的「刮了但库里没有」原因。

⚠️ SQLite 锁风险：inc115/validate115 通知 Jellyfin 时会往
Jellyfin 数据库（`config/data/jellyfin.db`）短暂写入临时
API Key 再删除。Jellyfin 正在运行时这是正常并发（WAL 模式），
但不要在同一时刻手动跑 inc115 又跑 validate115、也不要在
备份/恢复时动数据库；日志出现 `database is locked` 就等一轮
重试，不要删 wal/shm 文件硬来。

本地媒体目录结构（inc115 生成，Jellyfin 只读）：

```
/opt/jellyfin/media/
├── movies/     ← 电影类 STRM（国语电影+电影）
│   └── 某电影 (2024)/
│       ├── 某电影 (2024).strm
│       ├── 某电影 (2024).nfo
│       ├── poster.jpg / fanart.jpg / clearlogo.png
└── tvshows/    ← 剧集类 STRM（其余分类）
    └── 某剧 (2024)/
        ├── tvshow.nfo / poster.jpg / fanart.jpg / clearlogo.png
        ├── season01-poster.jpg
        └── Season 01/
            ├── 某剧 S01E01.strm / .nfo / -thumb.jpg
            └── …
```

Jellyfin 后台逐项设置（控制台）：

1. **建两个库**：电影库 → `/media/movies`；剧集库 → `/media/tvshows`
   （容器内路径，对应宿主机 `/opt/jellyfin/media/...`）。
   （Jellyfin 库类型是写死的、没有自定义分类，所以 9 个 115 分类
   在本地只分电影/剧集两棵树，分类信息写在 NFO 的 genre 里。）
2. **关掉所有刮削器**：每个库的设置里，元数据下载器全部取消勾选，
   图片获取器全部取消勾选。只保留本地 NFO 读取。否则 Jellyfin 会
   自己去刮、覆盖 inc115 写的海报和剧情。
3. **关转码**：控制台 → 播放 → 转码相关全部关；每个用户的
   「允许视频转码」也关。STRM 是直链转发，转码只会拖垮小机器。
   客户端选支持直放的（Apple TV 用 VidHub/SenPlayer/Infuse，
   ISO 原盘部分客户端支持）。
4. **关读视频的计划任务**：控制台 → 计划任务，停用「进度条预览图
   提取」「章节图片提取」「媒体分段/片头检测」「音频标准化」等
   需要读视频文件的任务——它们会对每个 STRM 发起远程读取，
   又慢又打 115。保留库扫描、数据库优化等本地任务。
   （任务名称以 Jellyfin 12.4.0 为准；找不到某个名称时，
   按「凡是需要读视频文件内容的任务都停用」这个原则判断。）
5. **装 FastSTRM 插件**（出处见 NOTICE.md，实测版本 3.2.1.0）：
   控制台 → 插件 → 存储库 → 添加
   `https://raw.githubusercontent.com/mmyysnd/Jellyfin-FastSTRM/main/manifest.json`
   → 目录里安装 FastSTRM → 重启 Jellyfin。插件设置：
   开「入库自动探测」；**单文件探测间隔设 5000ms**（别调快，
   探测会打 115，太快触发限流）；有播放时自动避让保持开。
   作用：预先探好每个 STRM 的流信息，起播不用等 ffprobe
   远程探测，秒开。

## 第 5 步：部署 inc115

以下命令在仓库目录 `~/inc115` 里执行（第 0 步 clone 的位置）：

```bash
cd ~/inc115
sudo mkdir -p /opt/inc115
sudo cp inc115.py validate115.py inventory115.py /opt/inc115/
```

**填配置**（两个文件都要改，用你顺手的编辑器，如 `sudo nano /opt/inc115/inc115.py`）：

- `inc115.py`：把 `CATS` 里 9 个分类的 `REPLACE_WITH_YOUR_CID`
  逐个换成第 1 步的分类 cid；`INBOX_CID` 换成「未刮」的 cid；
  `PARENT_CID` 换成「影视库」父文件夹 cid；STRM 地址里的
  `192.168.1.10` 换成 play115 所在机器的局域网 IP。
- `inventory115.py`：同样把 10 个 `REPLACE_WITH_YOUR_CID`
  （9 分类 + 未刮）换成对应 cid。
- 改完检查一遍没有漏网的占位符：
  `grep -n REPLACE_WITH_YOUR_CID /opt/inc115/*.py` 应无输出。

变量对照（别填串行）：

| 变量 | 文件 | 填什么 |
|---|---|---|
| `CATS` 的 9 个值 | inc115.py | 9 个分类文件夹 cid |
| `INBOX_CID` | inc115.py | 「未刮」cid |
| `PARENT_CID` | inc115.py | 「影视库」父文件夹 cid |
| `CATS` 的 10 个值 | inventory115.py | 9 分类 + 「未刮」cid |
| STRM 地址 IP | inc115.py | play115 机器局域网 IP（示例 192.168.1.10） |

改完的片段长这样（cid 为示意数字，换成你第 1 步抄的）：

```python
CATS = {
    "国语电视剧": "1111111111111111111", "国语电影": "2222222222222222222",
    # ... 其余 7 个分类同理，一行一个、引号内纯数字
}
INBOX_CID = "3333333333333333333"    # 未刮
PARENT_CID = "4444444444444444444"   # 影视库父文件夹（在文件后部）
```

放凭据文件：

```bash
sudo cp cookie.json tmdb_key.txt /opt/inc115/
sudo chmod 600 /opt/inc115/cookie.json /opt/inc115/tmdb_key.txt
```

**代理（可选，TMDB 直连不通才需要）**：不需要代理就**不要**建
`proxy.txt`，跳过这一小段。需要时把代理地址写进
`/opt/inc115/proxy.txt`（一行，格式见 `examples/proxy.txt.example`；
`user:password` 换成你的代理认证信息、无认证就写
`http://代理IP:端口`，`192.168.1.1:7893` 换成你的代理地址）。
用编辑器写、不要把带密码的命令留在 shell 历史里：

```bash
sudo nano /opt/inc115/proxy.txt
sudo chmod 600 /opt/inc115/proxy.txt
```

验证分流是否正确（TMDB 走代理、115 直连）。密钥和代理地址
都从文件读进环境变量、不要明文敲进命令，用完 unset：

```bash
TMDB_KEY=$(cat /opt/inc115/tmdb_key.txt)
PROXY_URL=$(cat /opt/inc115/proxy.txt)
# TMDB 经代理应通：
curl -s -x "$PROXY_URL" "https://api.themoviedb.org/3/configuration?api_key=$TMDB_KEY" | head -c 100
unset TMDB_KEY PROXY_URL
# 115 不经代理直连应通（返回任意 HTTP 状态码即网络通）：
curl -s -o /dev/null -w "%{http_code}\n" https://115.com
```

**回传上传依赖 py115 库**（115 上传协议实现，作者 deadblue，
见 NOTICE.md）。新版 Debian/Ubuntu 直接 `pip install` 会被
externally-managed-environment 拦下，推荐装进 vendor 目录：

```bash
cd ~/inc115
pip3 install --target /tmp/py115-vendor py115
sudo mkdir -p /opt/inc115/vendor
sudo cp -r /tmp/py115-vendor/* /opt/inc115/vendor/
ls /opt/inc115/vendor   # 应能看到 py115 包目录
```

inc115 会先找 `/opt/inc115/vendor`。（只刮削不回传可以不装，
刮削/入库不受影响，回传会报错停在队列里。）

**Jellyfin 通知不需要你手动建 API Key**：inc115 定向通知 Jellyfin
扫新路径时，会把一枚临时 API Key 直接写进 Jellyfin 数据库
（`/opt/jellyfin/config/data/jellyfin.db`）、用完立刻删除。
前提是 inc115 与 Jellyfin 在同一台机器、且数据库路径如上；
分机部署时通知会失败但只记日志、不影响刮削入库（新片靠 Jellyfin
下次库扫描出现，或手动扫一次）。

⚠️ 手动试跑前先确认：**第一次运行会建立基线**——当时已在
9 个分类里的文件夹会被当作已处理、之后不补刮（见「首次全量」
一节）。试跑前分类和未刮应为空、存量放暂存区，别拿存量库
直接试跑。

手动先跑一次看日志。⚠️ **已知限制：inc115 没有进程锁**
（未来版本计划加 flock），两轮同时跑会撞车（重复刮削、
状态互相覆盖）。所以只要定时器已装，手动运行前必须先停
timer、并等正在跑的那一轮 service 结束——**停 timer 不等于
停正在跑的 service**，它只阻止下一轮触发：

```bash
sudo systemctl stop inc115.timer
systemctl is-active inc115.service   # 等到输出 inactive 再往下
# 若输出 failed：先 journalctl -u inc115.service 看失败原因，
# 处理完再手动跑，不要带着失败状态硬跑
sudo python3 /opt/inc115/inc115.py
tail -f /opt/inc115/inc115.log
sudo systemctl start inc115.timer    # 手动跑完恢复定时器
```

（首次部署还没装定时器时，上面 stop/is-active 会报不存在，
跳过即可，直接手动跑。）全文凡说「手动运行 inc115.py」
都按这个顺序：stop timer → 等 service inactive（failed 先看
journal）→ 手动跑 → start timer。

没报错、日志里出现 count 检查记录，再装 systemd 定时器：

```bash
cd ~/inc115
# 装 unit 前先核对三处与你的部署一致（示例 unit 无 User/
# WorkingDirectory，即以 root 跑、路径全为绝对路径）：
grep -E 'ExecStart|User|WorkingDirectory' systemd/inc115.service systemd/inc115.timer
# ExecStart 应指向 /usr/bin/python3 /opt/inc115/inc115.py；
# 你改了安装路径/运行用户就同步改 unit，改完可用
# systemd-analyze verify systemd/inc115.service 检查语法。
sudo cp systemd/inc115.service systemd/inc115.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now inc115.timer
systemctl list-timers inc115.timer   # 确认每 2 分钟触发
```

## 第 6 步：部署 play115（播放解析）

```bash
cd ~/inc115
sudo cp play115-proxy.py /opt/
# play115 默认只读 /opt/play115-cookie.json（代码里 COOKIE_FILE
# 写死此路径），cookie 必须放这里、格式同第 2 步：
sudo cp cookie.json /opt/play115-cookie.json
sudo chmod 600 /opt/play115-cookie.json
# 装 unit 前核对 ExecStart/User/WorkingDirectory（示例无 User/
# WorkingDirectory，即 root + 绝对路径；改路径/用户同步改 unit）：
grep -E 'ExecStart|User|WorkingDirectory|PLAY115_BIND' systemd/play115-proxy.service
sudo cp systemd/play115-proxy.service /etc/systemd/system/
# 编辑 unit 里的 PLAY115_BIND 为你机器的局域网 IP（只监听局域网，
# 绝不要把 12366 端口映射到公网——等于把你的 115 直链公开）。
# 示例行（192.168.1.10 换成你的）：
#   Environment=PLAY115_BIND=192.168.1.10
sudo nano /etc/systemd/system/play115-proxy.service
sudo systemctl daemon-reload
sudo systemctl enable --now play115-proxy
systemctl status play115-proxy        # 应为 active (running)
journalctl -u play115-proxy -n 30     # 启动失败时看这里的报错
```

验收分两级，别只看端口：

```bash
# 一级（服务在跑）：端口有监听
curl -s -o /dev/null -w "%{http_code}\n" http://192.168.1.10:12366/play115/test
# 返回 502 是正常的——test 不是真 pickcode，解析必然失败；
# 这只证明服务在监听，不证明能播放。

# 二级（真能解析播放）：入库一部片后，取它 STRM 文件里的地址测 Range
head -1 "/opt/jellyfin/media/movies/某电影 (2024)/某电影 (2024).strm"
curl -s -o /dev/null -w "%{http_code}\n" -H "Range: bytes=0-1023" "<上一步输出的完整地址>"
# 返回 206 = 解析+转发全通；502 = cookie 失效或直链解析失败，查故障表
```

**分机部署**（play115 单独放一台机器）：在那台机器上重复本步
（只需 Python 3.10+ 和 cookie，不需要 Docker/Jellyfin），
`PLAY115_BIND` 填那台机器的局域网 IP；同时 inc115.py 里 STRM
地址的 IP 填这台机器的 IP。cookie 两处（inc115 机器的
`/opt/inc115/cookie.json`、play115 机器的 `/opt/play115-cookie.json`）
必须是同一份、同步更新。传文件示例（在 inc115 机器上执行，
用户/IP 换成 play115 机器的；传完在那边 chmod 600 并重启服务）：

```bash
scp cookie.json 用户名@192.168.1.10:/tmp/play115-cookie.json
ssh 用户名@192.168.1.10 'sudo install -m 600 /tmp/play115-cookie.json /opt/play115-cookie.json && rm /tmp/play115-cookie.json && sudo systemctl restart play115-proxy'
```


## 日常使用：未刮收件箱

**新片只往 115 的「未刮」里存**，文件夹、裸文件都行：

- 存文件夹：`未刮/某电影 (2024)/….mkv` 或 `未刮/某剧/全集文件…`
- 存裸文件：单个电影文件、或一部剧的全部集文件直接扔进未刮，
  inc115 会按片名建「片名 (年份)」子文件夹归位，多集合并同一夹。

之后什么都不用管：2 分钟内被发现 → 刮削 → 分类挪移 → 入库 →
元数据回传。判断不准的（TMDB 没匹配、分类拿不准）会留在未刮
并记日志，绝不瞎挪——你改好文件夹名（带年份最稳）它下轮重试。

自动分类规则（判定顺序从上到下）：

| 条件（TMDB 数据） | 去向 |
|---|---|
| 题材含 Documentary | 纪录片 |
| 剧集且题材含 Reality/Talk | 综艺 |
| 剧集且题材含 Animation | 动漫 |
| 港剧（出品地 HK 的剧集） | TVB 剧集 |
| 台剧（出品地 TW 的剧集） | 台剧 |
| 电影：华语（zh 或 CN/HK/TW） | 国语电影 |
| 电影：其他 | 电影 |
| 剧集：内地/合拍（zh + CN） | 国语电视剧 |
| 剧集：其他 | 电视剧 |
| 拿不准 | 留在未刮，记日志等你处理 |

直接存进分类文件夹也可以：10 分钟一轮的父目录 count 检查会发现，
6 小时全量兜底再兜一层，只是比未刮慢一点、且不会自动纠正分类。

## 端到端验收（第一次部署后照着走一遍）

1. 往 115「未刮」存一部测试电影（文件夹带年份最稳）。
2. 等 2–4 分钟，看日志：`tail -f /opt/inc115/inc115.log`，
   应依次出现发现新片、TMDB 匹配、分类挪移记录，无 401/403/429。
3. 115 里确认：片子已从「未刮」挪进对应分类的「片名 (年份)」
   子文件夹，元数据文件（nfo/poster 等）随后回传进来
   （回传慢速串行，稍等几分钟）。
4. 本地确认：`/opt/jellyfin/media/movies/片名 (年份)/` 下有
   `.strm`、`.nfo`、`poster.jpg`。
5. Jellyfin 里确认：新片出现、海报剧情齐全（没出现就手动扫一次库，
   并回头查第 5 步的通知前提）。
6. 客户端实际播放：能起播、能拖进度 = 全链路通。
7. 跑一次验收器（见下）确认无 FAIL。

## 首次全量 vs 日常增量（重要区别）

- **日常增量**（本方案的主场）：未刮进新片，上面那套自动流程，
  请求量极低。
- **首次全量**：你 115 里已有几百部存量。不要指望 inc115 一口气
  刮完——它设计为增量，全量跑会长时间高频请求、易风控，
  小机器也吃不消。

  ⚠️ 先懂首次运行行为（代码实测）：inc115 第一次运行只建立基线——
  当时已在 9 个分类里的文件夹一律当作「已处理」，只在日志里报
  `BASELINE-UNMATCHED`，**不会刮削**，之后也不会补刮（文件夹没变化
  就不再是候选）。所以存量**不要**预先放进分类等它刮，那样永远
  刮不到。正确做法是存量先放暂存区、再分批挪进「未刮」，
  走收件箱流程刮削分类。操作顺序：

  1. 在 115 里建一个暂存文件夹，放在影视库父目录**之外**
     （例如根目录下「待入库暂存」），存量全部先放这里，
     一部一个文件夹、片名+年份命名。放父目录之外是为了不干扰
     父目录 count 检测；
  2. 先按前文把 inc115 装好、定时器启用，等定时器空跑一轮
     建立基线，此时分类和未刮都是空的。基线建完的判断
     （两个都满足才算）：`journalctl -u inc115.service` 或
     `/opt/inc115/inc115.log` 里依次出现 `baseline established`
     和 `run done (baseline)` 正常结束，且状态文件
     `/opt/inc115/state.json` 里 `"baseline_done": true`
     （`grep baseline_done /opt/inc115/state.json`）；
  3. 一次把几部到十几部文件夹从暂存挪进「未刮」，等定时器
     （2 分钟一轮）自动处理，看日志确认这批刮削/分类挪移/
     入库完成、回传队列在消化（pending 下降）。
     ⚠️ inc115 没有进程锁（已知限制，未来加 flock），定时器
     启用期间**不要直接手动运行** `inc115.py`。确需手动跑，
     按第 5 步的顺序：`sudo systemctl stop inc115.timer` →
     `systemctl is-active inc115.service` 等到 inactive
     （停 timer 不停正在跑的 service；failed 先
     `journalctl -u inc115.service` 看原因）→ 手动跑 →
     `sudo systemctl start inc115.timer`；
  4. 重复第 3 步直到暂存清空。已有 STRM 的片子不会重复生成
     （不覆盖原则），放心分批；
  5. 全量期间 FastSTRM 探测间隔保持 5000ms，耐心等它慢慢探完，
     空流信息会逐渐清零。

  已经把存量放进分类、且基线已建立的补救：把文件夹从分类挪进
  「未刮」，收件箱流程照样会刮（它不看基线，只看有没有 STRM），
  刮完自动挪回对应分类。分批挪、分批等消化完再挪下一批。

## 元数据回传原理

刮削生成的 NFO/图片排进回传队列，串行传回 115 对应片名文件夹：
先 listing 对账（已落盘的跳过）→ 上传新文件 → 回读校验大小/sha1 →
删旧同名元数据（只删同名元数据，绝不删视频）。115 同名文件不覆盖，
所以必须走这个事务顺序。遇到 401/403/429 只停回传、队列保留、
退避 1 小时，刮削和播放不受影响。想手动暂停回传：
`touch /opt/inc115/backupload_paused`，恢复删掉该文件。

## 验收与清单工具

两个工具都只读。配置说明：

- `inventory115.py`：拉 115 全库视频清单并与本地 STRM 对账
  （死链/重复/孤儿/缺 STRM）。需要第 5 步填好的 10 个 cid，
  并读取 `/opt/inc115/cookie.json`。请求量约每分类 1–2 个，低频跑：
  `sudo python3 /opt/inc115/inventory115.py`
- `validate115.py`：验收——清单=STRM=Jellyfin 条目是否对齐、
  海报/背景/季海报/集缩略图/tmdbid 是否齐全、空流信息多少、
  回传队列是否积压。退出码 1 表示有 FAIL。默认路径按本文部署
  （`--inventory /opt/inc115/inventory.json`、
  `--media /opt/jellyfin/media`、`--state /opt/inc115/state.json`、
  `--jf http://127.0.0.1:8096`、
  `--jf-db /opt/jellyfin/config/data/jellyfin.db`），
  路径不同用参数改；它不打 115、不需要 cookie 和 TMDB Key，
  查 Jellyfin 条目时同样用临时 API Key 写数据库、用完删除
  （加 `--no-jf` 可跳过 Jellyfin 检查）。文件头 `WHITELIST`
  是已知例外清单（命中只报 WARN 不报 FAIL），按你库的实际
  情况填：`no_genre_titles` 填已知无 genre 的片名、
  `tmdb_no_match` 填已知 TMDB 无匹配的片名、
  `person_no_avatar_known` 填已知无头像人数。默认是空占位，
  不填也不影响使用，只是 WARN 会多一些。改完大动作后跑一遍：
  `sudo python3 /opt/inc115/validate115.py`

## 出门观看（Tailscale）边界

本方案默认只在家里局域网播放。出门想看，要分清三件事：

- **只连 Jellyfin 界面不够**：STRM 指向局域网里的 play115
  （`192.168.1.10:12366`），手机在外网解析不到这个地址，
  界面能开、片子播不了。
- **要播必须让手机能到达 play115**：例如 Tailscale 子网路由
  把家里网段宣告出去、手机经 Tailscale 访问局域网 IP。
  这需要你在路由器/Tailscale 后台自行配置，不在本方案范围内。
- **速度受家里上行和打洞成败限制**：播放流量经 play115 转发再
  出家门，上行带宽是天花板；运营商 CGNAT（无公网 IPv4）下
  Tailscale 可能打不通直连、走境外中继，速度会慢到看不了。
  这是网络条件问题，不是本方案能解决的。
- 无论如何**不要把 play115 或 Jellyfin 端口直接映射到公网**。

## 常见故障排查

| 现象 | 原因与处理 |
|---|---|
| 日志报 401/403/429 | 115 限流或 cookie 失效。先停手等 1 小时（程序会自动退避），不要手动反复重试、不要批量换文件试。持续 401 多半 cookie 被踢，重新取 cookie 两处同步（见下行）。 |
| 换 cookie | 重新取一份 `cookie.json` 后：`sudo cp cookie.json /opt/inc115/cookie.json && sudo cp cookie.json /opt/play115-cookie.json && sudo chmod 600 /opt/inc115/cookie.json /opt/play115-cookie.json && sudo systemctl restart play115-proxy`（分机部署时第二份拷到 play115 机器）。 |
| 上传回传 403 但播放正常 | 可能是 115 服务端上传故障（历史上发生过，全站用户同报）。建暂停开关停回传，等恢复后删开关自动续传，队列不丢。 |
| 某集播不了/死链 | 115 偷偷轮换了 pickcode。inc115 会在巡检时自动刷新 STRM 里的 pickcode；急用可跑 inventory 对账定位。 |
| 起播慢/空流信息多 | FastSTRM 还没探完，或探测间隔太小被限流。保持 5000ms 等它探完；新入库的几十条空流信息是正常的。 |
| 海报被换掉/剧情不对 | Jellyfin 刮削器没关干净，回第 4 步第 2 项逐库检查。inc115 本身不覆盖已有图。 |
| 新片进了未刮没反应 | 看日志：TMDB 无匹配（改文件夹名加年份）、分类拿不准（手动挪进分类）、cookie 失效（重取）。 |
| 播放 502 | play115 解析失败：查 cookie 是否失效、服务是否在跑（`systemctl status play115-proxy`）、STRM 里 IP 是否还是 play115 的 IP。 |
| 全库播不了 | 多半机器 IP 变了。路由器绑静态 IP；已变的批量替换 STRM 里的 IP（见下行）。 |
| 批量改 STRM 里的 IP | 先备份再替换：`sudo cp -a /opt/jellyfin/media /opt/jellyfin/media.bak`，然后 `sudo grep -rl '旧IP:12366' /opt/jellyfin/media --include='*.strm' \| sudo xargs sed -i 's/旧IP:12366/新IP:12366/g'`，改完抽查一条 STRM 内容并实播一部。 |

风控红线（血泪经验）：请求串行慢速；115 直连不走代理；
不在多台机器同时用同一 cookie 高频跑；被限流就停，不要换姿势重试。

## 备份恢复

`backup-jellyfin.sh` 是第三份独立备份示例（改掉里面的 IP/路径后用）：
每周打包本地媒体元数据、Jellyfin 配置与数据库（在线备份不停容器）、
inc115 代码与状态、play115 脚本，到另一块盘，保留 8 份，带 sha256 校验。
安装与定时（脚本名全程统一为 `backup-jellyfin.sh`）：

```bash
cd ~/inc115
sudo cp backup-jellyfin.sh /opt/backup-jellyfin.sh
sudo chmod +x /opt/backup-jellyfin.sh
# 先手动跑一次确认无报错，再加 crontab（周日 03:40）：
sudo /opt/backup-jellyfin.sh
sudo crontab -e   # 加入一行：40 3 * * 0 /opt/backup-jellyfin.sh
```

恢复（在 Jellyfin/inc115 机器上，先停服务再解包，别覆盖正在跑的
数据库；备份包结构见脚本内 MANIFEST，`mediahost.tar.gz` 里是
相对 `/` 的路径）：

```bash
# 1) 校验备份包完整性（.sha256 与包同目录）
sha256sum -c jellyfin-backup-YYYYMMDD-HHMMSS.tar.gz.sha256
# 2) 停服务（停 timer 不停正在跑的 service，等它 inactive；
#    failed 先 journalctl -u inc115.service 看原因再恢复）
sudo systemctl stop inc115.timer play115-proxy
systemctl is-active inc115.service   # 等到 inactive 再往下
cd /opt/jellyfin && sudo docker compose down
# 3) 先预览包内容确认路径，再解（别闭眼解到 /）
tar tzf jellyfin-backup-YYYYMMDD-HHMMSS.tar.gz | head -20
mkdir -p /tmp/restore && tar xzf jellyfin-backup-YYYYMMDD-HHMMSS.tar.gz -C /tmp/restore
tar tzf /tmp/restore/mediahost.tar.gz | head -20
# 应看到 opt/jellyfin/...、opt/inc115/...、tmp/jellyfin-db-backup.db
# 这类相对路径；确认无误、且与原机路径一致时再解回根目录：
sudo tar xzf /tmp/restore/mediahost.tar.gz -C /
# 4) 在线备份的数据库放回原位（解包后在 /tmp 下），清旧 wal/shm
sudo cp /tmp/jellyfin-db-backup.db /opt/jellyfin/config/data/jellyfin.db
sudo rm -f /opt/jellyfin/config/data/jellyfin.db-wal /opt/jellyfin/config/data/jellyfin.db-shm
# 5) 凭据权限收紧，play115 脚本/cookie 在包内 pve/ 目录（分机部署拷回对应机器）
sudo chmod 600 /opt/inc115/cookie.json /opt/inc115/tmdb_key.txt
# 6) 起服务并验收
cd /opt/jellyfin && sudo docker compose up -d
sudo systemctl start inc115.timer play115-proxy
sudo python3 /opt/inc115/validate115.py
# 7) 验收无误后清理恢复临时文件（内含 cookie/key 副本，别留）
sudo rm -rf /tmp/restore /tmp/jellyfin-db-backup.db
```

注：包内数据库是脚本在线备份生成的 `tmp/jellyfin-db-backup.db`
（mediahost 包内相对路径，解到 `/` 后即 `/tmp/jellyfin-db-backup.db`）；
你改过脚本就以 MANIFEST 和 `tar tzf` 预览为准。
注意备份包里含 cookie 和 key，存放目录权限 700，不要外传、
不要公开分享。

## 发布/分享前自检清单（fork 或转发本仓库时）

- [ ] `grep -rn REPLACE_WITH_YOUR_CID .` 只剩文档说明、无真实 cid
- [ ] `git status` 干净，cookie.json / tmdb_key.txt / proxy.txt /
      state.json / 备份包不在仓库里（.gitignore 已排除，仍要目检）
- [ ] 全文搜一遍自己的内网 IP、邮箱、账号名，示例 IP 已标注
- [ ] 凭据文件权限 600、备份目录 700
- [ ] 路由器无 8096/12366 端口转发、UPnP 已关
- [ ] NOTICE.md 出处与许可证与你实际用的版本一致

## 文件清单

| 文件 | 作用 |
|---|---|
| `inc115.py` | 增量刮削主程序（未刮收件箱+分类+回传） |
| `play115-proxy.py` | 播放直链解析与 Range 转发服务（MIT，内嵌 p115rsacipher 代码，见 NOTICE） |
| `inventory115.py` | 全库清单与 STRM 对账（只读） |
| `validate115.py` | 验收器（只读） |
| `backup-jellyfin.sh` | 每周第三份备份示例 |
| `systemd/` | inc115 定时器与 play115 服务单元 |
| `examples/` | cookie/key/proxy 配置格式示例 |

## 出处与许可证

本仓库代码（含 play115-proxy.py 内嵌的 MIT 代码）以 MIT 发布，
见 [LICENSE](LICENSE)；第三方出处与各自许可证（TgtoDrive、
FastSTRM、Jellyfin、py115、p115rsacipher、TMDB、115）
见 [NOTICE.md](NOTICE.md)。

This product uses the TMDB API but is not endorsed or certified by TMDB.
（TMDB 归属要求见 NOTICE.md：如为本项目做带界面的衍生版本，
须按 TMDB 官方要求在其 About/Credits 处放置官方 TMDB logo
与上述非背书声明。）
