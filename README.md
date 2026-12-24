# Jellyfin 配合 115 网盘搭建影视库

把 115 网盘里的影视变成 Jellyfin 影视库：新片存进 115 的「未刮」文件夹，
几分钟后自动刮削（TMDB 海报/剧情/演员/集缩略图）、自动分类、入库播放，
元数据还会回传到 115 对应文件夹备份。日常以轻量 count 探测为主
（每 2 分钟 1 个小请求）、低频全量兜底（每 6 小时一次），
请求量低，尽量降低触发 115 风控的概率（但不保证不触发，见下「慢就是安全」）。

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
      │  直链失效（410）才自动重新解析重试（上限 2 次）；
      │  401/403/429 立刻停并冷却，绝不重试/换接口硬闯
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
  pickcode（启用 play115 token 鉴权时再带 `?token=…`，见第 6 步），
  播放瞬间才解析，起播快、拖进度顺。
- **元数据双份**：本地一份 + 回传 115 片名文件夹一份。本地盘坏了，
  115 里还有全套 NFO/图片，重新生成 STRM 即可恢复。再加每周第三份
  独立备份（见「备份恢复」）才算容灾。
- **不覆盖原则**：已有 NFO/海报/季海报/集缩略图不覆写，只补缺失，
  你手动换过的图不会被冲掉。
- **慢就是安全，但不是免风控保证**：inc115 列表/检测请求串行、
  间隔 ≥1 秒；回传上传是文件间隔 ≥2 秒（单个文件的上传协议
  内部可能连续几个请求）；遇到 401/403/429 立刻停并退避 1 小时，
  绝不重试刷接口。注意这只是 inc115 一个组件的节奏——play115
  解析直链、FastSTRM 探测、你手动在 115 网页/App 里的操作都会
  各自产生请求，彼此之间没有全局协调、无法做到全系统串行。
  115 的风控规则不公开，本方案只能降低概率，**不保证不触发
  风控/限流**；被限流就停手等恢复，别换姿势重试。

## 前置条件

1. **115 网盘账号**（建议会员，直链速度与空间都靠它），影视文件已在 115 里
   或准备往里存。
2. **一台常开的 Linux 机器**：NAS、软路由虚拟机、旧电脑都行。需要能跑
   Docker（Jellyfin）+ Python 3.12+（inc115 本体标准库、回传
   上传另需 py115，见第 5 步；play115 另需 p115rsacipher，
   见第 6 步；两者都是运行时依赖、装进各自 vendor 目录，
   本仓库不包含其代码）。内存 4GB 起（8GB 更从容），
   本地只存元数据，几千集也就 1–2GB。详见下「硬件与环境要求」。
3. **局域网固定 IP**：给这台机器在路由器里绑静态 IP（下文
   `192.168.1.10`、备份脚本里的 `192.168.1.11` 等都是**示例 IP**，
   全部换成你自己的）。STRM 里写死这个 IP，IP 变了全库播不了。
   顺手在路由器里核对：关掉 UPnP 自动端口映射、确认没有把
   8096（Jellyfin）/12366（play115）做端口转发到公网。⚠️ 家里开了
   IPv6 的还要查 IPv6 入站防火墙：IPv6 是全球地址、没有 NAT 遮挡，
   路由器/光猫 IPv6 防火墙若放行入站，8096（Jellyfin 可能监听
   IPv6）可能直接暴露在公网上。play115 本身只监听 IPv4
   （`PLAY115_BIND` 是 IPv4 地址），12366 不会经 IPv6 直接暴露；
   但 8096 暴露同样危险（即使设了 `PLAY115_TOKEN`，token 也
   只是写在 STRM 的 URL 里，拿到 STRM 仍等于公开直链，见第 6 步）。
   确认 IPv6 入站默认
   拒绝、没有给这台机器开 IPv6 端口放行；本方案不需要 IPv6 入站。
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
  例如 play115 放在更稳的宿主机上、Jellyfin+inc115 放在虚拟机里，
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
  可能走 DERP 中继（中继节点多在境外）、速度极慢，这不是本方案能解决的。Tailscale 的
  具体边界见「建账号分享给家人朋友」一节。
- **115 必须直连，不走代理**：走代理出口易触发 115 风控（异地登录）。
  **TMDB 则相反**：`api.themoviedb.org` / `image.tmdb.org` 在国内
  通常需要代理才能访问。两者分开走是硬要求（见前置条件第 5 条）。

### 客户端

客户端要支持两件事：**识别 STRM 文件**、**播放 play115 转发的
HTTP 视频流并支持 Range 请求**拖进度。实测可用的：

- **Apple TV / iOS**：Infuse、SenPlayer、VidHub（ISO 原盘支持程度
  各家不同，VidHub/SenPlayer 对 ISO 更友好）。客户端行为随版本
  变，本仓库不锁客户端版本口径：以你实际用的客户端+版本实测
  为准，升级后重新测起播/拖进度。
- **Jellyfin 官方客户端**：能播，但部分格式可能触发转码（本方案转码
  已关，触发即播不了），优先用上面这类直放型播放器。
- 不支持 STRM 的播放器（多数电视自带播放器）用不了这套方案。

### 软件版本（实测）

- **Jellyfin 12.4 系列**实测通过。注意区分**软件版本**和
  **Docker 镜像标签**：官方镜像没有 `12.4.0` 这个标签（写了会
  拉不到），可用标签是 `jellyfin/jellyfin:12.4`（跟随 12.4 系列
  最新构建）或带日期的完整构建标签如
  `jellyfin/jellyfin:12.4.20261026-211555`（固定到某一次构建，
  升级时手动换）。本仓库 compose 示例用 `:12.4`。不要无脑
  `latest` 跟随大版本升级；升级前先做全备份（见「备份恢复」）。
- **FastSTRM 插件 3.2.1.0** 与上述 Jellyfin 版本配套实测，
  探测间隔 5000ms。
- **Python 3.12+**（inc115 本体标准库、回传上传另需 py115==0.1.1；
  play115 另需 p115rsacipher==0.0.1；均装进 vendor 目录，见第 5/6 步）。
- **Docker**（Jellyfin 容器部署）+ **systemd**（inc115 定时器、
  play115 服务）。不用 Docker 也可以原生装 Jellyfin，路径对应改即可。

### 不需要的东西

- **不需要公网 IP**：核心全套只在局域网内工作，play115 只监听局域网。
  出门/分享给朋友是可选项，见「建账号分享给家人朋友」一节。
- **不需要域名、不需要 VPS**：在家看不需要对外服务。即使做
  域名入口，也只反代 Jellyfin，绝不要把 8096/12366 直接映射
  到公网（12366 裸奔等于公开你的 115 直链）。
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

# 2) Python 3.12+（Debian/Ubuntu）
python3 --version
sudo apt update && sudo apt install -y python3 python3-pip git curl

# 3) Docker Engine + Compose 插件（已装可跳过）
#    按官方文档安装：https://docs.docker.com/engine/install/
#    装完验证两条都输出版本号：
docker --version
docker compose version
```

验证标准：`python3 --version` ≥ 3.12，`docker compose version`
有输出。任何一条报错先解决再往下走，后面步骤默认它们可用。

依赖口径（和第 5/6 步一致，别装错）：inc115 本体只用 Python
标准库，回传上传另需 py115；play115 另需 p115rsacipher。
`python3-pip` 只是把这两个运行时依赖装进各自 vendor 目录时用
（`pip3 install --target ...`），**不要**全局 `pip install`，
新版 Debian/Ubuntu 也会因 externally-managed-environment 拦下。
本仓库不包含 py115/p115rsacipher 的源代码。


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
也不要公开分享）。play115 的 token 文件
（`play115_token.txt`、`play115.env`）同等对待：只放
`/opt`、`/etc`，不要放进仓库目录、不要提交。cookie 失效时
重新取一份，两处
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
变量、不要明文敲进命令（避免留在 shell 历史里；也别把 Key 拼进
curl 参数，进程列表里同机用户能看到——下面用 `curl -K -` 从
标准输入读配置），用完 unset：

```bash
TMDB_KEY=$(cat tmdb_key.txt)
printf 'url = "https://api.themoviedb.org/3/configuration?api_key=%s"\n' "$TMDB_KEY" | curl -s -K - | head -c 200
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
镜像不要用 `latest`；`:12.4` 是跟随 12.4 系列的浮动标签、
不是锁定到某次构建，要真正锁定用带日期的完整构建标签，见
「软件版本」）。媒体目录挂 `:ro` 只读，Jellyfin 只读 NFO/STRM、
不需要写媒体目录，防止它或插件误改元数据；config 目录保持可写。`/opt` 下普通用户无写权限，
用 `sudo nano /opt/jellyfin/docker-compose.yml` 编辑粘贴：

