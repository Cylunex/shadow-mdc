# MDC 两仓规划依据 · 功能盘点与参考项目

[回到产品规划](library-sites-and-swipe.md)

> 这份对照记录的是改造前基线。后续版本已增加 `queue_v1`、站点条目与作品的显式关联、HPP 静态 HTML 子集和客户端片库授权。现行行为见[刷流与插件兼容范围](swipe.md)。

以 `5eeb483` 的 MDC 源码、项目文档和 `mdc-operator` 的只读能力目录为依据。能力目录此次返回 97 项，覆盖识别、片库维护、入库、订阅、播放解析、TVBox 和任务等操作。能力数量不代表网页入口数，也不证明线上已部署本分支。未运行第三方站点脚本，未对私人库或所有真实站点逐一实播。

## 1. 改版前的 MDC 功能基线

基线版本的主导航有九项，[页面调度](../web/src/App.tsx)分别处理作品、演员、分类、榜单、刷流、影视仓、订阅、任务、设置，以及作品和演员详情。下表最后一列为初始提案。现有 Web 页面归属见[导航表](../web/src/components/TopNav.tsx)。

| 现有功能 | 现状和边界 | 建议放置 |
| --- | --- | --- |
| [影片和演员](../web/src/views/UnifiedCatalogView.tsx)、[详情](../web/src/views/WorkDetailView.tsx) | 支持组合查询、演员与别名、制作职责、系列、目录返回和版本播放。可区分仅资料、有文件和 Emby 关联 | 资源仓 → 作品、人物。详情可双向找片 |
| [分类](classifications.md)、[标签](tags.md)、[机构与系列](catalog-entities.md) | 正式词条有稳定身份，题材标签支持层级。角色、机构、片单和版本已有各自含义 | 资源仓 → 分类、人物、片单。影视仓只引用明确映射 |
| [片单与偏好](unified-library.md)、[资料工具](../web/src/views/CatalogManagement.tsx) | 手工顺序、动态条件、想看和编辑能力已存在。片单空间与共同想看范围不同 | 资源仓 → 片单。保留原空间，不自动合并个人站点收藏 |
| [榜单](../web/src/components/DiscoverPanel.tsx)、[发现](../src/shadow_mdc/services/discover.py) | 能浏览、检索、查库和按动作建档。发现结果可以独立于正式档案 | 资源仓 → 收集 → 榜单。站点自身榜单留在影视仓 |
| [入库](../src/shadow_mdc/intake_api.py)、[订阅](../web/src/views/SubscriptionsView.tsx) | 有番号、磁力、链接入口和任务回读。网页有演员订阅与影片队列，CLI 另有按番号或演员盯磁。手动任务独立 | 资源仓 → 收集。来自影视仓的动作复用同一流程 |
| [扫描与识别](architecture.md)、[刮削和整理](user-guide.md) | 本地、映射盘、UNC、STRM、NFO、外部身份、指纹、无番号候选、字段锁、翻译、图片、字幕、词库导入导出、整理计划与记录 | 资源仓 → 整理。文件操作继续受原计划约束 |
| [网盘管线](../src/shadow_mdc/services/pipeline_status.py)、[导出](../src/shadow_mdc/services/strm_export.py) | 115、OpenList、离线轮询与恢复、STRM、媒体服务器通知分段执行。离线任务、已导出与可播放是不同结果 | 资源仓按位置看资产，任务展示阶段与异常。补足可播放网盘版本索引 |
| [任务中心](../web/src/components/TaskCenter.tsx)、[设置](../web/src/views/SettingsView.tsx) | 待确认、运行记录、媒体库与 Emby、网盘与管线、刮削与词典。通用任务和离线任务的标识及重试入口不同 | 保留全局入口，回到触发任务的对象。设置只管连接、策略和默认值 |
| [传统影视仓](tvbox-design.md)、[管理来源](../web/src/views/TvBoxManage.tsx) | 单仓、多仓、JSON/XML CMS、分组、导入检测、来源修订、启停、重测、发布和迁移。JAR/CSP 等运行时有兼容边界 | 影视仓 → 站点、管理来源。保留仓库范围与发布管理 |
| [全部站点](../web/src/views/TvBoxChannels.tsx)、[来源目录](../src/shadow_mdc/services/swipe/feed.py) | 合并 `tvbox:`、`tube:`、`hpp:`。Tube 仍由[原服务桥接](../src/shadow_mdc/services/swipe/tube.py)，HPP 从本机模块读取 | 影视仓 → 同一份站点目录。按来源能力显示页面 |
| [本库播放](playback.md)、[在线源解析](../src/shadow_mdc/services/playback.py) | 本地文件可在支持的浏览器播放。另有 Emby/Jellyfin 深链、外站模板与 VOD 匹配。模板跳转和按编号查 VOD 不一定能列目录 | 可枚举的来源进入站点目录，只能根据作品查找的保留为详情里的播放候选，纯跳转单列 |
| [Media 契约](media-client.md)、[CLI](skill.md)、[HGhub 客户端](../web/src/plugins/mdc-swipe.js) | Media 有作品、目录、Emby 绑定、在线计划及传统影视仓路径。CLI 管理业务。HGhub 客户端用短期会话读在线内容 | 按客户端能力扩展队列，保持原部署与授权范围 |

