# 链签终版复验

后续完成了自动码事务重试、真实 Chrome 看板、Redis 故障与离线恢复、限流隔离和首访 SQL 对照。下文保留首轮测量口径。[12 月 16 日复验](completion-20261216.md)

后续实测覆盖了创建阶段 Bloom 的候选成本和 150 秒持续积压。积压复跑修正了反复从 PEL 队头扫描造成的延迟。[创建对照与公平性修复](followup-experiments.md)

本轮在 `4c74457` 的已有改动上继续，测试使用 Windows 11、Java 17、MySQL 8.0.46、Redis 8.4.0 和回环网关。新数据只进入专用测试实例。上一轮缓存、统计和 500 RPS 证据仍按各自 JAR 哈希保留。[上一轮复验](verification.md) · [上游来源](contributions.md)

## 首轮交付

| 项目 | 改前证据 | 改后证据 |
| --- | --- | --- |
| 5 月 2–3 日看板，PV/UV/IP = 4/3/1 | 四访客样本汇总新 1、老 3，明细为新 2、老 1 | 汇总和明细均为新 2、老 1 |
| 加入 5 月 4 日零点的访问 | 同一历史窗口变成新 0、老 4 | 汇总仍为新 2、老 1 |
| 补投 A 的区间前访问 | 汇总仍为新 0、老 4 | 新 1、老 2，PV/UV/IP 仍为 4/3/1 |
| 日期、分页请求返回乱序 | 乙的第二页先返回后，界面状态保留甲的汇总 | 汇总归乙的日期请求，明细保留乙第二页。迟到失败、切换分组和关闭都有保护 |
| 25 条同秒明细 | 原排序缺少次序相同的处理 | 单链和分组均分页 10/10/5，无缺重，重新访问第一页顺序一致 |

访客先按当前窗口是否活跃筛选，再按有记录的首次有效访问归类。外部仍接收含结束秒的时间参数，SQL 内部使用结束秒加一后的左闭右开窗口。软删除事件不参与，空访客标识计作 PV，明细标「未识别」，分类与 UV 排除它。空窗口保持原 API 空结果。对请求级别使用一套日期/对象版本，明细另用页序号，关闭时撤销当次请求资格。前端实验直接执行 Vue 组件的真实请求函数，借助可控 Promise 交付响应顺序。真实浏览器交互录屏仍未做。

在真实 MySQL 另比较了单链日志两种查询。两案均使用既有 `idx_link_user_time`，小样本扫描 34 行；单次执行顶层分别约 0.063 ms 和 0.079 ms，没有新增索引。该对照用于解释选型，实际网关与分片查询用独立 HTTP 回归验证。 · [看板乱序复现](../console-vue/tests/dashboard-order.check.mjs)

## 冷链接、故障与限流

- **创建、缓存和路由**。普通、自定义、聚合端锁创建、批量四类入口都产生唯一的路由记录，清除单条正缓存后仍返回目标。管理端 XLSX 批量导出、第二次写失败后项目回滚、跨账号同码竞争、永久删除短码不复用由 `verify-core.py` 复验。Java 复现 Murmur 哈希为零原先生成空短码，改后为 `0`。真实 MySQL 记录了 `short_uri` 区分大小写、`full_short_url` 默认不区分大小写；同分片的未知大小写别名改前误跳到了已登记地址，改后返回未找到页。通过 SQL 模拟的两个不同分片自动码夹具仍分别跳到各自的地址。可注入自动码碰撞重试、大小写历史数据迁移与跨大小写访问统计尚待验证。
- **Bloom 数据缺失**。保持 MySQL，分别移除专用 Redis 的位图和 Bloom 配置。旧版位图丢失组三条活链全跳未找到页。改后两种缺失条件下，三条活链均返回正确目标，永久删除的链接仍跳未找到页。负结果在回填锁内使用共享 Redis 预算查询路由，超额返回 `503 + Retry-After`，并保持负缓存为空。默认 50 次/秒，专项将额度调为 4 次/分钟以稳定构造超额。正常热缓存路径沿用原实现。Redis 整体不可用、在线版本切换、完整分片重建属于后续演练。
- **统计投递与恢复**。全量隔离回归重跑投递被拒、已入流但回复超时、提交后停机重领、坏批、ACK 失败、跨日旧 Cookie 和跨物理分片往返。新增成功事务提交与成功 ACK 的秒级时间指标，真实故障回归校验两个时间前进。专项另外注入一次 Redis 读锁获取错误和一次 `XREADGROUP` 错误，后续轮询均恢复；读锁失败的事件留在 PEL，重领后入账且未进入死信。55 条旧 PEL 与 4 条新待处理事件并存时，四条新消息全部入账约 0.044 秒，最终 59 条对账并排空约 3.444 秒。该结果来自有限追加新事件的试验，持续流量下的公平性和去重表长期回收待复验。诊断命令采集 lag、pending 及最多 100 条待确认记录的 idle，无积压记空闲。ACK 后删除 Stream 项依赖单消费组。
- **管理端限流**。用户透传过滤器顺序为 0，限流过滤器为 10。6 秒、5 次测试窗口中，第 6 次匿名请求收到原业务错误体和 HTTP 200，持续发送不刷新 TTL。改前匿名与登录账号 `other` 串用额度，改后匿名仍共用总配额，`other` 与第二账号保有各自额度。两个账号的分组权限断言通过。新 Redis 键将匿名与登录账号分开，旧短周期计数按自身 TTL 过期；本次保持业务错误协议。限流 Redis 异常仍返回既有失败体，服务端日志可区分。

