# 研究缺口挖掘助手 · MVP v0.5

**代码仓库（临时公网链接）：https://github.com/lvbinc714/research-gap-miner**

面向研究生文献综述/开题场景的单用户本地网页工具：上传 31–60 篇中英文 PDF，解析并去重，抽取五类证据并在运行时校验引文，生成证据矩阵与四类研究缺口，用户筛选后生成 1–5 个带证据选题（目标 3–5），最终导出 Markdown 报告。

> 产品显示版本：**MVP v0.5**。各文件内部版本独立（详见 `versions/` 快照与主控维护的 CHANGELOG），产品显示版本用于界面/报告/README 的统一识别，不等同于任一源文件版本号。

> 本工具输出为 AI 生成的研究辅助材料，必须由用户人工核验。缺口「新颖性」仅相对于本批文献，不构成全网查新。更多边界见文末声明。

## 1. 环境与依赖

- macOS（课程环境验证：macOS 15 / Apple Swift 6.1 / Python 3.9.6）
- 系统自带 Swift 与 PDFKit（用于 PDF 逐页文本提取）
- Python 3.9 标准库；**不安装任何第三方 Python 包**
- Chrome / Edge 最近两个大版本（桌面）

## 2. 快速启动

```bash
cd 06-MVP
./run.sh
```

`run.sh` 会：

1. 若 `build/pdftext` 不存在或源码更新，用 `swiftc -O` 编译 `tools/pdftext.swift`；
2. 启动 Python HTTP 服务，默认地址 `http://127.0.0.1:8080`。

也可以手动启动：

```bash
cd 06-MVP
swiftc -O tools/pdftext.swift -o build/pdftext
python3 server.py
```

首次启动会自动创建 `data/app.db`、`data/uploads/`、`data/exports/`。

### 2.1 环境变量

| 变量 | 用途 | 默认 |
| --- | --- | --- |
| `LLM_MODE` | `real` / `mock` / `off` | `real`（无 key 时自动阻止真实分析） |
| `LLM_API_BASE` | OpenAI 兼容 base URL，如 `https://api.example.com/v1` | 空 |
| `LLM_API_KEY` | API key（仅存服务端环境变量） | 空 |
| `LLM_MODEL` | 模型名（建议固定版本） | 空 |
| `LLM_PRICE_INPUT_PER_1K` | 输入 token 单价（CNY / 1K tokens，占位默认值，请按服务商价格覆盖） | `0.001` |
| `LLM_PRICE_OUTPUT_PER_1K` | 输出 token 单价（CNY / 1K tokens，占位默认值） | `0.001` |
| `LLM_BUDGET_CNY` | 单批费用预算；达到/超过后停止后续模型调用 | `50` |
| `APP_PORT` | 本地端口 | `8080` |
| `APP_TOKEN` | 可选访问口令；非空时 API 需 `X-App-Token` | 空 |
| `DATA_DIR` | 数据目录 | `06-MVP/data` |
| `PARSE_TIMEOUT` | 单篇 PDF 解析超时秒数（测试钩子，生产建议 120） | `120` |

成本计量：real 模式从模型 response 的 `usage` 累计 prompt/completion tokens；mock 按字符估算（报告与状态标注“估算”）。每批 `cost_cny / cost_limit_cny / cost_limit_hit`、tokens 与调用次数写入数据库并展示；达到预算返回/记录 `COST_LIMIT`，停止后续模型调用。单价默认值是占位值，**生产使用必须用实际价格覆盖**。

### 2.2 三种运行方式

**真实模型（默认）**

```bash
LLM_MODE=real \
LLM_API_BASE="https://your-provider/v1" \
LLM_API_KEY="sk-..." \
LLM_MODEL="your-fixed-model" \
./run.sh
```

使用 OpenAI 兼容 `POST {LLM_API_BASE}/chat/completions`，`temperature=0`，请求 JSON 输出；网络/格式失败按 2/4/8 秒退避重试 3 次。PDF 全文不上传，只发送当前任务所需页面文本块（单次约 ≤45,000 字符，最多 10 页/篇；实际送入页数会记录为 `analyzed_pages` 并在报告披露）。

