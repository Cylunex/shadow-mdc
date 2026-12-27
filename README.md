# Shadow MDC

本地优先的影片元数据识别、刮削与整理服务。支持编号、来源身份、无稳定编号和用户指定 URL 等识别线索，作品与演员统一浏览。

## 设计重点

- **作品与文件分层**：作品保存标题、演职员、剧情、图片和来源；文件独立保存画质、编码、音轨、时长与指纹。
- **多身份识别**：结合番号、标题、来源 URL、provider ID 和 oshash；确定性身份可自动匹配，低置信候选留待确认。
- **本地线索与增量扫描**：支持实体视频、STRM、映射盘和 UNC；复用未变化文件的技术信息，垃圾过滤不删除源文件。
- **多源聚合与追溯**：按内容类型路由来源，保存字段来源和快照；手动字段锁保护用户编辑，来源失败相互隔离。
- **本地元数据互操作**：读取 NFO、影片同名 sidecar 和相邻图片；导出 Kodi/Emby 可用的 NFO 与封面。
- **演员与分类管理**：维护演员、别名、头像、关联作品及目录人物规则，辅助非标准文件识别。
- **可审计整理**：原地、复制、移动、硬链接和软链接五种模式，先生成计划，执行后保留运行记录与可用的撤销日志。
- **图片与中文展示**：集中保存作品图片和缩略图，复用缓存；中文标题与简介翻译独立于原始来源数据。
- **任务与可选连接器**：查看进度、取消标记和中断恢复；可选接入字幕、115/OpenList、STRM、Emby 与配置化播放来源。
- **发现与收集**支持片库和在线站点双向查找，按作品添加资源、追踪订阅与离线进度。
- **刷流浏览**支持外站、本库及两者混刷，复用片库续播与在线站点的分类、搜索和分集。
- **源管理**集中查看站点能力，导入与检测传统影视仓，管理仓库分组和订阅。

## 开发入口

使用 Python 3.12+、uv、Node.js（推荐 22.13+ LTS 或 24 LTS）、pnpm 和 just。

```bash
just setup
just dev
```

本地 API 和 Web 开发地址由启动命令输出。以下命令在项目根目录运行。

```bash
just test
just check
just build
```

`just test` 运行 Python 测试与前端离线回归。`just check` 还会检查前后端代码格式、静态规则和类型。

在 `web/` 下运行 `pnpm format` 统一格式，运行 `pnpm check` 检查格式、Oxlint 规则和 TypeScript 类型。第三方脚本、构建产物与锁文件不参与格式化。

实际运行配置、站点列表和凭据保存在本地忽略路径或独立运维目录；仓库仅保留脱敏示例。

## 文档索引

- [功能分区、跨来源播放与后续规划](docs/library-sites-and-swipe.md)
- [架构与数据模型](docs/architecture.md)
- [用户指南](docs/user-guide.md)
- [参考项目与取舍](docs/references.md)
- [参考审计与本轮改进](docs/reference-audit.md)
- [性能预算与缓存边界](docs/dev/performance.md)
- [播放连接器](docs/playback.md)
- [Media 原生片库与 Emby 播放](docs/media-client.md)
- [TVBox 源管理接管与 Shadow Media 点播设计](docs/tvbox-design.md)
- [统一作品、人物、机构与播放](docs/unified-library.md)
- [标签标识、展示名称与兼容](docs/tags.md)
- [多维分类与数据迁移](docs/classifications.md)
- [代码与运行数据边界](docs/data-storage.md)
- [MDC skill 与受支持 CLI](docs/skill.md)
- [刷流与解析生命周期](docs/swipe.md)
- [开发文档](docs/dev/index.md)
