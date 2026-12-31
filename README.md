# 飞牛 IPTV 代理

将运营商 RTSP / HTTP(S) / RTP / UDP 直播源实时转码为标准 HLS 流，让飞牛影视内外网均可流畅播放 IPTV 频道。

## 工作流程

```mermaid
flowchart LR
    A[飞牛请求] --> B{路径与频道有效?}
    B -->|否| C[404]
    B -->|是| D{ffmpeg 运行中?}
    D -->|否| E[按协议/硬解/直通启动]
    D -->|是| F[等待或直出切片]
    E --> F
    F --> G{切片就绪?}
    G -->|是| H[零拷贝流式返回 HLS]
    G -->|否| I[VAAPI自动降级 或 502/504冷却]
    J[空闲超时] -.-> K[停进程并清理切片]
    L[编辑 M3U] -.-> M[目录热加载 + 清理失效流]
```

## 特性

- **均衡防抖、假死自愈与断流无缝续播** — `-tune zerolatency` + 基于 `prev_forced_t` 的 1 秒首片 / 3 秒常规切片防抖缓冲 + `-fflags +discardcorrupt` / `-thread_queue_size 512` 坏包容错；VAAPI 拆离均值目标码率与峰值上限避免码率虚高；内置假死看门狗（超时无新切片自动无缝重启）+ 重启旧切片 20 秒延迟清理防 404 + 单调 `MEDIA-SEQUENCE` & `#EXT-X-DISCONTINUITY` 衔接；HTTP 源启用断网与 `429/5xx` 自动重连，`copy` 直通模式兼容长 GOP 不超时
- **Intel VAAPI 全链路硬解+硬编与 4K 自动降分辨率** — `x86_64` 镜像内置 `intel-media-driver` / `libva-intel-driver`，挂载 `/dev/dri` 即自动启用 VAAPI 硬件解码 + `deinterlace_vaapi` + `scale_vaapi`（4K/10-bit 源默认自动降为 8-bit 1080p NV12）+ `h264_vaapi` 硬编；遇异常源按频道自动三层降级（去硬件反交错 → CPU 解码+GPU 硬编 → `libx264` 软编）
- **智能编码直通（`auto` / `copy`）** — 支持按频道自动探测（带并发去重与结果缓存），已是 8-bit 逐行 H.264（且不超过分辨率上限）/ 立体声 AAC 的源直接 `-c copy` 近零 CPU 转发
- **频道自动增强与本地 EPG 代理** — 不修改原 M3U 文件，动态智能分组（4K/央视/卫视/地方/少儿教育/影视特色/轮播）、自动补全缺失台标；内置 `/epg.xml` 本地定时缓存代理（支持 `.xml`/`.xml.gz` 与 gzip 压缩响应），同步优化 `tvg-name` 提升节目单匹配率并消除 HTTPS 混合内容问题
- **轻量 Web 运维面板与清晰日志** — 浏览器打开 `http://NAS_IP:18888/` 即可查看实时播放频道、一键停止转码流、搜索/按分组筛选频道、低并发批量/单频道测活（显示编码/分辨率/延迟/失败原因）及实时日志（自动脱敏密钥参数）；全部日志显示完整日期时间与中文频道名
- **零拷贝 I/O 与高效缓存** — `.ts` 切片通过 WSGI `file_wrapper` 64KB 分块流式直传，带会话代数前缀避免重启串片并启用安全缓存；`/iptv.m3u` 内置渲染缓存；Linux 下 Waitress 启用 `poll()` 事件循环
- **多协议与可靠热加载** — 支持 `rtsp/rtsps/http/https/rtp/udp`；目录挂载兼容原子保存与 UTF-8 BOM；基于 URL 生成稳定频道 ID，增删改频道不串台
- **生产运维友好** — 全环境变量配置、FFmpeg 错误日志透出、`/health` 运行时指标、`HEALTHCHECK` 健康检查、`SIGTERM` 秒级优雅停止，支持 `linux/amd64` 与 `linux/arm64`

## 背景

国内运营商 IPTV 直播源通常是 **RTSP 协议 + MPEG-2 / 1080i / 10-bit 编码**，而飞牛影视（及常见 Web/移动端播放器）需要 **HTTP/HLS 协议 + 8-bit H.264/AAC 编码**。