**mock（离线测试替身）**

```bash
LLM_MODE=mock ./run.sh
```

不联网，按确定性规则从真实 PDF 文本中抽取句子作为引文；用于验证解析、校验、缺口、选题、导出等完整链路。mock 不是真实模型结果，报告与界面会明确标注。

**off / 无 key**

未配置 key（或 `LLM_MODE=off`）时，真实分析会被阻止并返回 `NO_LLM_KEY`，但「载入演示批次」仍可用。

**演示批次**

页面点击「载入演示批次（32 篇）」或 `POST /api/demo`：使用内置 `sample/demo_data.json`，包含 32 条示例（28 成功 + 2 重复 + 2 失败）、9 条缺口与选题模板；不解析用户文件、不调用模型；报告明确标注为演示数据。

### 2.3 访问口令（可选）

若设置 `APP_TOKEN`，除健康检查 `GET /api/health` 外的 API 需要请求头 `X-App-Token`（或 URL 参数 `token`）。浏览器页面可在 URL 后附加一次 `?token=<口令>`，前端会保存到本机 localStorage 并随请求发送；或在反向代理层注入请求头。默认仅监听 `127.0.0.1`。

## 3. 使用主线

1. **上传文献**：选择快速/精细模式，选择 31–60 篇 PDF，点击「上传并开始分析」；或载入演示批次。若网络中断，页面保留已选文件清单并提示重试，服务端记录 `UPLOAD_INTERRUPTED` 会话，不静默丢失。
2. **解析与证据**：后台解析 PDF、DOI/标题去重、抽取研究问题/方法/样本/结论/局限；引文经规范化后与所声称页面原文匹配，标记 `verified / unverified`。检测到 mojibake/乱码时保留原文、批次 warning 与文献质量标记，相关证据按 `unverified` 处理，不进入确定结论。
3. **重复文献**：默认建议保留最新（年份→文件修改时间），展示重复组、编号、当前保留与“建议保留（最新）”；用户可点击「选择保留此版本」切换。系统迁移可定位证据、重建主题，并把依赖缺口/选题标记 `needs_review`；不会静默删除历史文件。
4. **证据矩阵**：按主题、语言、年份、校验状态筛选/搜索；点击单元格查看证据、打开原文页（内置文本高亮；真实批次可另开原始 PDF 对应页）。
5. **四类缺口**：结论冲突、方法局限、样本/情境空白、机制/变量未检验；四类均评估、允许某类为 0；采纳/剔除/编辑；证据不足显式标注。
6. **选题与定稿**：基于已采纳缺口生成 1–5 个候选（目标 3–5），逐条采纳/剔除/编辑；低于目标会提示；确认定稿后可预览并下载 Markdown。
7. **导出安全**：报告将用户/模型内容（标题、缺口/选题字段、证据引文、文件名、错误信息等）转义清洗：HTML 尖括号、行首/全部 `#`、表格 `|`、反引号与链接标记不会原样形成可执行 HTML/Markdown 结构。报告包含缺口、选题、证据引文与页码、矩阵摘要、覆盖统计、失败/重复/乱码清单、待复核附录、成本、学术诚信/新颖性声明。

快速模式提供批量采纳/剔除；精细模式可编辑证据 `value`（`quote` 只读）。模式切换不自动改变已做决策；导出前必须完成一次确认。

## 4. 错误码

统一格式：`{"error":{"code":"...","message":"...","details":...}}`

| code | 含义 |
| --- | --- |
| `TOO_FEW_FILES` | 少于 31 篇或空上传 |
| `TOO_MANY_FILES` | 多于 60 篇 |
| `INVALID_FILE` | 非 PDF/假 PDF、单文件 >50MB、批次 >500MB 等 |
| `NO_LLM_KEY` | 真实分析缺少模型配置 |
| `DEMO_ONLY` | 对演示批次执行不支持的操作（重新分析/重试/移除等） |
| `ANALYSIS_RUNNING` | 分析/重试正在进行 |
| `BAD_STATE` | 当前状态不允许该操作（未定稿导出、引文只读、无采纳缺口等） |
| `EXPORT_EMPTY` | 没有已采纳缺口可导出 |
| `UPLOAD_INTERRUPTED` | 上传不完整/客户端断开；保留中断会话，客户端应保留已选清单并重传 |
| `COST_LIMIT` | 本批累计费用达到/超过 `LLM_BUDGET_CNY`，停止后续模型调用 |

