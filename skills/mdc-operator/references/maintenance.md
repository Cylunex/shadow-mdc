# 片库整理与收口

## 标签和展示名

先读详情。`works.tags` 按增量操作，保留其它标签，支持注册表的别名归一：

```json
{"work_id":"REPLACE_WORK_ID","add":["LTX","经典","forum"],"remove":["REPLACE_TAG"]}
```

这里的标签仅为输入示例，按用户真实要求取子集。查询时使用 `tags.list` 返回的正式 ID。
`works.update {"work_id":"REPLACE_WORK_ID","title":"REPLACE_DISPLAY_TITLE"}` 修改展示名，
也支持明确给出的演员、剧情、制作商、系列或整组标签，默认 `lock_edited=true`。
时长使用 `runtime_seconds` 写入正整数秒，不接受分钟、零、负数或小数。
可靠来源补空时使用 `only_missing=true, lock_edited=false`，服务端保留已有值与人工锁；
省略字段保持原值。普通手动更正沿用默认覆盖与锁定行为，写入后回读详情和时长筛选。
整组 `tags` 是替换，普通补库追加标记应使用 `works.tags`。编辑后读 `works.detail` 核对。

## 维护标签和分类词条

作品标签增删与词条管理是两件事。`tags.dictionary {"q":"REPLACE_QUERY","offset":0,"limit":100}`
分页查询词条，包含来源标签、隐藏状态、别名和 revision。新增用 `tags.create`：

```json
{"name":"REPLACE_NAME","aliases":["REPLACE_ALIAS"],"hidden":false}
```

改名或显隐用 `tags.update`，保留真实 ID，并提交当前 revision：

```json
{"tag_id":"REPLACE_TAG_ID","name":"REPLACE_NEW_NAME","revision":1}
```

省略 aliases/hidden 保持原值，旧名称会自动保留为别名。修改后重新查询并用作品筛选核对。
已隐藏的来源标记仍保存在作品原始标签中，不批量删库或重写历史标签。
作品分类词条用 `classifications.create {"dimension":"genres","name":"REPLACE_NAME"}`，
或 `classifications.update {"term_id":"REPLACE_TERM_ID","name":"REPLACE_NEW_NAME","revision":1}`。
分类更新省略 aliases 保留原值；冲突回读，不自动采用较大修订号覆盖他人修改。

`tags.rules` 返回展示顺序、常用筛选和噪声规则以及字典 revision；用户明确要求修改全局规则时，
将读取结果中的 rules 按要求最小修改，再用 `tags.rules.update` 提交。普通标签改名不修改全局规则。
这些数据保存于运行词典/数据库，不通过改源码、改 seed 或重启服务完成。

## 只补空

```json
{"work_id":"REPLACE_WORK_ID","fields":["actors","artwork","translation"]}
```

调用 `works.fill`，默认字段如上。先用 `describe works.fill` 核对当前连接可用的字段。
可选字段为 `title/plot/actors/artwork/translation/runtime_seconds/release_date`。

按缺项清单处理时，保留原作品 ID，回读 `works.detail` 核对编号和当前缺项。仅传仍需补齐的字段。
简介、时长、年份、封面分别对应 `plot`、`runtime_seconds`、`release_date`、`artwork`。
分类另用 `classifications.fill`，只提交有依据的维度。缺少补空权限时保留清单并报告缺失的能力。
`works.lookup` 会重新刮削，可能覆盖已有资料。`intake.item` 对已建档的编号可能跳过刮削，两者都不适合代替补空。

- 元数据只查询和写入被请求且为空的字段，不改其它元数据，也不覆盖人工锁。
- 只接受达到既有匹配门槛的来源记录；没有编号时不自动套用远程演员，改用有依据的 `works.update`。
- `release_date` 只接受匹配来源的发行日期，不从编号或榜单年份推算。缺少可信日期时保留空值。
- 日期型纯数字番号和一位流水号仅限已建档的日本 JAV。保留前导零，要求库内唯一、来源编号一致，且来源 ID 已关联同一作品或原片名相符。仅有编号无法证明身份。
- 编号解析会丢失分段号等身份信息时，返回 `incomplete catalog code match`，不查询母版。遇到重号或查询期间身份变化导致的 409，重新核对原 ID 和编号。
- translation 跳过已有翻译、人工填写和被锁的片名或剧情，沿用当前翻译配置和缓存。
  Google 翻译并发上限为 2，短暂错误最多重试一次。限流时遵守 Retry-After，较长等待返回 HTTP 状态或 cooldown。
  遇到部分失败先检查 changed 并回读作品，只对仍缺的译文单独调用 `fields=["translation"]`。
