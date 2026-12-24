# 使用指南

## 本地运行

安装 Python 3.12、uv、Node.js、pnpm 与 just，然后执行：

```bash
just setup
just dev
```

浏览器打开 `http://127.0.0.1:5173`。已有文件时，进入「整理 → 扫描与整理」创建媒体库，填写影片目录后扫描。只有影片线索时，进入「收集 → 添加资源」用番号、详情页或外部 ID 建档。只浏览在线内容时可直接进入「发现」。完整入口见[功能分区](library-sites-and-swipe.md)。

创建媒体库时不需要选择主分类。扫描器逐文件自动判定：JAV 只接受成功提取的标准番号或专用编号；目录中的
`JAV`、`Japan`、日本、有码和无码只是结构标签，不参与无番号内容分类。其它无番号内容再结合附近目录中的
国产、麻豆、探花、韩国、欧美等关键词和标题文字特征分类，不使用媒体库名把内容强制归为 JAV。

扫描跳过 `backdrops`、`trailers`、`extras`、`featurettes`、`interviews`、`scenes`、`shorts`、
`behind the scenes` 和 `deleted scenes` 等辅助视频子目录（名称完整匹配、大小写不敏感），避免
把主题视频、预告和花絮登记为正片。名为 `Extras collection` 的目录仍会扫描；直接选为媒体库根的
目录仍按用户指定扫描。该过滤不删除既有资产记录或源文件。

