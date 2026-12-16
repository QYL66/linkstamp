# LinkStamp 的上游与改动

历史 `60e2285:NOTICE` 将上游定位到 nageoffer/shortlink 的 `02da2983c9211928cb473bbbaac67b93f925c138`。本次检出了 GitHub 镜像中的同一完整提交，和 `4c74457` 的重点文件进行比较。对比去掉空行与纯格式差异，并归一化 Java 包名。文件相似度只用于定位值得阅读的差异，不能反映贡献比例。[原上游](https://gitee.com/nageoffer/shortlink) · [对应 GitHub 提交](https://github.com/nageoffer/shortlink/tree/02da2983c9211928cb473bbbaac67b93f925c138)

| 归属 | 文件或历史证据 | 判断 |
| --- | --- | --- |
| 继承 | `ShortLinkServiceImpl`、`RecycleBinServiceImpl`、`LinkMapper.xml`、`ShortLinkStatsSaveProducer` | 创建、缓存跳转、回收、分片和 Redis Stream 等基础路径有对应上游实现。 |
| 适配 | `893def5`、`f697dfb` 的服务与统计变更，管理端和控制台 | 命名、部署、页面和短码产品规则适配，统计路径加入消费重领与索引。产品改造与工程优化按各自实现说明。 |
| 项目内实质新增 | `1115e51` 的 `VisitStatsBatchWriter`，`migrate-visit-stats.sql`，`scripts/verify-core.py`，`docs/benchmark/LinkStamp.jmx` | 基线中已有批量聚合、Stream ID 去重、PV/UV/IP 一致性回归、开放式热点压测；对应上游快照没有这些同名文件。 |
| 本次未提交 | `RedirectCacheCoordinator`、`VisitStatsMetrics`、各隔离脚本、管理端业务结果透传 | 协调回填和变更，增加统计投递与消费观测，复验回滚、重领和跨分片，并校验已归档指标。 |
| 尚待作者确认 | 个人职责和结对分工 | 版本历史和文件差异可以确认工程来源，个人负责的范围需由作者补充。 |

`LICENSE` 和适用源码声明随仓库保留。当前 `NOTICE` 恢复历史上游地址及基线说明。[许可证](../LICENSE) · [NOTICE](../NOTICE) · [本次复验](verification.md)

[公开验收汇总](release-verification-20261216.json)。详细实测结果按相应报告的章节列出。