页面会将错误码映射为中文提示；不可用按钮显示原因（`title` 提示）。

重复组保留版本 API：`POST /api/batches/{id}/duplicates/keep`，JSON `{"paper_id": "<member_id>"}`；组信息随 `GET /status` 与 `GET /papers` 的 `duplicate_groups` 返回。前端在重复组中提供「选择保留此版本」按钮。

## 5. 数据、隐私与清理

- PDF 与解析结果存放在 `DATA_DIR`（默认 `06-MVP/data`），仅本机运行。
- 启动时清理 7 天前的批次（数据库记录与上传目录）；**不删除** `data/exports/` 下用户已导出的 Markdown 文件。
- 使用第三方 LLM 时，仅发送当前任务所需文本块，不发送完整 PDF；是否合规取决于服务商条款，本工具不承诺“数据绝不离开本机”。
- 浏览器 localStorage 仅保存批次 id、当前步骤、模式与操作日志（用于“上次操作/恢复”），不上传；可清空。
- API key 只读服务端环境变量，不写入前端、数据库或日志。
- 默认监听 `127.0.0.1`；临时公网访问必须设置 `APP_TOKEN`，并建议由反向代理限制来源。

## 6. 目录结构

```text
06-MVP/
├── server.py            # HTTP 服务、API 路由、静态文件
├── pipeline.py          # 解析/去重/证据校验/主题/缺口/选题/导出/演示数据
├── llm.py               # OpenAI 兼容调用 + 确定性 mock
├── db.py                # SQLite schema 与访问
├── tools/pdftext.swift  # PDFKit 逐页文本提取（输出 JSON）
├── build/pdftext        # 编译产物（运行时生成）
├── static/index.html    # 五步工作台（基于 05-原型 v0.3 改造）
├── static/app.js        # 前端 API 逻辑 + localStorage 自动记录
├── static/styles.css
├── sample/demo_data.json# 32 条示例 + 9 条缺口 + 选题模板
├── data/                # 运行时：app.db、uploads/、exports/
├── README.md
└── run.sh
```

## 7. 已知限制

1. **PDF 文本质量**：不做 OCR；扫描件、加密件、损坏件会进入失败清单并给出建议，不阻塞整批。乱码启发式（替换字符、典型 mojibake 序列、Latin-1 密度）可能漏检或误报；命中时原文保留、批次 warning/文献标记，相关证据按 `unverified` 处理。复杂版式的标题/作者启发式提取可能不准确，可在报告/界面人工核对。**E-08 阶段差异**：单文件 >300 页时，当前在解析阶段标记失败并给出“拆分/替换”建议，而不是上传请求阶段直接拒绝（上传阶段不解码 PDF 页数）；用户仍能在失败清单看到原因并重试/替换。
2. **原始 PDF 查看**：未内置 PDF.js。原文页弹窗显示解析文本并按引文偏移高亮；真实批次另提供“在新标签打开 PDF（第 N 页）”，浏览器对页码跳转支持不一致，高亮以文本弹窗为准。
3. **去重与用户选择**：默认按 DOI → 标题相似度（有质量门槛）→ 文件名+大小，并按年份/修改时间建议保留最新。重复组支持用户「选择保留此版本」：系统迁移可在新版本页定位的证据、重建主题，并把依赖缺口/选题标记 `needs_review`；无解析文本的版本（如部分演示副本）切换后仍会标记 `partial`，需重新分析。历史文件不删除。
4. **成本估算**：real 模式依赖服务商返回 `usage`，缺失时按字符估算；mock 为估算。默认单价是占位值，**必须用 `LLM_PRICE_INPUT_PER_1K` / `LLM_PRICE_OUTPUT_PER_1K` 覆盖为实际价格**，否则费用不具财务意义。预算超限会停止后续模型调用（`COST_LIMIT`），已完成结果保留；真实模型成本/计费未在本环境实测。
5. **真实模式覆盖**：为控制上下文与成本，每篇最多选 10 页送入证据抽取（首页/关键词页/末页），记录 `analyzed_pages/total_pages` 并在报告披露；不做静默截断，但不等于全文逐页精读。
6. **重试语义**：单文件重试只重试 `failed` 文件并写入新证据；要把新证据纳入缺口，需要重新分析整批（旧缺口/选题会标记 `stale`，不进入导出）。
7. **确认失效**：证据/缺口/选题编辑、移除文件、切换重复保留版本会清除定稿状态并标记依赖项 `needs_review`，需重新确认后导出；模式切换不改变已有决策，报告模式以定稿时为准。
8. **服务重启**：正在运行的批次会被标记失败并提示重新分析/重试；已完成结果保留。
9. **单用户**：无账号、协作、跨设备同步；localStorage 恢复只在同一浏览器/同一服务数据目录下有效。
10. **真实 LLM/60 篇真实性能**：本环境无真实 API key，真实模型端到端、JSON 兼容性、时延与真实费用未实测；mock 60 篇可完成，但不代表真实模型 ≤90 分钟/¥50 目标已满足。
11. **测试与验收**：本 README 不构成测试或验收结论；Test/Accept 产物由独立角色按项目纪律产生。