- artwork 为缺封面或只有剧照的作品补封面，保留剧照和人工选定的封面，并复用已有缓存。
- 返回 `changed/errors/outcome`。缺少可信资料或下载失败会报告失败，不能把部分更新说成全部补齐。

演员档案头像可用 `actors.images.fill` 补齐，默认不强制刷新；执行前看 schema，按范围设置 limit。
预演 `dry_run=true` 不写数据库、别名、图片或索引文件，`planned` 表示可匹配数，`filled` 为零。
正式下载失败保持待补，不把失效远程地址计为补齐；`download=false` 仅保存来源地址，
不证明最终图片可以显示。下载成功会校验图片内容并立即更新文件索引。
`visible_profiles` 单独统计统一档案中新增可显示的本地头像，合并档案只计一次；
人工清空或指定的头像仍受保护，来源记录写入数可能大于可显示档案数。
这与作品缺演员名单是两种操作。批量使用 `prepare works.fill`，见 [批量工作](batches.md)。
确实需要替换已有未锁元数据时才用 `works.refresh`，沿用重刮配额。
已核实来源时可传 `{"work_id":"REPLACE_WORK_ID","providers":"r18dump"}`。
回读 `selected_provider`、发布日期、演员和对应的 `field_sources`。

## 演员档案维护

服务目录支持时，`actors.update` 接受 `person_id/name/revision` 及明确修改的字段；省略字段保持原值，
不要把展示图片路由当作新的来源地址。`actors.merge` 只对已经确认是同一人的两份档案使用，
携带 `target_id/source_id/target_revision/source_revision`，冲突先回读。
合并保留双方名字、别名、关联与资料；`actors.merges` 读取合并记录，
`actors.merge.undo {"merge_id":"REPLACE_MERGE_ID"}` 可撤销没有后续冲突的合并。
姓名相似、大小写相同或短昵称本身不构成合并依据。

`metadata.lookup.providers` 可传 `true` 查询已配置来源、`false` 禁止远程查询，
或传逗号分隔的正式来源 ID 定点查询；未知 ID 拒绝执行，省略沿用本地优先的默认行为。
来源拒绝访问或限流后进入冷却，不自动切换传输；连接池等待超时单独报告，不反复重试同一池。

## LTX 选择

自动入库、盯磁和失败换磁共用磁力排序：番号匹配优先，再优先名称中明确标识的完整 LTX 发行，
随后按现有字幕、画质与体积排序。错误番号、sample/trailer 和过小片段不会靠 LTX 标识胜出。
用户指定的磁力优先于自动选择。名称标识是候选线索，不能当作实测画质。

## 离线失败、OpenList 已存在、缺 STRM

先用 `intake.job`、`intake.status` 和 `intake.pipeline` 读取原任务和作品：

- 批次优先用 `intake.receipts` 传入 `info_hashes`，每次最多 200 个完整的十六进制哈希。
  只计 `stage=in_library` 且 `exported=true`，歧义、未查到、导出缺失和失败分别列出。
  有 STRM 仍不能证明 Emby 已索引或可播放。等待后台整理时交还任务，避免循环调用。
- OpenList/115 的 10008 表示已受理。核验中为 `verifying`，超时转为 `result_missing`。
  已核实 115 原任务状态为 -1 时，可用 `intake.failed_result` 传原 task_id、info_hash、
  provider_status 和实际 progress 纠正旧的未匹配记录。不要将未完成文件导出。
  已有本地任务用
  `intake.recover {"task_id":"REPLACE_OFFLINE_TASK_ID"}` 重新交给轮询器核对结果并补导出。
  它不提交第二次下载，返回 `rechecking` 仍是等待核对。源文件找不到或权限/配置有误时按实际错误收口。
- 已完成却缺导出、或导出失败，也用 `intake.recover`，保留原下载身份和远端任务 ID。
- 如果 115 原离线任务按完整哈希回读已完成，且其文件 ID 确认属于原目标目录，可向
  `intake.recover` 同时传入 `task_id`、`info_hash` 和文件或文件夹的精确 `result_name`。
  确认 CLI schema 支持这些参数，然后回读同一任务的远端路径和 STRM。共享目录里的新文件名不能代替这份证据。
  已取消任务不能这样复活；已有实际 STRM 文件会跳过。
