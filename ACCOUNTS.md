# 邮箱接入与隔离

PostgreSQL 持久化、DeepSeek 初筛与私有原件归档按账号显式开通。配置与回滚步骤见 [VAULT.md](VAULT.md)。未配置的账号沿用旧采集流程。

只允许持有该应用容器运维权限的人管理账号。在容器 `/app` 下操作，保证 `/data` 为本应用独占持久卷，且支持文件锁、原子改名和 SQLite。`gateway.py` 每约 2 秒检查注册表，每个启用的账号启动一个独立进程，停用时撤销路由并终止该进程。进程共用系统用户，属于应用逻辑隔离；需要防范不可信系统管理员时必须另用独立容器、用户和卷。

## 日常操作

```sh
python accounts.py list
python accounts.py validate
python accounts.py add < /run/secrets/new-mailbox.json
python accounts.py test "$ID"
python accounts.py enable "$ID"
python accounts.py disable "$ID"
python accounts.py remove "$ID"
```

`ID` 为 add 返回的 `mb_…`。新增默认停用，`test` 仅用校验证书的 IMAP TLS 登录、只读选目录和检查 UIDVALIDITY。停用后等待进程退出再移除；如仍占锁会拒绝。移除清除注册表中的凭据，保留 ID 墓碑和历史；再次新增生成新 ID。外部密钥源、旧环境和备份须单独撤销或轮换。`list` 只列 ID、服务商、启用状态、配置支持的能力；实际权限还取决于远端授权和知识库文件。

示例仅供制作权限 0600 的密钥文件，勿将真实值放进命令行、仓库、日志或聊天。每次 add 读一个对象：

```json
{"provider":"imap","host":"imap.example.org","port":993,"user":"sales@example.org","password":"替换为应用密码","folders":["INBOX"],"sent_folder":"Sent"}
```

```json
{"provider":"zoho","host":"imap.zoho.com.cn","user":"team@example.org","password":"替换为应用密码","folders":["INBOX"],"brand":"hongxiu","integrations":{"ZOHO_REGION":"cn","ZOHO_CLIENT_ID":"替换","ZOHO_CLIENT_SECRET":"替换","ZOHO_REFRESH_TOKEN":"替换","ZOHO_MAIL_ACCOUNT_ID":"123456","CAMPAIGNS_LISTKEY":"替换","FEISHU_APP_ID":"替换","FEISHU_APP_SECRET":"替换","FEISHU_RECEIVE_ID":"替换","FEISHU_VERIFICATION_TOKEN":"替换"}}
```