要在本地片库扫描中跳过整个目录，可在该目录内创建普通文件 `.nomedia`、`.tmmignore` 或零字节的 `.ignore`。
标记对媒体库根和子目录都生效，移动后的清理计划也会跳过被标记的目录及其子目录。
标记保留已有资产、作品关联和播放入口，移除标记后再次扫描即可发现新文件。
MDC 仅支持 Jellyfin 的空文件用法，含通配符等规则的 `.ignore` 及标记软链接均不生效。
参见 [tinyMediaManager 扫描设置](https://www.tinymediamanager.org/docs/movies/settings)、
[Kodi 目录排除](https://kodi.wiki/view/Updating_or_removing_videos#Exclude_Folder) 和
[Jellyfin 扫描排除](https://jellyfin.org/docs/general/server/media/excluding-directory/)。

媒体根目录不可用时扫描报错并保留登记记录；部分子目录读取失败也会记录错误。当前扫描不根据
本轮缺少文件自动删除登记记录。尚未绑定物理卷身份，挂载点仍存在时不能据此识别是否换了磁盘。

## Docker

```bash
cp .env.example .env
MEDIA_PATH=/path/to/media docker compose up -d --build
```

容器内媒体根目录是 `/media`。创建媒体库时应使用容器路径，而不是宿主机路径。

## 片库浏览

- **分类**按标签树逐层浏览，分组也是高层节点。图卡展示封面、名称和包含下级的去重作品数，支持名称／别名搜索、按作品数或名称排序，以及仅显示有作品的分类。
  未配置封面的分类仍可浏览，库内新增标签也会自动出现。点击高层卡片浏览下级，点「查看全部」进入整棵子树的作品；具体标签卡片直接进入作品并清除旧筛选。
  「作品 → 片单与资料工具 → 标签字典」可以搜索上级并调整节点位置，改名和移动保留既有标签 ID；作品仅保存实际标记的标签。
- **演员**按页读取轻量档案，支持姓名／别名搜索、按作品数或姓名排序，以及仅显示已关注演员。
  演员和分类列表均支持页码、上一页／下一页、每页 24／48／96 项；页数较多时可输入页码直接跳转。
  当前浏览器标签页会记住搜索、排序和页码，从详情返回时继续原列表；更换筛选或每页数量时回到第一页。
- **作品**使用游标继续加载，显示已加载数量和总数；失败时可原位重试，保留已有卡片。
  作品和分类统计可分别重试，统计读取失败不阻断作品浏览。按 `Ctrl/Cmd + K` 可聚焦列表搜索。
  内容体系、作品类型、题材、形式、音轨语言、字幕语言和制作地区在作品列表中组合筛选；详情页可编辑，分类项可在「片单与资料工具 → 分类字典」新增或改名。

### 按番号找片和整理片单

在「作品」里搜索 `ABC-012`，也可以输入 `abc012`、`ABC 012` 或 `ＡＢＣ＿０１２`。
片名、原名、演员和机构仍按文字检索。想按一张外部清单核对库内作品时，用「我的片单」里的批量添加更准确。

1. 打开「作品 → 片单与资料工具 → 我的片单」，新建或选择一个手选片单。
2. 将番号粘贴到「按番号批量添加」。每行一个，也可以用逗号、分号、顿号或制表符分隔，每次最多 500 个。
3. 点「匹配并加入片单」。已有成员保留原顺序，唯一匹配的新作品按首次出现的顺序追加。重复项只保留一份。
   未匹配的番号留在输入框里，可展开查看库内缺失、重号和不支持的格式。此操作只查当前片库，不会下载或新建作品。
4. 在列表中按片名查找、移出作品。清空片名搜索后可以跨页调整顺序，每页展示 50 部。点「保存片单及顺序」写入。

批量匹配以库内主番号为准，保留前导零和版本尾字母。`ABC-012`、`ABC-12` 和 `ABC-012A` 分开核对。
在同一编辑器内切换片单时，未保存的名称、顺序和待匹配编号会随片单保留。刷新页面或离开编辑器前请先保存。
动态片单仍由筛选条件决定成员。其他客户端修改片单后，网页会阻止旧版本覆盖或删除最新内容。

## 识别方式

- 有番号的 JAV：文件名保留番号，例如 `SSIS-123.mp4`。
- FC2、HEYZO 与无码日期号：支持常见文件名格式。
- 国产长尾或无番号内容：用标题搜索，或把作品详情页 URL 填入人工识别框。
- 欧美场景：配置 ThePornDB Token 后可使用 oshash；也可用标题、来源 URL 或 provider ID。
- 不确定结果：候选停留在审核队列，确认后才创建正式作品。

候选明确返回另一个番号时，即使 URL、来源 ID、指纹或描述字段相同，也会记录 `code_conflict`
并阻止自动接受。冲突比较允许常见分隔符、全角字符和补零差异；已有自动接受规则保持原样。
本地 NFO 与文件识别番号冲突时不导入该 NFO，也不采用其锁定字段或相邻封面；扫描错误会列出
期望和实际番号，文件名候选仍可继续处理。没有番号的 NFO 沿用原导入规则。
影片标题可用 `title`、`name` 或 `localtitle`，简介可用 `plot`、`review` 或 `biography`。
每组采用影片节点下最后一个非空值。有效的 IMDb、TMDb 和 TVDb 标识会随 NFO 导入和导出，
同一来源优先读取带类型的 `uniqueid`。导入的标识仅保存在旁车资料中，不会直接用于合并作品。

首次扫描和常规重扫遇到损坏的 XML、未知编码或非影片根元素时，扫描报告会给出 NFO 路径和原因。
修正 NFO 后执行增量扫描即可重读。替换已有缓存的海报或背景图时，如果新图片无法解码，扫描会报告文件路径，并保留原图缓存。
混放多部作品时，请使用与媒体同名的 NFO 和带片名的海报，例如
`SSIS-123.nfo`、`SSIS-123-poster.jpg`。

扫描先保存可追溯的 `local-path` 候选。标题优先使用文件名；`V (1)`、`v2`、纯数字、
`1(16)` 等通用名称会逐级查找最近的有效目录。例如
`Dragon's (@DragonLLLLL) 推特合集/V (2).strm` 会得到 `DragonLLLLL_2` 识别线索。执行“识别并优化媒体”时，
无番号文件先按这个标题搜索在线来源；没有可接受结果时自动形成 China 分类的本地作品。
`有码/河北彩花/[SONE-118]/SONE-118A.strm` 与 B 分段会提取同一番号，一次查询命中后关联到
同一个 Japan/JAV 作品，并把河北彩花作为目录演员线索。

媒体库卡片的“识别并优化媒体”会分别按规范化番号和优化标题去重查询，并优先轮转到最久未处理的资产。
有番号作品只有精确候选达到自动接受阈值才进入作品库，失败继续待确认；无番号作品在线无可接受结果后按本地
标题、演员和自动分类入库。界面会分别报告“在线识别”和“本地优化”数量。

公开网页可能出现地区限制、登录要求或反自动化挑战。来源失败会单独记录，不会阻断其它来源；项目不尝试绕过访问控制。

## STRM 文件

媒体库会扫描 `.strm`。文件应是 UTF-8、带 BOM 的 UTF-16 或 GB18030 文本，首个非空、非注释行是媒体地址；
单文件上限 64 KiB。支持 HTTP(S)、RTSP、SMB、`plugin://`、绝对路径和相对路径等常见定位符。

扫描只读取 `.strm` 文本，不连接播放地址，不下载媒体，也不把播放地址当作详情页刮削。
文件名是 `001.strm` 之类通用名称时，会尝试使用目标 URL 的文件名或父目录作为标题。
保存到数据库和界面展示的地址会移除账号、密码、签名参数和 URL 片段。

### 115 离线 → STRM 导出

设置 → 115：开启“离线完成后写 STRM”并填写输出根目录后，离线任务完成时会按
`{根目录}/{番号}/` 导出：先写 `poster`/`fanart`，再写 `{番号}.nfo`，最后写 `.strm`；
每个文件都先写临时文件再原子改名，Emby 实时监控不会看到半成品目录。多分段作品命名为
`{番号}-cd1.strm`、`{番号}-cd2.strm`。遍历 115 目录时每次请求间隔约 350 ms + 随机抖动。

- **OpenList 模式**（默认，原有行为）：`.strm` = `{URL 前缀}/{115 路径}`。
- **302 中转模式**：`.strm` = `{对外地址}/api/strm/play/{115 file_id}[?token=…]`。本服务收到播放请求后
  用播放器同一 User-Agent 向 115 取直链并 302 跳转。直链失败时尝试 115 播放/转码地址。
  没有 User-Agent 的播放器由 MDC 使用同一个备用 User-Agent 取链并转发正文，支持 HEAD、单段 Range 和 HLS。
  设置了令牌时必须携带正确的 `token`，否则返回 403。建议仅在局域网暴露。
- 修改对外地址、令牌、模式或前缀后，会按目录内 `.shadow-strm.json` 记录的 file_id **原地重写**
  现有 `.strm`，不重新导出；也可点“按当前设置重写 STRM”。
- 修改**输出根目录**后，会把旧根目录下带 `.shadow-strm.json` 的导出目录按原相对路径**迁移**到新根目录
  （同盘直接改名；跨盘先复制到隐藏临时目录再改名，最后删旧目录），然后按当前设置重写 `.strm`。
  新根目录已存在同名导出时不覆盖，记为冲突保留在旧位置；非本服务生成的文件不动。Emby 收到旧路径
  `Deleted` + 新路径 `Created`。也可 `POST /api/pan/strm/migrate {"old_root": "..."}` 手动迁移。
- 删除对账（默认每 24 小时，可点“立即删除对账”）：某目录对应的 115 文件全部确认不存在时，
  删除本地导出目录并通知 Emby；网络错误或限流视为“未知”，不会删除。
- Emby 通知：在“Emby / Jellyfin”卡片填写 Base URL 与 API Key 并启用后，导出/重写/删除的路径会
  防抖（默认 5 秒）后合并为一次 `POST /Library/Media/Updated`。Emby 容器看到的路径与本机不同，
  填写“Emby 看到的 STRM 根目录”做映射。待通知路径持久化在 `data/pan/emby-notify-queue.json`
  （按路径合并、带版本号），发送失败按指数退避重试，重启后继续；保存媒体服务器设置或
  `POST /api/pan/strm/notify/retry` 会立即重试。增量导出只发路径通知，**从不**退回全库 `Library/Refresh`
  （整理批量应用后的通知也走同一队列）。
- 限流：所有 115 请求共用一个进程级 Retry-After 闸门（OpenList 另一个）；任一请求收到 429 或
  `Retry-After`，其它请求都会等到截止时间（期间再次 429 会顺延）；没有 `Retry-After` 的 429 按
  1/2/4… 秒退避。当前剩余等待时间见 `/api/pan/strm/status` 的 `rate_limit`。
- 删除对账在独立后台任务中运行，长时间对账不会阻塞离线任务轮询与导出。
- 增量写入：重复导出时逐个比较 poster / fanart / NFO / `.strm` 的字节，内容未变的文件不重写（不改
  mtime），整次导出没有变化时也不发 Emby 通知；有变化的文件仍按图片 → NFO → `.strm` 最后的顺序写。
- 配置硬校验：302 中转模式缺少输出根目录或对外地址（须为 http(s) 绝对地址），或启用了 Emby 通知却没填
  “Emby 看到的 STRM 根目录”时，拒绝导出 / 重写 / 迁移，离线任务行和设置页会显示缺哪一项，不会写出半配置的
  媒体库（`GET /api/pan/settings` 的 `strm_config_errors`，`/api/pan/strm/status` 的 `config_errors`；
  `POST /api/pan/strm/rewrite` 返回 400）。
- 配额：播放时 file_id → pick code 优先从本地 `.shadow-strm.json` 读取，只有 pick code → 直链（downurl）
  这一次走 115 API 限流闸门；导出前下载海报等小图片走单独的短超时（15 秒）、有限次重试（2 次，只重试网络
  错误和 408/429/5xx）通道，不占 115 / OpenList API 闸门。
- 鉴权：并发的 115 token 刷新 / OpenList 登录合并为一次请求。115 明确拒绝 refresh token、OpenList 拒绝
  API 令牌或用户名密码（错误密码、需要 OTP 等）时，立即清除失效的令牌，状态显示“需要重新登录”
  （`needs_relogin`），不再循环重试；重新扫码 / 导入 token / 重新填写 OpenList 凭据后自动解除。网络错误、
  限流和服务端故障不会清除凭据。

订阅自动离线每次检查开始时取一个截止时间，按页（每页 25 个）处理截止时到期的**全部**目标，而不是每次只
处理一小批，夜间不会积压；到期 = 从未检查过，或上次检查早于截止时间 10 分钟以上。每处理一个目标都保存
断点，中途重启后沿用原截止时间继续，已检查过的不重做；只有访问了磁链来源或提交了离线的目标之间才按
2 秒节奏间隔。订阅页分开显示“按偏好搜磁链中”（还没有符合偏好的磁链，或网盘未就绪）和“已加入 115 离线”
（离线任务进行中或已完成）的数量。新增演员订阅时会初始化
游标（默认回看 7 天；若该演员所有已知作品都在近 120 天内，视为新人并回看到其出道作），避免漏掉出道作。

## 网络磁盘

- Windows 可填写已连接的盘符路径（如 `Z:\媒体`）或 UNC 路径（如 `\\server\share\媒体`）。
- 服务进程必须能使用相应共享凭据；浏览器当前用户能访问并不代表后台服务账号也能访问。
- Linux/macOS 和 Docker 应先把 NFS/SMB/WebDAV 挂载为本地目录，再把挂载路径添加为媒体库。
- 只读共享可以扫描和识别；移动、复制、整理与写 NFO 需要写权限。
- 断开的子目录会出现在扫描错误列表中，不会丢弃已经扫描成功的资产。操作系统级网络超时仍可能使一次目录访问等待较久。

## 无番号别名

“媒体库”页面的“无番号别名规则”可以维护三组 JSON 映射：`studios`、`series` 和 `actors`。
键是文件名或目录里可能出现的别名，值是希望保存的规范名称。保存后重新扫描即可更新线索，例如：

```json
{
  "studios": {"杏吧原创": "杏吧传媒"},
  "series": {"小宝": "小宝探花"},
  "actors": {"人物别名": "规范姓名"}
}
```

匹配最长别名并去重。别名增加候选评分和内容族路由；无番号在线无结果时也用于规范本地作品信息。
“演员库”以 Actor 与 Work 的多对多关系汇总演员、创作者别名、分类和关联作品，并展示演员代表图与作品海报。已知演员名会在下一次扫描时自动加入演员别名匹配，
辅助识别通用文件名所在目录。演员知识独立保存在 `data/actor-catalog.json`，新作品只做合并；清理扫描、候选、
任务或测试作品数据库不会删除演员库。仍可在待确认资产上输入更准确标题或创建人工候选进行纠错。

非 JAV 演员和独立创作者使用单独的 `data/non-jav-actors.json` 词库，不会混入上述 JAV 演员作品库。词库保存
规范姓名、别名、平台分组、地区分类和允许自动匹配的安全名称，可用
`python scripts/import_non_jav_actors.py <名单.txt>` 从 Markdown/CSV 混合名单重新整理生成。扫描时它只作为本地
路径和文件名的演员证据，不会把无番号内容误标为 JAV。

前端“演员库 → 非 JAV 演员名单”直接管理这份词库，可维护规范名称、别名、分组、分类、简介和备注，并上传
本地头像；头像保存在 `data/actor-images/`。 词库条目可通过 `image_file` 指向该目录中的文件（上传接口使用姓名 NFKC casefold 的 SHA-256 加扩展名）。可运行 `python scripts/seed_non_jav_placeholders.py` 仅拉取公开真人照片（Wikipedia / Wikidata-Commons，以及配置了 `SHADOW_MDC_THEPORNDB_TOKEN` 时的 ThePornDB performer 图）；默认路径不再生成 identicon / 纯色占位图。没有真人照片时 `image_file` 留空，界面用 CSS 显示姓名缩写；之后可在演员库中上传替换。待确认页面的“确认多级目录的演员”可以从当前叶子目录向上选择
真正的演员层级，并把演员应用到所选目录及全部子目录，规则保存到 `data/directory-actors.json`。演员以下的
目录层级会参与标题和标签：例如 `江南第一深情/旧版/短 黑t妹妹/IMG_0940` 会生成标题
`江南第一深情-旧版-短黑t妹妹-IMG_0940`，并写入 `探花`、`旧版`、`短黑t妹妹` 等标签。以后该目录新增的
`1`、`2`、`3`、`V1` 等数字或分段文件会自动按同一层级规则生成本地作品，不再进入待确认。选择更高层级时会
替换其下旧的叶子规则，避免后续扫描重新套用错误演员。已在演员名单中登记、且目录组件与规范名称或
安全别名完全一致时，上述数字分段也可在首次扫描时自动处理。

JAV 演员头像若仍是第三方 CDN 地址（刮削来源或 GFriends），接口不会把原始 CDN URL 交给浏览器：已有本地副本时返回 `/api/actor-images/remote-<hash>.<ext>`，否则返回 `/api/actor-images/remote/<hash>`，首次查看时由服务端下载（校验真实图片字节、限制大小）存入 `data/actor-images/` 后返回；失败返回 404，界面显示姓名缩写，不回退热链。只有数据库中已有的头像 URL 可被拉取，不是开放代理。

## 导入其它服务器的词库 / 策展作品

其它已整理好的服务器可导出便携词库后，在本机**合并导入**，不会清空媒体库、扫描资产、候选或任务记录，也不会整库覆盖 `data/` 或 `shadow-mdc.db`。

支持两种包布局：

1. 本地数据包装：含 `non-jav-actors.json`、`non-jav-works.json`、`actor-images/`、`artwork/`（可在根目录或 `data/` 下）。
2. `python scripts/export_catalog_bundle.py` / `export_nas_catalog.py` 的输出：`manifest.json` + `data/`（含便携 catalog，无 runtime 表；支持 `--incremental`）。

命令行（推荐）：

```bash
# 预览
python scripts/import_catalog_bundle.py --bundle /path/to/catalog-bundle --dry-run

# 合并导入到当前 data/
python scripts/import_catalog_bundle.py --bundle /path/to/bundle.zip --data-dir data

# 仅演员或仅作品
python scripts/import_catalog_bundle.py --bundle ./export-dir --actors-only
python scripts/import_catalog_bundle.py --bundle ./export-dir --works-only
```

合并规则摘要：

- `non-jav-actors.json`：按姓名合并；保留本机字段，并并入更丰富的别名/分组/分类；本机无头像时复制 `actor-images/` 并写入 `image_file`。
- 策展作品：按 `non-jav-works.json` 幂等写入 SQLite（复用 `seed_non_jav_works`），不删除已有作品；缺失海报从包内 `artwork/` 补齐。
- 可选：若包内含 `actor-catalog.json` / `identity-aliases.json` / `filter-words.txt` / 便携 `shadow-mdc.db`，仅做增量合并或正式作品 upsert，不触碰 `libraries` / `media_assets` / `match_candidates` / `task_runs`。

Web：媒体库页「导入词库」可填服务器本地路径，或上传**单个** `.zip` / `.tar.gz`；亦可调用 `POST /api/catalog/import` 与 `POST /api/catalog/import/upload`。上传接口一次只能选一个文件，无分片合并；浏览器上传大包（数百 MB）可能受反向代理限制，优先用服务器本地路径或 CLI。

### 聊天分卷包（`shadow-mdc-chat-*.tar.gz` / `shadow-mdc-part-*.tar.gz`）

这类导出是**按内容切开的多个 tar.gz**（meta / actor-images / artwork / db），每个分卷本身不是完整词库：

- `*-00-meta-*.tar.gz`：含 `non-jav-actors.json`、`non-jav-works.json`、`shadow-mdc.db`（可导入演员与作品，但无头像/海报文件）
- `*-0N-images-*.tar.gz`：仅 `data/actor-images/`（需与 meta 合并后才有完整头像；单独上传只会补齐已存在的头像文件名）
- `*-art-*.tar.gz` / artwork 分卷：仅 `data/artwork/`
- `*-part-db-*.tar.gz`：仅便携 `shadow-mdc.db`

**正确做法：先把全部分卷解压到同一目录（路径会合并到 `data/`），再导入该目录或重新打包成一个 archive。**

Windows（PowerShell，需系统自带 `tar`）示例：

```powershell
$src = "$env:USERPROFILE\Downloads\shadow-mdc-catalog-20260905"
$dst = "$env:USERPROFILE\Downloads\shadow-mdc-catalog-merged"
New-Item -ItemType Directory -Force -Path $dst | Out-Null
Get-ChildItem $src -Filter *.tar.gz | ForEach-Object {
  tar -xzf $_.FullName -C $dst
}
# 推荐：把 $dst 拷到服务器后用「服务器本地路径」导入；或：
# tar -czf "$env:USERPROFILE\Downloads\shadow-mdc-catalog-complete.tar.gz" -C $dst .
```

若已有完整单包（如 `shadow-mdc-catalog-YYYYMMDD-*.tar.gz` 含 `manifest.json` + `data/`），可直接导入，无需合并分卷。



## 导出词库包（完整 / 增量）

与「导入词库」对称，可用 CLI 导出便携 catalog（正式作品、演员关系、头像与海报），不含媒体库扫描、候选或任务等 runtime 状态。

```bash
# 完整导出（并写入 data/export-manifest.json 指纹基线）
python scripts/export_catalog_bundle.py \
  --output /tmp/shadow-mdc-catalog-full \
  --target-data-dir /data

# 仅导出相对上次导出有变更的演员 / 头像 / 作品 / 海报
python scripts/export_catalog_bundle.py \
  --output /tmp/shadow-mdc-catalog-delta \
  --target-data-dir /data \
  --incremental

# 等价写法
python scripts/export_catalog_bundle.py --output /tmp/delta --target-data-dir /data --since-last

# 按时间阈值（ISO）导出之后变更的内容
python scripts/export_catalog_bundle.py \
  --output /tmp/since-bundle \
  --target-data-dir /data \
  --since 2026-09-01T00:00:00+08:00
```

增量依据 `data/export-manifest.json` 中的逐项指纹：演员资料哈希、作品字段/海报文件 sha、`actor-images/` 与 `artwork/` 文件 sha。完整导出与增量导出成功后都会刷新该基线（可用 `--no-update-state` 跳过）。旧脚本 `scripts/export_nas_catalog.py` 仍可用，等同于完整导出。

导出目录可直接交给 `scripts/import_catalog_bundle.py` 在另一台机器合并导入。已有有效导出基线的榜单、热门和 VR 任务，可在源数据目录创建权限为 0600 的 `catalog-sync.local.json`，让 `scripts/sync_catalog_to_nas.sh` 和播种脚本的 `--sync-nas` 改用 HTTP。

```json
{
  "catalog_base_url": "https://example.com/mdc",
  "skill_config": "../skills/mdc-operator/skill.local.json",
  "target_data_dir": "/REPLACE_TARGET_DATA_DIR"
}
```

- 目录地址须为受信任的项目内网入口，允许调用 `POST /api/catalog/import/upload`。回读用独立的 HTTP skill 配置，相对路径按同步配置所在目录解析。只向 skill 入口传递它的凭据。
- 用 `scripts/sync_catalog_to_nas.sh --dry-run` 上传增量并在服务端预检。正式同步会核对导入快照数，并通过 `works.resolve_codes` 逐号核验。失败保留原基线，先查服务端收录情况再决定是否重试。已选择 HTTP 时，连接失败不会改走 SSH。
- 此模式只合并带来源快照和唯一番号的作品及其配图，单次最多 500 个番号，压缩包还受入口大小限制。独立演员、词典、单独变更的图片需另行处理。播种请同时传 `--no-auto-offline`，离线操作另走已有技能。
- 未配置此文件时保留原 SSH 流程，包含分类封面同步和旧版离线步骤。


## 浏览作品库

在「片库 → 影片」浏览作品，演员、分类和片单在同一排切换。手机将源管理、设置和刷新数据收进「更多」。
手机上点快捷筛选右侧的「工具」，可展开「标签树」「片单与资料工具」和「保存的筛选」。
在演员详情页可直接关注或订阅演员，编辑资料、上传头像和合并档案的入口在「档案管理」中。

- 按 `Ctrl + K` 或 `⌘ K` 聚焦搜索框。输入片名、番号、演员或片商，按 `Esc` 只清除搜索词。
- 选「有文件」或「仅资料」，再点「想看」可以组合筛选。更多条件在「分类与筛选」中。点击条件旁的 × 可逐个移除。
- 选海报视图浏览封面，选列表视图逐行核对番号。切换视图保留当前结果，浏览器会记住显示方式。点番号可复制。封面右下角的文件夹表示有关联文件，底部进度条表示本机续播位置。
- 选「随机」后点「换一批」可以重排。点右上角「刷片」从首部开始，点卡片的「… → 从这部开始刷片」可从指定位置开始。
- 「片单与资料工具」包含入库、批量操作和字典管理。在同一页中收起再展开，未提交的输入仍会保留。

## 作品详情与字段锁

点封面或片名进入详情页。点详情封面可放大，按 `Esc` 关闭。顶部「管理」收纳刷新等维护操作。
详情页显示 `field_sources` 来源、关联本地资产和缓存海报，支持编辑标题、演员、片商、系列、标签和剧情。
手动保存只改 Work，不改 SourceSnapshot；默认锁定已编辑字段。刷新元数据时锁定字段不会被覆盖。详情分别列出机构署名和所属系列。

## 待确认批量工作台

「待确认」支持状态筛选与多选：批量接受最高分候选、批量跳过（junk）、批量应用演员。目录级「确认多级目录的演员」仍处理整棵子树。
列表展示已计算的匹配证据（番号/标题/时长等）。媒体库在「识别并优化媒体」旁提供「继续剩余识别」。

## 片商、所属机构与作品系列

片商是制作或经营主体，工作室可隶属片商，厂牌是品牌，发布平台是渠道；系列是一组作品的正式归属，不属于机构类型。
作品库分别提供制作机构、厂牌、发布平台和系列筛选，可以同时使用。按公司查询包含已知所属机构的作品；仅指定系列归属不代表该机构制作了系列中的每部作品。

在「片单与资料工具 → 片商与所属机构」维护机构名称、别名、简介和所属关系，以及作品制作、发行、厂牌或平台署名。
在「作品系列」单独创建或编辑系列，指定有依据的归属机构，并把当前结果中的作品加入系列。系列成员不产生机构署名。
人物档案也分别展示合作机构和参演系列。

来源字段 `studio` 表示片商 / maker，不能因此断定它是工作室。平台关键词不会覆盖明确的系列字段。归属不明时保持未知。
旧合集 ID 和筛选链接继续兼容，但新资料使用不同的机构与系列接口。模型及迁移说明见[片库实体与归属关系](catalog-entities.md)。

## 垃圾文件过滤

“媒体库”页面的“垃圾文件过滤词”按每行一个普通关键词维护。扫描器只对支持的视频和 `.strm`
检查规则，匹配范围是媒体库内的完整相对路径，因此文件名或任一父目录命中都会过滤。匹配不区分大小写，
并忽略关键词及路径中的空白差异；英文单词按文件名分词匹配，`Example` 不会因包含 `sample` 字母片段而被过滤。

初始规则包含常见直播/裸聊广告文案，并补充 `sample`、`trailer`、`preview`、试看、预告片、
防走失、最新地址、公众号和 APP 推广等高置信规则。保存后写入
`data/filter-words.txt`，下次扫描生效。普通扫描只是不入库，不删除、移动或改写原始文件；扫描完成后的
“过滤”数量与不支持扩展名的“跳过”数量分开显示。使用“移动到新路径”时是唯一例外：预览计划会明确列出
源目录中待删除的过滤文件和空目录。只有当目录除本次已移动媒体、空子目录及过滤文件外不含其它内容时，
执行后才会删除这些过滤文件并从内到外清理空目录；媒体库根目录永远保留。

已入库文件命中新增过滤词后，下次扫描会将其标记为 `ignored`。作品详情、目录筛选和本地播放只显示其余版本，
被过滤版本的旧视频与字幕链接返回 404。原始媒体和已有审计记录保留。
移除对应过滤词后，执行增量扫描即可恢复该版本。用户手动跳过或标记为垃圾的文件不会因移除过滤词自动恢复。

## 每库识别范围

每个媒体库都有独立的“处理范围”：`全部内容` 保持 JAV、国产、韩国、欧美及无番号内容的完整处理；
`仅 JAV` 只把内容族识别为 JAV 的文件送入批量在线识别和整理计划。范围外文件仍保留扫描记录，切回
“全部内容”即可继续处理，不会被错误归入 JAV，也不会在仅 JAV 模式下被移动。

待确认、作品库和演员库页面顶部提供关键词与自动分类展示筛选；媒体库页面可按名称、路径和处理范围筛选。
这些控件只隐藏当前页面中不匹配的条目，不修改数据库，也不影响扫描、识别或整理范围。

## 查找资料待补的作品

在「作品库 → 分类与筛选 → 资料待补」选择缺简介、缺封面记录、缺标签、缺发行年份或缺时长。
「任一资料缺项」按作品去重。每项计数都会套用当前的其他条件，例如先选「有关联文件」就能只查看已有媒体的作品。
可将条件保存为动态片单；补齐资料后，再次打开片单就会读到最新成员。

封面检查使用资料库里登记的图片地址或本地路径，样片截图除外。它不读取磁盘或探测远程地址。
只有剧照的作品可以通过 `works.fill` 或 R18 缺项补全添加封面，并保留已有剧照。
年份优先采用手动维护的发行年份，其次采用发行日期。时长为零或负数计入待补。
没有番号或没有系列归属的作品，也可以拥有完整的上述五项资料。

## 整理与 NFO

作品元数据和实际媒体文件分开保存。同一番号换成 4K、HEVC 或不同音轨版本时，重新扫描会直接关联已有作品，
保留标题、演员、剧情和图片，只刷新文件自身的分辨率、编码、帧率、码率、HDR、音频和实际时长。
这些质量字段会显示在文件线索中，并写入 NFO 的 `fileinfo/streamdetails`。

“媒体库”页提供五种批量输出模式：

- 当前文件夹：在单片目录或可确认的同片分段目录写 `movie.nfo` 和图片。混放多部影片时按媒体文件名写旁车。
- 复制到新路径：保留源文件，在目标作品库复制媒体并写 NFO。
- 移动到新路径：把媒体移入目标作品库并同步数据库路径；按预览计划清理仅含过滤文件的空源目录。
- 硬链接到新路径：不重复占用文件数据；源和目标必须位于支持硬链接的同一文件系统。
- 软链接到新路径：建立指向源媒体的链接；Windows 可能需要开发者模式或链接权限。

例如，`春日.mkv` 和 `夏夜.strm` 放在同一目录时，原地整理春日会写 `春日.nfo`，有封面时会写
`春日-poster.jpg` 等图片（扩展名随图片格式）。重新扫描这类目录时，目录里的 `movie.nfo`、
`poster.jpg` 和 `fanart.jpg` 无法指明所属影片，扫描器只采用能归属到当前媒体的资料。
单片目录已有影片同名 NFO 或专属封面时，整理沿用扫描器会读取的文件。
若两个文件主名相同，例如 `春日.mkv` 和 `春日.strm`，可先分目录或改成各自唯一的文件名再原地整理。

复制媒体、字幕和封面时，先在目标目录写完临时文件，再生成正式文件。如果复制期间出现同名文件，
会保留该文件并报告冲突。整理时不把样片截图用作封面，NFO 只引用目标目录里已有的图片。

后四种模式必须填写已存在的目标根目录。默认模板为
`{group}/{subgroup}/{actor}/{folder_name}/{media_name}.{ext}`，JAV 会整理为
`JAV/有码/演员/[番号] 标题/番号.ext`。此外可使用 `{category}`、`{studio}`、`{code}`、
`{code_or_title}`、`{family}`、`{year}`、`{part}` 和 `{ext}`。每次先“预览计划”，检查数量、目标和冲突，
再显式确认执行。媒体目标永不覆盖；已有 NFO 可选择覆盖、跳过或报错。NFO 通过临时文件原子替换，
内容兼容 Kodi、Jellyfin 与 Emby 常用 movie NFO 字段。

即使预览时目标空闲，移动时遇到同名文件也会停止。撤销时若原路径已被占用，该项会跳过。
跨盘移动先在目标目录复制并检查大小和源文件状态，确认目标仍空闲后才写入正式文件名。
若正式文件写入后检测到源文件变化，操作会报错并保留两份文件，便于核对。

单文件和整库整理都会为已执行的文件操作保存撤销日志。若移动后写 NFO 失败，任务记为部分完成，
媒体路径会指向实际位置。用该次任务 ID 请求 `POST /api/organize/runs/{task_id}/undo`，
先用 `{"dry_run":true}` 查看可恢复和跳过的项目，再用 `{"dry_run":false}` 执行。

选择覆盖时，原 NFO 需要是可读取的 UTF-8 文件且不超过 512 KiB，无法备份时该项目会在移动前停止。
撤销会跳过整理后又被修改的 NFO。新日志对小文件记录内容摘要，对大媒体核对设备、文件编号、大小和修改时间。
这无法识别保留上述全部属性的原地修改。旧日志只能按当时记录的字段核对。

非 JAV 使用更严格的本地准入规则：作品必须来自用户确认的目录演员，或命中维护中的非 JAV 演员目录别名；
演员、分类与作品记录必须相互一致。实体视频还必须先点击“生成非 JAV 截图”，由 `ffmpeg` 在影片中段附近
生成并绑定该文件自己的 `fanart.jpg` 和 `poster.jpg`，缺图时不会进入任何整理计划。`.strm` 只保存远程
媒体地址，无法可靠截帧，因此免截图，但仍要求有效地址、明确演员和正确分类。未通过的条目继续留待确认，
不会因为顶层目录名是 `Japan`、`国产` 或 `欧美` 而被自动写入作品库。
Docker 镜像已经包含 `ffmpeg`；直接在 Windows/macOS/Linux 本地运行时，需要让 `ffmpeg` 位于 `PATH` 中。

整理器识别 `CD2`、`PART2`、`v2`、`-B` 和番号后的尾部单数字分片；模板未使用 `{part}` 时会自动在
目标视频名追加 `-CDn`，避免多段落到同一文件。媒体同目录的 `.srt`、`.ass`、`.ssa`、`.vtt`、`.sub`
按番号和分片配对，并使用相同的移动/复制/链接方式。无番号的 `Dragon_1`、`Dragon_2` 不会被误认为同一作品分片。

## 按番号建档与图片

“作品库”页可以直接输入番号查询，不要求先扫描本地视频。媒体库页也可批量识别扫描得到的番号，同一番号的
分集只请求一次来源。精确同番号的多个来源会聚合成一个作品：主结果提供
标题等标量，其余来源补齐剧情、日期、片商等空字段，并合并演员、标签和图片；标量字段来源保存在数据库中。

普通 JAV 会并发查询 R18.dev、FANZA、JavLibrary、MGStage、JavDB、JavBus、Jav321、AirAV、AVSOX
和 FreeJavBT 元数据；FC2 会额外查询 FC2Club、FC2Hub、官方 FC2 Contents Market 与 Paipancon。站点受到地区限制、Cloudflare、登录或临时网络故障时，
来源诊断会单独标记失败，其他来源仍继续工作。所有来源只查询番号、文本或用户指定 URL，不使用截图或图片反搜。

`r18dump` 可以使用本地 SQLite 或私有 R18 转储服务。将 [示例配置](dev/r18-service.example.json)
复制为仅运行账户可读的 `r18-service.local.json`，填写地址和令牌，再用
`SHADOW_MDC_R18_SERVICE_CONFIG` 指定配置文件路径。服务查询通过直连发送 Bearer 认证，命中后沿用
`r18dump` 的字段来源与排序。配置路径省略时使用本地 SQLite。

远程模式下，404 表示未命中。503 和连接故障会限时重试一次，随后由现有多来源流程继续。远程服务负责刷新转储。
本地周更脚本在远程模式下退出。已有作品可在 MDC 按需重刮，也可批量预览补全。

    python scripts/enrich_from_r18_dump.py --dry-run --limit 100
    python scripts/enrich_from_r18_dump.py --codes SSIS-001,SONE-118

脚本使用同一个私有配置，通过 `POST /videos/batch` 每次最多查询 100 个番号，分批写回已有作品的空字段，
并保留人工字段。返回记录与查询番号冲突时，该条计入冲突结果。使用 `--dry-run` 可以预览补全结果。

预览中的 `matched` 是来源命中数，`planned` 是预计至少能补一项资料的作品数。
`would_fill` 按字段列出可补数量，`protected` 统计有来源值但受人工保护的空字段。
`updated` 和 `filled` 只累计正式写入的作品和字段数量。服务和本地转储共用这些规则。
正式运行按当时的作品身份、已有资料和字段锁重新判断。

服务模式正式运行会打印任务 ID，并在目录数据库里保存本次候选清单及已提交进度。中断后使用
`python scripts/enrich_from_r18_dump.py --resume <任务 ID>` 从该清单的未完成项继续。
`--limit`、`--offset`、`--year` 和 `--codes` 用于创建新任务时筛选。
需要使用本地转储时，可通过 `--sqlite` 指定文件。

JavDB **短评**经移动端 App API（``/api/v1/movies/{id}/reviews``）刮入本地 ``work.reviews``，详情页「精选评价」直接展示，不嵌外站。新刮/刷新作品会自动带上；已有库可用 ``scripts/backfill_javdb_reviews.py --code SSNI-806`` 补写，或对单部 ``POST /api/works/{id}/refresh`` 重刮。片源里的 JavDB 镜像仅作外站深链备用，与短评落库无关。

作品首次正式识别后会缓存公开图片；也可点击“缓存图片”，整理预览会补齐尚未下载的图片。图片按作品独立存入
`data/artwork/<作品ID>/poster.*` 和 `fanart.*`，不会跟随媒体质量版本重复下载。缓存
只接受常见图片 MIME，单图默认最大 25 MiB，并拒绝 localhost、私网 IP 和 `.local` 地址。整理时图片统一写为
`poster.jpg/png/webp` 与 `fanart.jpg/png/webp`；来源只有一张封面时会同时作为 poster 和 fanart。已有图片默认跳过。

## 标题翻译

新识别的日文、英文和韩文作品会自动把展示标题翻译为简体中文。作品库的“补翻译标题”可为已有作品批量补齐。
翻译前标题保存在 `original_title`，来源快照保持原样；NFO 同时输出中文 `<title>` 和原文
`<originaltitle>`。相同原文使用 `data/translations.db` 缓存，重复刷新不会再次请求翻译服务。

默认使用 Google Translate 公共端点，并沿用服务端代理设置。翻译失败不会撤销识别或覆盖原文。可通过环境变量关闭
或替换端点：

```dotenv
SHADOW_MDC_TRANSLATION_ENABLED=true
SHADOW_MDC_TRANSLATION_ENDPOINT=https://translate.google.com/translate_a/single
SHADOW_MDC_TRANSLATION_TARGET_LANGUAGE=zh-CN
```

启用后，待翻译标题会发送到配置的翻译服务；不希望发送时应关闭该开关。



## 在线播放

在作品详情顶部点「播放」或「继续播放」，可直接观看已入库的 MP4、M4V 和 WebM。同一浏览器再次打开时，会优先回到上次看到的版本和位置。换到其他分片时，各自的进度独立保存。

把外挂字幕放在视频旁，沿用完整视频名。例如 `Film-CD1.mp4` 可搭配以下文件。

| 文件名 | 播放时的用途 |
| --- | --- |
| `Film-CD1.zh-Hans.default.srt` | 默认显示简体中文字幕 |
| `Film-CD1.en.sdh.vtt` | 可切换到带声音提示的英语字幕 |
| `Film-CD1.zh-Hant.forced.srt` | 可单独选择繁体中文强制字幕 |

多条字幕可在播放器内直接切换。未指定默认轨时优先显示完整中文字幕。字幕失效会自动尝试下一条，所有字幕都失败时仍能观看视频，修复文件后点「重试字幕」即可。

「打开 Emby」使用设置页的媒体库配置。外站与 VOD 片源需另行配置。详见[播放说明](playback.md)。

## 在线来源与代理

“在线来源诊断”会用一个已知番号实际请求各个已配置来源，区分成功、无结果、连接超时、HTTP 拦截和未配置。
若所在网络无法直连 JavDB/JavBus，在 `.env` 中配置代理并重启：

```dotenv
SHADOW_MDC_PROXY_URL=http://127.0.0.1:7890
SHADOW_MDC_REQUEST_TIMEOUT_SECONDS=20
SHADOW_MDC_REQUEST_RETRIES=1
```

代理地址只从服务端环境读取，不通过浏览器或诊断响应回传。重试仅用于连接错误、超时、429 和 5xx；来源失败
不会覆盖本地已识别作品。

## 运行记录

“运行记录”保存最近的扫描、番号查询、图片缓存和批量整理结果，包含处理范围、成功/部分完成状态、数量统计和
完成时间。当前是同步操作的持久审计历史，不冒充后台队列；页面请求关闭时不可依赖它继续执行。后续后台 Worker
会沿用同一任务实体增加阶段进度、重试与取消。

## 数据边界

本地播放使用用户已加入媒体库的文件。外部播放来源由用户自行配置，仓库不附带真实站点或登录凭据。

## 任务中心与增量处理

- 在「整理 → 扫描与整理」使用「增量扫描」检查新文件、媒体变化和旁车变化。
  更新文件名识别规则后，使用「全量扫描」重新提取已有文件的线索。
- 媒体库的扫描与批量识别提交后会在后台继续。每个库同时只执行一个扫描或识别任务。
  重复提交相同参数、相同重试来源的后台请求会返回现有任务。参数不同或正在取消时接口返回 409，
  请等当前任务结束后再提交。全量与增量扫描按不同请求处理。
  「运行记录」可以查看进度、取消任务或重试。服务重启后，任务会从已落盘的文件或识别批次继续。
- 任务中心在实时连接失败、8 秒内未收到首条有效进度，或连续 40 秒未收到进度和心跳时自动轮询。
  轮询每 2.5 秒尝试一次，已有刷新请求未结束时跳过本轮，收到有效实时进度后停止轮询。
- 扫描记录显示更新数，其中「仅旁车变化」计入已更新总数。展开错误可查看前 10 条文件路径及原因。
  修好出错的 NFO 后可直接重试原任务。扫描重试跳过原任务已完成的文件。批量识别的失败重试只查询该任务未识别的资产。
  标准番号的本地复用、已识别资产跳过以及低置信候选待确认规则继续生效。
- 媒体库可设置「定时增量扫描」，默认关闭。设定周期后，从启用时间或最近一次扫描起计时。
  媒体文件大小和修改时间均未变时，增量扫描仍会检查归属明确的 NFO、海报和背景图。仅旁车变化时复用已有媒体探测结果。
- CD1/CD2 等同番号分段会归入同一 Work。无番号批量识别会区分同名影片的演员、机构、指纹等证据。
- 手动确认有远程候选的资产后，任务中心的「回放人工确认样本」可用现有规则重放样本，
  按有无番号统计人工确认量、自动匹配量和与人工选择不一致的数量。它反映已人工确认的样本，
  新安装从零开始积累。来源地址用哈希参与等值匹配，报告只返回计数。

## 翻译后端

通过环境变量选择翻译链：`SHADOW_MDC_TRANSLATION_BACKEND=google|deepl|deeplx|custom`。
可配置 DeepL / DeepLX / 自定义 URL，Google 作为回退。译文缓存仍在 `translations.db`，标题与剧情可分开翻译。

## NFO 反导入与媒体服务器

- `POST /api/nfo/import`：读取已有 `movie.nfo` 写入 Work（可 dry-run）。
- 设置页 / `.env` 可配置 Jellyfin/Emby：整理成功后按路径触发刷新；可选 NFO 字段检查 stub。

## 演员 X（Twitter）

非 JAV 演员资料与 JAV Actor 实体均可保存 `x_handle`。界面接受 `@name` 或 `https://x.com/name`。

**仅真实存在的账号才会被标记**：保存时服务端会做公开主页校验（`GET https://x.com/{handle}`）；校验失败或不存在则拒绝写入并返回明确错误。演示/测试类占位 handle（如 `DemoUser`、`DogfoodHandle`）一律拒绝。不会从别名或导入文本自动推断 X 账号。通过校验后才持久化，界面仅在有已校验 handle 时显示可点击链接。

## 字段优先级与词库导出

- `GET/PUT /api/settings/field-priority`：默认字段来源优先级。
- `GET /api/lexicon/export`：导出过滤词、别名与字段优先级（导入仍用既有 catalog/别名接口）。
- `POST /api/actors/merge`：合并两名演员并重挂 WorkActor。

## URL / 外部 ID 识别

作品页与媒体库提供番号 / 详情 URL / provider ID 入口，调用 `POST /api/works/lookup`。

## 发现与作品库分离（inspired by miyabi discover separation）

侧栏「发现」浏览远程榜单/搜索目录，**不会**因为浏览就写入作品库。只有主动「建档元数据」才会创建/更新 Work 元数据种子；本地媒体仍需扫描入库后才算「已有本地媒体」。

「多源番号搜索」会聚合已配置来源；若来源页面暴露磁力，可勾选后**保存到 Work**（一对多 `work_magnets`），或一键复制。磁力始终保存在本地；向 115 提交离线是**单独动作**（作品页「推到 115 离线」）。

### 115 云下载与 STRM

设置页「115 网盘」支持 Open Platform **设备码 + PKCE** 二维码登录（不在聊天中粘贴 token）：

1. 点击「二维码登录」，用 115 App 扫码；轮询状态 `waiting → scanned → ok`。
2. 选择离线目录 cid（可浏览文件夹或手填），保存。
3. 可选：启用 STRM，配置本地输出根目录与 OpenList 前缀（如 `http://openlist:5244/d/115`；Emby 侧签名需关闭）。
4. 每日「榜单补库 / 热门补库」对新入库作品会自动选最佳磁力（优先番号匹配）并经 OpenList 提交 115 离线（`--no-auto-offline` 可关；box→NAS 同步后也会在 NAS 再跑一遍）。也可在作品磁力列表点「推到 115 离线」；后台轮询任务，完成后按 `{studio}/{CODE}/{CODE}.strm`（旁路 `movie.nfo` / poster / fanart（NFO 只引用同目录本地文件名，不写远程图片 URL；入库时封面会下载到 `data/artwork/`））写入并触发 Emby/Jellyfin 路径刷新。

环境变量：`SHADOW_MDC_PAN_CLIENT_ID`（默认社区临时 id `100197303`，**建议申请自有应用**）、可选 `SHADOW_MDC_PAN_CLIENT_SECRET`。设置页也可保存自有 client_id/secret（secret 只返回 `client_secret_set`；切换 client_id 会清除凭证）。凭证落盘 `data/pan/credentials.json`（chmod 600），配置在 `data/pan/config.json`。默认 **不**把 115 流量送进 `SHADOW_MDC_PROXY_URL`（可在设置中打开，但有风控风险）。

若暂时无法申请自有应用，可在设置页输入 OpenList 115 Open 存储中的 `access_token` 与 `refresh_token`，点击「导入 OpenList Token」；服务端只返回连接状态，不回显 token。

相关 API：`GET /api/pan/status`、`POST /api/pan/credentials`、`POST /api/pan/login`、`GET /api/pan/login/{id}`、`GET|DELETE /api/pan/account`、`GET /api/pan/files`、`PUT /api/pan/directory`、`GET|PUT /api/pan/settings`、`POST|GET /api/works/{id}/offline`、`GET /api/pan/offline/tasks`。

### OpenList 后端（`pan_backend = openlist`）

已经在 OpenList（原 AList）里挂载了 115 时，可以不在本服务里做 115 二维码登录，改由 OpenList 完成离线下载、目录遍历和直链：
设置 →「115 网盘」→「网盘后端」选 **OpenList**。115 凭证只保存在 OpenList 中。

需要填写：

| 字段 | 说明 | 例 |
|------|------|----|
| OpenList 地址 | 本服务访问 OpenList 的 base URL | `http://192.168.0.2:5244` |
| API Token **或** 用户名/密码 | Token：OpenList 管理 → 设置 → 其他 → 令牌（请求头 `Authorization: <token>`）；或填用户名/密码，由本服务调用 `/api/auth/login` 换取 JWT（过期或 401 时自动重新登录） | — |
| 离线目标路径 | OpenList 中 115 挂载下的目录，必须在 115 存储内 | `/115/云下载` |
| 离线工具（tool） | 与挂载驱动对应：`115 Cloud`（Cookie 驱动，默认）或 `115 Open`（Open 平台驱动） | `115 Cloud` |
| 删除策略 | `add_offline_download` 的 `delete_policy`，默认 `delete_on_upload_succeed` | — |
| STRM 中的 OpenList 地址（可选） | Emby/播放器访问 OpenList 的地址，不同于上面时填写；留空则同上 | `http://192.168.0.2:5244` |
| /d 附带 sign | OpenList 开启了签名（全局“签名所有”或存储“启用签名”）时勾选 | 关 |

未指定单次目录时，新提交的有番号 JAV 按发行日期落到离线目标路径下的 `jav/年/月/番号`，例如
`/115/云下载/jav/2025/03/ABC-123`。发行日期缺失时使用 `jav/未知/番号`。
提交前自动建好缺失的子目录并核验，无法使用时停止提交。磁力自带的文件夹会保留在番号目录内。
已有任务沿用原目录。非 JAV、无番号作品以及显式指定目录的任务按原设置处理。

点「测试连接」会调用 `/api/me`、`/api/public/offline_download_tools`，并对目标路径做一次 `/api/fs/list`，返回用户名、目标目录是否可访问/可写以及工具是否可用（不回显任何密钥）。
Token、用户名和密码只通过 `POST /api/pan/openlist/credentials` 写入 `data/pan/openlist-credentials.json`（chmod 600），读取接口只返回 `openlist_token_set` / `openlist_password_set`，日志中也不会出现。

工作方式：

- **离线**：「推到离线」与订阅自动离线都调用 `POST /api/fs/add_offline_download`（`urls`、目标 `path`、`tool`、`delete_policy`），本地任务行记录 `backend=openlist` 和 OpenList 任务 id。仍按 info_hash 加锁去重：OpenList 上已有同一磁力的未完成任务时直接接管；115 的 10008“任务已存在”进入结果核验，包括 OpenList 后台的失败和等待重试状态，不重复提交或自动换磁。后台继续按番号 / 磁力 `dn` 查找目标目录中的既有文件并补 STRM；查找超时记录为结果缺失，停止自动换磁。按完整哈希核实原目录文件后可在原任务补导出。批量核对用 `intake.receipts`，仅非空 STRM 且无错误时确认导出。
- **状态**：后台轮询 `GET /api/task/offline_download/{undone,done}`（任务状态 2=完成，4/7=取消/失败，其余视为进行中），并参考 `offline_download_transfer/undone`，转存未结束时保持 99%。OpenList 重启导致任务丢失时，按番号在目标目录里找结果；长时间找不到才标记失败。
- **STRM**：完成后在目标目录中按磁力 `dn` 名称 → 番号匹配结果文件夹，用 `/api/fs/list`（与 115 冷遍历相同的 ~350 ms + 抖动节奏）遍历视频文件，仍按 poster/fanart → `movie.nfo` → `.strm` 最后的顺序导出，多分段命名 `{番号}-cdN.strm`，并通知 Emby。导出目录为多级 Emby 友好布局（默认 `{studio}/{code}/`，例如 `SODクリエイト/STARS-145/`，可用设置项 `strm_layout_template` 改为 `{group}/{subgroup}/{studio}/{code}` 等；占位符与整理模板一致）。`.strm` 内容为 `{OpenList 地址}/d{路径}`（路径按 URL 编码，开启签名时附 `?sign=`）。
- **302 中转**：STRM 模式选“本服务 302 中转”时写 `{对外地址}/api/strm/openlist{路径}[?token=]`，请求时 302 到 OpenList `/d` 链接（开启签名时实时取 sign）；只允许离线目标路径以内的文件。
- **重写 / 删除对账**：`.shadow-strm.json` 以 OpenList 路径为键；修改 OpenList 地址、签名、模式、对外地址或令牌后原地重写。对账用 `/api/fs/get` 判断文件是否存在，只有 OpenList 明确返回“object not found”才删除导出目录；存储未挂载、鉴权失败或网络错误一律保留。
- 切回 `115_open` 不影响已有 115 任务和 STRM；两种后端的任务行互不干扰，只轮询当前后端的任务。

OpenList API：`POST /api/pan/openlist/credentials`、`DELETE /api/pan/openlist/credentials`、`POST /api/pan/openlist/test`、`GET /api/pan/openlist/files?path=`、`GET|HEAD /api/strm/openlist/{path}`；`GET|PUT /api/pan/settings` 新增 `pan_backend`、`openlist_base_url`、`openlist_strm_base_url`、`openlist_offline_path`、`openlist_offline_tool`、`openlist_delete_policy`、`openlist_strm_sign`。

作品库网格优先使用 `data/artwork/<work_id>/thumb.*` 列表缩略图；扫描时若旁路已有 `.nfo` 与 poster/fanart，会优先用于重建元数据与图片缓存。运行记录可通过 SSE（`/api/tasks/events`）实时刷新。

## 入库字段完整性（lookup / identify / seed）

新作品经「番号查找」「识别接受」「发现建档」写入时，应尽量填齐与作品详情页一致的字段集：

- 双语标题：`title` + `original_title`（开启翻译时）
- 双语简介：`plot` + `original_plot`（`SHADOW_MDC_TRANSLATION_PLOT=true` 时）
- 演员、片商、系列、标签、评分、封面/artwork

实现约定：

- `/api/works/lookup`、`/api/works/{id}/refresh`、候选接受路径会在写入后调用 `translator.translate_work`
- `/api/discover/seed` 在建档后同样触发翻译，避免仅种下原文标题/简介
- 神作 TOP100 可用 `scripts/enrich_shenzuo_top100.py` 对缺失字段做幂等补全，再 `scripts/sync_catalog_to_nas.sh` 同步到 NAS

## 找片、收集和来源

- 「发现 → 综合找片」可查片库、在线站点或两者。输入后点「查找」才会搜索。仅片库不会向站点提交关键词。在线查找可指定一个站点，片库和在线结果可分别加载更多。
- 从作品详情点「在线找片」，优先发送番号，没有番号时使用片名。在线详情可用「在片库查找」反查，也能补充线索建档。查找结果不会自动合并。
- 「收集 → 添加资源」可给唯一命中番号的作品提交离线任务。同号或无番号作品在对应详情点「添加资源」，直接绑定当前作品。按网盘配置选择目录，在「收集 → 离线进度」查看结果、换磁力、取消或打开作品。订阅与手动提交各自独立。
- 「源管理 → 来源目录」支持按接入方式和能力找站、浏览或批量刷推荐。「导入与检测」维护传统仓库。「分组与发布」提供影视仓订阅和其他客户端接入说明。

## 影视仓

在「发现 → 影视仓」浏览已有仓库，也可查看收藏与继续观看。在「发现 → 全部站点」里搜索站点名称，浏览 HGhub 插件、原刷流站点和影视仓。按站点提供的能力，首页可看分区和榜单，分类可按条件筛选、排序，搜索可看热搜与输入联想。点「演员 · 标签」或详情里的名字继续找片。图文可打开正文、文内视频和关联影片。

选好条件后点「刷这组」进入全屏连播，返回列表后仍保留筛选结果。也可以从刷流卡片的「站点详情」打开简介、相关推荐和分集。详见[影视仓的站点浏览](swipe.md#在影视仓浏览站点)。

## 片库刷流

从顶栏进入「刷流」。在「外站 → 选源」里查找站点，可以混选已启用的刷流站点、本地插件和影视仓。单选可浏览分类，也可以输入关键词后点「搜索并刷」。上下滑动或按 J/K 换片，点画面暂停，点标题下方的菜单切集。「连播」打开时当前视频结束会自动刷到下一张。

也可以在「选源」下载 [HGhub 客户端插件](swipe.md#在-hghub-里刷-mdc)，导入 HGhub 后连接自己的 MDC。默认只看在线站点，登录时输入 `MIX` 可加入私人片库。

切到「本库」可按有文件、想看筛选。「混刷」把本地、已导出并校验的网盘文件和在线推荐按作品归组，选源控制在线范围，关键词同时筛选两边。在站点详情展开「在片库查找」可以关联或解除关联，作品详情和混刷卡片的「全部来源」可切换版本。直达 `/mdc/swipe/` 或 `/?view=swipe`。详见[刷流与增加来源](swipe.md)和[播放说明](playback.md)。

## NAS：deploy 与 ops 备份保留

生产部署脚本：`scripts/nas/deploy-mdc.sh`（须 root；**本仓库不自动部署**，由运维在 NAS 上执行）。

部署成功并写出新备份后，会清理历史 ops 备份，**最多保留 2 个**（按目录 mtime 取最新；可用环境变量 `SHADOW_MDC_BACKUP_KEEP` 覆盖，默认 `2`）。

| 项 | 值 |
| --- | --- |
| 备份根目录 | `/data/project/.ops-backups/shadow-mdc/`（`SHADOW_MDC_BACKUP_ROOT`） |
| 单次备份目录 | `pre-<commit12>-<UTC stamp>/` |
| 保留数量 | 默认 2；超出则删除更旧的 `pre-*` 目录 |
| 仅 prune | `SHADOW_MDC_BACKUP_ROOT=... scripts/nas/deploy-mdc.sh --prune-backups [--dry-run]` |

不会删除备份根目录以外的路径，也不会动名称不符合 `pre-<12hex>-<YYYYMMDDTHHMMSSZ>` 的兄弟目录。已在最新 commit 且健康检查通过时的早退路径不创建备份，也不做 prune。

## NAS：每周 r18.dev dump 刷新

把原先 Shadow Grok Bot 的周三例程迁到 **仓库内脚本 + NAS crontab**（服务停写 SQLite 单写者）。

### 路径与代理

| 项 | 值 |
| --- | --- |
| release | `/data/project/shadow-mdc/current` |
| data | `/data/project/shadow-mdc/shared/data` |
| 主库 | `sqlite:////data/project/shadow-mdc/shared/data/shadow-mdc.db` |
| dump SQLite | `.../shared/data/r18-dumps/r18_dump.db` |
| 代理 | `SHADOW_MDC_PROXY_URL=http://192.168.0.110:7893` |
| health | `http://127.0.0.1:8700/api/health` |

### 启用

1. 先手动跑通（不改 crontab）::

       /data/project/shadow-mdc/current/scripts/nas/r18_dump_weekly.sh --force

2. 在 supervisor / 环境中设置 `SHADOW_MDC_R18_DUMP_REFRESH_ENABLED=true`。
3. crontab（root，与 supervisor 同用户）::

       CRON_TZ=Asia/Shanghai
       1 10 * * 3 /data/project/shadow-mdc/current/scripts/nas/r18_dump_weekly.sh >>/var/log/shadow-mdc-r18-dump.log 2>&1

Settings / 环境变量：`SHADOW_MDC_R18_DUMP_REFRESH_ENABLED`（默认 `false`）、
`SHADOW_MDC_R18_DUMP_REFRESH_CRON`（默认 `1 10 * * 3`，供文档/对照）、
`SHADOW_MDC_R18_DUMP_REFRESH_TIMEZONE`、`SHADOW_MDC_R18_DUMP_REFRESH_SERVICE`、
`SHADOW_MDC_R18_DUMP_REFRESH_HEALTH_URL`、`SHADOW_MDC_PROXY_URL`、`SHADOW_MDC_DATA_DIR`。

实现：`scripts/run_r18_dump_weekly.py`、`src/shadow_mdc/services/r18_dump_refresh.py`。
dump 未变时可跳过 enrich；enrich 后若 `jav_total` 增加则失败。勿把 `r18-dumps/` 推进 git。


### 字幕配对与整理（2026-10-28）

整理时优先使用影片完整文件名对应的字幕，例如 `Film.1080p.mp4` 对应
`Film.1080p.zh-Hans.forced.srt`。语言、强制字幕和 SDH 标记随重命名保留。
番号回退需要相同分段且没有同目录版本歧义；`ABC-123-CD2.zh.srt` 不会归给 CD1，
无分段字幕也不会自动归给 CD1。同一分段存在多个版本时，请把字幕命名为所选视频完整名
加语言后缀，再重新生成整理计划。未识别后缀及字幕软链接留在原位置。

预览若显示两个字幕将写入同一目标，执行会在移动视频前报冲突；先明确要保留的字幕命名再重试。
SubtitleCat 下载会检查 SRT 结构，错误结果中的 `detail` 给出原因；它不会覆盖已有或并发写入
的字幕。结构有效不代表字幕已经与影片时长、发行版本或对白同步匹配。字幕下载与整理复制都需要
目标目录支持硬链接或不覆盖已有文件的原子重命名。如果两种方式都不可用，会返回错误并保留原文件。


批量补中文字幕时，每个目录仍处理主 STRM。若 `Film.strm` 旁只有 `Other.zh.srt` 或
`Film.en.srt`，仍会查找中文并另存 `Film.zh.srt`。如果另一部媒体也会认领该目标名，例如同时有 `Film.zh.strm`，
则跳过查询并在补全结果中计入 `ambiguous`。已有同片中文、双语或未标语言的
`Film.srt` 会跳过。入库任务的“有字幕”表示该 STRM 有可配对的字幕，英语等其他语种也算。
