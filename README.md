# 飞牛 IPTV 管理与转码代理

集**多源 IPTV 管理后台**与**高性能 HLS 转码 / 转发代理**于一体的轻量 NAS 应用。支持通过 Web 界面上传本地 M3U/TXT 文件、订阅远程直播源定时同步、手动维护频道、分组排序与关键词过滤、在线内置试播预览、多设备子订阅分发，并将运营商 RTSP / RTP / UDP / HTTP(S) 源流畅输出给飞牛影视及各类 IPTV 播放器。

## 核心架构

```mermaid
flowchart LR
    S1[远程订阅 URL 定时拉取] --> AGG[多源聚合与去重引擎]
    S2[Web 上传 M3U / TXT] --> AGG
    S3[手动录入频道] --> AGG
    S4[本地挂载 M3U 热加载] --> AGG
    AGG --> RULE[覆写 / 分组排序 / 黑名单 / 测活筛选]
    RULE --> SUB[/iptv.m3u · /iptv.txt · /sub/*.m3u]
    SUB --> P1[FFmpeg HLS 硬解硬编 / 智能直通]
    SUB --> P2[HTTP 轻量转发 无 FFmpeg]
    SUB --> P3[直连原始地址]
```

## 核心特性

- **多源聚合管理（M3U / M3U8 / TXT 全兼容）** — 支持 Web 直接上传 `.m3u/.m3u8/.txt`（兼容 `#genre#` 与 `#` 多源线路语法）、添加远程订阅 URL（按源配置 6h/12h/24h 定时同步与自定义 `User-Agent`/`Referer`）、手动单条/批量粘贴频道；同时无缝兼容宿主机挂载的本地 `iptv_channels.m3u` 热加载，支持调整源优先级、独立启停与精确 URL 去重
- **三种播放转发模式（按源默认 + 单频道覆写）** — 支持 **FFmpeg HLS 代理**（运营商 RTSP/MPEG-2/1080i/内网源内外网通吃）、**HTTP 轻量转发**（不启 FFmpeg 直接代理 HTTP/HLS，带 HMAC 签名防开放代理滥用）、**直连原始地址**（公网 HLS 源直连不占 NAS 并发与上行带宽）
- **精细频道与分组管理** — 单频道编辑显示名、分组、台标、`tvg-name`、转发模式、置顶与自定义排序（源刷新时保留覆写）；支持新建/重命名/合并分组、自定义分组输出顺序、整组启停、批量改分组/显隐、一键隐藏失效频道，以及关键词/正则黑名单自动过滤（如自动屏蔽“购物/测试”）
- **Web 端内置试播预览（零外网 CDN）** — 本地内置 `hls.min.js` 与原生 HLS 适配，频道列表点击「试播」直接在浏览器验收画面与声音
- **主订阅 + 多设备自定义子订阅 + 防盗链 Token** — 保留 `/iptv.m3u`（及 `/iptv.txt`、`/epg.xml`）100% 兼容既有飞牛影视配置；可按场景创建 `/sub/<标识>.m3u` / `.txt` 子订阅（分别勾选源、分组、仅健康频道、转发覆写）；可选开启订阅/播放防盗链 Token（自动拼入订阅及 HLS 切片链接）
- **全参数 Web 化 + 3 步引导 + SQLite 持久化与备份** — 除端口与 `/dev/dri` 硬件挂载外，几乎全部参数均可直接在 Web 面板调整并持久化至单文件 SQLite（`/config/iptv.db`，零新增 Python 依赖）；提供首次启动 3 步配置引导与一键 JSON 导出/恢复备份；只读挂载 `:ro` 自动优雅降级内存运行
- **智能定时测活与自动容灾** — 支持低并发手动/定时 `ffprobe` 测活、按可用性与延迟智能排序同名多线路，以及「连续失败 N 次自动隐藏、测通自动恢复」
- **稳定转码与硬件加速** — 完整保留 Intel VAAPI 全链路硬解+硬编、三层自动降级、4K 自动降分辨率、智能编码直通（`auto`/`copy`）、假死看门狗无缝自愈、旧切片宽限保留、`MEDIA-SEQUENCE` 连续衔接、本地 `/epg.xml` 缓存代理与 3 次错误渐进锁定登录保护

## 快速部署

镜像同步推送到以下两个仓库（均支持 `linux/amd64` 和 `linux/arm64`）：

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
    # devices:
    #   - /dev/dri:/dev/dri
    # group_add:
    #   - "44"
    #   - "109"
    environment:
      - TZ=Asia/Shanghai
    volumes:
      # 持久化 SQLite 数据库（/config/iptv.db）、播放源与 Web 设置
      # 若目录内已有 iptv_channels.m3u，将自动挂为内置本地文件源热加载
      - ./config:/config
    tmpfs:
      - /tmp/hls:size=256m,mode=1777
