# #461 Droid CLI 后端 — 技术设计

- Issue: [#461](https://github.com/xforce-io/kairo/issues/461)
- L1: [product.md](product.md) v1（S1.A1–S1.A3、S2.A1–S2.A3、S3.A1–S3.A2、S4.A1–S4.A2、S5.A1）
- 版本: L2 v1
- 状态: Draft
- 确认: 沿用 L1 v1 的会话确认。不自批。

how 不单开文档。将改的子系统已在候选提交里落地，本节直接引用源码。

## 1. 设计依据与技术目标

落实 L1 v1 的选择、参数、结果行、note 超时、doctor 与 Project 能力位。非目标与 L1 第 2 节相同。不新增 HTTP API，不改 Topic 目录布局。

## 2. 现状与改动范围

`origin/main` 的 `select_provider()` 没有 droid。机器 note 在本变更前不走 Droid 默认。

本变更落在：

- `src/kairo/provider.py`：`DroidProvider`、配置解析、自动顺序、结果行提取。
- `src/kairo/generated_note.py`：非 stub 时返回不带模型与推理的 `DroidProvider`；`note_timeout_s` 缺省 120。
- `src/kairo/install.py`：stub 警告文案列入 droid CLI。doctor 的 `provider:` 行本来就打印选中后端的名字。
- `README.md`、`README.zh-CN.md`：选择顺序与配置说明。
- 测试：`tests/test_provider.py`、`tests/test_agent_provider.py`、`tests/test_note_grok_low_425.py`。

## 3. 总体架构与关键路径

```mermaid
flowchart LR
  cli[kairo doctor 或加工入口]
  sel[select_provider / select_note_provider]
  droid[DroidProvider.run]
  bin["droid exec"]
  parse[只取成功的 result 文本]
  cli --> sel --> droid --> bin --> parse
```

主路径：选中 droid，在产物目录写提示文件，运行 `droid exec`，从 stdout 取出成功 `result`，写成产物。失败路径：进程失败、stdout 缺失、非 JSON、`type=error`、没有 result 行、`is_error`、subtype 不是成功、result 空，都在写正文前失败。不捕获后再选别的后端。

折衷：复用现有 `AgentProvider.run(config)`，不把 Droid 的 JSON 事件流暴露给 Topic。Project 不增加目录旗标，因为该 CLI 在 medium 自动级别下处理读写；这不扩大 serve root 的产品权限模型，只是不发明一套新旗标。

## 4. 数据与状态契约

不新增 Topic 文件，不改 digest、note 或 compose 的落盘格式。配置只读机器本地 `config.toml` 的 `[provider.droid]` 与 `[agent] note_timeout_s`。空字符串表示不传对应旗标。已有 note 不改写；下一次机器 note 才走 droid。

## 5. 接口与协作契约

显式名 `droid` 注册在后端表。自动探测用 `droid --version` 退出码 0。

`droid exec` 固定带：`-f _prompt.md`、`--auto medium`、`--disable-builtin-skills`、`--output-format json`。model 非空才加 `-m`。reasoning_effort 非空才加 `-r`。工作目录是本次 artifact 目录。超时沿用调用方传入的 `timeout_s`；机器 note 另用 note 超时上限。

stdout 按行解析 JSON。可用正文只有一条 `type=result`、非错误、subtype 为空或 `success`、且 `result` 为非空字符串的记录。多行时取最后一条 result。

机器 note 选择忽略 `KAIRO_PROVIDER`。`KAIRO_STUB` 时仍返回 stub。

## 6. 运行与保障机制

doctor 只读，不写盘。选中非 stub 时打印 `provider: {name}`。stub 警告必须含 `droid CLI`。

note 超时读取 `note_timeout_s`，缺省或非法时为 120 秒，且至少为 1。它不读取 digest 用的 `timeout_s`。

没有新的凭据字段。Droid 自己的登录状态沿用本机 CLI。本票不重试、不跨后端。

## 7. 迁移、发布与回滚

无数据迁移。合入后，未设置 `KAIRO_PROVIDER` 且本机已有更前 CLI 的环境行为不变。只有更前 CLI 都不可用时，自动选择才会 newly 选中 droid。已经把默认后端设成别的名字的环境不变。

回滚是撤回该提交。已写好的 digest 与 note 保留。生产工作区不在本票部署范围内。

## 8. 测试与验证

功能文件：`.agents/skills/verify-kairo-web/features/droid-cli-provider.md`。

| 验收 | 层级 | 机制 |
|---|---|---|
| S1.A1、S2.A3、S3.A1、S3.A2 | Unit | `tests/test_agent_provider.py` 注入 runner，断言参数、正文与失败不写文件 |
| S1.A2、S1.A3 | E2E | 真实 `kairo doctor`，分别在 `KAIRO_PROVIDER=droid` 与无法识别的显式名下看输出 |
| S2.A1、S2.A2、S5.A1 | Unit | `tests/test_provider.py` 注入 CLI 可用性与显式环境变量 |
| S4.A1、S4.A2 | Integration | `tests/test_note_grok_low_425.py` 走 note 选择与超时缺省；argv 断言不调用真实模型 |

## 9. 技术风险与开放问题

真实 `droid exec` 的 JSON 形状以当前 CLI 约定为准，本票用替身锁定解析，不出网核对供应商。若上游改了 result 字段，解析会失败而不是写入半截正文。

Project 任务是否能在 cwd 外写完 cache，本票只保证选择不被能力位拒绝，不保证整次 Project Run 成功。