本代理在收到飞牛的播放请求时自动按需启动 ffmpeg，将直播源转码（或直通）为标准 HLS 切片并通过 HTTP 输出，配合反向代理即可实现内外网统一播放。

## 前提条件

- 一台支持 Docker 的 NAS 或服务器（`amd64` / `arm64`）
- 已安装飞牛影视
- 有可用的运营商 IPTV 直播源

## 第一步：准备频道文件

在 NAS 上创建目录结构（推荐挂载目录，避免单文件挂载导致编辑器保存后热加载失效或未建文件时启动失败）：

```text
iptv-proxy/
├── docker-compose.yml
└── config/
    └── iptv_channels.m3u
```

在 `config/iptv_channels.m3u` 中写入你的 IPTV 直播源（UTF-8 编码，兼容带 BOM、空行及 `#EXTVLCOPT` 等指令）：

```m3u
#EXTM3U x-tvg-url="http://epg.51zmt.top:8000/e.xml"
#EXTINF:-1 tvg-id="1" tvg-name="CCTV-1高清" tvg-logo="http://epg.51zmt.top:8000/tb1/CCTV/CCTV1.png" group-title="央视频道",CCTV-1高清
rtsp://123.147.xxx.xxx/xxxxxx
#EXTINF:-1 tvg-id="2" tvg-name="CCTV-2高清" tvg-logo="http://epg.51zmt.top:8000/tb1/CCTV/CCTV2.png" group-title="央视频道",CCTV-2高清
rtsp://123.147.xxx.xxx/xxxxxx
```

- `tvg-id`、`tvg-name`、`group-title` 控制飞牛中的节目单匹配、显示名称和分组
- `tvg-logo` 指定台标（可选）
- 支持 `rtsp://`、`rtsps://`、`http://`、`https://`、`rtp://`、`udp://`
- 代理会按频道 URL 自动生成稳定 ID（`ch_xxxxxxxx`），增删或重排频道不会导致其他频道串台

> 兼容旧版单文件挂载 `./iptv_channels.m3u:/app/iptv_channels.m3u:ro`，但强烈建议升级为 `./config:/config:ro` 目录挂载。

## 第二步：部署

镜像同步推送到以下两个仓库（均支持 `linux/amd64` 和 `linux/arm64`，任选其一即可）：

- **GitHub Container Registry**：`ghcr.io/chanhuan1/fntv-iptv-proxy:latest`
- **Docker Hub**：`chanhuan01/fntv-iptv-proxy:latest`

`docker-compose.yml`：

```yaml
services:
  fntv-iptv-proxy:
    image: ghcr.io/chanhuan1/fntv-iptv-proxy:latest
    container_name: fntv-iptv-proxy
    restart: unless-stopped
    init: true
    stop_grace_period: 10s
    network_mode: host
    # 如需开启 Intel 核显 VAAPI 硬编（x86_64 NAS），取消下方注释：
    # 先在宿主机执行 `stat -c '%g' /dev/dri/renderD128` 获取 render 组 GID 并替换 109
    # devices:
    #   - /dev/dri:/dev/dri
    # group_add:
    #   - "44"
    #   - "109"
    environment:
      - TZ=Asia/Shanghai
      - M3U_PATH=/config/iptv_channels.m3u
      # 混合源（同时含 H.264 和 MPEG-2）可取消注释开启自动直通：
      # - FFMPEG_VIDEO_MODE=auto
      # - FFMPEG_AUDIO_MODE=auto
    volumes:
      # 可写挂载用于持久化 Web 面板设置（/config/settings.json）；保留 :ro 也可正常运行（仅内存生效）
      - ./config:/config
    tmpfs:
      - /tmp/hls:size=256m,mode=1777
```

启动容器：

```bash
docker compose up -d
```

## 第三步：导入飞牛影视

**方式一：URL 导入（推荐）**

在飞牛影视中：添加直播源 → URL 导入，填入：

```text
http://NAS_IP:18888/iptv.m3u
```

修改 `config/iptv_channels.m3u` 后，在飞牛里点击刷新即可生效。

**方式二：文件导入**

先通过浏览器访问 `http://NAS_IP:18888/iptv.m3u` 下载**代理生成的 M3U 文件**，再上传到飞牛影视。

