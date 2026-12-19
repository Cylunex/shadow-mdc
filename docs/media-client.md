# Media 原生片库与 Emby 播放

移动端契约位于 `/api/media/v1`。分页查询先限制作品集合再序列化，按入库时间与作品 ID 降序排列，游标绑定检索词。每页最多 100 条。Media 聚合搜索与 Web、移动片库采用同一关键词匹配规则，可按番号、展示片名、原片名、演员主名或别名、片商、厂牌和系列查找。人工更改的参演关系会反映到搜索结果，历史作品保留按原始署名查找的能力。

## 连接

在仓库外运行数据目录的既有 `media-server.json` 中添加 `media_client_token`。示例片段如下，需合并到已有配置。

```json
{
  "enabled": true,
  "kind": "emby",
  "base_url": "https://example.com",
  "api_key": "REPLACE_EMBY_SERVER_TOKEN",
  "media_client_token": "REPLACE_RANDOM_MOBILE_TOKEN"
}
```

令牌使用高熵随机值，实际文件放在既定秘密存储边界并设为 0600。移动端只填写服务地址与移动端令牌，Emby 服务端 API Key 留在 MDC。现有 Web 设置保存会保留移动端令牌。

所有移动端接口与封面都要求 `Authorization: Bearer REPLACE_RANDOM_MOBILE_TOKEN`。未配置移动端令牌返回 503，错误令牌返回 401。此令牌授权读取片库及维护播放关联。既有管理 API 沿用原来的网络和网关保护，外部移动访问的网关应只开放该契约路径，不应开放管理 API。现有浏览器登录网关若拦截 Bearer 请求，需要按此窄路径配置访问。

Media 中从「影视 → 媒体库 → Shadow MDC 片库」添加连接。设置页也有入口。HTTPS 为默认选择，HTTP 需显式启用。连接凭据使用独立 Android Keystore 存储。MDC 目录默认独立浏览，可在连接中显式加入聚合搜索。

## 直接播放

`POST /works/{id}/resolve` 返回结构化 `server_id` 和 `item_id`，由 Media 使用已保存的同服务器 Emby 用户登录播放。已关联作品按条目 ID 验证后直接返回。Emby 404 时重新匹配，其他错误保留原关联。首次匹配要求作品番号完整边界命中且候选唯一，多个版本或分片不自动挑选。

持久绑定使用 [Emby Items 查询](https://dev.emby.media/reference/RestAPI/ItemsService/getItems.html) 的 `Ids` 参数精确校验，不带搜索词。返回 ID 与视频类型均须匹配；后续播放直接复用绑定。

没有番号或有多个候选时，在作品详情选择「选择或更换 Emby 影片」，搜索并选一次。候选接口只返回 ID 和标题，选择后用 `PUT /works/{id}/binding` 保存，目标必须为 Emby 上存在的视频条目。关联是服务端全局作品关联，播放权限、进度和时长按 Media 中实际登录的账号及 Emby 条目处理。多账号时优先当前已选账号，不能唯一决定时要求先选择 Emby 账号。

每部作品可保存主要 Emby 条目，也可显式选择配置的在线版本。各分片使用独立续播身份，用户可更换 Emby 绑定。统一演员导航、机构资料、分类组合和片单见 [统一片库](unified-library.md)。

## 验证范围

自动回归覆盖鉴权、静态库分页、检索、番号边界、持久关联复用、无番号手动关联与旧设置保存兼容。客户端回归检查代理前缀、稳定 ID、游标、POST 解析以及重定向不携带移动端令牌。上线前还需在真实 Emby 与手机验证首帧、续播、Seek、无权限条目和返回 MDC 详情。

## 统一分类目录与在线计划

Web 使用 /api/catalog，移动端使用受移动令牌保护的 /api/media/v1/catalog。
works/query 接收组合筛选，facets 返回去重数量；people 汇集两类历史人物档案并保留旧 ref，
无作品档案仍可检索。机构沿用已有 ID，制作、发行、厂牌与平台职责分别保存；系列使用独立档案和成员关系，不作为机构职责。参见[实体与归属关系](catalog-entities.md)。
年代、发行年、演员任意/共同出演、标签任意/全部/排除、机构与文件/Emby 状态可组合。
形式、题材、制作地区存于 work_taxonomy，Web 分类编辑保存的值独立于刮削字段。

POST /api/media/v1/works/{id}/plan 优先返回已确认的 Emby 目标，无法关联时查询配置的在线源。
online=true 可显式只查询在线候选。候选先校验完整编号，再探测清单，返回稳定版本和线路身份。
未经确认的不同 VOD 条目/分片各自记录进度。已有旧 resolve 接口保持兼容。

统一人物现已持久化，原档案作为兼容来源保留，支持合并、撤销、头像与演职关系维护。
机构角色、合作关系和手工排序片单均已提供入口。真机播放由用户验收。
详细边界与验收步骤见 [统一片库](unified-library.md)。


## 按作品播放与混刷

服务声明 `queue_v1` 时，Media 在 MDC 入口显示「混刷」，在作品详情显示「播放与切换来源」。支持片库单刷、上下切换、换一批、版本和清晰度选择。沿用当前连接授权，不需要给 Media 安装 HGhub 插件。接口、范围与 HGhub 临时授权见[统一刷流接口](swipe.md#统一刷流接口)。

## TVBox

MDC Web 中通过测试且启用的 type 0 和 type 1 站点由移动能力 `tvbox_v1` 提供。Media 在当前 MDC 连接内打开 TVBox，通过 tvbox_groups 选择仓库，浏览分类、搜索和选集，复用已有登录与原生播放器。播放请求使用稳定分集标识，客户端需要持有与该连接对应的会话。旧服务可继续使用片库入口。[TVBox 观看、订阅与迁移](tvbox-design.md)

### 关联筛选与片库字幕

支持 `work_filters` 的服务提供 `GET /api/media/v1/catalog/works/{id}/filters`。结果给出演员、系列、制作方和厂牌的目录 ID，客户端可直接按该 ID 检索。

支持 `work_subtitles` 的在线播放计划附带同作品片库文件已匹配的 SRT 和 WebVTT 字幕。原有 `url` 和 `label` 字段不变，另提供 `language`、`default`、`forced` 和 `hearing_impaired`。未识别语言时返回 `null`。多版本的字幕由播放器列出供选择。

客户端用当前 MDC 身份请求 `GET /api/media/v1/works/{id}/subtitles/{key}`，响应采用 WebVTT。服务端每次核对字幕与文件的归属，文件删除、变为软链接或内容无效时返回 404。详见[本地多轨字幕](playback.md#本地多轨字幕)。
