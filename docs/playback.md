# 在线播放（Emby + 本地片源配置）

Shadow MDC 可在网页播放片库内的本地文件，也支持 Emby/Jellyfin 深链和外站或 Apple-CMS VOD m3u8。外部片源列表只存本地或 NAS，不进 Git。

## 行为概要

1. **媒体库优先**：若已配置 Emby/Jellyfin 且 Items 搜索命中，首选打开媒体库条目深链（或 App Scheme）。
2. **外站跳转**：按本地 `playback-sites.local.json` 的 `external_sites[].url_template` 用番号展开 URL，在新标签打开。
3. **VOD m3u8**：对配置的 Apple-CMS `provide/vod` 用 `ac=detail&wd=番号` 搜索；仅保留 **白名单 type_id** 且分类名未命中未成年暗示词的结果；应用内 HLS 页播放（hls.js），**不代传媒体字节**。
4. **有界多源 resolve**（LumenBox 思路重写）：整次解析有总预算 `resolve_budget_ms`（默认 12s）；顺序 Emby → 外站模板 → VOD；单源探针失败（超时 / 非 200 / 清单非法）记入 `failures` 并跳过下一源，已命中源仍返回。响应含 `chosen`、`failures`、`resolve_ms`，片源可带 `probe_ok` / `probe_reason`。
5. **m3u8 完整性门闩**：把 VOD URL 标为可播前，有界拉取清单（`m3u8_max_bytes` / `m3u8_probe_timeout_seconds`）；须以 `#EXTM3U` 开头且含 `#EXTINF` 或 `#EXT-X-STREAM-INF`；截断 / 空体 / HTML 错误页视为失败，**不当成功缓存**。同一门闩供 resolve 与应用内播放预检复用。
6. 已入库且位于对应媒体库根目录内的 MP4、M4V、WebM 文件可在网页直接播放，无需配置外部片源。实际解码能力取决于浏览器。

## 配置

| 项 | 说明 |
|---|---|
| `SHADOW_MDC_PLAYBACK_SITES_PATH` | 片源 JSON 绝对路径；未设则用 `{data_dir}/playback-sites.local.json` |
| Emby 设置 | 设置页「Emby / Jellyfin」卡片（`data/media-server.json`） |

Schema 示例（示例域名为 `example.invalid`，**勿提交真实站点**）：见 [dev/playback-sites.example.json](dev/playback-sites.example.json)。