> 注意：不要直接上传原始的 `config/iptv_channels.m3u` 到飞牛影视（其中是 `rtsp://` 源地址，飞牛无法直接播放）。

## 管理频道

直接编辑 `config/iptv_channels.m3u`：

- **删除频道**：删掉对应的 `#EXTINF` 行和 URL 行（代理会自动停掉对应转码进程）
- **添加频道**：新增 `#EXTINF` 行和直播源 URL
- **改名 / 改分组 / 改台标**：直接修改 `#EXTINF` 属性

代理自动检测文件变更并热加载，无需重启容器。

## Web 运维面板与日志监控

直接访问 `http://NAS_IP:18888/` 即可打开内置运维看板（纯本地零外部 CDN 依赖）：

- **后台密码登录与防爆破锁定（可选）**：设置 `ADMIN_PASSWORD` 后自动保护 `/` 面板与 `/api/*` 管理接口，每连续 3 次密码错误锁定 10 分钟（再次连续错 3 次递增延长 10 分钟，登录成功清零）；不影响飞牛影视的 `/iptv.m3u`、`/epg.xml`、HLS 播放与 Docker `/health` 检查
- **播放防抖预设切换（自动持久化）**：提供「均衡防抖 / 弱网省流 / 内网极速」三档极简预设一键切换，点击后自动持久化到 `/config/settings.json` 并无缝平滑重启当前活跃流；若容器以 `:ro` 只读挂载则自动降级内存生效并提示
- **系统与实时活跃流监控**：顶部实时展示系统 CPU、进程/容器内存、HLS tmpfs 缓存与总出站带宽；每路流展示中文频道名、帧率（fps）、转码速度（speed）、实际输出码率（Mbps）、单路 CPU/内存占用、假死自愈次数、当前观看客户端 IP 及一键手动停止
- **最近观看记录**：内存中自动记录近期播放过的频道、客户端 IP、编码/码率、观看时长与流量，支持一键清空
- **频道列表与测活**：按分组/名称检索频道、复制单频道播放链接、一键切换「合并同名线路」、手动触发低并发测活（`ffprobe` 检测可用性、分辨率、音视频编码与延迟）
- **实时日志**：免 SSH 直接查看最近应用与 FFmpeg 日志（带 `YYYY-MM-DD HH:MM:SS` 日期时间，自动脱敏 URL 中的鉴权参数）
- **本地 EPG 代理**：`http://NAS_IP:18888/epg.xml` 缓存上游节目单并支持面板一键刷新；通过 HTTPS 反代访问且未转发协议头时自动弹出配置提醒

命令行查看容器日志：

```bash
docker logs -f fntv-iptv-proxy
```

健康检查与实时性能状态：`GET http://NAS_IP:18888/health`

```json
{
  "status": "ok",
  "active_streams": 1,
  "max_concurrent": 3,
  "channels": 189,
  "hwaccel": "vaapi_full",
  "max_height": 1080,
  "epg": {
    "enabled": true,
    "cached": true,
    "channels_indexed": 950,
    "size_kb": 1420.5
  },
  "streams": {
    "ch_a1b2c3d4": {
      "name": "CCTV-1高清",
      "group": "央视频道",
      "video": "vaapi_full",
      "audio": "aac",
      "ready": true,
      "uptime_s": 42.3,
      "idle_s": 0.4
    }
  }
}
```