```yaml
services:
  jellyfin:
    image: jellyfin/jellyfin:12.4
    container_name: jellyfin
    network_mode: host
    volumes:
      - /opt/jellyfin/config:/config
      - /opt/jellyfin/media:/media:ro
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
    └── 某剧 (2024)/          ← 剧集平铺：不建 Season 子目录
        ├── tvshow.nfo / poster.jpg / fanart.jpg / clearlogo.png
        ├── season01-poster.jpg
        ├── 某剧 S01E01.strm / .nfo / -thumb.jpg
        ├── 某剧 S01E02.strm / .nfo / -thumb.jpg
        └── …（全部季的集文件都平铺在剧名文件夹里）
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
   （任务名称以 Jellyfin 12.4 为准；找不到某个名称时，
   按「凡是需要读视频文件内容的任务都停用」这个原则判断。）
5. **装 FastSTRM 插件**（出处见 NOTICE.md，实测版本 3.2.1.0；
   这是第三方插件、会以 Jellyfin 进程权限运行并访问你的 STRM
   地址，装之前确认你信任该作者/仓库，版本尽量固定在实测的
   3.2.1.0、不要无脑跟随更新，升级后重新验收播放）：
   控制台 → 插件 → 存储库 → 添加
   `https://raw.githubusercontent.com/mmyysnd/Jellyfin-FastSTRM/main/manifest.json`
   → 目录里安装 FastSTRM → 重启 Jellyfin。插件设置：
   开「入库自动探测」；**单文件探测间隔设 5000ms**（别调快，
   探测会打 115，太快触发限流）；有播放时自动避让保持开。
   作用：预先探好每个 STRM 的流信息，起播不用等 ffprobe
   远程探测，秒开。

### TMDB 署名：放进 Jellyfin 界面（照做即可）

元数据和图片来自 TMDB，按 TMDB 归属要求，使用其 API 的应用要
在 About/Credits 一类显著位置放官方 TMDB logo + 非背书声明。
本项目本身没有图形界面，能落地的放置点是 Jellyfin 的登录页
声明（Jellyfin 原生界面没有可编辑的 About/Credits 页）：

1. 打开 TMDB 官方 logo 页
   https://www.themoviedb.org/about/logos-attribution ，
   选一个与登录页底色对比够的官方批准版本（SVG 优先），
   下载下来自己托管（例如你反代的静态目录），或在该页
   右键复制该 SVG 的链接地址备用。logo 不得改色、拉伸、
   翻转或旋转，也不要比你自己的标识更显著；不要用搜索引擎
   随便找的第三方 logo 图。
2. 管理员登录 Jellyfin 网页版 → 控制台 → 品牌（Branding；
   旧版在控制台 → 常规的「品牌」一节）→「登录声明」
   （Login Disclaimer）里粘贴下面这段，把 `logo 地址`
   换成第 1 步托管/复制的官方 logo 地址，保存：

   ```html
   <p><a href="https://www.themoviedb.org"><img src="logo 地址" alt="TMDB" style="height:24px"></a><br>
   This product uses the TMDB API but is not endorsed or certified by TMDB.</p>
   ```

   要点：logo 本身链接到 https://www.themoviedb.org ；
   声明原文照抄、不要改写或翻译替代；声明里绝不放你的
   TMDB API Key（登录页未登录也能看到）。
3. 退出登录（或开无痕窗口）打开登录页验证：logo 和声明
   都能看到、点 logo 能跳到 TMDB 官网，看不到就先查
   logo 地址在客户端网络里是否可达、声明是否已保存。
   注意登录声明主要出现在网页版界面，原生电视/手机客户端
   可能不显示——这是 Jellyfin 界面的限制；如果你把本项目
   做成带界面的衍生应用分发，必须在那个应用自己的
   About/Credits 页放同样的官方 logo（链接官网）+ 声明，
   只靠 Jellyfin 登录声明不算完成。非商业使用免费 API
   须署名，商业使用须另行联系 TMDB 授权。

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

**play115 token 文件（可选，强烈建议，见第 6 步）**：给 play115
设了 `PLAY115_TOKEN` 鉴权后，inc115 生成的 STRM 必须带
`?token=…` 才能播。token 的 inc115 侧放法：把同一个 token
（一行）写进 `/opt/inc115/play115_token.txt` 并 `chmod 600`
（或给 inc115 进程设环境变量 `PLAY115_TOKEN`，环境变量优先）；
inc115 会自动在新 STRM 地址后追加 `?token=…`。文件不存在或
为空 = STRM 不带 token，只适用于 play115 未设 token 的情况。
生成 token、给 play115 侧配置、以及给存量 STRM 批量补 token
的顺序见第 6 步「token 鉴权」一小节，别只改一侧。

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
都从文件读进环境变量、不要明文敲进命令，也别拼进 curl 参数
（进程列表里同机用户能看到）——用 `curl -K -` 从标准输入读
配置，用完 unset：

```bash
TMDB_KEY=$(cat /opt/inc115/tmdb_key.txt)
PROXY_URL=$(cat /opt/inc115/proxy.txt)
# TMDB 经代理应通：
printf 'url = "https://api.themoviedb.org/3/configuration?api_key=%s"\nproxy = "%s"\n' "$TMDB_KEY" "$PROXY_URL" | curl -s -K - | head -c 100
unset TMDB_KEY PROXY_URL
# 115 不经代理直连应通（返回任意 HTTP 状态码即网络通）：
curl -s -o /dev/null -w "%{http_code}\n" https://115.com
```

**回传上传依赖 py115 库**（115 上传协议实现，作者 deadblue，
见 NOTICE.md）。新版 Debian/Ubuntu 直接 `pip install` 会被
externally-managed-environment 拦下，推荐装进 vendor 目录：

