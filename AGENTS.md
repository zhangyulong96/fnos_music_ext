# fnmusic 项目规则

## 硬性性能约束（用户 2026-12-26 定）

**每次修改本项目——不管新增功能、优化、还是修 bug——都必须把音乐界面数据加载响应时间控制在毫秒级。**

可断言判据（NAS 进程内 ASGI 基准，见下方验证方法）：
- 所有界面读取接口（`/music/api/v1/playlist/list`、`/music/api/v1/playlist/detail`、`/music/api/v1/track/playlist-detail/list`、`/music/api/v1/track/list`、`/music/api/v1/play-history/list` 等）响应 **< 100 ms**；热路径（缓存命中）**< 20 ms**。
- 任何请求路径 **禁止同步等待**：外部网络（QQ 榜单、音源 CDN、官方上游慢接口）、磁盘全量扫描/SQLite 全表查询、缓存重建、整榜匹配、直链/歌词预热、封面代拉等，全部走后台线程或 `asyncio.create_task`，请求只读内存快照或缓存，先出数据再后台热缓存。
- 新增或修改任何接口时，先评估它在请求路径上引入的最大耗时；若无法保证毫秒级，必须拆成「立即返回可用数据 + 后台补齐」两段，不得让界面转圈等待。
- 代码改动后必须实测各接口耗时并回归测试；超过上述阈值不得提交/合并。

### 验证方法（NAS Linux）

在 NAS 上用 `/tmp/fnmusic-pytest-20261225/venv/bin/python` 跑：
- 回归：`PYTHONPATH=/vol1/@appcenter/fnmusic-ext-fork/repo <venv>/bin/python -m pytest /tmp/_dsh_fnmusic_tests/ -q --tb=short`
- 耗时基准：进程内 `TestClient` + mock `app.state.upstream_client`（`/music/api/v1/user/me` 返回 `{"code":0,"data":{"guid":...}}`，其余返回空列表），连续三轮打印各接口 ms；实测耗时需写入提交/回复证据。

### 历史教训（2026-12-26）

榜单打开耗时 15 秒 → 2 秒仍不达标。根因是 `fncharts._qq_hot` 同步网络请求、`_schedule_local_prewarm` 创建任务时同步调用 `localmatch.resolve_many` 全表扫 SQLite、`_probe_upstream_auth` 每请求重查上游、`disguise_client_json` 每次递归写盘映射、`ensure_registry_warm` 首个请求同步扫全缓存目录。改造后均为内存快照 / 后台预热 / 线程化，禁止再次引入同类同步阻塞。