### 三条刷流路径需要合并的部分

| 现在从哪里进 | 实际行为 | 需要统一什么 |
| --- | --- | --- |
| 作品、演员筛选后进入[片库连播](../web/src/views/CatalogFeedView.tsx) | 带入已加载结果、筛选、游标和索引，当前卡调用 `workPlayResolve` | 保留顺序和起点，复用翻页与进度 |
| 顶部[刷流](../web/src/views/SwipeFeedView.tsx) | 外站与本库是两个模式。本库用随机种子、全部/有文件/想看筛选，点击解析。外站支持自动播放、选集和有限预取 | 加跨仓范围，统一播放触发、失败与返回。现有本库解析可能包含外站，应在仅资源仓模式限定解析范围 |
| 影视仓「刷这组」 | `TvBoxSwipe` 用弹窗挂载同一 `SwipeFeedView`，传入站点条件。顶部刷流去站点详情则会切换页面 | 复用同一队列状态和详情面板，保留条件与列表位置。避免退出后又拉一批 |

目前[在线聚合](../src/shadow_mdc/services/swipe/feed.py)按站点维护分页、分批取数和去重。省略站点时排除 TVBox，再按所需能力选站。显式选择可混刷三类在线来源。资源仓查询走另一条目录链路，尚无把两仓同时交给客户端的一份队列。

[传统仓库页](../web/src/views/TvBoxView.tsx)保存浏览器收藏、最近观看和分集选择。[通用站点页](../web/src/views/TvBoxChannels.tsx)虽共用播放控件，尚未沿用全部收藏和续播记录。[本库进度](playback.md)按作品和版本保存在当前浏览器。Media 端另有 Emby 账号进度和本机线路历史。先兼容读取各自记录，再按可靠关联聚合展示，不用片名覆盖旧记录。

## 2. HGhub 能力逐项核对

