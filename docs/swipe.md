# 刷流（Swipe / Tube）

MDC 网页、Media 和 HGhub 客户端插件共用按作品归组的播放队列。可只刷在线站点，或开启本地、网盘与在线混刷。

## 使用

「刷流 → 外站 → 选源」可按名称查找站点，单选、多选或对筛选结果全选。默认混刷使用已启用的原刷流站点和具备推荐能力的本地插件。影视仓只在选中后参与，沿用影视仓的启用、隐藏和检测结果。可以把三种来源放在一起刷。搜索只发给参与站点，单选站点时还可以按该站的分类浏览。

选源时，浏览器只记住能直接浏览的站点 ID，不保存搜索词。对有稳定标识的影片，刷流和站点详情在同一浏览器按分集共享续播位置。进度记录不保存分集链接或媒体地址。

上下滑动、按方向键或 J/K 换片，点画面可暂停或恢复。「连播」开启时当前条目播完切到下一张卡片。关掉后停在当前卡片。开启连播时，当前视频起播 800 毫秒后提前解析下一张，最多准备一张。后台、离线或浏览器报告省流量时不启动。不会创建第二个播放器，站点自身的探测仍可能读取少量媒体数据。多集影片可在标题下方切换线路和分集。卡片解析失败可原地重试。

「本库」保留原有的筛选、续播、详情和入库操作。本库作品与外站卡片使用独立身份。

「混刷」按作品交替展示片库和在线推荐。未选站点时，在线部分使用所有支持本次操作的已启用来源，包括影视仓。选源只限制在线部分，搜索词同时筛选片库。换一批会重置分页。一边结束后另一边可继续。上滑播放下一部，在当前卡片切换文件、网盘或站点，点「全部来源」看关联站点和分集。

### 同一作品有哪些来源

- 本地读取该作品名下、位于媒体库根目录内的 MP4、M4V 和 WebM。按设备号和文件号消除硬链接重复，保留不同文件。网页可加载同名字幕。
- 网盘读取已完成离线任务的 STRM 清单。要求导出目录、作品、后端、账号与目标目录相符，按后端和文件标识去重。支持 115 和 OpenList。未导出或缺少归属信息的网盘文件暂不加入。读媒体时重新校验归属，不直接打开用户填写的 STRM 链接。
- 在线站点优先使用手工关联。站点命名空间内完全匹配的外部 ID、完整番号、片名括号内的明确番号、片名前带分隔符且有清晰边界的番号和带分隔符的条目标识，只有指向同一个唯一作品时才自动归组。重名、相互冲突或一号多作时分别展示。没有明确归属的卡片按站点和条目 ID 区分。不会仅为找关联而把片库标题发给外站。
- 在站点影片详情展开「在片库查找」，找到作品后点「关联此作品」。点「解除关联」后会忽略该条目的自动匹配。手工关联保留站点和条目标识摘要，格式安全的稳定 ID 可用来重新取票。必须依赖临时页面地址的来源，需要再次浏览到该条目。自动关联随本次队列和近期结果生效，不修改作品元数据。
- 搜索后返回混刷，近期命中的同一作品仍可切换来源。最多保留 256 条视频记录，30 分钟后失效。重用前重新核对接口范围、所选站点、插件修订、票据、作品归属和手动解除记录。「片库」不补在线来源。多个版本来自同一站点时，用来源序号区分，切换时按稳定的来源 ID 定位。
- 从作品详情点「全部来源」查看可用版本，原播放入口保留 Emby、VOD 等选源策略。`local_only=true` 仍只读本地。混刷不把 Emby 深链、未下载的磁力和无法验证的远端地址当成直接可播文件。

## 在影视仓浏览站点

打开「发现 → 全部站点」，按名字或 ID 查找 HGhub 本地插件、刷流站点或已通过检测的影视仓来源。「发现 → 影视仓」保留原有仓库、分组、继续观看和收藏。站点浏览与刷流读取同一份目录，站点能力决定显示哪些入口。