分组按当前归属查询，跨时区使用 UTC+8。新的迟到时间线先由真实 CookieJar 访问两条短链，同一浏览器得到两个路径限定的标识，再将带固定时刻的合成事件写入隔离 Stream。L1 在两个物理分片间往返，先入账第二天的事件再补投第一天；两天 PV/UV/IP 为 1/1/1 和 2/2/1，窗口汇总 3/2/1。两链回到同组后报表为 4/3/1，移入回收站后为 1/1/1。完整隔离回归另验证同 Stream ID 的重领去重。

## 性能

本次用 24 条固定自定义短码做 12 次首访，种子 1001 交错顺序。提交后的手动预热与冷回填各创建 12 条，分别访问其中 6 条，逐条检查 302 完整目标。两组首访中位数分别为预热 9.77 ms、冷回填 13.33 ms，预热了 6 条未访问链接，12 个缓存项占 1,236 字节。预热是测试端发 Redis 命令，报告单独记录 CLI 开销。样本用于解释取舍，尚未单独取得业务 SQL 次数及创建候选使用 Bloom 的有效边际成本。当前未改生产预热策略。

上一轮基于同快照和索引的改前改后 500 RPS 各三轮两版各 101,361 次成功、六轮四项对账一致。该记录属于上一轮 JAR；本轮新 JAR 只做了首访与功能回归。创建 TPS、冷热占比扩大实验、单热点和批大小变量、均匀与单组分片倾斜仍待单独测量。

## 复跑与回退

```powershell
node console-vue/tests/dashboard-order.check.mjs
python scripts/check-benchmark.py
python scripts/diagnose-stats.py --self-check
mvn.cmd -B -o -pl aggregation,gateway -am '-Dmaven.jar.forceCreation=true' -DskipTests package
python scripts/verify-isolated.py --out "$env:USERPROFILE/linkstamp-visitor-review-v1" --visitor-dashboard fixed
python scripts/verify-isolated.py --out "$env:USERPROFILE/linkstamp-bloom-review-v1" --cold-redirect fixed
python scripts/verify-isolated.py --out "$env:USERPROFILE/linkstamp-quotas-review-v1" --management-rate-limit fixed
python scripts/verify-isolated.py --out "$env:USERPROFILE/linkstamp-integration-review-v1"
python scripts/verify-isolated.py --out "$env:USERPROFILE/linkstamp-first-visit-review-v1" --first-visit-pilot
python scripts/verify-isolated.py --out "$env:USERPROFILE/linkstamp-late-review-v1" --late-stats-timeline
python scripts/verify-isolated.py --out "$env:USERPROFILE/linkstamp-code-case-review-v1" --code-case fixed
python scripts/verify-isolated.py --out "$env:USERPROFILE/linkstamp-delivery-review-v1" --delivery-only
```

每次用全新目录，Windows 建议用 ASCII 路径。前序失败包括 MySQL 错误日志默认写入受限目录、管理端返回 XLSX 被当成 JSON，以及看板测试里 Node 全局对象未显式导入。运行器已显式设置日志路径，创建专项使用聚合端 JSON，Node 测试也已通过作用域内 ESLint。前端生产构建已通过，Vite 有产物体积提示。无表结构迁移，按上一轮 JAR 或相应源码回退。隔离脚本退出后只需处理该次目录。CI 配置已新增看板及诊断自检，尚无远端执行记录。

| 验收状态 | 范围 |
| --- | --- |
| 已复现并修复 | 新老访客汇总、前端异步覆盖、缺 Bloom 的活链误判、匿名与同名账号串用额度、空短码与未知大小写别名 |
| 已有机制通过复验 | 四创建入口、无孤立记录、已有缓存回滚、迟到分组统计、两消费者接手、保留短码占用 |
| 待实跑 | 可控自动码碰撞、完整中间件不可用与重建恢复、消费积压公平性、创建阶段 Bloom 成本和数据倾斜 |
| 按现有实现保留 | 回源保护、单消费组 ACK 删除规则、短码历史排序规则，现有证据不足以调整持久化或重建架构 |

[公开验收汇总](release-verification-20261216.json)。详细实测结果按相应报告的章节列出。