```bash
cd ~/inc115
pip3 install --target /tmp/py115-vendor py115==0.1.1  # 锁定实测版本，勿跟随升级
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

手动先跑一次看日志。inc115 已有 flock 进程锁：两轮同时启动时
后到的一轮直接跳过（日志 `another inc115 instance is running`），
不会重复刮削/互相覆盖状态。但你手动跑时若定时器那轮正在跑，
手动这轮会被锁挡下、白跑一趟；想确保手动这轮真的执行，
仍按下面顺序先停 timer、等正在跑的 service 结束
（**停 timer 不停正在跑的 service**，它只阻止下一轮触发）：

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
journal）→ 手动跑 → start timer。flock 锁是兜底防撞车，
不是让你和定时器抢跑的许可证。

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

play115 的 RSA 加解密是运行时依赖 **p115rsacipher**（作者
ChenyangGao，见 NOTICE.md），本仓库不包含其代码，和 py115
一样装进 vendor 目录（锁定版本、勿跟随升级；上游许可标注
不一致，安装前先看 NOTICE.md 该条目）：

```bash
cd ~/inc115
pip3 install --target /tmp/p115rsacipher-vendor p115rsacipher==0.0.1
sudo mkdir -p /opt/play115-vendor
sudo cp -r /tmp/p115rsacipher-vendor/* /opt/play115-vendor/
ls /opt/play115-vendor   # 应能看到 p115rsacipher 包目录
sudo cp play115-proxy.py /opt/
# play115 非 root 专用用户运行（它要读 cookie、对外转发流，别给 root）：
sudo useradd --system --no-create-home --shell /usr/sbin/nologin play115 2>/dev/null || true
# play115 默认只读 /opt/play115-cookie.json（代码里 COOKIE_FILE
# 写死此路径），cookie 必须放这里、格式同第 2 步：
sudo cp cookie.json /opt/play115-cookie.json
sudo chown play115:play115 /opt/play115-cookie.json
sudo chmod 600 /opt/play115-cookie.json
# 装 unit 前核对 ExecStart/User/WorkingDirectory（示例已设
# User=play115、无 WorkingDirectory（路径全为绝对路径）+ systemd
# 加固（NoNewPrivileges/ProtectSystem/PrivateTmp 等）；核对
# User=play115 与上面建的专用用户一致，改路径/用户同步改 unit）：
grep -E 'ExecStart|User|WorkingDirectory|PLAY115_BIND|PLAY115_TOKEN|EnvironmentFile' systemd/play115-proxy.service
sudo cp systemd/play115-proxy.service /etc/systemd/system/
# play115 代码与示例 unit 默认只监听 127.0.0.1；编辑 unit 里的
# PLAY115_BIND 为你机器的局域网 IP 才对外提供服务（只监听局域网，
# 绝不要把 12366 端口映射到公网——等于把你的 115 直链公开），
# 绑局域网 IP 时必须同时设 token（见下）。
# token 鉴权强烈建议一并打开，做法见下面「token 鉴权」一小节；
# 未设 PLAY115_TOKEN 时服务无鉴权、启动日志会打 WARNING，
# 只允许在完全可信的局域网里这样跑。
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
curl -s -o /dev/null -w "%{http_code}\n" http://192.168.1.10:12366/play115/test/
# 未设 token 时返回 502 是正常的——test 不是真 pickcode，
# 解析必然失败；这只证明服务在监听，不证明能播放。
# 设了 token 时不带 token 应返回 401（鉴权在解析之前拒绝），
# 带对 token 才进入解析（假 pickcode 仍是 502）：
curl -s -o /dev/null -w "%{http_code}\n" -H "X-Play115-Token: $(sudo cat /opt/inc115/play115_token.txt)" http://192.168.1.10:12366/play115/test/

# 二级（真能解析播放）：入库一部片后，取它 STRM 文件里的地址测 Range
# （设了 token 时 STRM 地址自带 ?token=…，整行照抄，不要截掉；
#  地址含 token，不要把输出贴到公开场合求助）
head -1 "/opt/jellyfin/media/movies/某电影 (2024)/某电影 (2024).strm"
curl -s -o /dev/null -w "%{http_code}\n" -H "Range: bytes=0-1023" "<上一步输出的完整地址>"
# 返回 206 = 解析+转发全通；401 = token 没带/不对；
# 502 = cookie 失效或直链解析失败，查故障表
```

### token 鉴权（可选，强烈建议）

play115 的鉴权是可选的：环境变量 `PLAY115_TOKEN` 设了才启用，
没设就是无鉴权。STRM 是播放器直接打开的纯 URL、带不了自定义
header，所以 token 只能走查询串：inc115 生成的 STRM 地址形如
`http://192.168.1.10:12366/play115/<pickcode>/…/<文件>?token=<token>`，
play115 校验不对或没带 token 直接返回 401（不解析、不打 115）。
非 STRM 客户端也可以用 header：
`X-Play115-Token: <token>` 或 `Authorization: Bearer <token>`。

启用顺序（存量库尤其注意，别先开 play115 再补 STRM，
中间这段时间全库 401）：

```bash
# 1) 生成一个长随机 token，写 inc115 侧（新 STRM 自动带 ?token=…）。
#    不要把 token 明文敲进命令/聊天/截图，也不要提交到 Git；
#    token 文件只放 /opt、/etc，不要放进仓库目录。
sudo install -m 600 /dev/null /opt/inc115/play115_token.txt
openssl rand -hex 32 | sudo tee /opt/inc115/play115_token.txt >/dev/null
sudo chmod 600 /opt/inc115/play115_token.txt
# 2) 存量 STRM 批量补/换 token（inc115 不会为补 token 重刮存量）。
#    先停 timer 防并发写 STRM，先备份 media 目录：
sudo systemctl stop inc115.timer
systemctl is-active inc115.service   # 等到 inactive 再往下
sudo cp -a /opt/jellyfin/media /opt/jellyfin/media.bak-token
sudo python3 - <<'PY'
import os, urllib.parse
token = open('/opt/inc115/play115_token.txt').read().strip()
changed = 0
for dp, dn, fn in os.walk('/opt/jellyfin/media'):
    for f in fn:
        if not f.endswith('.strm'):
            continue
        p = os.path.join(dp, f)
        url = open(p).read().strip()
        # 本方案 STRM 的查询串只有 ?token=…（或没有），先剥掉旧的再加新的
        base = url.split('?token=')[0].split('&token=')[0]
        new = base + '?token=' + urllib.parse.quote(token, safe='')
        if new != url:
            open(p, 'w').write(new)
            changed += 1
print('strm updated:', changed)
PY
sudo systemctl start inc115.timer
# 3) play115 侧用同一个 token：写 0600 的 EnvironmentFile
#    （不要把 token 直接写进 unit，unit 常被贴出来求助），
#    并把 unit 里注释掉的 EnvironmentFile 行取消注释：
printf 'PLAY115_TOKEN=%s\n' "$(sudo cat /opt/inc115/play115_token.txt)" | sudo tee /etc/play115.env >/dev/null
sudo chmod 600 /etc/play115.env
sudo nano /etc/systemd/system/play115-proxy.service
#   确认有一行未注释的：EnvironmentFile=/etc/play115.env
sudo systemctl daemon-reload
sudo systemctl restart play115-proxy
journalctl -u play115-proxy -n 5
#   应看到 token auth enabled；看到 WARNING PLAY115_TOKEN not set
#   说明 env 文件没被读到（路径/取消注释/权限），先修好再验收。
# 4) 按上面两级验收：不带 token 401、带 token 假 pickcode 502、
#    真 STRM Range 206、客户端实播能起播能拖进度。
#    STRM 内容变了，Jellyfin/FastSTRM 可能要重新扫描/探测一轮，
#    空流信息短暂变多是正常的，等探测完再跑 validate。
```

play115 对 115 返回的直链和每一跳重定向做 SSRF 校验：
只允许 http(s)、拒绝带凭据的 URL，且主机解析出的每个地址
都必须是公网 IP——解析到私网/环回/链路本地/保留地址直接
拒绝，防止被污染的直链把服务当跳板去打局域网。

边界说清，别把 token 当万能锁：

- **未设 token**：启动日志打 WARNING、无任何鉴权，能连到
  12366 的人凭 pickcode 就能播你账号里的文件。只允许
  `PLAY115_BIND` 绑局域网 IP、在完全可信的局域网里跑；
  访客 WiFi、合租网络、要分享给朋友时都应设 token。
- **设了 token 也仍只走局域网/VPN**：连接是明文 HTTP，
  token 写在 STRM 的 URL 里，拿到 STRM 地址的人（或能在
  局域网抓包的人）就拿到了 token。不要因为有 token 就把
  12366 端口转发到公网或套域名裸奔。
- token 是全库共用的一把钥匙，不区分用户：收回某个人的
  访问、或怀疑 token 泄露时，换新 token 并重跑上面第
  1–3 步（批量脚本会把旧 token 换成新的），旧 STRM 地址
  随即失效。备份包里含 token 文件（见「备份恢复」），
  同 cookie 一样不要外传。

**分机部署**（play115 单独放一台机器）：在那台机器上重复本步
（只需 Python 3.12+、p115rsacipher vendor 和 cookie，不需要 Docker/Jellyfin），
`PLAY115_BIND` 填那台机器的局域网 IP；同时 inc115.py 里 STRM
地址的 IP 填这台机器的 IP。cookie 两处（inc115 机器的
`/opt/inc115/cookie.json`、play115 机器的 `/opt/play115-cookie.json`）
必须是同一份、同步更新。token 同理分两侧：inc115 机器留
`/opt/inc115/play115_token.txt`（生成 STRM 用），play115 机器
把同一个 token 写进它自己的 `/etc/play115.env`（0600，unit
里启用 `EnvironmentFile=` 后重启）；两侧 token 不一致时
播放全是 401。传文件示例（在 inc115 机器上执行，
用户/IP 换成 play115 机器的；传完在那边落盘时属主改 play115、
权限 600——服务以 play115 用户运行，属主是 root 的 600 文件它
读不了——并重启服务）：

```bash
scp cookie.json 用户名@192.168.1.10:/tmp/play115-cookie.json
ssh 用户名@192.168.1.10 'sudo install -m 600 -o play115 -g play115 /tmp/play115-cookie.json /opt/play115-cookie.json && rm /tmp/play115-cookie.json && sudo systemctl restart play115-proxy'
```


## 日常使用：未刮收件箱

**新片只往 115 的「未刮」里存**，文件夹、裸文件都行：

- 存文件夹：`未刮/某电影 (2024)/….mkv` 或 `未刮/某剧/全集文件…`
- 存裸文件：单个电影文件、或一部剧的全部集文件直接扔进未刮，
  inc115 会按片名建「片名 (年份)」子文件夹归位，多集合并同一夹。

之后什么都不用管：2 分钟内被发现 → 刮削 → 分类挪移 → 入库 →
元数据回传。判断不准的（TMDB 没匹配、分类拿不准）会留在未刮
并记日志，绝不瞎挪——你改好文件夹名（带年份最稳）它下轮重试。

自动分类规则（判定顺序从上到下，先命中先走；genre 用 TMDB
genre id 判定，语言/出品地用 TMDB original_language /
origin_country / production_countries / networks）：

| 顺序 | 条件（TMDB 数据） | 去向 |
|---|---|---|
| 1 | 题材含 Documentary(99)，电影或剧集 | 纪录片 |
| 2 | 剧集且题材含 Reality(10764)/Talk(10767) | 综艺 |
| 3 | 剧集且题材含 Animation(16)（动画**电影**不走这条，按电影规则） | 动漫 |
| 4 | 剧集且出品网络含 TVB / Television Broadcasts | TVB 剧集 |
| 5 | 港剧：剧集且出品地含 HK，或原始语言 cn（粤语），或 origin 为空且制作国家含 HK 且语言 zh/cn | TVB 剧集 |
| 6 | 台剧：剧集且出品地含 TW 且不含 CN，或 origin 为空且制作国家含 TW、不含 CN 且语言 zh（台湾**电影**按电影规则进国语电影） | 台剧 |
| 7 | 电影且语言 zh/cn，或出品/制作国家含 CN/HK/TW | 国语电影 |
| 8 | 其他电影 | 电影 |
| 9 | 剧集且语言 zh 且出品/制作国家含 CN（内地/合拍） | 国语电视剧 |
| 10 | 剧集且语言 zh 但国家不含 CN/HK/TW（细分拿不准） | 留在未刮，记日志等你处理 |
| 11 | 其他剧集 | 电视剧 |

TMDB 无匹配、或命中第 10 条拿不准的，留在未刮并记日志、
按 retry_after 周期性重检（改好文件夹名加年份，下轮重试）。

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
     inc115 有 flock 进程锁防撞车，但定时器启用期间手动跑
     可能被锁挡下跳过。确需手动跑且要保证它真的执行，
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

两个工具对 115 和媒体目录只读（inventory 写自己的清单/对账 JSON（0600）；inc115 的 state.json、validate 报告同样 0600；
validate 默认把详细报告 JSON 写到
`/opt/inc115/validate-report.json`，并临时在 Jellyfin 数据库
插/删一个临时 ApiKey；`--out` 的准确口径见下）。验收请在
FastSTRM 探测完成后再跑：空流信息判 FAIL，
探测中的条目会如实报出。配置说明：

- `inventory115.py`：拉 115 全库视频清单并与本地 STRM 对账
  （死链/重复/孤儿/缺 STRM）。需要第 5 步填好的 10 个 cid，
  并读取 `/opt/inc115/cookie.json`。递归逐目录列举，约每目录 1 个请求（大目录另加分页）、串行间隔 1 秒，百余目录约两分钟量级，低频手动跑：
  `sudo python3 /opt/inc115/inventory115.py`
  它写两份 0600 JSON：清单 `/opt/inc115/inventory.json`
  （validate 的输入）和对账报告
  `/opt/inc115/inventory-reconcile.json`（match /
  pickcode_changed_same_fid / sha_match_fid_changed /
  strm_orphan_no_115 / inv_no_strm 及按片名明细，终端只打
  摘要）。只想用已有清单重跑对账、不再请求 115：
  `sudo python3 /opt/inc115/inventory115.py reconcile`。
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
  是已知例外清单（命中只报 WARN 不报 FAIL），共 5 个字段，
  按你库的实际情况逐项填（默认全空，空字符串会匹配一切、
  勿填）：
  `no_genre_titles`（已知无 genre 的片名子串列表）、
  `tmdb_no_match`（已知 TMDB 无匹配的片名子串列表）、
  `person_no_avatar_known`（已知无头像人数，整数）、
  `episode_thumb_tmdb_no_still`（已核对 TMDB 确实无剧照的
  集文件路径子串列表）、
  `season_poster_tmdb_no_poster`（已核对 TMDB 确实无季海报的
  季目录路径子串列表）。
  不填也不影响使用，只是 WARN 会多一些。改完大动作后跑一遍：
  `sudo python3 /opt/inc115/validate115.py`
  `--out` 口径（别记反）：**默认就写文件**——摘要和 FAIL/WARN
  永远打到终端，同时把完整报告（summary/problems/warnings/
  state/jellyfin 明细）写到 `/opt/inc115/validate-report.json`
  （父目录不存在会自动建，同名旧报告会被覆盖）；
  `--out /你的/路径.json` 改写到别处；
  `--out ''`（空字符串）才是不写报告文件、只看终端输出。
  报告里含片名和本地路径，按内部文件对待、别公开贴。
  `--prev 旧报告.json` 是拿旧报告做 diff：本次出现旧报告里
  没有的新问题时，即使没有 FAIL 退出码也是 1；`--prev`
  文件不存在则跳过 diff、不报错。想留对比基线就先把当前
  报告拷一份再跑下一轮：
  `sudo cp /opt/inc115/validate-report.json /opt/inc115/validate-report.prev.json`
  然后 `sudo python3 /opt/inc115/validate115.py --prev /opt/inc115/validate-report.prev.json`

## 建账号分享给家人朋友（在家 / 在外 / 有无域名）

先说清一个最容易踩的坑：**能打开 Jellyfin 界面，不等于能播放。**
本方案的 STRM 里写的是局域网地址
`http://192.168.1.10:12366/play115/<pickcode>/...`（示例 IP，
换成你 play115 机器的；设了 token 时末尾还带 `?token=…`）。
播放时有两种走法：

- 经 Jellyfin 取流：客户端向 Jellyfin 要视频流，Jellyfin 服务器
  再去连局域网里的 play115 转发——这时客户端只要能到达 Jellyfin；
- 直连媒体源：客户端拿到 STRM 指向的媒体源地址后**自己直连
  play115**——这时客户端还必须能到达 `192.168.1.10:12366`
  这个局域网地址。

走哪种**不按客户端品牌划分**，取决于具体客户端的实现、版本、
播放模式与设置，同一品牌不同版本/模式都可能不同。不要凭
「某某播放器应该走服务器」下结论，分享前用朋友实际用的
客户端+版本+模式实测（见下），换客户端或升级后重新测。

所以在外分享要同时想两件事：客户端怎么到达 Jellyfin（8096），
以及播放时怎么到达 play115（12366）。下面每个方案都按这个标准写，
上线前务必用手机流量（关 WiFi）实测登录、起播、拖进度，再答应朋友。

### 第一步：给每人建独立的只播放账号

不要把管理员账号给任何人，也不要多人共用一个账号（观看进度会串、
收回权限时只能一起停）。家人、朋友一人一个账号，电视等共用设备
可以单独建一个受限账号。

管理员登录 Jellyfin → 控制台 → 用户 → 添加用户，填用户名和密码后，
逐项这样设（选项名称以 Jellyfin 12.4 界面为准，不同版本措辞
略有差异，按意思对应）：

| 设置 | 家人/朋友账号 |
|---|---|
| 允许此用户管理服务器（管理员） | **关** |
| 库访问 | 只勾要分享的库（电影/剧集），不默认全给 |
| 允许媒体播放 | 开 |
| 允许需要转码的音视频播放 | **关**（本方案靠直放，转码拖垮小机器） |
| 允许无需重新编码的转换播放 | **关**（同上；代价是某些客户端/字幕组合会直接播不了，而不是自动转码，换支持直放的客户端） |
| 允许下载媒体 | **关** |
| 允许删除媒体 | **全部不勾** |
| 允许管理字幕 / 合集等 | 关（界面有就关） |
| 允许远程控制其他设备 | 关 |
| 允许远程连接此服务器 | 只在家看就关；要在外看才开 |
| 登录失败锁定次数 | 设一个有限值（如 5 次），不要设为不限 |
| 家长控制 | 按需设分级/时段 |

保存后退出管理员，用新账号亲自登录验证一遍：能看该看的库、
看不到控制台、没有删除/下载入口，再把账号密码发给对方。
密码用长且唯一的，不要和 115、邮箱等任何账号共用。注意
Jellyfin 本体没有可直接开启的双因素登录（第三方插件不在本方案
实测范围内），所以强密码 + 登录锁定 + 下面的网络收口就是主要防线；
管理员账号尤其要强密码，能只在局域网/VPN 里用就不要在外网用。
Quick Connect 只批准你自己当场操作的设备，别随手点同意。

**只给 Jellyfin 账号，绝不给 115 账号、cookie 或 TMDB Key。**
朋友看片不需要、也不应该拿到这些。

⚠️ **play115 是这套分享的安全边界，要心里有数**：分享前先按
第 6 步给 play115 设好 `PLAY115_TOKEN`。没设 token 时 play115
**没有任何鉴权**，只要能连到 12366、又知道某个文件的
pickcode（STRM 地址里就带着），就能绕过 Jellyfin 直接请求
play115 拉流/下载。设了 token 后，没带对 token 的请求会被
401 拒绝，但 token 是写在 STRM 地址里的全库共用钥匙、不区分
用户——拿到 STRM 地址的人就同时拿到了 pickcode 和 token，
照样能绕过 Jellyfin 账号的库访问、只播放、无下载等权限
（这些权限**管不到 play115 这一层**）。所以凡是能到达 12366
又能拿到 STRM 地址的人（家里局域网里的人、被你邀请进
tailnet 并放行 12366 的朋友），都等于被信任到「能下文件」
的程度，只给真正信任的人；不要把 STRM 文件、带 pickcode
和 token 的地址随手转发。收回分享时必须**一起撤干净**：
停用/删除他的 Jellyfin 账号 **+** 在 Tailscale 后台移除他的
用户/设备（或收紧访问策略）**+** 若他可能拿到过带 token 的
STRM 地址，轮换 token 并批量更新 STRM（见第 6 步），
只撤一边不算收回干净。

### 在家怎么用

家人朋友连家里 WiFi/有线网，客户端（电视、手机、平板、电脑）
添加服务器，地址填 Jellyfin 机器的局域网地址：

```
http://192.168.1.10:8096
```

再用各自的账号登录即可。注意：

- Jellyfin/play115 机器要在路由器里绑静态 IP（DHCP 保留），
  IP 变了客户端和全库 STRM 一起失效；
- 访客 WiFi、AP 隔离、不同 VLAN 可能让客户端连不到服务器，
  表现为界面打不开，先换到主 WiFi 验证；
- 在家播放流量走局域网，不占宽带上行。

### 在外方案一：没域名、没公网 IP —— Tailscale（推荐先试）

这是无公网 IP 时不用暴露端口的推荐办法：把在外设备用 VPN
接回家里局域网，Jellyfin 和 play115 的局域网地址都可达，
客户端配置和在家一模一样。

自己用：

1. 在家里一台常开机器上装 Tailscale 并登录（Jellyfin/play115
   所在机器、NAS 或路由器都可以），手机/电脑也装并登录同一账号；
2. 让家里这台机器做子网路由，宣告家里网段。在 Linux 上大致是：

   ```bash
   # 开 IP 转发（持久化写法按你的发行版来）
   sudo sysctl -w net.ipv4.ip_forward=1
   # 宣告家里网段，换成你自己的
   sudo tailscale set --advertise-routes=192.168.1.0/24
   ```

   然后到 Tailscale 管理后台批准这条子网路由；
   （说明：子网路由默认做 SNAT，家里设备看到的来源是这台路由
   机器的局域网 IP、不是朋友的 Tailscale IP，所以 Jellyfin 里
   按来源 IP 区分/限制朋友不成立，权限靠账号和 Tailscale 策略。
   关 SNAT 需要家里设备有回程路由、配置更复杂，本教程不覆盖。）
3. 在外打开手机 Tailscale，Jellyfin 客户端仍填
   `http://192.168.1.10:8096`，用自己的账号登录播放。

分享给朋友，要分清 Tailscale 的两种分享，**对本方案结果完全不同**：

- **邀请朋友加入你的 tailnet**（后台 Users 里邀请，朋友用自己的
  Tailscale 账号接受）：朋友的设备能使用你批准的子网路由，
  上面的局域网地址打法成立。⚠️ 但 tailnet 默认策略是全通，
  邀请前先在后台访问策略（ACL/grants）里把朋友限制为只能访问
  Jellyfin 的 `192.168.1.10:8096`（必放）；play115 的
  `192.168.1.10:12366` 只在朋友客户端经实测确实直连 STRM、
  非放不可时才放——放了就等于朋友能绕过 Jellyfin 权限用
  STRM 里的 pickcode（和 token）拉流（见上安全边界），
  只给信任的人；
  客户端走 Jellyfin 取流的就不要放 12366。策略语法以 Tailscale
  官方文档当前版本为准，写完用朋友设备实测「能到的只有该到的」，
  （两台机器分开部署就写两个 IP），
  否则朋友等于进了你家局域网，路由器、NAS 等后台登录页都能打开
  （还要各自密码，但没必要暴露）。不要先邀请、以后再收口；
- **只分享单台机器**（Machines 里对某台机器点 Share 生成邀请）：
  朋友只能到达被分享的那一台机器，**子网路由不会随分享带过去**。
  本方案 STRM 指向局域网 IP，朋友即使能打开被分享机器上的
  Jellyfin 界面，播放时直连 play115 的局域网地址仍然到不了，
  很容易「能看海报不能播」。所以本方案不要指望单机分享，
  除非你重新设计 STRM 地址并逐客户端实测。

朋友的操作：装 Tailscale → 用自己的账号登录 → 接受邀请 →
看片前先打开 Tailscale 开关 → Jellyfin 客户端填上面的局域网
地址、用你给他的 Jellyfin 账号登录。（在外设备是 Linux 时，
子网路由默认不自动接受，需要先
`sudo tailscale set --accept-routes`；手机/桌面 App 一般在
设置里确认接受子网路由已开启。）不要把你的 Tailscale
账号密码给朋友，每人用自己的身份，收回时在后台移除该用户/设备
并停用他的 Jellyfin 账号即可。

如实说清限制，别对朋友打包票：

- 家里宽带是运营商 CGNAT（无公网 IPv4）、朋友在 5G/公司网等
  严格 NAT 后面时，Tailscale 可能打不通直连、改走 DERP 中继（节点多在境外），
  速度可以慢到连界面都卡、更别说看片。这不是配置错误，
  是网络条件问题，本方案解决不了；
- 即使直连成功，播放流量也要从家里宽带上行出去，上行带宽是
  天花板。4K 原盘在外看通常不现实，1080p 更实际；
- 朋友如果没有能装 Tailscale 的环境（例如所在地区应用商店
  没有这个 App、登录连不上、电视不支持装），这条路就走不通，
  先让朋友试装试登录，成功了再谈分享；
- 手机系统可能在后台挂起 VPN，表现为「刚才还能看、锁屏后断了」，
  重新打开 Tailscale 再播。

### 在外方案二：有公网 IP + 自己域名 —— 反向代理 HTTPS

有真正的公网 IPv4 时，可以给 Jellyfin 一个域名入口，朋友不用
装 VPN。先确认是真公网，看路由器 WAN 口 IP，分清两种情况：

- WAN 是 `100.64.0.0/10` 段：高度提示运营商 **CGNAT**（运营商级
  NAT），但单看这一条不算实锤——再和网页查到的出口 IP 对比：
  出口 IP 与 WAN 不一致、且 WAN 在该段，基本可判定无公网 IPv4，
  端口转发不会通。回到方案一，或向运营商申请公网 IP；
- WAN 是 `10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`
  这类私网段：**不一定是 CGNAT**，也可能是你家自己的上级
  设备在做 NAT（双重 NAT）——比如光猫没改桥接、光猫和路由器
  两层都拨号/分配地址。先查上级设备（光猫/上级路由器）：
  看它的 WAN 口是不是公网 IP、和网页查到的出口 IP 是否一致。
  上级是公网就把光猫改桥接、或在上级设备上再做一层转发/
  DMZ 指向你的路由器；上级 WAN 也是 `100.64.0.0/10`，
  那才是真 CGNAT，按上一条处理。

两种情况没分清之前别急着买域名、配转发——CGNAT 下怎么配
都不会通，双重 NAT 则是自己能修好的。

步骤：

1. 域名加一条子域名记录，如 `jellyfin.example.com`，
   A 记录指向家里公网 IP。公网 IP 会变的话，在路由器/NAS 上
   开 DDNS 自动更新这条记录；
2. 在家里常开机器上跑反向代理，推荐 Caddy（自动申请和续期
   HTTPS 证书）。Caddyfile 最小配置：

   ```
   jellyfin.example.com {
       reverse_proxy 192.168.1.10:8096
   }
   ```

   （Caddy 和 Jellyfin 同机可写 `127.0.0.1:8096`。用 Nginx
   也可以，思路相同，但要自己配证书、WebSocket 转发等，
   不如 Caddy 省事。）
3. 路由器只把 **TCP 80 和 443 转发给 Caddy 所在机器**
   （80 用于证书签发/跳转），**不要转发 8096，更不要转发
   12366**。关掉路由器 UPnP，避免设备自己开端口。
   ⚠️ 有些运营商会封入站 80/443（家宽常见），表现为证书
   签不下来、外网打不开。先在外网实测这两个端口通不通；
   80 被封、443 通时：Caddy 还能用 TLS-ALPN-01（走 443）签证书，
   通常自动切换；80/443 都被封时才需要 DNS-01——但 DNS-01 不是
   改个开关就行：Caddy 标准版不带 DNS 服务商插件，要用带对应
   插件的构建（xcaddy 自编译或官方下载页勾选插件），并把 DNS
   服务商 API 凭据给 Caddy（凭据权限收紧、别进 Git）；而且证书
   签下来也没用，朋友访问仍需要 443 入站能进来。443 被封就别
   硬撑，回到方案一 Tailscale；
4. Jellyfin 控制台 → 网络：允许远程连接打开；「已知代理」
   填 Jellyfin 实际看到的 Caddy 来源 IP（同机通常 `127.0.0.1`，
   Caddy 在另一台机器/容器里就填那台的局域网 IP，填完从外网
   登录一次、在 Jellyfin 日志/活动里核对记录的客户端 IP 是
   朋友的公网 IP 而不是 Caddy 的 IP），否则
   Jellyfin 会把所有外来访问都当成本地访问，远程限制失效；
   「局域网」填家里网段如 `192.168.1.0/24`；
5. 朋友客户端添加服务器填 `https://jellyfin.example.com`
   （不带端口），用各自的只播放账号登录。

⚠️ **域名只解决了 Jellyfin 入口，播放不保证。** 如本节开头所说，
STRM 里是 play115 的局域网地址。客户端若经 Jellyfin 服务器
取流，上面这套就能播；客户端若直连 STRM 地址，在外就播不了，
表现是界面、海报、剧情都正常，一点播放就失败。所以：

- 上线前用朋友同款客户端、关 WiFi 用流量实测起播和拖进度，
  能播再分享；换客户端要重新测；
- 测不过就回到方案一 Tailscale（局域网地址全通），
  或换一个经实测走 Jellyfin 取流的客户端；
- **不要为了让直连客户端能播，就把 play115 的 12366 端口
  转发到公网、或给它套个域名裸奔。** 没设 token 时 play115
  没有任何鉴权；设了 token 也只是 STRM 地址里带
  `?token=…` 的明文 HTTP，谁拿到地址谁就能拉流甚至把文件
  完整下载下来，还消耗你的 115 流量和家里上行。token 是
  局域网/VPN 内的第二道门，不是公网暴露的许可证；
- 反代日志里可能出现带 `api_key` 的请求路径，日志别公开分享；
  STRM 地址里的 `token=` 同理，不要贴到公开场合。

另外，公网入口等于把 Jellyfin 登录页放到全互联网面前被扫描：
所有账号强密码、登录锁定打开、不用了的账号及时停用/删除、
Jellyfin 保持更新。管理员账号不要在外网日常使用，管理走
局域网或 Tailscale。

### 在外方案三：有公网 IP、没域名 —— DDNS 免费域名

没有自己域名但有公网 IP，可以用 DDNS 服务给的免费子域名
（路由器自带 DDNS，或 DuckDNS、No-IP 这类服务；免费政策
和续期要求会变，注册前看清条款）。拿到形如
`yourname.duckdns.org` 的主机名后，剩下和方案二完全一样：
DDNS 客户端负责把主机名跟随家里公网 IP 更新，Caddy 用这个
主机名签 HTTPS 证书、反代到 Jellyfin，路由器只转发 80/443。

不要图省事让朋友直连 `http://公网IP:8096`：明文传输，
账号密码在路上裸奔，很多客户端也会拦截；`https://公网IP`
则证书对不上 IP、客户端报错。（Let's Encrypt 已支持短期
IP 地址证书，但有效期极短、续期和客户端兼容都要单独验证，
本教程不覆盖，别照此硬上。）没有域名入口就老老实实走方案一。同样提醒：DDNS 域名只解决 Jellyfin 入口，
STRM/play115 的播放限制和方案二一字不差，先实测再分享。

### 分享前安全清单

- [ ] 每人独立只播放账号，无管理员、无删除、无下载、无转码；
- [ ] 管理员和所有分享账号都是长且唯一的密码，登录锁定已开；
- [ ] 路由器 UPnP 已关，端口转发列表里没有 8096、没有 12366
      （走域名方案时只有 80/443 指向反代机器）；
- [ ] Tailscale 邀请朋友前，访问策略已收口：8096 必放、
      12366 仅直连型客户端且信任该朋友时才放，其余全拒；
- [ ] 已用手机流量（关 WiFi）实测朋友同款客户端能登录、
      能起播、能拖进度；
- [ ] play115 已设 `PLAY115_TOKEN`（日志是 token auth enabled，
      不是 WARNING），STRM 都带 `?token=…` 且实播正常；
      没设 token 就只在完全可信的局域网分享；
- [ ] 115 账号、cookie、TMDB Key、play115 token 没有发给任何人；
- [ ] 知道怎么收回：停用/删除 Jellyfin 账号 + 在 Tailscale
      后台移除用户/设备（或关掉域名入口）+ 必要时轮换 token，
      一起撤干净；明白能到达 12366 又拿到 STRM 地址的人可
      绕过 Jellyfin 权限拉流，只给信任的人。

## 常见故障排查

| 现象 | 原因与处理 |
|---|---|
| 日志报 401/403/429 | 115 限流或 cookie 失效。先停手等 1 小时（程序会自动退避），不要手动反复重试、不要批量换文件试。持续 401 多半 cookie 被踢，重新取 cookie 两处同步（见下行）。 |
| 换 cookie | 重新取一份 `cookie.json` 后：`sudo cp cookie.json /opt/inc115/cookie.json && sudo cp cookie.json /opt/play115-cookie.json && sudo chown play115:play115 /opt/play115-cookie.json && sudo chmod 600 /opt/inc115/cookie.json /opt/play115-cookie.json && sudo systemctl restart play115-proxy`（play115 以专用用户运行，cookie 属主必须改 play115，否则 600 权限它读不了；分机部署时第二份拷到 play115 机器并在那边 chown，见第 6 步分机示例）。 |
| 上传回传 403 但播放正常 | 可能是 115 服务端上传故障（历史上发生过，全站用户同报）。建暂停开关停回传，等恢复后删开关自动续传，队列不丢。 |
| 某集播不了/死链 | 115 偷偷轮换了 pickcode。inc115 会在巡检时自动刷新 STRM 里的 pickcode；急用可跑 inventory 对账定位。 |
| 起播慢/空流信息多 | FastSTRM 还没探完，或探测间隔太小被限流。保持 5000ms 等它探完；新入库的几十条空流信息是正常的。 |
| 海报被换掉/剧情不对 | Jellyfin 刮削器没关干净，回第 4 步第 2 项逐库检查。inc115 本身不覆盖已有图。 |
| 新片进了未刮没反应 | 看日志：TMDB 无匹配（改文件夹名加年份）、分类拿不准（手动挪进分类）、cookie 失效（重取）。 |
| 播放 401 | play115 token 鉴权拒绝（和 inc115 日志里的 115 401 不是一回事）：STRM 没带 `?token=…`、token 与 play115 的 `PLAY115_TOKEN` 不一致、或刚轮换 token 没批量更新 STRM。按第 6 步 token 小节核对两侧并补 STRM；play115 日志是 WARNING 说明它根本没读到 token。 |
| 播放 502 | play115 解析失败：查 cookie 是否失效、服务是否在跑（`systemctl status play115-proxy`）、STRM 里 IP 是否还是 play115 的 IP。 |
| 全库播不了 | 多半机器 IP 变了。路由器绑静态 IP；已变的批量替换 STRM 里的 IP（见下行）。 |
| 批量改 STRM 里的 IP | 先备份再替换：`sudo cp -a /opt/jellyfin/media /opt/jellyfin/media.bak`，然后 `sudo grep -rl '旧IP:12366' /opt/jellyfin/media --include='*.strm' \| sudo xargs sed -i 's/旧IP:12366/新IP:12366/g'`，改完抽查一条 STRM 内容并实播一部。 |

风控红线：inc115 请求串行慢速（但 play115 解析、
FastSTRM 探测、手动操作各自产生请求，无全局串行，不保证
不触发风控）；115 直连不走代理；不在多台机器同时用同一
cookie 高频跑；被限流就停，不要换姿势重试。

## 备份恢复

`backup-jellyfin.sh` 是第三份独立备份示例（改掉里面的 IP/路径后用）：
每周打包本地媒体元数据、Jellyfin 配置与数据库（在线备份不停容器）、
inc115 代码与状态、play115 脚本，到另一块盘，保留 8 份，带 sha256 校验。

play115 从它**实际部署的那台机器**备份，脚本能到达的两台都查、
存在才打：远端 mediahost（Jellyfin/inc115 机）上若有
`/opt/play115-proxy.py`、`/opt/play115-cookie.json`、
`/etc/systemd/system/play115-proxy.service`、`/etc/play115.env`，
就随 mediahost 包一起打；备份机本机若有这几件（含 `/opt/play115-vendor`），
就拷进包内 `backup-host/`。单机部署（play115 和 Jellyfin 同机）和
play115 在备份机上两种拓扑都被覆盖。play115 若在第三台机器上，
这两处都没有，脚本不会假装备份了——包内 `MANIFEST.txt` 会逐个
组件列 present/absent 并给出 `play115 coverage:` 结论
（complete / PARTIAL / ABSENT），日志和终端输出也带这个结论；
ABSENT/PARTIAL 时自己给 play115 那台机器另做备份。
inc115 侧的 `play115_token.txt` 同样存在才打，恢复后 token
两侧才对得上。数据库在线备份在远端用 `mktemp -d` 随机目录
（0700、DB 文件 0600、trap 自动清理），不用可预测的
`/tmp` 固定路径。安装与定时（脚本名全程统一为
`backup-jellyfin.sh`）：

```bash
cd ~/inc115
sudo cp backup-jellyfin.sh /opt/backup-jellyfin.sh
sudo chmod +x /opt/backup-jellyfin.sh
# 先手动跑一次确认无报错、MANIFEST 里 play115 coverage 符合
# 你的拓扑，再加 crontab（周日 03:40）：
sudo /opt/backup-jellyfin.sh
sudo crontab -e   # 加入一行：40 3 * * 0 /opt/backup-jellyfin.sh
# 备份机是 Proxmox 且想顺带保存 VM 配置时，在 cron 行或环境里设
# PVE_VMIDS（空格分隔，如 PVE_VMIDS="101 102" /opt/backup-jellyfin.sh）；
# 不设就不保存 VM 配置；设了但机器上没有 qm 命令会跳过并记
# MANIFEST，不会让整份备份失败。
```

恢复原则：**先读 MANIFEST，只恢复里面列为 present 的组件，
恢复到它来源的那台机器**（mediahost 树 → Jellyfin/inc115 机，
`backup-host/` → 备份机/play115 机；旧包里这一层叫 `pve/`），不要无条件 install 包里可能
不存在的文件。下面命令在 Jellyfin/inc115 机器上执行
（先停服务再解包，别覆盖正在跑的数据库；`mediahost.tar.gz`
里是相对 `/` 的路径）。恢复临时目录用 `mktemp -d` 随机建
（0700，内含 cookie/key/token 副本），trap 兜底清理：

```bash
# 0) 随机恢复目录（在同一个 shell 里把下面命令走完；
#    中途退出 trap 会清掉它，正常走完第 7 步也会清）
RESTORE=$(mktemp -d /tmp/jellyfin-restore.XXXXXXXX)
chmod 700 "$RESTORE"
trap 'rm -rf "$RESTORE"' EXIT
# 1) 校验备份包完整性（.sha256 与包同目录），再解外层包、
#    先看 MANIFEST 决定恢复什么
sha256sum -c jellyfin-backup-YYYYMMDD-HHMMSS.tar.gz.sha256
tar xzf jellyfin-backup-YYYYMMDD-HHMMSS.tar.gz -C "$RESTORE"
cat "$RESTORE/MANIFEST.txt"
#    看 components 每行 present/absent 和 play115 coverage；
#    coverage 是 ABSENT/PARTIAL 时，play115 缺的那部分不在
#    这个包里，别指望下面步骤能把它变出来。
# 2) 停服务（停 timer 不停正在跑的 service，等它 inactive；
#    failed 先 journalctl -u inc115.service 看原因再恢复；
#    play115 不在这台机就跳过停它）
sudo systemctl stop inc115.timer
systemctl is-active inc115.service   # 等到 inactive 再往下
[ -e /etc/systemd/system/play115-proxy.service ] && sudo systemctl stop play115-proxy
cd /opt/jellyfin && sudo docker compose down
# 3) 先预览 mediahost 包内容确认路径，再解回根目录
#    （数据库成员单独处理，不解到 /，见第 4 步）
tar tzf "$RESTORE/mediahost.tar.gz" | head -20
# 应看到 opt/jellyfin/...、opt/inc115/...、jellyfin-db-backup.db
# 这类相对路径；确认无误、且与原机路径一致时再解：
sudo tar xzf "$RESTORE/mediahost.tar.gz" -C / \
  --exclude=jellyfin-db-backup.db --exclude=tmp/jellyfin-db-backup.db
#    mediahost 上原有 play115 时，它的脚本/cookie/unit/env
#    已随这一步回到 /opt、/etc 原位；MANIFEST 里 mediahost
#    play115 是 absent 就说明这一步没装 play115，正常。
# 4) 在线备份的数据库放回原位，清旧 wal/shm。
#    新包成员是 jellyfin-db-backup.db（包根），旧包是
#    tmp/jellyfin-db-backup.db，按包里实际有的那个取：
if tar tzf "$RESTORE/mediahost.tar.gz" | grep -qx 'jellyfin-db-backup.db'; then
  tar xzf "$RESTORE/mediahost.tar.gz" -C "$RESTORE" jellyfin-db-backup.db
  DB="$RESTORE/jellyfin-db-backup.db"
elif tar tzf "$RESTORE/mediahost.tar.gz" | grep -qx 'tmp/jellyfin-db-backup.db'; then
  tar xzf "$RESTORE/mediahost.tar.gz" -C "$RESTORE" tmp/jellyfin-db-backup.db
  DB="$RESTORE/tmp/jellyfin-db-backup.db"
else
  echo "包里没有数据库备份成员，先停下核对 MANIFEST"; DB=""
fi
[ -n "$DB" ] && sudo install -m 600 "$DB" /opt/jellyfin/config/data/jellyfin.db
sudo rm -f /opt/jellyfin/config/data/jellyfin.db-wal /opt/jellyfin/config/data/jellyfin.db-shm
# 5) 凭据权限收紧：只改实际存在的文件（含可选的 proxy.txt、
#    play115_token.txt；解包可能改变属主/权限，别只改两个）
for f in /opt/inc115/cookie.json /opt/inc115/tmdb_key.txt \
         /opt/inc115/proxy.txt /opt/inc115/play115_token.txt; do
  [ -e "$f" ] && sudo chmod 600 "$f"
done
# 6) play115 按来源恢复，只装包里实际有的：
#    a) mediahost 来源的已在第 3 步落回原位，这里只收紧
#       cookie/env 权限与属主（文件不存在就跳过）：
[ -e /opt/play115-cookie.json ] && sudo chown play115:play115 /opt/play115-cookie.json && sudo chmod 600 /opt/play115-cookie.json
[ -e /etc/play115.env ] && sudo chmod 600 /etc/play115.env
#    b) backup-host/ 来源的是备份机上的 play115（旧包为 pve/）：在备份机/play115 机上
#       解外层包后按存在与否逐个装（不要在 Jellyfin 机上
#       无条件装，那会把 play115 装错机器）：
#       [ -e "$RESTORE/backup-host/play115-proxy.py" ] && sudo install -m 644 "$RESTORE/backup-host/play115-proxy.py" /opt/play115-proxy.py
#       [ -e "$RESTORE/backup-host/play115-cookie.json" ] && sudo install -m 600 -o play115 -g play115 "$RESTORE/backup-host/play115-cookie.json" /opt/play115-cookie.json
#       [ -e "$RESTORE/backup-host/play115-proxy.service" ] && sudo install -m 644 "$RESTORE/backup-host/play115-proxy.service" /etc/systemd/system/play115-proxy.service
#       [ -e "$RESTORE/backup-host/play115.env" ] && sudo install -m 600 "$RESTORE/backup-host/play115.env" /etc/play115.env
#       [ -d "$RESTORE/backup-host/play115-vendor" ] && sudo mkdir -p /opt/play115-vendor && sudo cp -a "$RESTORE/backup-host/play115-vendor/." /opt/play115-vendor/
#       装完在那台机 daemon-reload 并重启 play115-proxy，
#       看日志确认 token 状态（enabled / WARNING）符合预期。
# 7) 起服务并验收（play115 unit 不在这台机就不起它）
cd /opt/jellyfin && sudo docker compose up -d
sudo systemctl daemon-reload
sudo systemctl start inc115.timer
[ -e /etc/systemd/system/play115-proxy.service ] && sudo systemctl start play115-proxy
sudo python3 /opt/inc115/validate115.py
#    validate 默认把报告写到 /opt/inc115/validate-report.json
#    （--out '' 可不写，见「验收与清单工具」）。
# 8) 验收无误后清理恢复临时目录（内含 cookie/key/token 副本）
rm -rf "$RESTORE"
trap - EXIT
```

注：你改过备份脚本就以包内 MANIFEST 和 `tar tzf` 预览为准，
不要套用上面与你的包结构不符的路径。备份包里含 cookie、
TMDB Key 和 play115 token，存放目录权限 700，不要外传、
不要公开分享。

## 发布/分享前自检清单（fork 或转发本仓库时）

- [ ] `grep -rn REPLACE_WITH_YOUR_CID .` 只剩文档说明、无真实 cid
- [ ] `git status` 干净，cookie.json / tmdb_key.txt / proxy.txt /
      play115_token.txt / play115.env / state.json / 备份包不在
      仓库里（.gitignore 覆盖了其中一部分，token 文件尤其要
      目检——它们本应只在 /opt、/etc，不要放进仓库目录）；
      再查已跟踪文件和全部历史（删掉当前文件不等于历史里没有）：
      `git ls-files` 目检清单，
      `git log --all --oneline -- cookie.json tmdb_key.txt proxy.txt play115_token.txt play115.env state.json '*.tar.gz'`
      应无输出；历史里真提交过凭据，光删文件不够，要清理历史
      并把泄露的 cookie/Key/token 作废重换
- [ ] 全文搜一遍自己的内网 IP、邮箱、账号名，示例 IP 已标注；
      搜 `token=` 确认没有真实 token 混进文档/STRM 样例
- [ ] 凭据文件权限 600（含 token 文件）、备份目录 700
- [ ] 路由器无 8096/12366 端口转发、UPnP 已关
- [ ] NOTICE.md 出处与许可证与你实际用的版本一致

## 文件清单

| 文件 | 作用 |
|---|---|
| `inc115.py` | 增量刮削主程序（未刮收件箱+分类+回传） |
| `play115-proxy.py` | 播放直链解析与 Range 转发服务（MIT；p115rsacipher 为运行时依赖、本仓库不含其代码，见 NOTICE） |
| `inventory115.py` | 全库清单与 STRM 对账（对 115/媒体只读） |
| `validate115.py` | 验收器（对 115/媒体只读） |
| `backup-jellyfin.sh` | 每周第三份备份示例 |
| `systemd/` | inc115 定时器与 play115 服务单元 |
| `examples/` | cookie/key/proxy 配置格式示例 |

## 出处与许可证

本仓库全部代码以 MIT 发布，见 [LICENSE](LICENSE)，且不包含
任何第三方源代码。py115 与 p115rsacipher 是运行时依赖、由
使用者自行安装（p115rsacipher 上游许可标注不一致，见
NOTICE.md 该条目，安装前自行确认）。第三方出处与各自许可证（TgtoDrive、
FastSTRM、Jellyfin、py115、p115rsacipher、TMDB、115）
见 [NOTICE.md](NOTICE.md)。

This product uses the TMDB API but is not endorsed or certified by TMDB.
（把这条声明和官方 TMDB logo 放进 Jellyfin 界面的可执行
步骤见第 4 步「TMDB 署名」一小节，归属要求全文见
NOTICE.md；如为本项目做带界面的衍生版本分发，须在那个
应用自己的 About/Credits 处放置官方 logo（链接
https://www.themoviedb.org ）与上述非背书声明。）