部署时用 `scp`/`rsync` 把本机 `data/playback-sites.local.json` 拷到 NAS `shared/data/`，**不要**经 git push。可并列配置 JavDB 官方与自建镜像搜索模板（深链打开外站）；**短评仍走 App API 写入本地库**，不在 mdc 内嵌浏览镜像站评论。

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/works/{id}/emby-link` | 仅媒体库搜索深链（兼容旧 UI） |
| GET | `/api/works/{id}/play` | 返回片源、推荐项和探测结果 |
| GET / HEAD | `/api/works/{id}/local/{asset_id}` | 播放指定版本的本地媒体 |
| GET | `/api/works/{id}/local/{asset_id}/subtitle.vtt` | 获取默认字幕，可用 `track` 参数选择该版本的具体轨道 |
| GET | `/api/works/{id}/player` | 应用内 HLS 播放页 |
| GET | `/api/intake/v1/play/{code}` | Skill `playback.code`：按番号解析（需服务令牌） |

### Media 的作品与播放计划

- 移动端的 `GET /api/media/v1/works` 和 `GET /api/media/v1/works/{id}` 都返回 `year`、`rating_value` 和 `rating_max`。年份优先采用人工分类中的发行年，缺失时取发行日期。评分和满分沿用来源量表，未知时为空。
- `POST /api/media/v1/works/{id}/plan?online=true` 返回可用在线线路。探测通过或跳过时均保留候选的 `version_id`、`source_id` 和 `mime_type`，探测失败仍剔除。跳过探测时 `probe_ok` 为空。
- 已知在线版本时，`POST /api/media/v1/works/{id}/plan?online=true&version_id=…` 会跳过 Emby 和其它版本的播放探测，先匹配标识再应用可用线路数量限制。原有来源站点数量和总超时仍生效。找不到对应版本时返回空候选，由客户端提供重新选线入口。
- 查找本地字幕时，传入 `local_subtitles=true`。服务按文件配对字幕，跳过外部探测。能通过片库分段读取的 MP4、M4V、WebM 在播放源和对应字幕上共享 `version_id`、`asset_revision`。其他格式只供预览台词。跳转前按原 `version_id` 重新取计划并核对字幕内容与时间，文件更换后旧地址失效。客户端只向当前片库的受保护相对路径发送访问凭证。
- 混刷自动选线优先尝试可播放流。仅有原站入口时会返回 `official_page` 和空的 `qualities`，保留选中的来源与分集。客户端仅在用户点击后打开已校验的页面。
- 客户端按连接、作品、版本关联历史。播放地址失效时重新获取计划并匹配原版本。如果该版本已经下线，请用户选择其他线路，避免把旧时间套在不同剪辑上。

## 安全与合规

- 片源 URL / API base **禁止**写入仓库、PR、skill 描述或公开文档。
- 运行时与探测阶段均过滤分类名命中萝莉/童颜/学生校园/李宗瑞等暗示词的 type；VOD 须配置 `whitelist_type_ids`。
- GPL/AGPL 参考项目只借思路，不拷代码。

## UI

作品详情顶部可选择「播放」或「继续播放」。下方播放区仍可选择「打开 Emby」或「在线播放」。可播放的本地视频、VOD 和直链使用页内播放器，深链可在新标签打开。外站媒体经 `/api/swipe/hls` 或 `/api/swipe/stream` 代理。

### 本地多轨字幕

每个本地片源的 `subtitles` 列出同目录、同版本的 SRT 和 WebVTT。服务端先找完整视频名，按番号回退时要求同分片只有一个候选。播放清单按目录枚举一次，加载具体字幕时重新验证归属。跳过字幕软链接。
每条记录保留文件名和站内地址，并标注语言、默认、强制及听障属性。默认轨按以下顺序选择。

1. 优先文件名标记了 `.default` 的字幕。
2. 相同优先级下，先选完整对白，再选 `.forced` 或 `.foreign` 标记的强制轨。优先中文，其次其他已知语言，再到未标语言的文件。
3. 其余条件相同时，优先普通字幕，再选 `.sdh` 或 `.cc` 听障字幕。

网页只请求当前轨道。切换或隐藏字幕不会重载视频。加载失败时自动尝试下一条，全部失败后可点「重试字幕」。
指定的轨道失效时接口返回 404。旧客户端仍可请求 `subtitle_url`，服务端按排序返回首条通过校验的字幕。
单文件最多 8 MiB。SRT 校验后转成 WebVTT，原生 WebVTT 使用 UTF-8。原文件保持不变。

### 本库作品续播

详情页、片库连播和本库刷流共用浏览器进度，按作品 ID 和版本 ID 分开保存。未指定起始片源时，优先恢复最近看过且尚可用的版本。
作品库卡片和详情页按钮显示最近一次有效的续播时间。新版进度同时保存该版本的实际播放时长。缺少实测时长的旧记录仍显示时间，卡片不绘制进度条。
自动换源仅尝试同版本且未探测失败的候选。手动换源会取消旧的地址刷新。同版本保留当前位置，不同分片或剪辑使用各自的进度。
若初次加载时长未知，等到浏览器取得有效时长后再恢复。若影片短于记录位置则从头播放。
不足 5 秒或距结尾 10 秒内的位置不作为下次续播点。播完或主动跳回开头会清除对应记录。

进度仅保存在当前浏览器的 `localStorage`，不新增服务器请求，也不记录媒体 URL、凭据或站点。
最多保留 200 条进度，超过 90 天的记录不再使用。播放中最多每 5 秒写一次，暂停、跳转、离页及卸载时补存变化。
清除网站数据会清除进度，禁用存储时仍可播放。外站刷流与外部播放器不使用此记录，进度不在设备间同步。

### 刷流（Swipe）

- 顶栏 **刷流**，或 `/?view=swipe` / `/mdc/swipe/`。
- **外站**支持原刷流站点、HPP 本地插件与影视仓混刷。可随时切换到**本库**。详见 [swipe.md](swipe.md)。
- 本库：在线播放走同一 `InAppPlayer` + play resolve（`chosen` / `failures` / `probe_ok`）；入库 / 详情仍可用。
- 与主 UI 同源 OIDC；片源 / tube 站点名单仅 NAS local-config，**勿**提交真实站点。