- 确认需要换磁后用 `intake.next`；需要停止时用 `intake.cancel`。既有恢复控制器先确认撤销，再提交替代磁力。
  盯磁和榜单自动离线不会重试已耗尽的磁力清单；发现新磁力后可继续尝试，明确的手动提交仍可重试。
- 用户明确要求清理无媒体的原始磁力占位档案时，用 `intake.discard_placeholder` 提交准确的 `work_id` 和 `task_id`。
  默认预演，`outcome=planned` 时才传 `dry_run=false`。它只删除该占位档案与其唯一的本地任务，
  有媒体、正式资料或其他关联时拒绝，且不会删除远端任务或源文件。执行后用两条原编号回读。
- `strm.status` 看导出配置和 Emby 待通知；`strm.rewrite` 按当前配置重写已管理 STRM，
  `strm.notify` 重试待通知。重写不能替代远端源文件恢复，也不保证 Emby 已完成索引。
- skill 不开放删除对账、迁移导出根目录、删除源文件、账号登录或凭据变更。

执行后持续读原 `intake.job`，报告 `status/stage/error/strm_path`；必要时用播放解析核对媒体服务器状态。
不能以 HTTP 200、重新进入 running 或发送了通知来认定收口完成。

## 重复档案与离线媒体归属

`works.merge` 传入原始占位 work_id、task_id、完整 info_hash 与已有同哈希磁力的 target_id。
先预演。用户明确要求合并且返回 planned 后，沿用原参数和 dry_run=false。回读原任务、
目标作品和导出回执。只合并同哈希的原始占位档案，保留原离线编号、媒体路径与目标元数据。
不动源文件。活动任务、已有其他归属或独立资料会返回冲突，停止重复尝试并报告具体原因。

## ed2k 和其它链接

`intake.magnet.*` 只接受 BT 磁力。来源页面可用 `works.lookup` 或 `intake.item` 建档，
已有作品的明确下载链接用 `intake.link.submit {"work_id":"REPLACE_WORK_ID","url":"REPLACE_DOWNLOAD_URL"}`。
直连 115 的 skill 链路不支持 ed2k，会明确拒绝；OpenList 仅转交给其实际支持的下载后端，
结果仍需核对。不能把 ed2k 建档成功、链接保存成功或 OpenList 接收当成 115 下载成功。

## 从 OpenList MP4 补缺失封面

在 MDC 所在 Linux 主机使用同版本的 `python -m shadow_mdc.cover_worker`，传入
`--config <本机回环技能配置> --data-dir <MDC数据目录> --screen <本机筛查依赖目录> --limit 3`。
默认只预览，显式加 `--apply` 才会读取视频并调用 `works.fill_cover`。每次 1 至 3 部，执行后退出。
需要本机 FFmpeg、FFprobe、可用的 /proc 和支持稀疏文件的临时目录。
筛查目录用独立的 `pip install --target <目录> nudenet==3.4.2 onnxruntime==1.23.2 numpy==2.2.6 opencv-python-headless==4.12.0.88`
准备，仅允许运行用户写入。检测在本机完成，无需向外部服务发送画面。

- `intake.cover_candidates` 按任务 ID 分页。只处理已完成且唯一匹配的非 JAV，跳过番号、日区、身份不明、人工锁、已有封面、多视频目录及来源不符的 STRM。
- 每部只沿用 OpenList 播放链接。每部 MP4 先读文件头，按顶层容器长度定位，必要时补读一次尾部索引或跨界索引。视频片段最多读一次，三段合计不得超过 8 MiB。
  在时长 20% 附近找最近关键帧，用连续 24 帧选代表图。曝光、对比度或本地画面筛查未通过即跳过。模型可能误判。
- 单进程串行，分段和作品之间分别至少 30 秒。OpenList 302 是首次读取的一部分。最近 24 小时最多尝试 12 部。
  离线队列活动时暂停。异常响应、超时或不确定写入会结束整批，保留至少 24 小时冷却，不自动重试。
- `pan/frame-covers.json` 保存按磁力哈希去重的尝试和结果，已尝试的作品不会自动再次请求。
  对旧版因缺索引或超预算而跳过的作品，可按用户指定重复传入 `--retry-work-id <作品ID>`，每部仅可复测一次。只处理列出的原作品和原哈希，不补位，原尝试保留并计入滚动配额。
  写入前重新核验原任务和封面，
  写入后回读作品，来源为 `openlist-frame`。只补 MDC 海报和列表缩略图，不改网盘文件，不触发全库同步。