## 环境变量配置

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `M3U_PATH` | 自动检测 | M3U 路径；未设置时依次查找 `/config/iptv_channels.m3u`、`iptv_channels.m3u` |
| `SETTINGS_PATH` | M3U 同目录 `settings.json` | Web 面板运行时设置持久化路径（目录只读时自动降级内存生效） |
| `ADMIN_PASSWORD` | 空（不开启） | Web 运维面板与 `/api/*` 管理密码；设置后需登录访问（不影响 `/iptv.m3u`、`/epg.xml`、HLS 播放与 `/health`） |
| `ADMIN_SESSION_TTL` | `604800` | 后台登录会话有效期（秒，默认 7 天，最小 `300`） |
| `ADMIN_MAX_ATTEMPTS` | `3` | 触发锁定的连续密码错误次数（`1`–`20`） |
| `ADMIN_LOCKOUT_SECONDS` | `600` | 每轮连续错误触发的锁定时长（秒，默认 10 分钟；连续多轮递增延长 10 分钟，登录成功清零） |
| `PLAYBACK_PROFILE` | `balanced`（自定义参数时为 `env`） | 播放防抖预设：`balanced`（均衡防抖）/ `stable_wan`（弱网省流）/ `fast_lan`（内网极速）/ `env` |
| `PORT` | `18888` | 监听端口 |
| `IDLE_TIMEOUT` | `30` | 频道空闲超时时间（秒，最小 `5`） |
| `MAX_CONCURRENT` | `3` | 最大同时转码频道数（最小 `1`） |
| `WAITRESS_THREADS` | `32` | HTTP 工作线程数（最小 `4`） |
| `WAIT_PLAYLIST_TIMEOUT` | `12` | 首个 HLS 切片等待超时（秒） |
| `DEAD_SOURCE_COOLDOWN` | `5` | 死源失败冷却时间（秒，`0` 为关闭） |
| `STALL_TIMEOUT` | `12` | 假死看门狗阈值（秒）：已就绪流超过该时长无新切片产出即自动无缝重启（`0` 关闭，最小 `4`） |
| `SEGMENT_RETENTION_SECONDS` | `20` | 无缝重启/自愈后旧代 `.ts` 切片保留宽限期（秒，`0`–`120`），避免切换瞬间 404 |
| `EPG_URL` | 透传或 `http://epg.51zmt.top:8000/e.xml` | 强制指定上游 EPG 地址；设为空字符串 `""` 可关闭 EPG |
| `EPG_PROXY` | `true` | 开启本地 `/epg.xml` 缓存代理（支持 `.xml`/`.xml.gz` 并优化 `tvg-name` 匹配） |
| `EPG_OPTIMIZE_TVG_NAME` | `true` | 按 EPG 规范化 `tvg-name` 以提升节目单匹配（飞牛会将同 `tvg-name` 的高清/标清合并为多线路；设为 `false` 保持各自独立频道） |
| `EPG_CACHE_TTL` | `21600` | 本地 EPG 缓存刷新间隔（秒，默认 6 小时，最小 `300`） |
| `AUTO_GROUP` | `true` | 对缺失或通用分组（如 `IPTV`）自动按 4K/央视/卫视/地方/少儿教育/影视特色/轮播 分类 |
| `AUTO_LOGO` | `true` | 自动补全缺失的 `tvg-logo`（优先取 EPG `<icon>`，否则使用 `LOGO_URL_TEMPLATE`） |
| `LOGO_URL_TEMPLATE` | `https://gcore.jsdelivr.net/gh/fanmingming/live@main/tv/{name}.png` | 自动台标 URL 模板（含 `{name}` 占位符，留空关闭模板回退） |
| `PUBLIC_BASE_URL` | 自动识别 | 固定 `/iptv.m3u` 中的访问域名/地址（如 `https://tv.example.com`） |
| `FFMPEG_HWACCEL` | `auto` | 硬件加速：`auto`（检测到 `/dev/dri` 自动启用 VAAPI，失败自动降级）/ `vaapi` / `none` |
| `FFMPEG_HWDECODE` | `auto` | 硬件解码：`auto`（VAAPI 启用时全链路硬解+硬编，异常源自动回退 CPU 解码）/ `vaapi` / `none` |
| `FFMPEG_VAAPI_DEVICE` | `/dev/dri/renderD128` | VAAPI 渲染节点路径 |
| `FFMPEG_MAX_HEIGHT` | `1080` | 最大输出高度（4K/2160p 自动降为 1080p，≤1080p 不放大；设 `0` 保持原分辨率；设置 `FFMPEG_SCALE` 时以之为准） |
| `FFMPEG_VIDEO_MODE` | `transcode` | 视频模式：`transcode`（转码）/ `copy`（全直通）/ `auto`（探测后对 8-bit 逐行 H.264 自动直通） |
| `FFMPEG_AUDIO_MODE` | `transcode` | 音频模式：`transcode`（转码立体声 AAC）/ `copy`（直通）/ `auto`（立体声 AAC 自动直通） |
| `FFMPEG_COPY_VIDEO` | `false` | 兼容旧参数，设为 `true` 等效 `FFMPEG_VIDEO_MODE=copy` |
| `FFMPEG_PRESET` | `superfast` | x264 预设（`ultrafast`/`superfast`/`veryfast`） |
| `FFMPEG_LOW_LATENCY` | `true` | 开启 `-tune zerolatency`，减少起播缓冲并降低内存占用 |
| `FFMPEG_CRF` | `20` | 画质参数（`0`–`51`，越小越清晰、CPU 占用越高） |
| `FFMPEG_MAXRATE` | `6000k` | 视频峰值码率上限（外网带宽较小可调低如 `3000k`，留空不限） |
| `FFMPEG_VAAPI_BITRATE` | 自动（`FFMPEG_MAXRATE` 的 60%，默认 `3600k`） | VAAPI VBR 平均目标码率，避免均值常驻峰值导致外网突发卡顿 |
| `FFMPEG_BUFSIZE` | `12000k` | VBV 缓冲区大小（建议设为 `FFMPEG_MAXRATE` 的 2 倍） |
| `FFMPEG_THREADS` | `2` | 每路软编线程数（`0` 为自动） |
| `FFMPEG_GOP` | `50` | 最大关键帧间隔帧数 |
| `FFMPEG_DEINTERLACE` | `true` | 智能反交错（仅对隔行源生效，1080p 源自动跳过） |
| `FFMPEG_SCALE` | 空（沿用 `FFMPEG_MAX_HEIGHT`） | 强制指定缩放分辨率（如 `1280:-2` 降到 720p 节省 CPU 与外网带宽） |
| `FFMPEG_AUDIO_BITRATE` | `128k` | AAC 立体声音频码率 |
| `FFMPEG_TIMEOUT` | `5` | 拉流连接/读写超时（秒） |
| `HLS_TIME` | `3` | 常规 HLS 切片时长（秒，默认 `3s` 平衡换台速度与抗抖缓冲） |
| `HLS_INIT_TIME` | `1` | 首个 HLS 切片时长（秒，越小换台越快） |
| `HLS_READY_SEGMENTS` | `2` | 首次起播前等待就绪的最少切片数（`1`–`5`，默认 `2` 保证飞牛等播放器首播不因单切片失败） |
| `HLS_LIST_SIZE` | `10` | 播放列表保留切片数量 |
| `PROBE_CONCURRENCY` | `2` | Web 面板批量测活的最大并发 `ffprobe` 数量（`1`–`8`） |
| `LOG_BUFFER_SIZE` | `300` | Web 面板保留的内存日志条数（`50`–`5000`） |
| `TZ` | `Asia/Shanghai` | 容器日志时区 |
| `LOG_LEVEL` | `INFO` | 日志级别（`DEBUG`/`INFO`/`WARNING`/`ERROR`） |