- `folder` 兼容旧单目录配置，默认 INBOX；其他目录使用服务器 IMAP 名称（含 modified UTF-7）。Gmail 仅限允许应用密码时；未接入 XOAUTH2、Graph 或 SMTP。普通 IMAP 默认只处理收件、已发送索引和本地追踪等，无 Zoho 能力。没有飞书接收配置不会外发通知；配好后才启用，避免漏通知。
- 飞书接收目标、询盘 webhook、追踪口令、Zoho 邮箱 ID、refresh token 和营销列表不得跨账号共享。只有明确 `brand: hongxiu` 且提供 `DEEPSEEK_API_KEY` 才启用红绣分析；回复另需 `HONGXIU_RAG_TOKEN` 和账号目录内 `knowledge/voice.md`、`knowledge/reply-rules.md`。不要将客户资料写入共享品牌知识库。默认无品牌的账号只做普通收件。`integrations` 允许项见 `accounts.py`。无来源旧卡拒绝，回调须有飞书 token 和有效签名。
- Zoho 联系人只用本账号的 Campaigns 授权和唯一列表，无需 Mail 账号读取权限。保存草稿需 [ZohoMail.messages.CREATE](https://www.zoho.com/mail/help/api/post-save-draft-template.html)。已核实的单账号迁移可沿用原授权；新账号或凭据变化需要已有的 [ZohoMail.accounts.READ](https://www.zoho.com/mail/help/api/get-all-users-accounts.html) 核实 API ID 和主邮箱地址，缺权限时拒绝草稿，不自动扩权。IMAP UID 仅用于 IMAP 回查，回复引用 MIME Message-ID。无邮件发送接口。
- 停用后运行 `python accounts.py credentials "$ID" < /run/secrets/rotation.json`，对象可含 `password` 或完整替换的 `integrations`。禁止改用户、主机、既有 Zoho ID、区域或列表。注册表 `/data/accounts-v1.json` 在本地以 0600 明文保存，务必限制挂载权限并加密卷和备份；不得直接编辑或单独重置注册表。
- `python accounts.py history "$ID" INBOX --limit 100` 只归档最近 N 封原始 EML，按账号、目录摘要、UIDVALIDITY、UID 分开，最多 10000，不改实时游标、不分析、不通知。`python accounts.py attachment "$ID" "$KEY" 0 > /secure/file.bin` 按缓存中的完整 key 只读回查附件（从 0 计），校验账号、目录及 UIDVALIDITY。输出文件须存于私有目录，先设置 `umask 077`。
- 每个账号的面板为 `/a/<ID>/tracking`，HTTPS 登录，`TRACKING_PAGE_TOKEN` 缺失则关闭。新扩展使用 `/a/<ID>/api/tracking/register`，POST JSON 带 `account_id` 及匹配的 `sender`，用 `X-Tracking-Key` 认证；像素 `/a/<ID>/t/<token>.gif` 只计已登记 token。每个账号的追踪、会话、模板、跟进、联系人、统计和报告均独立。WhatsApp 环境只允许明确迁移的单账号继承。

## 原账号兼容条件

- 只有显式迁移、处于启用状态的唯一原账号能接收旧路径。停用即撤销入口，删除后重加同邮箱不会继承旧入口。旧 `/t/` 只计已迁移或经旧扩展认证登记的令牌；未登记、仅能解码收件地址的旧链接无法确定来源，不计数。旧 `/api/templates` 系列和 `/api/tracking/register` 要求原账号的 `X-Tracking-Key`，登记另需匹配的发件邮箱，冲突的账号标识拒绝。迁移发现旧追踪记录存在其他发件人时停止，需人工核对。
- 旧飞书卡必须通过原 verification token、应用 ID、接收群或操作者、旧通知账本、旧缓存、文件夹以及切换时 UID 范围和当前 UIDVALIDITY 检查。只有携带 `folder::uid` 的操作参与兼容；旧“加联系人”按钮没有邮件键，拒绝。旧草稿保存前另比对 IMAP 原文的发件人、主题、日期和缓存正文。缺任何证据时不执行。
- 对于已核验的 `41b2dae` 单账号旧容器，若未显式设置 API 账号 ID，可在下方 `migrate` 后附加 `--legacy-source /run/legacy/main.py`，只读挂载旧镜像中 `/app/main.py`，仅当源码摘要固定匹配且旧发件地址与登录地址一致时导入历史 ID。不会执行旧源码。仅原 OAuth 客户端、密钥及刷新凭据匹配时复用原绑定。其他账号不继承。

## 首次部署与迁移

1. 确认仅目标应用，核实 Git 分支、自动部署及预览策略，禁止新旧版本重叠轮询。记录旧镜像摘要、配置和卷映射。先在隔离环境用合成账号验证；停止旧服务后做冷备份，包含 SQLite、WAL、文件、配置和密钥，使用访问受限的加密存储，在临时卷验证恢复与 `PRAGMA integrity_check`。无法确认备份可恢复时中止。
2. 空卷执行 `python accounts.py init`（gateway 首启也会执行），一次性读取 `MAILBOXES_JSON`；已有注册表以后以 CLI 为准。空卷环境不会自动分发旧全局集成密钥。旧文件存在时自动初始化拒绝。**只有确认历史唯一归属**时，在旧服务已停、新服务未起、具备原环境变量及卷的同版本工具容器中执行 `python accounts.py migrate --brand hongxiu`，非红绣省略 `--brand`。复制已知文件与 SQLite 一致性快照，保留原件。旧邮箱数不为一或状态含其他账号将拒绝。历史不明时改用 `python accounts.py quarantine`，只建立停用的账号、旧数据原地封存待人工核验。不会按第一账号分配。旧缓存和 UID 无有效版本记录，另存 legacy 文件供审查。
3. 完成单账号迁移后仍为停用，执行 `python accounts.py validate`，核对能力、权限、飞书目标及扩展改造。执行 `python accounts.py cutover "$ID"`，只读比对各目录最高 UID 与旧游标，完全相等才保存 UIDVALIDITY 与新游标。如有差异先人工核查，禁止直接开启、删除游标或重放历史。首次启用新账号和 UIDVALIDITY 变化时仅建立当前基线，历史静默；已发送重建仅取邮件头。
4. 完成放行后执行 `python accounts.py enable "$ID"`，启动 `python gateway.py`。观察 `/health` 的 active 数、子进程日志中的轮询错误、完成的轮询周期与文件游标；不得用真实客户邮件、飞书通知、营销订阅或草稿做测试。健康检查反映服务可达性，不能证明对方实际投递成功。
5. 回滚先停新服务并冷备新目录。若尚未处理新邮件，恢复旧镜像、旧配置和原卷；如已处理过，必须先离线对账两套状态、去重账本及追踪变化，确认 UIDVALIDITY 没变、无漏项或重复通知后才恢复旧轮询。无法确认时保持停用、人审；不可把新格式直接覆盖到旧卷。

本地验证：`python -m unittest discover -q`。扩展接入在 `providers.py` 实现 `MailProvider` 并登记到 `PROVIDERS`，同时更新配置校验、能力开关和隔离测试。当前同步器要求 IMAP 语义，纯 REST 提供方还需相应的游标及消息定位实现。