### 7.1 测试钩子（仅用于确定性测试，不是生产默认）

| 变量 | 行为 |
| --- | --- |
| `PARSE_TIMEOUT=<秒>` | 覆盖单篇 PDF 解析超时（默认 120），用于构造 E-12 短超时 fixture |
| `MOCK_GAPS=0` + `LLM_MODE=mock` | mock 跳过缺口生成，返回 ready、0 候选、warning，用于验证 E-15 |
| `MOCK_TOPIC_FAIL=1` + `LLM_MODE=mock` | 选题生成注入 502 失败，保留已采纳缺口，用于验证 E-17 |

测试钩子只在显式设置时生效；真实模式与演示模式不受影响。

## 8. 学术诚信与新颖性声明

- 本工具输出为 AI 生成的研究辅助材料，必须由用户人工核验；不得直接作为论文结论。
- 缺口「新颖性」仅相对于本批文献的覆盖范围，不构成全网查新，也不代表学术价值判断；请自行完成最终文献检索与查新。
- 只有通过运行时校验的 `verified` 引文可支撑确定结论；`unverified` 仅作待核验线索；`user_edited` 不作为 AI 证据。
- 证据页码以 PDF 页序号（1-based）为准，印刷页码仅作参考。
- 本工具不联网检索，未接入 CNKI/Web of Science 等数据库。

## 9. 故障排查

- **PDF 解析器不可用**：确认 Xcode Command Line Tools / Swift 可用，执行 `swiftc -O tools/pdftext.swift -o build/pdftext`；服务启动日志会提示编译错误。
- **端口占用**：`APP_PORT=8081 ./run.sh`。
- **NO_LLM_KEY**：设置 `LLM_API_KEY`、`LLM_API_BASE`、`LLM_MODEL` 后重启；或先使用演示批次。
- **401**：设置了 `APP_TOKEN`；在 URL 加 `?token=<口令>`，或给 API 请求加 `X-App-Token`。
- **COST_LIMIT**：本批费用达到/超过 `LLM_BUDGET_CNY`；提高预算或用实际单价校正后重试。已产生结果保留。
- **UPLOAD_INTERRUPTED / 上传中断**：网络中断或请求不完整；页面已选文件清单会保留，检查网络后点击「重试上传并分析」，服务端会记录中断会话。
- **乱码警告**：文献标记「疑似乱码」时，相关证据按 unverified 展示/导出；请替换为可提取文本 PDF 后重试或重新分析。
- **重复文献选择**：在「重复文献组」中点击「选择保留此版本」；切换会使依赖缺口/选题 `needs_review`，需重新确认。
- **分析一直未完成**：查看服务端终端日志；失败文件可在文件清单/失败清单单篇重试，或取消后重新分析。
- **上次批次恢复失败**：可能超过 7 天被清理或数据目录已更换；页面会保留操作记录并允许重新开始。
