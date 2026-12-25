# music-bridge：Music 音源快速搜索容器

把 Music 项目 `uui_app/src/music_source.cpp` 的酷我/咪咕在线搜索与直链算法，以独立 Docker 容器形式接入 fnmusic 代理的 musicdl 契约。

## 为什么需要

- fnmusic 内置 musicdl 在搜索阶段逐条确认/第三方兜底，实测「周杰伦」9.48s（咪咕）、33.57s（酷我）。
- Music 项目搜索只发一次裸请求、直链按需解析，实测 0.70-1.11s 返回 20 条。
- 本容器忠实移植该算法，实测搜索 0.06-0.17s 返回 20 条，封面与 FLAC 直链可用。

## 部署

由仓库根目录的 `docker-compose.yml` 与 `fnmusic-sources` 统一管理，不再单独启动
`music-bridge` 目录下的 Compose 项目。在 NAS 仓库目录执行：

```bash
cd /vol1/@appcenter/fnmusic-ext/repo
sudo docker compose up -d --build
```

`install.sh` / `extend.sh` 会按仓库内的源码变化自动重建两个镜像；只需在 `.env` 配置：

```env
FNMUSIC_MUSICDL_URL=http://127.0.0.1:8769
```

改配置后重启代理：`systemctl restart fnmusic-ext`。

容器只绑定 `127.0.0.1:8769`，与 `fnmusic-sources` 共用 Compose 项目网络，
`restart: unless-stopped`，缓存仍落在 `music-bridge/cache/`。

## 接口契约

与 musicdl 兼容：`/healthz`、`/sources`、`/search?keyword=&limit=`、`/info?id=`、`/stream?id=&proxy=true`（支持 Range 206）。

回退：把 `FNMUSIC_MUSICDL_URL` 改回 `http://127.0.0.1:8768` 并 `systemctl restart fnmusic-ext`，无需删除本容器。

## 已知限制

- 酷我直链三源并发探测（haitangw / lxmusicapi / nxinxz），拒绝 `/lx/resource/` 试听片段。
- 酷我三源只剩试听片段或全部失败时，`/stream` 播放取链按「标题 + 歌手」匹配 QQ 音乐同曲，依次尝试 320k mp3 → 128k mp3 → m4a，返回 QQ 免费可播的全曲直链；只做播放回退，不改变搜索/榜单来源。

## 常驻预热与缓存

- 容器启动后自动扫描代理的在线收藏、播放历史和 QQ 歌单缓存，按曲目 ID 预热直链与歌词（2 并发，最多 60 首），之后每 10 分钟巡检补热。
- 搜索结果新增曲目仍按「最新优先」后台预热前 6 首；榜单/收藏里的任意酷我曲目即使没有搜索缓存，也能按 `kuwo:<rid>` 直接解析直链与歌词。
- 直链、歌词与曲目缓存落盘到 `./cache/bridge_cache.json`，容器重启不丢；空歌词只做 60 秒短负缓存，避免源站一次限流锁死一小时。
- `/stream` 代理拉取 CDN 失败时自动排除失败源换源重试，减少客户端首次点播即跳歌。