依据 [HPP 内容模型](https://github.com/Minireel/HGhub/blob/main/docs/plugin-protocol/05-content-model.md)、[能力约定](https://github.com/Minireel/HGhub/blob/main/docs/plugin-protocol/06-capabilities.md)和[宿主交互](https://github.com/Minireel/HGhub/blob/main/docs/plugin-protocol/08-frontend.md)，对照 MDC 的[宿主桥接](../src/shadow_mdc/services/swipe/bridge.js)、[内容结构](../src/shadow_mdc/services/swipe/content.py)、[站点接口](../src/shadow_mdc/swipe_api.py)和[双向接入说明](swipe.md)。

| 能力 | 目前可用 | 后续重点 |
| --- | --- | --- |
| 首页与推荐 | 支持分区、样式、更多、分页和推荐。无推荐时可取首页条目 | 原站首页、指定分区、跨站推荐各自保留来源和顺序 |
| 分类与筛选 | 两级分类，站点动态条件、单多选、排序、搜索筛选 | 保留各站独有条件，跨站只映射可验证的维度 |
| 搜索 | 有单站查询、联想、热搜、外站聚合和传统仓库搜索 | 统一入口，分站进度、部分重试、与本库同片聚合 |
| 详情与播放 | 演职员、标签、相关推荐、分集、线路和 HLS/普通媒体。支持解析刷新 | 贯通同一条目的收藏、续播、找版本和错误恢复 |
| 演员与标签 | 汇总已加载卡片，点击后按同名分类、搜索或本页过滤处理 | 跟站内实体页、全站索引、本库正式人物档案分开呈现。目前缺少完整的跨站人物库 |
| 图文 | Web 有文章列表、正文安全块、图片、文中视频和关联影片 | 当前对外插件主要把正文转为文本和封面，内嵌图片排版未完全回传。保留阅读位置和文中视频入口 |
| 插件与扩展 | 本地单文件模块，受限的匿名 HTTPS GET、HEAD、逐接口授权的查询 POST 和独立播放主机。另提供给 HGhub 使用的 MDC 客户端 | 未实现完整 HPP 宿主。依赖登录、持久存储、完整浏览器、专用解析器、直播或媒体变换的模块需分别评估 |

面向 HGhub 的 MDC 客户端依赖宿主账号和存储能力，不能当作 MDC 本地站点模块反向安装。该客户端会暂存卡片票据，长时间后只靠票据无法恢复原条目。把稳定条目重新定位、临时资源重解和恢复观看位置分开验证。参考 [HGhub 媒体生命周期](https://github.com/Minireel/HGhub/blob/main/docs/plugin-protocol/09-media-transport.md)。

## 3. 八个项目各取什么

| 核对对象 | 观察到的设计 | MDC 的选择 |
| --- | --- | --- |
| [Minireel/HGhub](https://github.com/Minireel/HGhub) 的[分页](https://github.com/Minireel/HGhub/blob/main/src/plugins/usePagedPlugin.tsx)和[图文](https://github.com/Minireel/HGhub/blob/main/src/plugins/ArticlePage.tsx) | 首页来源、分类、搜索各有范围。页面支持独立分页，图文可以关联媒体。播放中能看详情 | 优先借鉴范围、返回、分集和抽屉。保留 MDC 独立作品详情用于编辑，纯浏览不启动播放 |
| [poisonhs/HGhub-Plugin](https://github.com/poisonhs/HGhub-Plugin) 的[清单](https://github.com/poisonhs/HGhub-Plugin/blob/main/manifest/manifest.json)与 CMS 样本 | 插件清单、单插件版本、分区、分类、详情、播放解析和失效刷新可以分开维护 | 目录只登记可审计来源。逐站检查修订、声明能力和首帧结果，保留上一可用版 |
| [CoderL98/hghub-plugins](https://github.com/CoderL98/hghub-plugins) 的能力表和两个模块样本 | 有的来源提供图文与推荐，有的缺少搜索。另一些依赖当前宿主没有的请求或持久化能力 | 按方法逐项判断，缺少搜索仍能浏览。对依赖缺失给明确原因，逐站自写适配和离线样例 |
| [dart_simple_live_fork 的站点接口](https://github.com/sunset-L/dart_simple_live_fork/blob/master/simple_live_core/lib/src/interface/live_site.dart) | 房间、主播检索、开播状态、清晰度和地址获取相互独立 | 人物检索与内容检索分开。将来直播独立判断在线状态，延后直播播放器和弹幕 |
| [PandaTv 的播放校准](https://github.com/7788dev/PandaTv/blob/master/docs/playback-calibration.md)与[兼容报告](https://github.com/7788dev/PandaTv/blob/master/docs/reports/2026-12-10-tvbox-compatibility.md) | 线路检测、起播、跳转和换源分别验证，保留不支持项 | 站点逐段验收，区分目录可读和首帧成功。换线限同一集同版本 |
| [gugaart](https://github.com/camille3344520/gugaart) 的片库交互和[共享界面层](https://github.com/camille3344520/gugaart/blob/main/ui/build.gradle.kts) | 继续观看、最近添加、演员检索、字幕偏好和侧边播放面板，多端输入有差异 | 作品页优先已有内容。桌面侧栏、手机底部面板、电视焦点返回共享相同语义，工具退到详情次级区域 |
| [mediary-scout 的任务路径](https://github.com/fancydirty/mediary-scout/blob/main/docs/architecture.md)和[多盘版本](https://github.com/fancydirty/mediary-scout/blob/main/docs/virtual-emby.md) | 转存后回读，多盘同片可切换，缺集单独补 | 复用 MDC 现有任务、网盘和 STRM，聚合已核实资产，不增加一套虚拟服务器作为前置条件 |
| [HGhubX 的来源方法](https://github.com/zxsos/HGhubX/blob/main/docs/source-plugins/methods.md) | 视频、帖子、标签、作者及线路有独立方法，按声明启用 | 共用 MDC 展示约定，协议分别适配。HGhubX v1 与 HGhub HPP 单独判定兼容性 |

另外参考 [Stremio 的目录、详情和流接口](https://github.com/Stremio/stremio-addon-sdk/blob/master/docs/api/README.md)区分列表和播放解析，参考 [Kodi 智能播放列表](https://kodi.wiki/view/Smart_playlists)将动态条件留在片单，执行时生成当次队列。已有实现优先复用。上游仅用于理解交互和兼容约定，站点规则和业务实现独立编写。

## 4. 下一轮测试基线

- 从[片库查询](../tests/test_catalog_query.py)、[播放](../tests/test_playback.py)、[Media](../tests/test_media_api.py)加入同一作品多位置、版本隔离、仅资料及只有外部深链的用例。
- 从[传统仓库](../tests/test_tvbox.py)、[混合分页](../tests/test_swipe_feed.py)、[本地模块](../tests/test_swipe_plugins.py)加入缺能力、站点停用、延迟返回、重解与不同授权范围的用例。
- 从[片库浏览](../web/src/views/CatalogBrowsing.test.tsx)、[站点页面](../web/src/views/TvBoxChannels.test.tsx)、[传统仓库页](../web/src/views/TvBoxView.test.tsx)、[刷流](../web/src/views/SwipeFeedView.test.tsx)加入返回位置、面板滚动、选集、队列分页、旧收藏和历史迁移用例。
- 离线样例验证契约，实际站点按清单记录成功阶段。模拟播放通过、真实首帧、拖动恢复和跨端播放分别报告。
