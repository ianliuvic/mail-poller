# 邮件清洗（每账号默认关闭）

未授权禁止合并、部署、执行 SQL 或启用。仅适用于 Vault 实时收件及已发送，历史回填仍静默。未来获批后按 [DEEP.md](DEEP.md) 先准备账号独立数据库；开启 `clean_enabled` 可独立于深度分析。切换前核查队列，先排清旧任务。关闭前先停 deep、核对未决任务；不得重放通知或回退游标。

## 输入及校验

- `clean_mail.classify` 每封新建官方 `deepseek-flash` 请求，合并轻筛。输入含完整解码纯文、原 HTML、带编号的非空行与 HTML 文本节点、方向、From/To/Cc、主题、时间、Message-ID、References、In-Reply-To、联系及回复标记、附件清单。未调用旧版去引文方法。隐私范围较旧版扩大，启用前确认授权。单次输入数据 JSON 上限 96000 UTF-8 字节（含编号和原文），最多 1200 行，输出最多 12000 tokens；超限复核。采集层原有 5 MiB 限制不变。
- 模型判定本次、回答、历史、转发、签名、免责声明、不确定、重复表示、结构，以及当前作者、他人或未知。程序核验覆盖顺序、同一行拆分逐字拼接、来源偏移、问答和摘要依据 ID。空白和标签保留在原文；只校验可寻址非空文本。语义、摘要和归属可能判错，不能证明每个数字真实有效。
- 仅模型要求时允许第二次独立调用。只查同账号唯一精确 `In-Reply-To`，检查已有 References 末项、反向收发及双方单一地址互换，要求同版成功父信，仅提供父信本次段落。负编号关联父信，记录父信键和选中原文。无匹配、冲突、多人、未完成时不猜测，转复核。信头并非发件人身份认证。没有按主题、地址或整段对话拼接。
- `clean_results` 按消息与版本保存，`messages.item.clean` 为当前视图。`vault.py search` 在私有输出中可查；勿将正文写入普通日志。`start` 为解码后 `body` 或 `html_body` 的零基字符偏移。业务及复核信入原件归档队列，可能失败时保留原邮箱定位及复核任务；沿用垃圾最小化和 hold 策略。任何状态都不删除邮箱原信。

## 下游

`segments-2` 另存附件指示，逐条核对附件序号、本次行号与逐字引文。深度分析的 `history_summary` 是模型选取的带说话人和原文编号的历史摘录，负号对应已核验的父信。保留摘录以便复查，不把模型改写当作原文。`message_id` 在内部跨模块传输使用含账号、文件夹、UIDVALIDITY 和 UID 的唯一键，信头 Message-ID 只用于查父信。附件队列细节见 [DEEP.md](DEEP.md)。

轻筛结果由同次请求生成。`view` 仅给出新增段落和模型明确关联的背景；`render` 用于询盘、RAG 和草稿。询盘二筛与草稿在此模式下固定官方 flash；通知摘要取轻筛，询盘卡展示仍受 4000 字符默认限制。查看原文缓存仍为 6000 字符，保存草稿原件引用仍为 12000 字符，历史缓存不倒填。通知账本及表单地址去重保持。跟进仍按地址，清洗模式下只对通过业务归档判定的新收件入队，不能区分同地址的不同项目。复核件无可靠正文时关闭草稿输入；重试成功不重发已占用通知。

无当前段、存在不确定段、缺父信、解码替换符或超过输入限制时转复核。模型格式或网络错误最多五次尝试后复核。失败不回退旧截断输入。查 `vault.py review` 后按单封 `retry ... screen` 处理。独立文件转录缓存和深度证据限制见 [DEEP.md](DEEP.md)。

## 合成验证

`uv run --no-project --with pgserver --with-requirements requirements.txt --with-requirements requirements-render.txt python -m tests.isolated_pg` 创建临时本机 PostgreSQL，运行模拟回归，通知和邮箱均替身。另行授权后，可用环境变量注入官方测试密钥执行 `python -m tests.synthetic_clean` 和 `python -m tests.synthetic_files`（后者也需 pgserver）；仅发送内置合成内容，会产生模型和文件识别费用。

集成验收使用 `uv run --no-project --with pgserver --with-requirements requirements.txt python -m tests.synthetic_pipeline`，需要另行授权官方 API 费用。此脚本只处理内置合成信件，独立数据库和内存文件替身，不运行通知、跟进或草稿。详见 [验收记录](SYNTHETIC.md)。
