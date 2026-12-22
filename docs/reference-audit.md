# 参考项目功能审计

本审计基于本地参考仓库中的 JavSP、JavSP-Web、MDCX、MDC-NG、Amane 与 Peach，以及下文列出的公开资料。
Shadow MDC 只吸收行为、边界和使用流程，所有代码、模型、接口与测试均独立实现。

## 2026-12-22 扫描过滤、NFO 互通与后台任务

| 场景 | 参考行为 | MDC 的处理与验证 |
| --- | --- | --- |
| 排除目录 | [tinyMediaManager](https://www.tinymediamanager.org/docs/movies/settings) 支持在目录放置 `.tmmignore`。 | [扫描和整理](../tests/test_path_filter.py) 共用目录排除规则，移动后清理计划跳过已排除的子树。单文件过滤另有[播放与恢复测试](../tests/test_api.py)，覆盖多版本作品和旧字幕链接。 |
| 导入已有 NFO | [Jellyfin](https://jellyfin.org/docs/general/server/metadata/nfo/) 允许同一字段使用多个标签。[Kodi](https://kodi.wiki/view/NFO_files/Movies) 用带类型的 `uniqueid` 区分来源。本地 Peach 的 `library_nfo.py` 也读取旧式 `id` 和 `uniqueid`。 | [导入导出测试](../tests/test_reference_improvements.py) 验证顶层字段优先级、番号与 IMDb ID 共存、保留有效来源 ID，以及避免把来源网址写作 ID。 |
| 跨盘整理 | [Syncthing](https://docs.syncthing.net/users/syncing.html) 在目标目录先写临时文件。 | [移动与撤销测试](../tests/test_organize_guard.py) 覆盖复制中源文件改变、目标被占用和原路径被重新创建。MDC 在落盘时要求目标仍为空闲。 |
| 重复提交 | [BullMQ](https://docs.bullmq.io/guide/jobs/deduplication) 允许按任务数据选择去重依据。Peach 的 `task_runs.py` 区分排队与执行中的任务恢复。 | [任务测试](../tests/test_library_jobs.py) 核对扫描方式、识别参数和重试来源。进度变化不影响同一请求的判断，取消中的任务拒绝复用。 |
| 进度断流 | [Yaffle/EventSource](https://github.com/Yaffle/EventSource) 建议用心跳检测失联。 | [任务中心测试](../web/src/hooks/useTaskUpdates.test.tsx) 覆盖无法建立连接、缺失初始快照、连接中断以及恢复。心跳只能延长已收到有效快照的连接。 |

### 本机对照

基线为 `f16c082`。每组先构造一次匹配器，再对 `library/collection{i}/TEST-{i}-HD.mp4` 逐条调用
`match(path, Path("library"))`，序号从 0 开始。以 `perf_counter` 计时，取 5 轮中位数，所有路径均未命中。

| 规则 | 路径数 | 改动前 | 改动后 |
| --- | ---: | ---: | ---: |
| 68 条默认规则 | 4,000 | 47.11 ms | 43.08 ms |
| `extra0` 到 `extra4999` | 400 | 660.98 ms | 3.74 ms |

以上只测路径匹配，不含目录遍历、媒体探测和数据库读写。另用 20,000 个随机样本比较新旧实现，命中词和未命中结果均一致。
在 macOS 临时目录进行 20 轮同名目标竞争，每轮 12 个文件同时移动，均只有一个成功，全部 240 份内容保留。跨盘路径用模拟的 `EXDEV` 错误验证。

## 2026-12-12 作品库、详情与随机浏览

| 使用场景 | 公开参考 | MDC 的实现 |
| --- | --- | --- |
| 选片、筛选和核对番号 | [Plex](https://support.plex.tv/articles/200392126-using-the-library-view/) 将常用筛选、排序、结果数放在片库上方。[Nextcloud](https://docs.nextcloud.com/server/stable/user_manual/en/files/access_webgui.html) 可以在列表与缩略图之间切换。 | [作品库工具栏](../web/src/views/CatalogToolbar.tsx) 将文件状态和想看做成可组合的选项。海报和列表复用同一批结果，切换时无需请求作品。资料工具首次展开时加载，收起保留草稿。 |
| 让封面和常用操作同时可见 | [digiKam](https://docs.digikam.org/en/setup_application/views_settings.html) 把状态和快捷操作放在缩略图上，标题、评分等信息放在图下。 | [作品卡片](../web/src/components/WorkCard.tsx) 在封面显示想看、文件和时长，图下列出番号、评分、片名、片商和演员。鼠标、触屏和键盘均可从指定作品开始刷片。 |
| 找回上次看到的位置 | [Infuse](https://support.firecore.com/hc/en-us/articles/115000070773-iCloud-Sync) 在待播列表中保留未看完的作品和播放位置。 | 卡片与[详情页](../web/src/views/WorkDetailView.tsx) 读取本浏览器的[分版本记录](../web/src/components/playbackProgress.ts)。进度条只使用播放器测得的版本时长。 |
| 换一批和稳定分页 | [Elasticsearch](https://www.elastic.co/docs/reference/query-languages/query-dsl/query-dsl-function-score-query) 允许用种子和字段值生成可复现的随机分数。 | [SQLite 排序键](../src/shadow_mdc/db/repository.py) 对种子和完整作品 ID 计算 BLAKE2s 摘要。[查询接口](../src/shadow_mdc/catalog_api.py) 保留刷流分组和作品 ID 次序作为平分时的依据。旧随机和刷流游标需重新从首页查询，普通排序游标兼容。 |

### 本机对照

以 `d273dd5` 为基线。Chrome 使用 45 条虚构作品和模拟接口，首批返回 24 条。默认海报视图中，首张封面上缘离视口顶部的距离和每行列数如下。

| 视口（CSS 像素） | 原版 | 本轮 |
| --- | --- | --- |
| 390 × 844 | 550 像素，1 列 | 261 像素，2 列 |
| 1440 × 920 | 463 像素，4 列 | 249 像素，5 列 |

从随机排序追加到 45 部，打开最后一部详情再返回，仍显示 45 部。普通列表中切换想看也保留后续页。当筛选依赖想看状态时重新查询。[浏览回归测试](../web/src/views/CatalogBrowsing.test.tsx)

另用临时 SQLite 库和 FastAPI TestClient 测试随机接口。对 `w0` 至 `w11` 使用种子 0 至 47，原版得到 2 种排列，本轮得到 48 种。扩充至 10,000 部后固定种子 23，取前 12 部，预热一次后测 7 次。请求耗时中位数从 2.97 毫秒升至 5.61 毫秒，增加的计算换来更丰富的排列。该结果仅代表本机合成数据。[分页与种子测试](../tests/test_catalog_api.py)

## 2026-12-12 本地播放、多轨字幕与续播

本轮对照播放器、字幕工具和媒体库的公开资料，复查从目录配对到浏览器换源的完整流程。

| 场景 | 参考项目与资料 | MDC 的实现与验证 |
| --- | --- | --- |
| 同一影片有不同版本和多种字幕 | [Emby](https://emby.media/support/articles/Subtitles.html) 使用同名文件和默认、强制标记。[Bazarr](https://wiki.bazarr.media/Additional-Configuration/Settings/Languages/) 在语言配置中区分强制字幕和听障字幕。 | [配对规则](../src/shadow_mdc/media/parts.py) 优先最长的完整视频名，按番号回退时要求同一分片只有一个候选。Web 与 Media 共用[轨道排序](../src/shadow_mdc/media/local_playback.py)，先取显式默认，再优先非强制的中文轨。 |
| 切换、隐藏、重试字幕 | [Video.js](https://videojs.org/docs/framework/html/guides/captions) 提供文本轨道和默认轨，[Shaka Player](https://shaka-project.github.io/shaka-player/docs/api/tutorial-upgrade.html) 区分语言和轨道用途，[Plyr](https://github.com/sampotts/plyr/blob/master/README.md) 提供字幕开关和当前轨道选择。 | [网页播放器](../web/src/components/useLocalSubtitles.tsx) 只挂载当前轨道。加载失败依次试下一条，全部失败时保留视频并提供重试。同语言同用途的选项附带文件名。 |
| 兼容 SRT 和 WebVTT 文件 | [Subtitle Edit](https://github.com/SubtitleEdit/subtitleedit/blob/main/docs/faq.md) 支持不同字幕格式。以 [MDN WebVTT](https://developer.mozilla.org/en-US/docs/Web/API/WebVTT_API/Web_Video_Text_Tracks_Format) 核对文本头、时间行和定位设置。 | [格式校验](../src/shadow_mdc/media/subtitle_validation.py) 在解析 SRT 时直接生成转义后的文本，WebVTT 保留提示标识、定位和行内标记。限制读取大小并拒绝空文件、错误页和倒序时间。 |
| 手机仍能使用已有字幕地址 | [Android Media3](https://developer.android.com/reference/androidx/media3/common/C) 区分默认、强制和听障等选择标记与用途。 | [移动端接口](../tests/test_media_api.py) 保留相对地址、文件名及原有身份校验，新增语言和用途字段。文件移除后旧地址返回 404。 |
| 多版本续播与延迟返回时长 | [mpv](https://mpv.io/manual/stable/) 支持按文件保存播放位置和字幕语言偏好。[MDN](https://developer.mozilla.org/en-US/docs/Web/API/HTMLMediaElement/duration) 说明媒体时长可能为 NaN 或 Infinity。 | [进度记录](../web/src/components/playbackProgress.ts) 按作品和版本区分，等待可用时长再定位。手动换源取消旧刷新，避免晚到响应覆盖选择。[场景测试](../web/src/components/mediaLifecycle.test.tsx) |
| 同一目录分片较多 | [Python os.scandir](https://docs.python.org/3/library/os.html#os.scandir) 可复用文件枚举时取得的类型信息。 | 解析播放清单时按目录一次收集视频和字幕，建立文件名和分片索引。未入选的视频也参与归属判断。[回归测试](../tests/test_parts.py) |

### 本机配对和转换实测

以 `6aa71d0` 为基线，在本机临时目录创建 `Film-CD1.mp4` 至 `Film-CD40.mp4`，每个视频各配一份 `.en.srt` 和 `.zh-Hans.srt`。
旧版逐文件调用 `find_subtitles`，本轮一次调用 `pair_subtitles`，两边都检查每个视频恰好配到两个文件。转换单独使用 3,000 条带中英文和特殊字符的 SRT。
每项预热一次，随后三次取中位数。计时范围仅含配对或转换函数，未计入数据库、网络或播放器启动。

| 操作 | 基线 | 本轮 |
| --- | ---: | ---: |
| 一次生成清单所需的目录枚举 | 40 次 | 1 次 |
| 40 个分片匹配 80 条字幕 | 279.48 ms | 0.53 ms |
| 3,000 条 SRT 转 WebVTT | 6.44 ms | 5.12 ms |

在独立 Chrome 中用 120 秒测试视频模拟默认字幕返回 404。播放器自动切到简体中文，手动切到英语后隐藏再显示，时间仍在第 48 秒。刷新后恢复到第 48 秒。另检查了 375 和 1280 像素宽的控件布局。

## 2026-12-12 跨端找片与外部片单核对

延续外部片单对照的调研，本轮查阅了书库、音乐库、检索引擎和前端项目的公开文档。实现、测试数据与索引结构由本项目独立设计。

| 问题 | 参考行为 | 在 MDC 中的处理 |
| --- | --- | --- |
| 去掉连字符后搜不到番号 | [Typesense](https://typesense.org/docs/guide/tips-for-searching-common-types-of-data.html) 讨论型号分隔符的不同写法。[Meilisearch](https://www.meilisearch.com/blog/meilisearch-1-15) 可单独关闭数字的拼写容错。 | [主番号检索](../src/shadow_mdc/normalize_code.py) 统一全半角、大小写和常见分隔符，保留前导零和版本字母。 |
| 原片名和含标点的短语搜索慢 | [calibre](https://manual.calibre-ebook.com/gui.html) 区分文字包含和精确匹配。[SQLite FTS5](https://www.sqlite.org/fts5.html#the_trigram_tokenizer) 支持按连续三个字符索引子串。 | 原片名进入全文索引。查询中的引号转义，百分号和下划线按原文处理。短词直接查原文。[跨端测试](../tests/test_media_api.py) |
| 一张外部清单中有重复和重号 | [Zotero](https://www.zotero.org/support/adding_items_to_zotero/) 可按粘贴的标识符添加条目。[Kavita](https://wiki.kavitareader.com/guides/features/cbl-import/) 逐项匹配阅读清单并报告缺失。 | 按输入次序核对库内主番号。只把唯一命中的作品追加到手选片单，已有成员不换位。未匹配输入可留在编辑框修正。[接口回归](../tests/test_catalog_codes.py) |
| 动态片单展开太多数据 | [Kodi](https://kodi.wiki/view/Smart_playlists) 和 [Koel](https://docs.koel.dev/usage/playlists) 按规则生成动态成员。 | 网页列表只需要规则和数量，使用数据库计数。保留完整成员接口及默认返回，供已有客户端使用。[片单接口](../src/shadow_mdc/catalog_management.py) |
| 切换片单串名、跨页排序及多人编辑 | [Funkwhale](https://docs.funkwhale.audio/stable/user/playlists/content/reorder.html) 提供顺序调整，[Spotify](https://developer.spotify.com/business/documentation/web-api/concepts/playlists) 为片单修改分配版本，[React](https://react.dev/reference/react/useEffect) 给出忽略过时响应的方式。 | 取消旧请求，按原位置跨页移动，删除时校验版本。测试覆盖旧响应晚到、拒绝旧版本删除请求及重复添加。[编辑器回归](../web/src/views/CatalogManagement.test.tsx) |

### 本机对照

以 `0c77e0c` 为基线，两个版本依次使用独立临时 SQLite 库，均有 10,000 部作品，ID 固定为 13 个 ASCII 字符。
在 FastAPI TestClient 中，每个请求预热一次，再跑五次取中位数。片单覆盖全库，按标题排序。响应大小按未压缩 JSON 字节数计算。

| 操作 | 基线 | 本轮 |
| --- | ---: | ---: |
| 统一片库检索 `ABC-01234` | 6.17 ms | 3.63 ms |
| 统一片库检索原片名 `原始标题01234` | 6.45 ms | 3.50 ms |
| `abc01234`、`ＡＢＣ＿０１２３４`、`ABC 01234` | 各 0 部 | 各 1 部 |
| 打开含一张动态片单的网页列表 | 13.24 ms，160,687 字节 | 1.04 ms，707 字节 |
| 批量核对 500 个番号 | 无此入口 | 2.91 ms，全部命中 |

动态片单的主要收益来自网页改用摘要。新版完整成员响应为 160,706 字节。测试不含首次建索引、真实 NAS 网络或浏览器绘制耗时。
操作入口见[按番号找片和整理片单](user-guide.md#按番号找片和整理片单)，索引升级和 API 约定见[统一片库](unified-library.md#番号与片名检索)。

## 2026-12-12 增量扫描、补全预览与连续浏览

本轮查阅以下项目的公开文档，将其中的行为转成 MDC 的独立实现和回归用例。

| 场景 | 参考行为 | MDC 实现与验证 |
| --- | --- | --- |
| 大库扫描 | 文件索引可先比较修改时间和大小，复用未变化文件的结果。[Syncthing](https://docs.syncthing.net/v1.0.0/users/syncing.html) · [Borg](https://borgbackup.readthedocs.io/en/2.0.0b23/internals/data-structures.html) | 每批最多 25 个路径，仅读取判断变化所需的资产列。52 个未变化媒体用 3 次查询，新增、修改与旁车变化分别验证。[扫描回归](../tests/test_strm_and_scanner.py) |
| 扫描范围 | 外部文件修改后重新扫描，按变化决定分析范围，目录标记可排除子树。[Immich](https://docs.immich.app/features/libraries/) · [Komga](https://komga.org/docs/guides/scan-analysis-refresh/) · [Navidrome](https://www.navidrome.org/docs/usage/configuration/options/) | 媒体库提供增量和全量入口，识别规则有变化时可全量重读。保留既有目录排除规则和旁车归属判断。[媒体库操作](../web/src/panels.tsx) |
| 文件名 | 将编号、分隔符、括号内容和发布噪声分开判断。[JAV-Info](https://github.com/gitqwerty777/JAV-Info) · [Anitomy](https://github.com/erengy/anitomy) | 使用已有前缀规则，仅采纳唯一、明确的括号编号。测试覆盖站点前缀、全角字符、双编号和无效日期。[文件名用例](../tests/test_identity.py) |
| 损坏文件和重试 | 从库内错误定位到具体文件，分别检查原件和缩略图状态。[PhotoPrism](https://docs.photoprism.app/getting-started/troubleshooting/) · [Paperless-ngx](https://docs.paperless-ngx.com/administration/) | 任务中心显示前 10 条错误。NFO 冲突可修正后重试。替换图片前解码临时副本，失败时保留原缓存及缩略图。[重试测试](../tests/test_library_jobs.py) · [海报测试](../tests/test_sidecar_directory.py) |
| 补全预览 | 报告操作将产生的变化。[Ansible](https://docs.ansible.com/projects/ansible/latest/playbook_guide/playbooks_checkmode.html) · [ExifTool](https://exiftool.org/TagNames.pdf#page=824) | R18 服务和本地转储按来源实际提供的字段计算可补项。分别统计预计补全和人工保护，测试在固定响应下对照实际写入。[服务回归](../tests/test_r18_service_enrich.py) · [转储回归](../tests/test_r18_dump_refresh.py) |
| 连续刷片 | 复用列表项渲染结果，减少长列表切换时的重复工作。[Swiper](https://swiperjs.com/swiper-api#virtual-slides) · [React memo](https://react.dev/reference/react/memo) | 按稳定的卡片标识查找当前条目，复用未变化的卡片。用连续 49 张卡片再回到首张验证播放源缓存淘汰。[刷片测试](../web/src/views/SwipeFeedView.test.tsx) |

在本机临时 SQLite 库中预先登记 2,000 个 STRM，媒体文件均未变化，目录无旁车。
使用 `Scanner.scan(only_new=True, release_writes=repo.commit)`，每版预热一次后取三次中位数。
相对 `cc92d33`，每轮查询资产表由 4,000 次降至 80 次，耗时约从 431 毫秒降至 96 毫秒。
此测量只覆盖扫描器，NAS 延迟、后台任务进度写入和远程来源请求另计。

## 2026-11-24 Miyabi 的字幕、片商元数据与海报

- SubtitleCat 按番号及剪辑标记筛选。MDC 优先从 STRM 旁车读取原视频文件名，按版本分别缓存查无结果。单个 STRM 有 NFO 片长时记录明显的时间轴差异，继续保存结构合法的字幕。 [Miyabi 字幕候选](https://github.com/ppxb/miyabi/blob/79400db461bac3618ff0ab3ab4a04596130e26d2/internal/subtitle/candidate.go) · [字幕预览](https://github.com/ppxb/miyabi/blob/79400db461bac3618ff0ab3ab4a04596130e26d2/internal/subtitle/preview.go)
- 1PONDO 来源接受带片商前缀的番号，同时验证响应的影片 ID 和站点 ID，并将片长按秒保存到候选。 [Miyabi 片商元数据](https://github.com/ppxb/miyabi/blob/79400db461bac3618ff0ab3ab4a04596130e26d2/internal/metadata/providers/tenmusume.go)
- 缺少竖版参考图时，MDC 可将已缓存的 DMM 横版包装正面裁为 2:3 海报。原图、手选封面及现有小图比对规则继续适用。 [Miyabi 海报裁切](https://github.com/ppxb/miyabi/blob/79400db461bac3618ff0ab3ab4a04596130e26d2/internal/image/poster.go)

## 2026-11-20 跨端片库检索

TMDB 的文本检索会考虑原名、译名和别名。Jellyfin 的条目接口支持按人物和片商的稳定 ID 筛选。MDC 将这两种做法用于同一条找片路径。输入原片名或公开别名可以找到作品，从演员详情进入仍按具体人物 ID 筛选。人物备注和私有目录提示留在管理端。[TMDB 检索说明](https://developer.themoviedb.org/docs/finding-data) · [Jellyfin 条目筛选参数](https://kotlin-sdk.jellyfin.org/dokka/jellyfin-model/org.jellyfin.sdk.model.api.request/-get-items-request/index.html)

Web 片库、Media 片库和聚合搜索共用关键词匹配，在本地使用已有演员索引、历史署名和机构、系列关系。手工移除的署名随人物索引一起更新。合成库含 1 万部作品和 1000 名演员，查询关联 10 部作品的演员别名，预热后 5 次 Web 请求的中位耗时从 83 毫秒降至 17 毫秒。同一查询在聚合搜索从 0 部增至 10 部，新版中位耗时为 10 毫秒。测量使用本机临时 SQLite 库。

## 2026-11-13 混放目录的旁车归属与中文字幕补全

| 参考项目或软件 | 核对的行为 | MDC 的实现 |
| --- | --- | --- |
| [Kodi 的媒体源设置](https://kodi.wiki/view/Scanning_videos_into_the_library) | 多片混放时按视频主名指定 NFO 和图片 | 扫描与原地整理依据同一目录的媒体名称决定能否共用旁车 |
| [FileBot 的伴随文件规则](https://www.filebot.net/forums/viewtopic.php?t=12172) | 文件名可明确指出伴随文件所属的媒体 | 混放目录里的影片按自己的文件名导出资料，并在 NFO 中引用对应图片 |
| [Bazarr 的缺失字幕判断](https://wiki.bazarr.media/Getting-Started/How-Bazarr-Connects-to-Sonarr-and-Radarr/) 与 [Subliminal CLI](https://subliminal.readthedocs.io/en/latest/user/cli.html) | 按具体视频和目标语言决定是否需要下载字幕 | 中文补全区分同片中文与其他语种，并沿用现有目录检查点 |
| [Jellyfin 的外置字幕约定](https://jellyfin.org/docs/general/server/media/movies/#external-subtitles-and-audio-tracks) | 文件名可以携带语言及 SDH、forced 等标记 | 入库状态查询按媒体主名配对字幕，保留已识别的语言和辅助标记 |

这些改动针对以后执行的扫描、整理和补全。历史误绑定作品仍需根据原文件核对。字幕规则依赖文件名，
未标语言的同名字幕保守跳过；分段时轴与字幕正文语种没有自动校验。

## 2026-11-13 作品资料缺项和 NFO 诊断

| 方案 | 上游行为 | 在 MDC 中的取舍 |
| --- | --- | --- |
| [tinyMediaManager](https://www.tinymediamanager.org/blog/display-missing-metadata/) | 逐字段显示缺少的资料与图片 | 五项资料分别计数，选择一项可查看作品 |
| [MediaElch](https://mediaelch.github.io/mediaelch-doc/movie/index.html) | 在影片列表筛选，按字段选择刮削内容 | 缺项查询接入作品库，用户可沿用已有详情与维护入口 |
| [MediaClinic](https://github.com/junqueirach/mediaclinic) | 离线检查 NFO/XML 与图片 | 扫描报告定位到损坏 NFO；数据库封面记录与文件可读性分别看待 |
| [Kometa](https://kometa.wiki/en/latest/files/builders/plex/smart-filter/) 与 [Plex](https://support.plex.tv/articles/201273953-collections/) | 资料变化时重新计算智能集合成员 | 动态片单保存缺项条件，再次读取时计算成员 |
| [Stash Identify](https://docs.stashapp.cc/in-app-manual/tasks/identify/) | 按字段选择更新方式，对跳过的匹配可再筛选处理 | 查询只统计资料；补全继续走已有的来源匹配和字段锁 |

本次核对上游公开文档，功能在 MDC 内独立实现。此前 P1 中的作品缺项已可查询；来源失败历史、
图片实际可读性与按资产聚合的 NFO 历史仍未纳入这项统计。NFO 报错可在本次扫描结果查看。

## 2026-11-10 同步笔记核对与扩展

本轮将外部 `SYNC-NOTES.md` 当作线索清单，并重新查询公开项目、读取上游 README、CHANGELOG
及 GitHub 许可元数据。没有执行笔记中的环境命令，没有运行上游服务或复制源码。下面的上游能力
是文档声明，MDC 行为由本地源码与离线测试验证；未以来源数量或上游耗时宣称本项目的性能收益。

### 本轮参考

| 参考文档 / 查询时修订 | 公开行为与取舍 | MDC 状态 |
| --- | --- | --- |
| [OpenAver CHANGELOG `5c9c0e0`](https://github.com/slive777/OpenAver/blob/5c9c0e0fa1c1639c19d5abacfea7c0102a99081e/CHANGELOG.md)，MIT | v0.18.16 文件名 LTX 边界；v0.18.17 首个来源命中与按编号形态跳源 | **本轮落地**文件名 LTX，沿用运行词典和字段锁；保留 MDC 多源补空，不改为首源整包覆盖 |
| [Kura README `1d04fc0`](https://github.com/p-nickzhang-q/kura/blob/1d04fc08f3922fa4074e8b55917a502f8980228b/README.md)，MIT | 辅助视频过滤、卷身份、缺盘中止；扫描/刮削/整理分离 | **本轮落地**按目录完整名称跳过辅助视频；MDC 已有缺根报错且不因少扫文件删索引，卷身份仍待设计 |
| [JavLibrarian README](https://github.com/syy674998887/JavLibrarian/blob/main/README.md)，Apache-2.0 | 来源番号必须与本地识别番号一致、JavDB 补空 | **本轮落地**候选番号冲突优先于其它相同证据；NFO 导入及手动字段回读也检查冲突 |
| [MediaClinic README `aa5f6a7`](https://github.com/junqueirach/mediaclinic/blob/aa5f6a72db94fcb915bd0fe0a26bdbe0e3e530ac/README.md)，MIT；本轮新增参考 | 离线检查 NFO、图片和资料完整性，按问题定位媒体 | **后续优先**聚合现有诊断为只读片库健康报告；不自动批量修复或清理 |
| [Javinizer-JS README `3dcf8cf`](https://github.com/AlaricRomeo/Javinizer-JS/blob/3dcf8cfc3436aa656744cabb15db622889c069f6/README.md)，GPL-2.0-only；本轮新增参考 | 优先复用本地人物与别名、可迁移 NFO、编辑保护 | 人物别名、字段锁与 NFO 已有；仅参考公开行为，不加入其代码或交互式抓取依赖 |

Kura 查询时已更新到 `1d04fc0`，因此不直接沿用笔记中的 `048775c8d`。OpenAver 查询时仍为
`5c9c0e0`。未将本轮检索自动加入周期任务或修改 NAS 服务。

### 本轮实现

1. 文件名只认有边界的 `-LTX` / `_LTX` / `.LTX`，实体视频与 STRM 一致；目录名、番号前缀和
   `LTXA` / `LTX2` 不命中。本地候选、接受远程候选、关联既有作品、普通重扫与覆盖重刮贯通；
   运行词典展示名与手动标签锁生效。只添加明确的 LTX 标记，不推断无码、画质或其它分类。
2. 明确番号冲突时，在指纹、URL、来源 ID 以及标题/演员/时长等评分之前返回可诊断的拒绝结果。
   冲突比较使用已有补零容忍规则；自动接受的评分阈值与确定性身份规则没有扩大。
3. NFO 与文件识别番号不符时，trust/candidate 模式均不采用该 NFO；已关联作品也不接收错误
   NFO 的锁定字段和相邻图片。扫描报告期望与实际番号，并保留正确的文件名候选；不改写源 NFO。
4. 扫描跳过完整名称匹配的辅助视频子目录，不将主题视频、预告、花絮排入识别队列；不追溯
   删除已登记资产，不改变用户明确选择的媒体库根目录。新增缺根回归保护原有登记记录。

### 笔记差异与后续实施顺序

| 优先级 | 下一项 | 现状与验收边界 |
| --- | --- | --- |
| P1 | 片库健康报告 | 汇总资料缺项、来源失败、NFO 冲突、图片不可用；只读输出，能按作品/资产定位，不自动删除 |
| P1 | 库根身份与重定位 | 先定义本地盘、UNC、挂载盘的可持久标识和不支持场景；离线、换盘、空挂载点分别测试，保留小库记录；不先加一个比例阀宣称安全 |
| P1 | JAVRanking 未接栏目 | 核对 makers/directors/harem/curated 与当前发现、机构和人物模型的映射，再补分页、去重、离线 fixture 与 UI 入口 |
| P2 | 115 树缓存与冷却持久化 | 按账号/挂载隔离，明确 TTL、事件失效及重启恢复；网络错误不能记成空树，限流不能触发额外全树请求 |
| P2 | STRM 抓帧封面兜底 | 现有 `/api/libraries/{id}/screenshots` 仅支持可信非 JAV 实体视频，会跳过 STRM；不能将此算作 STRM 兜底已完成。后续先做受控读取、超时和签名地址处理，再评估多帧择优 |
| P2 | 冷启动首源命中 | 仅作为明确的从零补库可选模式；已有作品继续多源补空。先统计本项目请求数和缺字段比例，不套用上游的 24s→1s 结果 |

STRM 方面已经有生成文件的 URL 重写、输出根迁移、Emby 路径映射与通知合并，见使用指南；
OpenAver 的任意播放侧路径映射仍是不同能力。撤销保留策略、候选可恢复忽略、创作者 follow
等保留为独立候选，不将本轮三组改进描述为完成整张 backlog。

验证：Python 全量 909 项、前端 114 项通过，前端类型检查通过；新增测试及文件名、匹配、NFO、
扫描和本地候选模块通过 Ruff 与严格 mypy。Repository 的 9 条 mypy 报错均定位到与 HEAD 完全
相同的既有函数，仓库全量静态检查仍有历史问题（含测试模块路径冲突与脚本导入）。本轮新增
代码未增加静态检查错误。取消回归的扫描包装函数同步转发新增诊断参数，仍验证去重、取消及重试。
所有文件与元数据测试使用临时目录、合成数据和本地模拟，不扫描生产片库；未部署服务。

## 项目观察

| 项目 | 值得吸收 | 需要避免 |
|---|---|---|
| JavSP | 多站并发、按内容类型路由、字段汇总、分片、封面与 NFO、可配置命名 | 同步 CLI 流程、站点逻辑与文件操作耦合、失败后人工流程不足 |
| JavSP-Web | 持久任务、阶段进度、预设、定时刮削、Cookie 同步、下载器和媒体服务器联动 | 把配置文件直接当业务模型、默认账号和高权限集成混在主流程 |
| MDCX | 来源覆盖广、国产/FC2/素人分流、字幕、演员、图片标签、软链接 | 大量站点特例堆叠、设置项过密、旧架构技术债 |
| MDC-NG | 原地/复制/移动/硬链/软链五模式、监控兼容模式、任务详情 | 本机副本只有 README 与静态资源，无法把宣传项当作已验证实现细节 |
| Amane | 数据库真值、多源字段来源、资源物化、任务图、HTTP 缓存/限流、插件边界 | 直接复制其源码或模型；过早引入 AI 助理和复杂插件运行时 |
| Peach | 稳定身份续播、已有预览复用、查询共享、任务后继、文件写入收口 | 把完整播放中心与资料实体系统搬入刮削工具；仅靠缓存掩盖慢查询 |

## Shadow MDC 对照

| 能力 | 状态 | Shadow MDC 方案 |
|---|---|---|
| 文件名、目录与无番号线索 | 已实现 | 文件名优先、三级目录回退、用户别名；在线未命中后接受本地优化记录 |
| `.strm`、映射盘、UNC | 已有 | STRM 只读取并脱敏 locator，网络路径局部失败不终止整库 |
| 番号直接建档 | 已实现 | 无需本地文件，按番号查询并创建/更新 Work |
| 媒体库批量识别 | 已实现 | 番号精确命中才关联、失败待确认；无番号标题搜索失败后本地优化 |
| 多来源逐字段聚合 | 已实现 | 主结果定标量，精确同番号来源补空字段并合并演员、标签和图片 |
| 字段来源与原始快照 | 已实现 | `field_sources` 记录标量来源，`SourceSnapshot` 保留来源记录 |
| 五种整理模式 | 已实现 | 原地 NFO、复制、移动、硬链接、软链接；全部先计划再确认 |
| 分片与字幕 | 已实现 | CD/PART/V/A-B/尾部单数字；字幕同分片配对并随媒体处理 |
| 在线图片本地缓存 | 已实现 | URL 哈希去重、MIME/大小校验、私网拦截、整理时复制缓存封面 |
| 大库增量扫描 | 已实现 | 文件大小和修改时间未变时复用时长与 oshash |
| 垃圾目录与常见容器 | 已实现 | 回收站/元数据目录跳过，扩展 ISO/M2TS/VOB/RMVB 等容器 |
| 来源诊断、代理与重试 | 已有 | 区分未配置、无结果、超时、拦截和成功，代理只在服务端配置 |
| 持久运行历史 | 已实现 | 扫描、番号查询、图片和整理记录范围、状态、统计与完成时间 |
| 后台任务、阶段进度与取消 | 部分实现 | 已有 TaskRun、SSE、取消标记和重启中断恢复；扫描仍是同步入口，独立 Worker 与事务分段尚待完善 |
| 目录监控与定时任务 | 计划 | 本地事件模式 + NAS 轮询模式，先登记/自动刮削分级，不自动整理 |
| 更多来源与内容路由 | 已扩展 | 普通 JAV 接入 R18.dev、FANZA、JavLibrary、MGStage、JavDB、JavBus、Jav321、AirAV、AVSOX、FreeJavBT；FC2 额外使用 FC2Club/FC2Hub/FC2 Contents Market/Paipancon。每源均有离线 fixture、合法未命中、非法输入和解析漂移测试 |
| 本地演员作品库 | 已实现 | 汇总演员、别名、分类和关联作品，已知演员反向辅助下一轮路径识别 |
| 演员资料与头像 | 已实现 | 非 JAV 名单可编辑名称、别名、分组、简介、备注并上传本地头像；媒体服务器同步待后续扩展 |
| 标题翻译 | 已实现 | 日/英/韩到简中、自动与批量补翻译、独立缓存；原文和来源快照不被覆盖 |
| 插件系统 | 后期 | 先稳定 Provider 契约，再做受信任本地插件；不在主进程加载未知代码 |
| 下载器、磁力、在线播放 | 可选集成已实现 | 115/OpenList、STRM、Emby 深链、可配置播放来源及刷流侧车；核心元数据不依赖这些连接器 |

## 实施顺序

1. 先保证识别、聚合、图片、NFO 和文件整理闭环可靠。
2. 再把长操作迁入持久任务，增加进度、重试、取消和运行历史。
3. 增加监控/定时、媒体服务器刷新与人物资料。
4. Provider 契约稳定后扩展来源和插件，不以“来源数量”代替可测试性。

## 2026-10-27 整体复查与独立改进

本轮核对官方文档和上游项目说明，并对照本仓库现有实现。以下“落地”是 Shadow MDC 自己的
设计与实现，不表示上游使用相同算法，也未复制上游源码、配置或界面。

| 一手参考 | 观察与本项目取舍 | 本轮落地 |
|---|---|---|
| [JavSP](https://github.com/Yuukiy/JavSP)、[Javinizer Go](https://github.com/javinizer/javinizer-go/blob/main/docs/01-getting-started.md) | 多源查询、聚合和缓存比单纯扩大来源数更重要；沿用已有路由、字段锁和来源快照 | Provider 增加整次调用截止时间；超时仍保留其他来源结果，排队后再次检查冷却状态 |
| [Stash 元数据来源](https://docs.stashapp.cc/metadata-sources/) | 指纹、来源 ID 与名称承担不同匹配作用；本项目不把同名当作品身份 | 无番号 NFO 优先复用来源 ID，没有来源 ID 时按 sidecar 路径生成身份，避免同名误合并；标题编辑不会换身份 |
| [tinyMediaManager 设置](https://www.tinymediamanager.org/docs/movies/settings) | 媒体信息与作品元数据分离，重复扫描应复用已有技术信息 | 保持按大小和修改时间复用探测；ffprobe 超时、异常输出和非有限数值不会中断扫库，跳过内嵌封面流 |
| [Jellyfin NFO](https://jellyfin.org/docs/general/server/metadata/nfo/)、[影片组织](https://jellyfin.org/docs/general/server/media/movies/) | 本地 NFO、来源 ID、同名 sidecar 和字段锁需要互操作；本项目选择更具体的 sidecar 优先 | 同名 NFO/海报优先于目录默认；IMDb ID 不再误判为 JAV；兼容嵌套 set/name、Runtime 锁、演员和标签去重 |
| [beets 导入](https://docs.beets.io/en/stable/reference/cli.html#import) | 增量与重试应保护已有工作；不引入第二套自动整理流程 | 保留逐文件增量规则，目录枚举和分片分析阶段也检查取消；沿用已解析根路径，减少逐文件 resolve |
| [hls.js 生命周期](https://github.com/video-dev/hls.js/blob/master/docs/API.md) | 媒体绑定和释放必须配对；异步加载完成不等于旧视图仍有效 | 切片/卸载后忽略迟到回调，销毁旧 HLS 并释放 video；更换作品重置选源；脚本失败可重试 |
| [HTTP Retry-After](https://www.rfc-editor.org/rfc/rfc9110.html#name-retry-after) | 尊重上游要求的等待时间，避免限流时反复请求 | 429 和带 Retry-After 的 503 进入来源冷却，支持秒数与 HTTP 日期，不触发额外传输回退 |

任务中心还修复了初始 SSE 信号被清除、线程通知未安全唤醒、每帧重连和断连后没有实际轮询的问题。
前端增加了封面换图后的错误状态恢复，图片预览支持关闭按钮、焦点限制与恢复、键盘事件隔离和索引收缩。

### 回归与保留边界

- `tests/test_reference_improvements.py` 使用本地 NFO、模拟 ffprobe、HTTP MockTransport、事件和短截止时间
  覆盖身份、探测、取消、限流、截止时间与 SSE；不会访问真实来源或修改用户媒体。
- 前端测试覆盖任务连接复用、断连轮询、慢请求互斥、播放器异步清理、换源和图片预览。
- 旧 STRM 回归用例更新为明确的片商/编号目录断言，并用相对当前时间的签名有效期代替过期的固定日期。
  没有放宽迁移冲突、幂等写入、路径通知和缓存命中的断言。
- 本轮不新增来源、不重写来源抓取逻辑、不自动整理既有媒体、不变更生产配置或部署。
- 扫描的独立 Worker、持久任务队列与事务分段仍是后续架构项；本轮没有把这些能力标为完成。
  已误合并的旧 NFO 作品也不会被自动拆分，避免破坏用户整理结果。

本轮验证结果：Python 全量 758 项、前端离线回归 21 项通过；前端类型检查和生产构建通过。
本轮涉及的 5 个后端核心模块与新增测试通过 Ruff 和严格 mypy。全仓库仍有其它文件的历史静态检查
问题，本轮未做无关的批量格式化。

## Peach 对照与独立改进

核对日期：2026-10-27。参考本地只读副本的 `1b8beb9b`（版本 0.50.0，提交日期 2026-10-26）。
源码入口为 [Peach 仓库](https://gitgud.io/peach-mitao/peach)。下表路径相对于该参考仓库；
只核对文档和实现，没有运行其服务、读写其业务数据库，也未复制源码。

| 证据入口 | 观察 | 对 MDC 的取舍与状态 |
|---|---|---|
| `frontend/src/player/progress.ts`、`memory.ts` | 播放位置按稳定媒体身份存浏览器，速率、字幕等设置另行持久化；卸载保存并移除监听 | **已落地**：独立实现作品 ID 续播，详情与本库刷流互通；媒体地址刷新不丢位置。不给无稳定身份的外站刷流存进度，不新增设置同步接口 |
| `src/peach/fsutil.py`、ADR-0001 | 同目录临时文件再替换；进程内状态和锁约束单 worker | **已落地**：使用 MDC 已有 `media/atomicfile.py` 原子更新收藏、人物标签、订阅与队列；同文件的多个 Store 实例共用可重入锁，覆盖完整读改写。仅提供同进程更新互斥，跨进程不能据此宣称事务安全；直接保存旧快照仍会覆盖新值 |
| `frontend/src/query/`、`docs/FRONTEND.md` 的查询与轮询契约 | 统一 QueryClient、查询键和并发请求合并；不同组件共享任务状态，写入后按资源更新或失效 | **优先后续**：逐步收拢 MDC 分散的页面取数，先统一键、并发请求和失效规则，再评估是否引入 TanStack Query。上一轮已有页面按需取数、详情渐进加载和刷流有界缓存，本轮没有把共享查询层标为完成 |
| `docs/VIDEO_PREVIEWS.md` | 优先复用准确配对的 WebVTT、HLS/DASH 图片轨、BIF、Jellyfin Trickplay；读取预览不启动 FFmpeg | **后续候选**：先做同文件名 WebVTT/BIF 只读适配，再扩展更多格式；须保留版本/分卷身份、限制索引引用范围。先确认实际媒体中有这些资源，再增加播放器时间轴能力 |
| `src/peach/task_runs.py`、ADR-0040 | 领域结果提交后保存检查点；成功任务声明有数量/深度上限的后继；活跃任务去重，写账本后继串行，失败独立记录 | **后续候选**：先以刮削后的图片补全为小范围试点；每项有幂等 key 与完成集合，再推广断点续跑。MDC 已有运行记录、中断恢复和订阅检查点，尚非所有任务都支持重启续跑 |
| `docs/ARCHITECTURE.md`、ADR-0001 | SQLite 是本地真值，FTS5 trigram 与短查询回退承担搜索；模块化单体渐进演进，单 worker 边界明确 | **保留现有方向**：继续区分 Work、Identity 与 Asset，不按番号合并文件版本。全文索引要用本库查询证据决定，不直接搬入全部实体/同步模型 |
| `src/peach/page_cache.py` | 采集脚本按 URL 落盘复用 HTML，调规则时减少重复网络访问 | **已有相近能力**：MDC HTTP 层已有响应缓存、容量限制与来源限流。保留 TTL、失败不当成功缓存及有界清理，不采用永久缓存替代首屏查询优化 |

### 本轮实现边界与验收

- 续播保留最近 200 个作品，90 天后过期；校验非有限值、过短位置和媒体时长。
  存储禁用、额度不足或内容损坏不阻止播放；媒体元数据尚未加载时离开不覆盖旧进度。
  先保存并解除监听再释放媒体，避免换源时的归零事件写坏记录；播完移除续播点。
- 偏好写入的失败继续返回原异常，不吞掉失败，也不把旧文件清空。沿用既有 JSON 格式和权限，
  无须迁移；真实运行文件不进入 Git。
- 回归覆盖跨作品隔离、签名地址刷新、自动/手动换源的位置优先级、播完、离页保存、写入节流、
  存储异常、容量与过期，以及多实例并发偏好更新、原子替换失败和文件权限。
- 本轮没有测量生产首屏耗时，不能把续播与写入可靠性改进计作页面加载提速。
  页面加载下一阶段优先统一查询与失效，并按路由分别记录无缓存首屏请求数和响应时间。

验证：Python 全量 770 项、前端 39 项通过；前端类型检查与生产构建通过。
本轮偏好模块与新增 Python 测试通过 Ruff 和严格 mypy；不表示全仓历史静态检查问题已清理。

## 共享查询与冷加载的后续落地

继上述 Peach 对照后，已将共享查询从候选项落到代码：全站唯一 QueryClient 与资源定义，
影片、演员、分类、详情、任务与离线状态共用资源查询；并发读取合并，写入按资源失效。
保留 MDC 的无路由预取结构，组件直接渲染已有数据；参考项目关闭挂载重取的设置不直接照搬。

本次重点是减少缓存为空时的工作：移除所有页面启动时的任务历史与媒体库配置读取，外站刷流不
预取全库；演员目录与设置状态独立显示，详情主体先于可选请求。设置、榜单、订阅另按需下载代码。
“想看”写入与背景任务完成都更新共享资源，不通过全局刷新反复下载整库。

请求预算、取消与失效规则、构建尺寸、回归入口和测量边界见
[共享查询与冷加载等待链](dev/performance.md#8-共享查询与冷加载等待链2026-10-27)。
已有预览格式复用、任务后继与通用断点续跑仍是候选，本次没有改变这些状态。

## 2026-10-28 独立 MDC：字幕配对与整理可靠性

范围仅为 MDC。先核对当前源码、此前交付记录和离线测试，再读取以下上游选定修订的源码与
LICENSE；未运行、安装或验证上游服务，不把 README 宣传计为实际效果。实现与测试独立编写，
没有复制上游代码、引入其依赖或新增 Shadow Relay 调用。

### 来源与取舍

| 参考及固定修订 | 已读实现 / 许可 | 本次取舍 |
|---|---|---|
| [mdcz `e2474680686f`](https://github.com/ShotHeadman/mdcz/tree/e2474680686f44c51e0e93e3546587b6673a99ea) | `packages/runtime/src/scrape/media/subtitleSidecars.ts`、`canonicalizeActorAliases.ts`、`packages/shared/subtitleFilename.ts`；GPL-3.0 | 借鉴字幕有明确所属文件、同目录版本歧义不抢占、改名保留后缀的行为；演员归一已有 `actress_aliases.py`、用户别名与关系表，不引入第二套人物真值 |
| [subtitle-scout `caae8e2719c5`](https://github.com/fancydirty/subtitle-scout/tree/caae8e2719c5c114c528f5c0b9a251d0c4f9f613) | `src/files/subtitleInspect.ts`、`subtitleWriter.ts`、`src/v2/subtitleJudge.ts`；AGPL-3.0 | 采用安装前结构检查、结果可诊断和保护已有字幕的原则；不引入 LLM 评判、翻译、压缩包或跨剧集自动安装 |
| [kaloscope `bec1f1c8bbd8`](https://github.com/kaloscope/kaloscope/tree/bec1f1c8bbd836bc251149364c64770541f2fd87) | `backend/app/core/flow/engine.py`、`backend/app/services/flow.py`；GPL-3.0 | 源码具有恢复实例和暂停／恢复任务机制；MDC 保留现有任务记录、协作取消和局部检查点，不为修复文件配对加入可视化图、调度引擎或任意脚本节点 |
| [Subliminal `dbbb1348a528`](https://github.com/Diaoul/subliminal/tree/dbbb1348a528baaff62418588cbffae3ac90a518) | 补充检索后核对 `src/subliminal/score.py`、`core.py`；MIT | 作品、季集、发行版本、帧率等匹配维度分开；本次先落实本地文件和分段约束，不将“同番号”当“同版本”，不凭下载量宣称同步匹配 |

### 现状核对

- `api.py` 自己创建 ProviderRegistry，`providers/base.py` 管理来源能力、并发、超时和冷却；
  `services/field_priority.py` 和 Repository 保留字段优先级、手工锁与快照。来源管理不依赖 Relay。
- 业务偏好、字段优先级、目录规则及播放站点已有本地文件存储；核心 `Settings` 仍有历史 `.env`
  兼容加载，本轮没有迁移实际配置，也不声称全部配置已统一。后续调整应继续采用文件优先原则。
- `services/strm_relay.py` 是 MDC 内部的 STRM 播放重定向实现，并非 Shadow Relay 项目依赖；
  播放／刷流接口和共享查询不需为本次配对修复变动。
- `services/jobs.py` 的通用执行器仍以进程内任务为主；`/api/tasks/{id}/retry` 只登记审计记录，
  不会自动重跑原动作。字幕补全有目录检查点，但仅处理主 STRM、目录内已有任意字幕即跳过；
  不将此等同于逐资产、逐版本的完整补全。这些是后续任务执行优化项。

### 已落地行为

1. 字幕先按完整媒体名匹配，比较做 NFC 和大小写归一；多个前缀都可匹配时由最长完整媒体名
   所属，同名实体视频和 STRM 并存时不猜所属。相邻编号、相邻片名不会因字符串前缀相同而配对。
2. 番号回退只接受完整番号加显式分段，分隔符差异可兼容，分段必须一致。同目录同分段有多个
   可能版本（包括无编号文件）时不回退；不再把无分段字幕自动塞给 CD1。未配对文件留在原处。
3. 改名保留 `.zh-Hans.forced`、`.en.sdh` 等已识别语言和辅助标记；未知后缀保守不配对。
   字幕软链接不会被跟随并搬走其目标；STRM 配对只读取文件名，不读取或访问远程媒体。
4. 不同字幕经归一后目标相同时，既有预览就显示冲突；执行在任何媒体移动前失败。
   无须新增审核页面，仍使用原计划 token、执行和撤销流程。
5. SubtitleCat 的“已存在”检查采用完整媒体名与字幕标记，邻号字幕或同名目录不再造成误跳过。
   下载内容必须包含有效 SRT 时间轴和正文，拒绝 HTML、空正文、倒序／逆向时间及超过 8 MiB 的
   内容；支持 UTF-8、带 BOM 的 UTF-16、GB18030 与 Big5，保留原字节。失败返回具体 `detail`，
   不安装、不记作“无结果”缓存。
6. 字幕使用同目录唯一临时文件，写完并 fsync 后以不覆盖的硬链接发布；若已有文件或其他写入
   抢先创建目标，返回 `exists` 并保留原内容。成功及失败均清理自己的临时文件。不支持硬链接
   发布的文件系统会明确返回 `error`，不降级成覆盖式写入。

### 验证与边界

- 新增离线测试涵盖邻号／邻片名、语言后缀、分段、STRM、版本歧义、Unicode、软链接、
  目标碰撞、四种整理模式及撤销、字幕编码／结构、下载并发目标保护与临时文件清理。
- 所有文件操作测试使用 pytest 临时目录；网络用 MockTransport。没有访问真实媒体目录，
  没有部署、APK 或其他发布包构建，未变更生产配置；没有 UI 改动。
- SRT 结构检查并不能证明内容语言、发行版、季集或音画同步；尚未接入资产时长比对。
  8 MiB 检查发生在响应下载后，不是流式下载内存上限。已有本地字幕不在本轮自动修复或重编码。
- 本轮不改变身份接受阈值、作品／文件分层、演员归一、手工锁、批量执行顺序及通用任务恢复模型。
  不对过往误配对文件执行自动迁移。跨项目需求无新增。

最终验证（包含远端已有播放更新 `7e6744f`）：`uv run --frozen python -m pytest` **800 项通过**；
`web/pnpm test` **64 项通过**，`pnpm check` 通过。本次涉及的 7 个 Python 源码／测试文件通过
Ruff 与严格 mypy（`--follow-imports=silent`，不宣称全仓静态检查已清理），`git diff --check` 通过。
仅保留已有 Starlette/httpx 弃用提示。测试工具自动产生的锁文件格式改写已撤销，未升级项目依赖；
测试临时目录已清理。
