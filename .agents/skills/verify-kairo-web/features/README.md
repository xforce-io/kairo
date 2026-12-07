# 功能地图

| 文件 | 功能 | 入口 |
|---|---|---|
| `knowledge-candidates.md` | Knowledge 页候选审核：待审核队列、目击队列、采纳 / 忽略 / 合并 / 编辑 | `/knowledge?workspace=<slug>&queue=candidates`、`&queue=sighted`；队列导航按钮 |
| `knowledge-drift.md` | 知识漂移只指真受影响产物；Topic 页「N 个产物基于旧知识 · 重算受影响」 | `/w/<slug>` 右侧面板；`/knowledge?workspace=<slug>&queue=drift` |
| `ref-run-runtime.md` | 单 Ref 一次推进墙钟下降 ≥40%；digest 提取与 compose 重叠、同文只提取一次 | `KAIRO_STUB=1 kairo run`；`pytest tests/test_ref_run_runtime_378.py` |
| `preview-mermaid.md` | Topic / Ref digest / Artifact 预览把 mermaid 画成图；非法 mermaid 可见失败 | `/w/<slug>`、`/w/<slug>/ref/<id>`、`/projects/<id>/runs/<run>` |
| `notion-project-datasource.md` | #388 Project 新数据源只认 Notion 页：Settings 文案、粘贴提示、Reader 标签、添加/读取错误码 | `/settings`；`/projects/<id>` 添加框；`/projects/<id>/datasources/<ds>`。S3 agent Run **skip**（需 provider，不在此触发 LLM） |
| `timeline-view-run.md` | #396 Timeline 当前视图一次确认推进：未加工标记、确认数字、Web/CLI `run-view` | `/timeline?day=`、`/timeline/run-preview`、`POST /timeline/run`、`kairo run-view`。真 ASR/LLM **skip** |
| `interactive-project-read.md` | #400 交互式读取 Project 登记源及一跳外链：临时读、引用记录、前置失败指引 | 正式 CLI `project context/read/read-url`、`project record *`。无 Console；真网 Reader / LLM **skip** |
| `continuous-compose.md` | #408 连续新增材料自动整理、分批恢复、失败保护与旧容量恢复 | CLI `run/status`；Topic 主按钮、产物与运行摘要；scratch 确定性 provider，无真实 LLM |
| `status-fold-progress.md` | #401 status 待处理／已融入／增量／blocked 口径与按 Ref 核当前 digest | 正式 CLI `kairo status`、`--json`、`--ref`。无 Console；LLM **skip** |
| `ref-find-read.md` | #402 / #445 按标题或 `--in` 字段字面检索并直接读 digest 或 transcript | 正式 CLI `kairo ref find`、`kairo ref read`。无 Console；LLM / step **skip** |
| `ref-markdown-notes.md` | #410 Ref 级 markdown notes 盖楼：CLI list/add/show、近窗稳定键、provenance 样例 | 正式 CLI `kairo notes`。无 Console（#411）；LLM / step / compose **skip** |
| `console-ref-notes.md` | #411 Console：Ref 详情 notes（digest 之上）列表/只读/空态/轻量追加；阅读画布与详情同一套文档批注观感；单条详情确认删除；Markdown 多行预览与更多/收起；Topic 形态整行进 `#reader` | `/w/{slug}` 形态与 `#reader`、`/refs/{id}`、`/refs/{id}/notes/{note_id}`。LLM / step / compose **skip** |
| `run-ref-generated-note.md` | #423 历史单条机器 note 路径；当前契约见 unified-generated-notes.md (#436) | 正式 CLI `kairo run --ref` 与 `kairo notes`。无新 Console；真网 LLM 可用确定性替身 |
| `pin-one-note-preview.md` | #431 Topic notes 预览同时只展开一条：人设置的置顶，否则追加序最早一条；空态可回到摘要 | `/w/{slug}/ref/{ref_id}/notes`、`POST .../notes/{note_id}/pin`。Ref 详情不加置顶。LLM / step / compose **skip** |
| `click-ref-notes-preview.md` | #433 历史默认 notes 路径；当前逐 Ref 落点见 unified-generated-notes.md (#436) | `/w/{slug}` 左侧 `hx-get` 带 `panel=notes`。无 `panel=notes` 的 `/ref/{id}` 仍是摘要。LLM / step / compose **skip** |

| `unified-generated-notes.md` | #436 四类入口确保自动 note、持久化失败/只补、逐 Ref 缺 note 落 digest、历史补齐与发布后能源恢复 | 正式 CLI + `/w/{slug}` 左侧本地/global 与 `/refs/{id}`，S1.A1–S7.A1 全映射；真实发布与数据单列 |
| `topic-member-notes-any-home.md` | #438 Topic 成员不论 home 在哪都能追加和置顶 note；写入仍在该 Ref 自己的 notes | `/w/{slug}/ref/{id}/notes`、`?home=global`、`/refs/{id}?home=global`。公开只读无表单。LLM / step / compose **skip** |
| `machine-note-markdown.md` | #440 新的机器 note 用 Markdown 标出主次；卡片内列表恢复标记 | `/refs/{id}`、`/w/{slug}/ref/{id}/notes`。不改已有正文。LLM / step / compose **skip** |
| `image-form-zoom.md` | #442 图片 form 预览可放大、缩小、拖到超出区域并适应预览区 | `/w/{slug}/ref/{id}`、`/refs/{id}` 的 form 预览。不改文本与听读。LLM / step / compose **skip** |
| `material-multiform-digest.md` | #453 digest 支持并反映同 Ref 正文+图；S1–S4 人读/Transform 指针 | scratch CLI/pytest 材料目录与 digest；真 LLM 识图 **skip**（Jenny） |
| `ref-progress-timeline.md` | #455 同一 Ref 的进展、补录与 Timeline 归日 | `/timeline?day=`、`/refs/{id}?home=`、Topic 改名；S1.A1 至 S3.A1 |
| `ref-html-preview.md` | #457 自包含 HTML 形态、两处预览和公开只读边界 | Topic 阅读区、独立 Ref 抽屉、公开只读 |
| `droid-cli-provider.md` | #461 digest / compose 可走 Droid；机器 note 固定该默认；doctor 点名 droid | `kairo doctor`；`pytest` 注入替身。无 Console；真 LLM / step / run **skip** |

新增用户可见功能时在此加一行并补功能文件；验收 Story 对不上任何一行即 BLOCKED。
