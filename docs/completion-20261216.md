# 链签 12 月 16 日复验

各项使用本机的隔离 MySQL 8.0.46、Redis 8.4.0 和回环地址，JSON 中保留了实际 JAR 及结构指纹。

## 创建、看板和 Redis 故障

- 自动短码通过独立事务尝试候选。固定序列验证主表冲突、路由表冲突、同分片大小写冲突、跨分片大小写并存、全局锁入口、11 次耗尽和保留路径。路由写入拒绝时主表没有孤立记录。非短码唯一索引错误未被重试。自定义短码冲突和永久占码仍由实际数据库判定。全局锁入口保留锁，在事务内与其他创建入口共用写入，并省去原来的候选主表预查。
- Chrome 驱动实际控制台。真实 5 月 2 日第 2 页在返回前被测试器暂缓，切换到 5 月 3 日后先显示 2 条正确记录。放行旧页后仍为 2 条，分组对话框可打开和关闭。
- Redis 整体停机时旧跳转入口返回 HTTP 200 的通用错误体，本轮改为 `503` 和 `Retry-After: 1`。空 Redis 和不完整位图启动后，已登记短链可受控回查。在隔离环境暂停应用写入，扫描全部 16 个路由分片，核对 19 个占码。恢复后 16 条活动短链返回完整目标，过期、回收站、永久删除各一条仍不可跳转。位图约 179 MB，最后一次停止到健康约 33.8 秒，包含重启时间。这是离线恢复验证；生产执行前需规划 Redis 预留内存、阻断所有写入口，并验证 Stream 或其他 Redis 数据的独立恢复。
- 聚合部署里管理端限流原来还命中 Feign 的内部请求。发现限流用例能被 Feign 解码异常误判为拒绝权限，修复时把过滤器限定在管理 API。复跑验证匿名窗口重置、Redis Lua 失败不扣请求额度且保留前端兼容错误体。两个账号各产生相同访客代号的一条访问，各自得到 `PV/UV/IP=1/1/1`，跨账号读取被拒绝。
- 短码大小写变体在不同分片上可各自保有路由。旧统计排序规则让两条链接的明细各返回 2 条。切换统计列排序规则并按精确路由做权限判断后，两条链接的明细各为 1，PV、UV、独立 IP 各为 `1/1/1`。同分片未登记大小写别名不能查询统计。迁移脚本也在旧试验库应用过，保留了原有行数，回滚式插入验证未来可保存两种大小写的日报。已经合并的历史聚合必须依靠保留的原始事件另行重算。线上数据库无需为复跑本报告而连接。

## 性能和容量

首访对照每档每组创建 20 条，固定预热在数据库提交之后，SQL 计数已扣除读取计数本身的一次查询。访问比例为 10%、50%、100% 时，冷组查询分别为 4、20、40 次；预热组三档均为零次首访 SQL。预热常驻 2,060 字节，冷组占 206、1,030、2,060 字节。小样本首访 P99 取到接近样本最大值，10% 组只有 2 次访问。本轮数据支持评估按访问比例预热的取舍。

数据倾斜每组 4,096 条，均匀组每表 256 条，单组集中到同一分片，最大值与均值比从 1 到 16。单并发读请求中锁等待计数没有增加，不代表多写并发没有等待。

用同一版 JAR、三枚种子、100 条已预热短链和 JMeter 开放式 500 RPS 目标，每种条件各跑三轮，稳态窗口为 15 秒。各轮全程 8,580 次正确的 `302 + Location`，累计 77,220 次；访问明细、去重、日报 PV 和累计 PV 全部逐轮一致，退出时无积压。

| 仅改一个条件 | 成功 RPS，三轮范围 | P99，三轮 |
| --- | ---: | ---: |
| 80/20 热点，批 128 | 494.47–496.93 | 3 / 33 / 18 ms |
| 单条 95% 热点，批 128 | 492.87–496.20 | 4 / 3 / 3 ms |
| 80/20 热点，批 32 | 495.20–496.87 | 4 / 2 / 3 ms |

本机顺序小样本中，响应最快的条件变化落在噪声可能影响的范围内，暂不能据此替换默认批大小。

已有 150 秒公平性实验的 5,400 条真实去重记录在 InnoDB 分配 229,376 字节。按该样本和持续 35 条每秒估算，单月约 3.85 GB，不含日志、备份和复制。当前保留去重记录。回收前须核对最长 PEL、允许的死信重放窗口及备份恢复窗口；无法保证晚到重放安全时继续观测增长。 · [积压公平性](followup-experiments.md)

两实例演练将首个消费者留在 Redis 锁等待状态。第二实例约 3.26 秒后重领同一 Stream ID，交付次数为 2。两实例继续执行后，访问明细、日报、累计和去重各增加 1。Actuator 列出实例内一项固定延迟轮询，配置为 250 ms；该测试实例没有其他注册的 Spring `@Scheduled` 任务。

