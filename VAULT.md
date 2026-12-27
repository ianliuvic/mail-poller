# 邮件持久化运维

可选的 [DeepSeek 正文及附件联合分析](DEEP.md) 单独部署、按账号开启，默认关闭。

Zoho 仍是权威源。每个账号使用独立 PostgreSQL 数据库和受限登录角色、R2 私有桶和桶级对象凭据、独立 32 字节 AES 密钥。只给运维管理员容器和卷的访问权。进程共享 Linux 用户，不能抵御恶意管理员。凭据与邮件都不能进 Git、工单或日志。

## 部署前

1. 在 VPS 的 Docker `--internal` 网络启动 PostgreSQL 16，使用独立持久卷和 SCRAM，禁止发布端口。数据库禁用 SQL 语句及错误参数日志；客户端只允许接入专网。部署时确保新应用容器同时加入该网络和原应用网络，重建时也要自动加入。不要把数据库放到公共代理网络。未连通前不要启用账号。
2. 管理员分别创建数据库、非所有者 LOGIN 角色（无建库、建角色、超级用户权限）。限制其他数据库的 PUBLIC CONNECT，撤销本库 PUBLIC 的所有权限及 public schema 的 CREATE，授予本角色 CONNECT、USAGE。在空库执行 `psql -v ON_ERROR_STOP=1 -v role="$ROLE" -v aid="$ID" -d "$DB" -f vault.sql`，角色名只用小写字母、数字、下划线。用其他账号角色做拒绝连接测试。运行角色没有 DDL 或 DELETE 权限。不要用生产库执行测试。
3. 单独创建私有 R2 桶，禁用托管域名、自定义域名，限制为本桶对象读写，禁止自动清理和公开分发。每个账号配置自己的 DEEPSEEK_API_KEY。保持原 IMAP 文件夹（含垃圾箱）和已发送目录；检查原账号、登录名、历史 UID 和 UIDVALIDITY 的一致性。
4. 暂停自动部署；停旧采集后对整个 `/data`、部署配置及原镜像版本做加密冷备，并对专用库 `pg_dump -Fc`，分离保管密钥。独立恢复到隔离目录及测试库，验证逐文件、SQLite 完整性、各表行数和内容，核实没有待处理通知。禁止双跑。使用已批准且核实提交的镜像，账号停用时配置下列密钥文件；在同一文件系统内原子改名，权限 0600。按账号逐个启用。没有此文件时保持兼容流程，有文件但数据库不可用时不会回退到旧采集。

`/data/accounts/<ID>/vault.private.json` 的结构（仅字段说明）：

```json
{"owner":"<ID>","pg":{"host":"<internal-dns>","dbname":"<database>","user":"<role>","password":"<secret>"},"r2":{"owner":"<ID>","bucket":"<private>","tenant":"<account-id>","access":"<access-id>","secret":"<secret>","key":"<64-hex>"}}
```

## 运行与恢复

在应用 `/app` 中执行，`ID` 取自 `python accounts.py list`。检索词从标准输入读取，输出包含私密数据，只写入受保护的本地文件；不要把 HTML 渲染到网页、打开外链或运行附件。

```sh
umask 077
python vault.py "$ID" status
python vault.py "$ID" review
python vault.py "$ID" search < /run/private/query > /run/private/result
python vault.py "$ID" search --thread < /run/private/message-id > /run/private/thread
python vault.py "$ID" backfill INBOX 2026-01-01 2026-01-03 --limit 25
python vault.py "$ID" retry "$MESSAGE" fetch
```

- 首轮从已核实的旧高水位开始。没有旧进度的目录以当前最大 UID 为基线。UIDVALIDITY 变化会记录 incident、重新建立基线；核实缺口后按日期静默补偿。实时每目录每轮最多 250 条。任务和游标同一事务提交，`fetch` 成功落库后才创建筛选任务。数据库失联时不前移游标。旧 JSON 游标在新流程中冻结，不可用作直接回滚点。
- 日期按 IMAP INTERNALDATE，左闭右开，最多 31 天、每次 1–500 封。仅补当前已核实基线以内缺失 UID，不动实时游标，不运行 AI、通知、跟进或原件下载。回填保存未分类信头正文与附件清单，需人工确认范围，禁止整库扫描。`--thread` 输入包含尖括号的 Message-ID，匹配该 ID、References 和 In-Reply-To。
- 默认旧轻筛只向 DeepSeek 提交主题前 180 字、去引用正文前 1000 字、至多 12 项附件元信息、方向和联系人/回复标志。缓存限定账号、模型、规则与输入摘要。启用 [clean_enabled](CLEAN.md) 后改为逐封完整清洗和轻筛，不复用其他邮件的判断。低于 0.8、矛盾或不明确进入复核。广告及其他低价值内容标记 hold，等待保留期决定，不自动清理。高置信垃圾在分类后只留定位、会话 ID、时间、大小和判定元数据。旧备份不受影响。业务原件按 `账号/eml/明文SHA256` 和 `账号/quarantine/明文SHA256` 存放，前 12 字节为 nonce，余下为 AES-GCM 密文和标签，完整对象键为 AAD；读回验证标签和 SHA-256。所有附件均隔离，不直接预览。正文上限 5 MiB、EML 25 MiB、解码单附件 12 MiB，超限或不支持的嵌套原件需人工复核。
- `status` 检查目录数、最早同步时间、待办、复核、事件；同时核对 `/health`、实例数、实际镜像。若最早同步时间超过两个轮询周期或积压增长，检查专网、凭据和上游。可恢复错误按 30/60/120/240 秒重试，五次后待复核。修复后可重试 fetch、screen、archive。通知先占用本地账本，发送状态不确定时只复核，必须人工对照飞书确认，不得自动重发。禁用账号后先等工作进程退出，再轮换凭据或移除。移除账号还必须另行撤销外部角色、对象令牌和密钥文件访问。
- 正式切换验证成功后恢复原部署策略。定期对数据库及应用卷分别加密备份，并验证独立恢复和 R2 抽样解密。回滚前停新进程，导出待处理队列和最新账本。若仍未采集新信可直接恢复原卷和镜像；否则先核对各目录 epoch、已处理连续 UID 与原件、账本和未决投递，保留最新账本及跟进记录，逐条处理不确定项后再恢复旧版。禁止直接覆写旧快照或跳过待处理 UID；不能证明边界时保持停用并人工复核。

测试：安装 requirements.txt，执行 `python -m unittest discover -q`。数据库测试需两个独立、全空的测试库，分别以 `a`、`b` 初始化，环境变量 `VAULT_TRIAL` 由私有文件注入 JSON，键为 `a`、`b`，值为上述测试配置（`r2` 为空对象），禁止使用生产凭据。