## 故障排查

**导入 M3U 提示格式不正确**
确认导入的是代理地址 `http://NAS_IP:18888/iptv.m3u`（或从该地址下载的文件），不要直接上传含 `rtsp://` 的原始文件。

**频道列表正常但播放失败（502 / 504）**
执行 `docker logs fntv-iptv-proxy` 查看 `[ffmpeg:...]` 错误日志，常见原因包括源地址失效、网络不通或运营商鉴权过期。

**播放卡顿 / CPU 占用高 / 外网缓冲**
- **首选**：Intel NAS 取消注释挂载 `/dev/dri` 开启 VAAPI 硬编，并在 `/health` 确认 `"hwaccel": "vaapi"`
- **混合 H.264 源**：开启 `FFMPEG_VIDEO_MODE=auto` 和 `FFMPEG_AUDIO_MODE=auto`，已是 H.264/AAC 的频道几乎零 CPU 占用
- **纯软编降载**：调低 `MAX_CONCURRENT`、提高 `FFMPEG_CRF`（如 `24`）、设为 `FFMPEG_PRESET=ultrafast` 或设置 `FFMPEG_SCALE=1280:-2`
- **外网带宽受限**：调低 `FFMPEG_MAXRATE`（如 `3000k`）和 `FFMPEG_BUFSIZE`（如 `6000k`）

**热加载不生效**
确保使用 `./config:/config:ro` 目录挂载，而非单文件挂载（编辑器原子保存会更换宿主机文件 inode）。