- **首页与推荐**　首页保留横幅、横排、网格、列表及榜单等分区，可以翻页。支持分区列表的站点可点「查看更多」。推荐使用独立的刷流列表。
- **分类与筛选**　支持两级分类，按站点返回的条件单选、多选及排序。点「全部」清除一个条件，切换站点、分类或模式会清空旧条件。
- **搜索**　站内搜索可使用搜索筛选项。支持联想的站点在输入停顿后给出建议，支持热搜的站点在输入为空时显示热门词。
- **演员与标签**　「演员 · 标签」汇总当前已加载卡片的演职员和标签。详情中也可以点名字或标签。优先打开同名分类，否则按站点能力搜索或只筛选已加载的卡片。原影视仓的作品详情也支持从演员、导演和标签跳转到仓库搜索。
- **详情与播放**　读取简介、年份、评分、演职员、标签、相关推荐和分集。打开详情不会自动解析视频。点击播放或选集才会建立播放会话，沿用影视仓的线路切换和连播控件。
- **图文**　独立显示文章列表、作者、摘要、正文、图片、配套视频和关联影片。正文只呈现文本、标题、引用和经验证的图片，脚本、样式、嵌入内容和事件属性不会进入网页。文内图片沿用插件的主机白名单。
- **刷这组**　将站点、分类、筛选、排序、搜索或分区条件带入全屏刷流。返回后继续看原来的列表。「站点详情」会暂停当前影片。关闭详情后回到原卡片，之前正在播放的影片会尝试恢复播放。

已启用的原刷流站点以侧车返回的字段为准，缺少详情时保留卡片信息和正片入口。影视仓从站点可用的 CMS 元数据里读取演员、导演和标签。不会为缺失字段编造演员、图文或筛选条件。

## 在 HGhub 里刷 MDC