### 去重记录的保留边界

用同一个隔离故障套件验证提交成功、ACK 尚未发送时的重启恢复。保留去重记录的对照组，重领后访问明细、日报 PV、累计 PV 仍为 `1/1/1`。另一条合成访问初次入账后仍在 PEL，此时在临时库移除该访问的唯一去重记录，再重启消费者。Redis 入流次数仍为 1，同一 Stream ID 重领后，三个计数变为 `2/2/2`，去重表重新登记一条记录。

验证命令为 `python scripts/verify-isolated.py --delivery-only --out <专用临时目录>`。实验使用独立 MySQL 数据目录和 Redis 实例。生产回收前需要确认 Redis 待确认记录、备份恢复和允许重放的最晚范围，以及恢复操作能否保留事件身份。

### 积压诊断复验

`scripts/diagnose-stats.py` 默认为每 5 秒采样，并要求至少观察 30 秒持续积压且没有提交或确认进展，才标记为 `backlog_without_observed_progress`。中途排空、观察到进展或指标重置会重新计时。未知 lag 且 PEL 为空时报告 `unknown_lag`。查询最多 100 条待确认记录，输出的最长 idle 是采样值。提交和确认指标来自指定 Actuator 实例，通过 PEL 和消费组 lag 观察共享队列。

在隔离 MySQL、Redis 和两个应用实例中，将观察窗口缩短到 1 秒。正常空闲和接替实例重领后的采样都是 `empty`。隔离代理卡住提交后的 ACK 时，5 次采样观测到 1 条 pending 且无进展，诊断标记为停滞。接替实例重领后，明细、日报和累计均保持 1 次，去重表只有 1 条记录。默认 30 秒规则另外通过纯逻辑自检覆盖，应用故障注入使用 1 秒窗口。

```powershell
python scripts/diagnose-stats.py --self-check
python scripts/verify-isolated.py --delivery-only --out "$env:TEMP/linkstamp-delivery-recheck"
```

历史短码可先用只读 SQL 查找折叠后相同、原始大小写不同的路由和有风险的列排序规则。名单输出 URL 的 SHA-256 而非原始短码。若进一步调整统计表排序规则，应先用同样大小写的历史路由快照核对别名、已有日报与分片归属，再验证新索引和历史记录的迁移，不改变已发出的短码。[只读审计](../scripts/audit-short-code-case.sql)

增补了按折叠 URL 哈希和日期范围运行的[只读历史回算](../scripts/reconcile-short-code-history.sql)。旧版实访副本的合并日报保存了 2 次访问。按原始短码回算后，两条链接各为 `PV 1 / UV 1 / 独立 IP 1`。回算前后，原始明细和聚合表的摘要一致。

本机 `13307/linkstamp` 的停机只读副本覆盖 16 个路由分片及 2026-11-12 至 2026-11-14 保留的 40 条访问明细，两处均无大小写冲突，当前保留范围无需历史回算。原目录的文件大小和修改时间清单一致，临时副本已清除。更早、已超出明细范围的访问事件无法核验，旧列排序规则仍按发布流程迁移。

回算以当日留存明细去重，小时 UV 和独立 IP 按当日首次出现的小时分配。日报 PV 对齐后，仍需结合来源留存范围和时区确认能否恢复其他数据库的历史。

公开复验入口使用 Docker 和 Python 标准库。脚本在无网络、无主机目录挂载的临时 MySQL 8 容器中生成合成访问记录，直接运行上述 SQL，核对按大小写和小时分账、跨天去重、缺失标识、留存不足、日报缺失以及非法日期和哈希。查询前后核对明细和聚合表摘要，最后删除临时容器。命令只打印校验汇总。[验证脚本](../scripts/verify-history-reconciliation.py)

```text
python scripts/verify-history-reconciliation.py
```

## 复跑

```powershell
mvn.cmd -B -o -pl aggregation,gateway -am '-Dmaven.jar.forceCreation=true' verify
python scripts/verify-isolated.py --out "$env:USERPROFILE/linkstamp-candidate-new" --code-retry
python scripts/verify-isolated.py --out "$env:USERPROFILE/linkstamp-bloom-new" --bloom-recovery
python scripts/verify-isolated.py --out "$env:USERPROFILE/linkstamp-quota-new" --management-rate-limit fixed
python scripts/verify-isolated.py --out "$env:USERPROFILE/linkstamp-first-visit-new" --first-visit-pilot
python scripts/verify-isolated.py --out "$env:USERPROFILE/linkstamp-shape-new" --storage-shape
```

浏览器复验先构建 `console-vue`，再用 `--visitor-dashboard fixed --dashboard-chrome` 指定本机 Chrome 可执行文件。Windows 使用新的 ASCII 输出目录。

[公开验收汇总](release-verification-20261216.json)。详细实测结果按相应报告的章节列出。