```

启动容器：

```bash
docker compose up -d
```

打开浏览器访问 `http://NAS_IP:18888/`，跟随 **3 步首次启动引导** 即可完成：
1. 设置管理密码（纯内网可跳过）
2. 添加首个播放源（填写远程订阅 URL 或上传本地 M3U/TXT 文件）
3. 选择播放防抖预设与 EPG 地址

## 导入飞牛影视 / 其他播放器

- **主 M3U 订阅**：`http://NAS_IP:18888/iptv.m3u`（支持 `?group=分组名`、`?source=源ID`、`?download=1`）
- **主 TXT 订阅**：`http://NAS_IP:18888/iptv.txt`
- **自定义子订阅**：`http://NAS_IP:18888/sub/<标识>.m3u` 或 `.txt`（在 Web「订阅分发」中创建并一键复制）
- **本地 EPG 节目单**：`http://NAS_IP:18888/epg.xml`

> 若在「系统设置」中开启了**订阅与播放防盗链 Token**，请在 Web「订阅分发」页直接一键复制已自动拼接 `?token=...` 的完整链接。

## Web 管理后台功能一览

- **概览与监控**：系统 CPU/内存/HLS 缓存与总出站带宽、一键切换播放防抖预设（均衡防抖 / 弱网省流 / 内网极速）、实时活跃流监控（fps/speed/码率/客户端 IP/一键停止）与持久化观看记录
- **播放源管理**：远程 URL 定时拉取、上传 M3U/TXT 文件、手动源与本地挂载源统一管理、优先级排序、转发模式与自定义请求头设置
- **频道与分组**：搜索/多维筛选、内置播放器试播预览、单频道编辑与置顶、批量启停/改分组/隐藏失效频道、分组排序与合并重命名、关键词/正则黑名单规则
- **订阅分发**：主订阅与自定义子订阅创建、复制与下载导出
- **系统设置**：全参数可视化配置、定时测活与连续失败自动隐藏策略、管理密码修改、防盗链 Token 生成、JSON 配置一键导出/导入备份
- **实时日志**：免 SSH 实时查看脱敏日志，支持级别与关键词过滤

## 环境变量说明（全部可选，作为默认初始值）

绝大多数运行参数现在都可以直接在 Web「系统设置」中修改并持久化到 `/config/iptv.db`；原有环境变量保持 100% 向后兼容：

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `PORT` | `18888` | 监听端口 |
| `DB_PATH` | 配置目录 `iptv.db` | SQLite 管理数据库路径 |
| `M3U_PATH` | 自动检测 `/config/iptv_channels.m3u` | 本地挂载 M3U 路径（存在时作为内置本地文件源热加载） |
| `ADMIN_PASSWORD` | 空 | 固定后台登录密码（留空时可在 Web 自由设置/修改） |
| `STREAM_TOKEN` | 空 | 订阅与播放防盗链 Token（默认关闭，也可在 Web 一键生成） |
| `PLAYBACK_PROFILE` | `balanced` | 播放防抖预设：`balanced` / `stable_wan` / `fast_lan` / `env` |
| `MAX_CONCURRENT` | `3` | 最大同时转码频道数 |
| `IDLE_TIMEOUT` | `30` | 频道空闲超时时间（秒） |
| `FFMPEG_HWACCEL` | `auto` | 硬件加速：`auto` / `vaapi` / `none` |
| `FFMPEG_VIDEO_MODE` | `transcode` | 默认视频模式：`transcode` / `copy` / `auto` |
| `FFMPEG_AUDIO_MODE` | `transcode` | 默认音频模式：`transcode` / `copy` / `auto` |
| `AUTO_PROBE_ENABLED` | `false` | 开启后台定时低并发全量测活 |
| `AUTO_PROBE_INTERVAL_HOURS` | `24` | 定时测活间隔（小时） |
| `AUTO_HIDE_FAIL_THRESHOLD` | `3` | 连续测活失败自动隐藏阈值（`0` 关闭） |
| `HTTP_PROXY_TIMEOUT` | `10` | HTTP 轻量转发上游超时（秒） |
| `EPG_URL` | 透传或 `http://epg.51zmt.top:8000/e.xml` | 上游 EPG 地址 |
| `PUBLIC_BASE_URL` | 自动识别 | 固定对外访问地址（如 `https://tv.example.com`） |

> 其余底层转码调优环境变量（`FFMPEG_MAX_HEIGHT`、`FFMPEG_CRF`、`FFMPEG_MAXRATE`、`FFMPEG_VAAPI_BITRATE`、`HLS_TIME`、`STALL_TIMEOUT`、`ADMIN_MAX_ATTEMPTS` 等）均继续完全支持，并可在 Web「系统设置」中实时微调。

## 本地开发与测试

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
```