1. 在 MDC 的「源管理 → 分组与发布」或「刷流 → 外站 → 选源」中点「下载 HGhub 客户端插件」，或取仓库中的 [mdc-swipe.js](../web/src/plugins/mdc-swipe.js)。将单个文件导入支持 HPP 1.0 的 HGhub。这个文件只在客户端使用，和下方放进 MDC 数据目录的站点模块用途不同。
2. 启用「MDC 刷流」。考虑到现有站点的内容范围，插件声明了 `mature`，可能默认隐藏。打开插件登录页，填写自己的 MDC HTTPS 根地址（含反向代理子目录，例如 `https://example.com/mdc`）与现有移动端令牌。地址应直接到达 Media API，不能依赖网页登录或重定向。自建服务还要符合 [HGhub 的宿主网络规则](https://github.com/Minireel/HGhub/blob/main/docs/plugin-protocol/03-host-rules.md)。
3. 需要私人片库时，在登录页选填项输入 `MIX`。留空只访问在线站点。开启后首页和信息流可混刷，在分类里可单独选「私人片库」。单选站点时仍只读该站。客户端插件 1.2.1 保留信息流，并提供首页分区、分区更多、按站点的分类树、筛选与排序、搜索联想与热搜、详情、分线路选集和图文。没有独立首页时使用推荐列表。受保护的图片需要请求头，客户端图文用首张正文图或原封面作封面并显示纯文字正文，保留文内视频和关联影片。要按原顺序看所有配图，可使用 MDC 网页。更新已有安装时用新文件覆盖同 ID 插件。
4. 插件只向填写的 MDC 服务发送移动端令牌，登录后仅保存有时限的刷流凭据。根据 [HPP 存储约定](https://github.com/Minireel/HGhub/blob/main/docs/plugin-protocol/04-host-api.md)，插件存储是明文，限在可信设备使用。退出时清空本地状态并请求服务端撤销，离线退出时服务端会话在到期后失效。媒体 ID 按服务地址、站点和影片 ID 生成。客户端只缓存一小时的卡片票据，过期、服务重启或来源变更后请从列表重新进入。

## 统一刷流接口

Web 前缀为 `/api/swipe/v1`，沿用 MDC 网页会话。Media 前缀为 `/api/media/v1/swipe`，在移动能力列表中声明 `swipe_v1`。Media 对目录、卡片、封面、清单和分片都要求 Bearer 凭据，支持移动端令牌或仅限刷流的临时会话。服务器返回的资源路径相对于应用根目录，前端在反向代理子目录下用 `appUrl` 补齐前缀。两个入口的分页游标和播放会话隔离。

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/sites` | 返回 `sites` 和不可用来源或目录数量 `unavailable`。站点提供 `id`、`kind`、`name`、`version` 和 `capabilities` |
| GET | `/categories?site=hpp%3Asample.cms` | 返回该站点的分类数组，每项含 `id` 和 `label` |
| POST | `/home` | 传 `site` 和可选 `cursor`，返回站点首页分区、布局、卡片和 `nextCursor` |
| POST | `/filters` | 动态分类筛选传 `site` 与 `category`，搜索筛选只传 `site`。静态筛选跟随分类返回 |
| POST | `/suggest` | 传 `site` 和 `query` 获取搜索联想，省略搜索词获取热搜 |
| POST | `/feed` | 读取卡片。空对象为默认混刷。支持 `sites`、`query`、`category`、`filters`、`sort`、`section`、`limit` 和 `cursor` |
| POST | `/articles` | 传 `site` 和可选 `cursor` 获取独立图文列表 |
| POST | `/detail` | 传卡片的 `site` 和 `ticket` 获取详情、`episodes` 和 `related`。图文还可返回 `blocks` 和 `linked` |
| POST | `/resolve` | 传当前卡片的 `site`、`ticket`，可加 `selection` 和 `reason`。返回 `episodes`、`chosen`、`qualities` 和 `expiresAt` |
| POST | `/queue/page` | `mode` 可选 `mixed` 或 `library`。传 `seed` 固定本轮顺序，支持 `/feed` 的筛选，指定 `workId` 时只查这部作品 |
| POST | `/queue/detail` | 用作品票据取来源、可用分集和原站卡片。缺失分集的站点按需展开 |
| POST | `/queue/resolve` | 传 `ticket`、可选 `selection` 与 `reason`，返回所选版本及线路。显式选源不会跳到其他来源 |
| GET、HEAD | `/queue/file/{ticket}/{source}` | 按授权范围读取本地或网盘文件，支持 Range。播放地址、海报和分片按响应路径访问 |
| POST | `/queue/link` | 仅网页。传 `site` 与 `ticket` 查询归属。传 `workId` 绑定，另加 `unlink: true` 解除 |

`queue_v1` 表示支持按作品混刷。返回卡片的 `site` 为 `queue` 时走 `/queue/detail` 和 `/queue/resolve`，其余卡片沿用原站接口。下一页原样带上 `nextCursor`、原筛选、页大小和种子。游标和作品票据最多有效一小时，缓存容量有限。已归组的作品在当前队列去重窗口内只出一张卡，后续页遇到新的站点版本可重新打开详情。网盘和线上线路都由 MDC 中转。

仅 Media 提供 `POST /api/media/v1/swipe/session`。使用现有移动端 Bearer 令牌调用，响应含 `token`、`ttlSec` 和 `library`。仅显式传 `?library=true` 时授予队列读取权限。普通临时会话无法读取队列、海报或文件。把临时令牌放在 `Authorization: Bearer REPLACE_TOKEN` 中即可调用刷流接口。临时会话不能读写其他 Media 接口，也不能签发新会话。使用该临时令牌调用 `DELETE /api/media/v1/swipe/session` 可撤销当前会话。最多保留 64 个会话，期限 24 小时，服务重启或轮换移动端令牌后需重新登录。会话、游标、票据和代理资源保存在当前服务进程，多进程部署需要将同一客户端请求分配给同一进程。

新增的首页、动态筛选、联想和图文接口仅用于具备对应能力的 `hpp:` 站点。普通分类与详情可供三类站点使用。图文含可播放分集时可直接用原卡片票据调用 `/resolve`。分页时将 `nextCursor` 原样传回同一入口和站点。

例如，单选一个插件站点，使用它提供的分类、筛选选项和排序标识。`filters` 的值一律是数组。搜索筛选改传 `query` 并去掉 `category` 和 `sort`。浏览首页分区的完整列表只传 `sites` 和 `section`。

```json
{"sites":["hpp:example"],"category":"movie","filters":{"region":["east","west"]},"sort":"latest"}
```

先从目录选取真实 ID。下例中的站点均为示意值。

```json
{"sites":["tube:demo_a","hpp:sample.cms","tvbox:REPLACE_ID"],"query":"示例","limit":12}
```

- 不传 `sites` 或传空数组使用默认混刷。ID 前缀隔离同名来源。选择不可用站点不会扩大搜索范围。单站分类与关键词互斥。每批默认 12 条，最多 48 条。
- 以 `(site, id)` 标识影片。响应含 `items`、`nextCursor`、`hasMore` 和失败站点 `failures`。翻页保持站点顺序和筛选条件不变，将上次的 `nextCursor` 原样放进 `cursor`。空页仍可能有下一页。游标在内存中保留最多一小时、128 份，失效后从首批重新开始。
- 每轮最多并发请求六个站点，按站交错出卡并保存各自的未发卡片和上游游标。有站点返回卡片后，另给其余站点约一秒钟。慢站移到后续轮次再试一次。单选时给该站完整的读取时间。
- 起播时从列表复制 `site` 和 `ticket`，不向接口传上游 URL。按需提前解析时可传 `reason` 为 `preload`。换集时再传从 `episodes` 选择的 `id` 和 `playlistId`。客户端根据 `mime_type` 播放 `qualities` 的同源地址，刷新时保留选集，改传 `reason` 为 `refresh`。不要把临时地址或票据用作持久化编号。

```json
{"site":"hpp:sample.cms","ticket":"REPLACE_TICKET","selection":{"playlistId":"1","id":"2"},"reason":"play"}
```

## 增加来源

- **原刷流站点**。侧车的启用目录直接参与选源和默认混刷，保留既有解析、站点开关和熔断逻辑。无需再维护一份随机站点白名单。演示源和停用站点不参与。
- **影视仓**。在 TVBox 页面或通过已有的 `tvbox.import` 能力添加站点。通过检测并启用后可从选源面板中的「影视仓」选择。复用现有分集、备用线路和媒体会话。
- **本地插件**。使用下面的 HPP 子集独立实现站点适配，页面和统一接口都无需增加站点分支。

### 本地 HPP 来源

1. 参考[自写的 JSON CMS 示例](dev/swipe-source.example.js)，将模块放入 MDC 数据目录下的 `swipe-plugins/<id>.js`。文件名须与 `meta.id` 一致。示例为 `sample.cms.js`。按站点实际情况设置允许的分类 ID。
2. 在现有 `playback-sites.local.json` 中合并 [swipe_plugins 示例](dev/playback-sites.example.json) 里的字段。配置 `id`、`enabled`、`hosts`，需要时填 `endpoint`。在允许列表中分别列出接口、图片和播放 CDN 的准确主机名。示例默认停用，确认使用的站点后再开启。声明 `meta.mature` 的来源还需要明确打开该项的 `allow_mature`。真实配置与模块均留在本地。
3. 打开「选源」并刷新站点。目录按文件与配置版本重新识别，替换模块或停用后旧播放票据失效。新站点应附脱敏的离线数据，覆盖正常列表、非法输入、上游结构变化、分页和播放。
4. [离线测试插件](../tests/fixtures/swipe/sections.js) 示范两级分类、演员和标签分组、分区、搜索、图文及详情字段，媒体仅用于模拟测试。客户端按方法识别 `home.getSections/listSection`、`catalog.getCategories/list/getFilters`、`search.search/getFilters/suggest/trending`、`articles.list/getDetail` 和 `media.getDetail/resolvePlayback`。
5. 推荐优先调用 `feed.list`，缺少时平铺 `home.getSections` 的分区。支持 `catalog.getCategories/list` 和 `search.search`。卡片提供 `entryEpisodeId` 时直接调用 `media.resolvePlayback`，其余通过 `media.getDetail` 的播放列表选集，跳过锁定集与花絮。只接受 HLS 或普通视频媒体流。

实现对照 [HGhub 的 HPP 1.0 草案](https://github.com/Minireel/HGhub/tree/main/docs/plugin-protocol) 和 [Stremio 的资源声明](https://github.com/Stremio/stremio-addon-sdk/blob/master/docs/api/README.md)。MDC 自行实现宿主、调用协议和适配层，没有内置第三方站点脚本或自动下载订阅。宿主提供 `hg.endpoint.current`、`endpoint.url`、`PluginError`、环境信息、匿名 HTTPS GET 和 HEAD、按完整地址授权的 POST、白名单请求头、查询参数、文本、JSON 和字节响应。相对地址按配置的 endpoint 解析，仍逐次检查允许的主机。模块可使用以下能力。

- `hg.html.parse` 解析静态标签和属性，支持标签、ID、类、属性条件、子代、后代和逗号选择器。支持节点遍历、文本和原始片段。不会执行页面脚本或加载子资源。没有完整 HTML5 容错和 CSS 伪类支持。
- 常见 HTTP URL 的只读解析、UTF-8、十六进制、Base64 和 URL 安全字母表。`hg.settings` 读取插件默认值与站点登记中的 `settings` 标量配置。
- 插件可用 `cache: { ttlSec: 30 }` 复用短期有效的 GET 文本或 JSON。只缓存状态码 200 的完整响应，单条最多 512 KiB，每个模块修订最多 32 条、合计 2 MiB，最长 60 秒。显式刷新跳过旧缓存。POST、字节响应和范围探测不缓存。
- `hg.storage` 提供限量 JSON 内存缓存，按模块修订隔离，默认一小时，最长一天。模块被淘汰或服务重启会清空，不能用于持久登录。单个模块最多缓存 256 键、256 KiB。
- macOS 和 Linux 提供 `hg.crypto.digest` 及 `randomUUID`。摘要支持协议指定的 MD5、SHA-1、SHA-256 和 SHA-512，单次输入最多 256 KiB。
- 依赖登录、Cookie、专用加解密、WebView、独立解析器、资源变换或直播的来源仍需单独适配。

### 查询接口和播放主机

`hosts` 只填普通 HTTPS 主机名。可选的 `media_hosts` 只用于播放、HEAD 和从第 0 字节开始的有界探测，可按 `video.example.com:8443` 登记非默认端口。端口必须完全一致。主清单、子清单、分片和重定向可能落在不同主机，每个都需要登记。主机解析到非公网地址时停止请求。每次连接重新校验整组 DNS 结果，同一出口和主机下优先使用最近一分钟成功的节点，降低超时节点的优先级。插件 GET 超时最多重试一次，播放中转只在收到响应头前超时才重试。两次请求共用原有的总时限。HTTP 拒绝、校验失败和 POST 不触发重试。

在 `playback-sites.local.json` 顶层用 `"swipe_proxy_sites": ["sample.cms"]` 指定需要使用服务端 HTTP CONNECT 代理的插件 ID，默认全部直连。选中的站点从列表、只读查询、封面到播放清单和分片使用同一出口。代理地址只从服务端读取，缺失或无效时选中站点不可用。仍逐跳验证允许主机、公网 IP 和 TLS 证书。修改出口会使该站旧票据失效。

`read_post_urls` 默认空。仅加入核实过的只读查询接口，包含固定查询串且不含凭据。支持表单、JSON 对象或字符串，编码后最多 64 KiB。301、302、303 只继续发送无正文 GET，307、308 不转发。宿主无法判断一个业务接口有无写入副作用，不要登记注册、登录、写入或通用操作入口。允许范围或查询地址变化会使旧票据失效。

```json
{
  "id": "sample.cms",
  "hosts": ["example.com"],
  "media_hosts": ["video.example.com", "segments.example.com"],
  "read_post_urls": ["https://example.com/catalog?mode=list"],
  "enabled": false
}
```

本地目录最多读取前 100 项插件配置，插件限本机配置的单文件模块。每次调用由独立 QuickJS 子进程处理，网络请求由父进程校验和执行。单模块不超过 2 MiB，JS 堆上限 48 MiB。单次调用最多 12 轮、共 28 个请求，每轮最多 4 个并发请求。各请求结果按顺序回填，个别失败由插件决定是否保留其他分区。每个响应最多 2 MiB，传入子进程的响应合计最多 12 MiB。业务调用总时限 12 秒。重定向及媒体资源请求逐跳检查地址与站点允许范围。不会转交浏览器 Cookie 和认证头。仅安装自己信任的代码，进程隔离不能替代操作系统级沙箱。

## 旧侧车与兼容接口

部分来源需要 Chromium 渲染。Linux 下以 root 启动侧车时，渲染子进程通过 `/usr/bin/setpriv` 使用非特权身份、独立临时目录和精简环境，保留 Chromium 沙箱。容器需支持用户命名空间，并安装 util-linux。未安装时仍可使用静态来源。

| 层 | 说明 |
|---|---|
| SPA `?view=swipe` / `/mdc/swipe/` | 全屏竖滑，可切换「外站」「本库」「混刷」 |
| FastAPI 旧版 `/api/swipe/*` | 除上述 v1 路由外，反向代理到 `SHADOW_MDC_SWIPE_UPSTREAM_URL` 所指向的 Node 侧车 |
| Sidecar `services/swipefeed/` | 原 swipefeed-web 精简：`feed` / `search` / `resolve` / `hls` / `stream` / `sites` / circuit |
| 站点配置 | `SWIPEFEED_DATA_DIR`（NAS：`shared/data/swipefeed/site-settings.json`），**永不进 Git** |
| 播放 | 共用 `InAppPlayer`：按线路提供的 MIME 和同源媒体路径播放 |

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `SHADOW_MDC_SWIPE_UPSTREAM_URL` | `http://127.0.0.1:8791` | sidecar 根 URL；空则 `/api/swipe/health` 报 unset |
| `SHADOW_MDC_SWIPE_PROXY_TIMEOUT_SECONDS` | （config） | 代理超时 |
| Sidecar `PORT` | `8791` | supervisor 模板 |
| Sidecar `SWIPEFEED_BROWSER_API_PREFIX` | `/api/swipe` | 改写 playlist 里的媒体 URL 前缀 |
| Sidecar `SWIPEFEED_DATA_DIR` | 见 supervisor | 本地 site-settings / sessions |

## 保留的旧版 API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/swipe/health` | sidecar 可达性 |
| GET | `/api/swipe/feed` | tube 列表 |
| POST | `/api/swipe/resolve` | 单条解析直链 |
| GET | `/api/swipe/hls` / `/stream` | 媒体代理（Query `u` + 可选 `r` Referer） |
| GET | `/api/swipe/sites` 等 | 站点/设置/circuit（与 sidecar 一致） |

本库播放仍用 `GET /api/works/{id}/play`；可播 m3u8 由前端 `swipeMediaProxyUrl` 包一层再进 `InAppPlayer`。

## 部署

`scripts/nas/deploy-mdc.sh` 会：

1. `npm ci` 安装 `services/swipefeed` 依赖  
2. 安装/更新 `/etc/supervisor/conf.d/shadow-mdc-swipefeed.conf`  
3. 确保 `shared/data/swipefeed/`；若无 `site-settings.json` 则从遗留 `/data/project/swipefeed-web/data/` 拷贝  
4. 重启 sidecar 并探测 `/api/swipe/health`

首次部署请在 `/data/project/.secrets/shadow-mdc/environment` 增加：

```bash
SHADOW_MDC_SWIPE_UPSTREAM_URL=http://127.0.0.1:8791
```

（未设时 Python 默认值已是该地址。）

## 合规

- 成人白名单 + 未成年/李宗瑞等排除：沿用 playback / 站内规则；勿新增 VIP/解锁绕过。  
- 真实站点 URL、cookie、token **只**放 NAS/本机 local 文件。  
- AUTH/OIDC 与主站相同；服务 Bearer 用于 `/api/skill/v1`、`/api/intake/v1` 和 `/api/operator/v1`。

## 与独立 swipefeed-web

生产可继续跑 `:8790` `/swipefeed/` 作对照；新入口是 `/mdc/swipe/`。确认稳定后可再停独立应用。

## 切片与解析生命周期

- 切换卡片、模式或退出页面会取消对应的旧播放解析，迟到的结果不会覆盖当前选择。
  本库播放在滑到其他卡片、切换筛选或打乱顺序时停止。
- 追加下一页只更新列表，不重启当前卡片的播放解析；同页和跨页按站点与规范化 ID 去重。
  分页失败后暂停自动追加，通过「重试加载」恢复，已有卡片继续可用。
- 成功解析的会话在页面内缓存至标明的截止时间，最长 5 分钟、最多 48 条；空结果和错误不缓存，返回卡片时可重新解析。

前端离线回归测试在 `web/` 执行 `pnpm test`，覆盖分页、取消、乱序响应、缓存过期与容量限制。
