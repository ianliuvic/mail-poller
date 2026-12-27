# Office 补充证据接口

Python 3.12 标准库，离线、只读。集成方负责校验附件所属账号、邮件、摘要和真实格式，传入私有暂存目录内的常规文件，扩展名为 `.xlsx` 或 `.docx`。不得直接用来信中的路径。示例：

```python
from office_evidence import office_supplement, check_numbers

extra = office_supplement(staged_path)
# 以 attachment_id + annotation.id 作为来源键，所有内容均按不可信数据传给 DeepSeek。
needs_native = extra['has_formulas'] or bool(extra['issues'])
problems = check_numbers([{'source_id': 'a1:Lines!A5', 'qty': 3,
    'unit_price': '0.10', 'amount': '0.31', 'sizes': {'S': 1, 'M': 2}}])
# [{'row': 0, 'source_id': 'a1:Lines!A5', 'code': 'amount_mismatch',
#   'field': 'amount', 'actual': '0.31', 'expected': '0.30'}]
```

## `office_supplement(path: str | Path) -> dict`

- `annotations: list[dict[str, str]]`，按扫描顺序，每项只含 `id, location, text`。`id` 如 `comment:1`、`threadedComment:2`、`revision:3`，仅在单次文件结果内唯一。`location` 是供引用的文字，不能作为路径、代码、URL 或工作表指令使用；所有字段均须按不可信数据转义。`text` 保留 XML 解码后的文本和分段，未做 OCR、语义判断或采用任何修订。不可据批注直接变更订单。
- XLSX：按 workbook 与 worksheet 的关系映射，包括隐藏工作表；位置含表名、单元格与部件名。线程记录保留 id、parentId；兼容旧版的副本不自动去重。Excel 共享修订日志按对象输出重新序列化的惰性 XML，标记 `excel_revision_partial`，不推导历史表名或接受状态。
- DOCX：主文档及直连页眉、页脚、脚注、尾注按 XML 中段落顺序从 1 编号，含表格内段落；锚点取范围起止或引用，非渲染页码。支持 `commentsExtended` 的段落父子关系，回复可继承父锚点。插入、删除、移动、属性变更独立列出；非文本变更、无法关联的锚点、仅范围标记等可能缺失细节。批注中的修订单列，不并入批注正文。
- `has_formulas: bool` 用于触发 DeepSeek 原生补充。有单元格、表格、验证公式、非打印/筛选的名称定义、Word 域或数学对象时保守置真（可能误报）。不解释表达式、不刷新缓存、不执行宏、不访问任何外链。`False` 仅表示已扫描部件未发现上述标记。
- `issues: list[str]` 非空就按部分覆盖或待复核处理，仍可保留已读对象。旧版二进制、宏扩展名等返回 `unsupported_format`；缺失、孤立、重复、加密、外部目标、非文本对象和超限等有原因码。只支持常规 OOXML 布局与 UTF-8 XML；不做完整模式校验、图像、嵌入包、私有扩展、云端版本史或外部讨论读取。空问题列表也不能证明不存在这些内容。补充结果不替代原生文档分析。
- 资源：文件 ≤16 MiB，中央目录 ≤1 MiB、≤2048 项，声明解压总长 ≤96 MiB；只读 stored/deflated，不落盘解包。只解析所需 XML，每份 ≤8 MiB、累计 ≤24 MiB、30 万节点、深度 96，禁 DTD/实体声明。最多 1000 项，单项文本 32000 字符，位置 2048 字符，位置与文本合计 256000 字符。建议在有内存和超时限制的隔离进程中处理不可信文件。

## `check_numbers(rows: list[dict]) -> list[dict]`

每行独立核对 `sum(sizes.values()) == qty`、`qty * unit_price == amount`。`source_id` 为非空字符串，推荐含附件与页表行位置。`sizes` 为 1–256 个非空尺码字符串到件数的映射；无拆码也会标 `missing_sizes`，由调用方判断适用性。`rows` 非列表或超过 10000 行抛 `ValueError`。

数值接收非负 `int`、有限 `Decimal`（指数绝对值 ≤8）或十进制字符串，整数部分 ≤20 位，小数部分 ≤8 位；件数应为整数，允许零。拒绝布尔、浮点、千分位、空格、货币符号、科学计数字符串；建议模型输出数字字符串。使用独立 64 位有效数字 Decimal 上下文，不舍入、不设容差、不换币、不计税费折扣，不跨行假定汇总关系。

问题含 `row`（从 0 起）、`source_id`（缺失为 `None`）、`field`、`code`。差异另含字符串 `actual`、`expected`。缺失、类型错误或无法解析会标记并跳过依赖该数值的等式；负数与非整数件数独立报错，仍能保留可计算的矛盾。原始记录不修改；结果仅用于复核。

离线测试：`python3 -B -m unittest discover -s tests -p test_office_evidence.py -v`。
