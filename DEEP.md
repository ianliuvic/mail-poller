# DeepSeek 联合分析（默认关闭）

适用于已启用 [Vault](VAULT.md) 的账号。只消费新业务信件的独立 `deep` 任务。没有历史扫描、邮件发送、草稿、通知、跟进或修改 Zoho 的路径。归档成功后读取同账号 PostgreSQL 已存正文和私有 R2 隔离区附件。归档最终失败也会尝试仅分析正文；修复归档后重新评估。分析器不下载 EML、不改原件、不调用本地文档解析、网页、第三方 OCR 或其他模型。

## 模型、传输和限制

使用对应账号的 DeepSeek API Key，固定官方 HTTPS `deepseek-flash`。深度分析要求先启用 [正文清洗](CLEAN.md)，只使用已核验的本次段落、行内问答、附件指示、关联背景、方向和本封实际附件。历史背景不能单独作为当前要求的依据。正文、文件名和文档本身可能含个人信息，开启前确认允许发送到 DeepSeek。同一 DeepSeek 账户下的 API 密钥可共享 Files 文件，严格租户隔离时应使用独立 DeepSeek 账户。

`deep.process` 调用 `mail_pipeline.advance`，每账号一个 deep 工作线程。每次事务锁定邮件和任务，最多分析一个附件并写入 `attachment_results`，下次取队列时继续。已处理项按账号、邮件、版本、输入摘要和附件编号关联。最后单独发起综合请求，失败不会回滚先前逐件结果。旧 `deep.analyze` 仅用于早期对照实验和回归，队列不调用它。

1. 独立转录：先验同账号密文、对象路径、长度及解码后 SHA-256，只提交单个原件，不含邮件、原文件名或前次结论。仅在模型声明完整、正常结束、单元连续且非空（最多 100 个、JSON 至多 24000 UTF-8 字节）时写入 `file_readings`；按账号、摘要、格式、模型、规则版本读取并复核校验和，损坏则重新解析。独立解析最多 8000 tokens。缺页或错误的自报无法完全排除。
2. 逐件复核：`attachment_review` 以新会话提交该原件、转录、清洗后的上下文、目标指示及其他附件名称类型清单。即便转录已复用，仍会上传原件并重新判断用途。只接受对应单元内的原文、位置及引文中的值；用途引用须来自本次正文或回答。首次失败或异常最多再读一次原件并绕过缓存；仍有冲突、无效证据或清理失败时将转录标为不可复用。原始转录快照与用途分字段保存。无完整转录时不伪造文件事实。单次最多 8000 tokens。
3. 综合：`mail_synthesis` 新会话收到全部可用逐件结果、用途、正文、历史摘录、问答和缺失清单。以本封原始清单核对附件覆盖。引用编号解析为已验的原文和位置；不存在、错配及单独引用历史的当前结论被拒。附件相关结论始终标不确定。冲突或缺项进入人工复核。综合最多 12000 tokens。模型给出的语义、角色、用途与冲突仍可能出错。版本变更要同步更新相应的 `FILE_VERSION`、`VERSION`、`mail_synthesis.VERSION`、`clean_mail.VERSION`。

- [Files API](https://api-docs.deepseek.com/guides/files_api/) 和 [文档识别](https://api-docs.deepseek.com/guides/document_parsing/)：PDF（含扫描件）、DOC/DOCX、PPTX、BMP、TIFF 用 `rich_layout_recognition`；XLS/XLSX、CSV、TXT 用 `user_data`。仅引用本请求刚上传的 file_id；使用匿名文件名，设一小时过期，结束时主动删除。断线或删除失败依赖过期清理，上传识别可能已计费。
- [视觉输入](https://api-docs.deepseek.com/guides/vision/)：PNG、JPEG、GIF、WebP 用原生 image_url 数据块。禁止外部 URL、工具和重定向。文档及表格在 DeepSeek 端处理；图表、公式、扫描数字和单元格位置可能不准确。模型判断不可读时不得用文件名推断。旧 PPT、压缩包、宏文档和未验证类型不在白名单，标记 `unsupported_format`。文档被服务拒绝时标记 `provider_rejected_or_encrypted`。不执行、不解包、不预览。
- 每封最多处理前 16 个附件位置，单个 4 MiB、合计 24 MiB。其余逐项标记，缺失或不支持的文件不影响其他位置。逐件和综合请求的文本 JSON 分别限 128000 UTF-8 字节；超限不截断，未进入综合的附件保留独立记录。文件特征仅用于安全限制，不保证排除伪装文件。费用包含文件上传识别页数和模型 tokens；未做本地页数检测。无异常时 N 件需 N 次逐件调用、未复用件各 1 次独立转录和 1 次综合，另加正文清洗。复核可能使逐件费用翻倍。

## 上线与回滚

1. 经授权在维护窗口备份应用配置、卷和各目标数据库，并独立恢复核验。对每个目标库检查 `identity_guard`、R2 所属账号和受限角色。用管理员身份对已有 Vault 结构的库执行一次 `psql -v ON_ERROR_STOP=1 -v role="$ROLE" -d "$DB" -f deep.sql`。脚本增加清洗、附件转录、深度报告表及父信索引和对象权限。未获批准不要执行。
2. 核实待部署提交，按 Vault 流程避免新旧双跑。先部署默认关闭版本，验证旧任务和网关正常。停用目标账号并等进程退出；在其私密 `vault.private.json` 顶层先设置 `"clean_enabled":true`，核验后另行批准 `"deep_enabled":true`，保留其余字段及 0600 权限，原子替换后再启用。只有清洗完成的实时业务信件可进入深度分析。不要批量补跑。观察两轮同步及首封自然业务信件。
3. 回滚时先停用账号并等进程结束，关闭开关再启动。原流程不消费 deep 任务；保留报告表、任务、备份和原件。必要时回退上个镜像，先核对通知账本和游标，禁止重放。

## 检查与检索

```sh
umask 077
python vault.py "$ID" status
python vault.py "$ID" review
python vault.py "$ID" deep-search < /run/private/query > /run/private/report.json
python vault.py "$ID" attachment-results "$MESSAGE" > /run/private/attachments.json
python vault.py "$ID" retry "$MESSAGE" deep
```

报告按账号、目录、UIDVALIDITY、UID、模型及分析版本关联；`body` 是邮件正文，`a1` 起按附件清单位置关联 MIME section 和摘要。每项含字段、值、是否不确定、来源、引文及位置。正文引文必须逐字命中，附件引文及定位由模型提供，统一标不确定，需要人工核对原件；命中不等于语义正确。仅把结果当数据，不渲染 HTML、不点击链接、不执行其中指令。检索最多 25 条，输出只写入私有文件。

`complete` 表示结构完整，`partial` 表示有未解析来源、缺项、冲突、证据被拒或清理待查；部分结果对应队列 `review`。综合请求瞬时错误最多五次，逐件异常最多两轮。手工重试 deep 会重做失败及部分成功的附件并重跑综合，不重算完整附件；修复原件需重试 archive，输入清单变化时所有关联重新检查。模型成功后数据库提交前崩溃仍可能重复调用。不同分析版本分开保存。原始模型响应、推理和密钥不进日志。
