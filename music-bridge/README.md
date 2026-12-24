# music-bridge：Music 音源快速搜索容器

把 Music 项目 `uui_app/src/music_source.cpp` 的酷我/咪咕在线搜索与直链算法，以独立 Docker 容器形式接入 fnmusic 代理的 musicdl 契约。

## 为什么需要

- fnmusic 内置 musicdl 在搜索阶段逐条确认/第三方兜底，实测「周杰伦」9.48s（咪咕）、33.57s（酷我）。
- Music 项目搜索只发一次裸请求、直链按需解析，实测 0.70-1.11s 返回 20 条。
- 本容器忠实移植该算法，实测搜索 0.06-0.17s 返回 20 条，封面与 FLAC 直链可用。

## 部署

在飞牛 NAS 上：

```bash
cd /vol1/@appcenter/fnmusic-ext/music-bridge
docker compose up -d --build
```

然后在 `/vol1/@appcenter/fnmusic-ext/repo/.env` 加/改：

```env
FNMUSIC_MUSICDL_URL=http://127.0.0.1:8769
```

重启代理：`systemctl restart fnmusic-ext`。

容器只绑定 `127.0.0.1:8769`，加入 `repo_default` 网络，`restart: unless-stopped`。

## 接口契约

与 musicdl 兼容：`/healthz`、`/sources`、`/search?keyword=&limit=`、`/info?id=`、`/stream?id=&proxy=true`（支持 Range 206）。

回退：把 `FNMUSIC_MUSICDL_URL` 改回 `http://127.0.0.1:8768` 并 `systemctl restart fnmusic-ext`，无需删除本容器。

## 已知限制

- 酷我歌词接口 `newh5/singles/songinfoandlrc` 当前返回 status 301，`/info` 的 `lyric` 为空，不影响播放。
- 酷我直链三源并发探测（haitangw / lxmusicapi / nxinxz），拒绝 `/lx/resource/` 试听片段。
