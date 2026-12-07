# #461 Droid CLI 后端 — 产品设计

- Issue: [#461](https://github.com/xforce-io/kairo/issues/461)
- 版本: L1 v1
- 状态: Draft
- 产品确认: 2026-12-07 会话。用户要求把尚未进入 `origin/main` 的 Droid 能力开票并合入。覆盖本文件 S1–S5、R1–R7 与 L1.8。这不是审查后的 human_approval，本文不自批为 Approved。
- 路径说明: 本仓库代理指令仍把 L1 写成评论概要、把 L2 写成单文件 `docs/design/{issue}-{slug}.md`。keel 设计合同要求完整产品设计与技术契约，默认放在本目录的 `product.md` / `technical.md`。本次按合同写在这里，不改代理指令，也不把半页评论当事实源。

名词沿用 [docs/glossary.md](../../glossary.md) 的 digest、compose、note、generated。Droid 是本机 CLI 的名称，与 Grok、Codex 一样不另造名词表条目。

## 1. 背景与目标

digest 与 compose 需要一个可选的 Droid CLI 后端。机器 note（generated）固定走这个后端自己的默认模型，不跟随 digest 当时选中的后端。用户用 `kairo doctor` 能看出当前是不是 droid。

## 2. 范围与非目标

In：显式 `KAIRO_PROVIDER=droid`；自动选择把 droid 放在 claude 之后；未配置时不传模型与推理旗标；机器 note 的后端、默认超时；doctor 文案；Project agent 的能力位。

Out：不改 Web 打开表单；不部署、不改生产工作区；不重跑现有 Topic；不改 digest 篇幅和 compose 积压；不把机器 note 改回跟随 digest 后端；不为 droid 新造授写旗标。

前置：本机装有可执行的 `droid`。没有该命令时，自动选择不会凭空变出 droid。

## 3. 用户与产品概念

用户通过环境变量和 `kairo doctor` 决定、查看后端。digest / compose 与机器 note 是两条调用，可以选不同后端。Project agent 只在选择阶段看能力位，本票不改变 Project 的目录布局。

## 4. 产品交互总览

```mermaid
flowchart TD
  start[用户发起 digest、compose、机器 note 或 doctor]
  note{机器 note 且未设 KAIRO_STUB?}
  droidNote[固定 droid，不传模型与推理旗标]
  explicit{KAIRO_PROVIDER=droid?}
  auto[按 Codex、Grok、Claude、Droid 取第一个可用且能读材料的 CLI]
  exec[droid exec，自动级别 medium，关闭内置 skills，JSON 输出]
  ok{有成功的 result 文本?}
  text[该文本成为助手正文]
  fail[失败，不改选其它后端，不写正文]
  doctor[doctor 打印 provider: droid，或 stub 警告里列出 droid CLI]
  start --> note
  note -->|是| droidNote --> exec
  note -->|否| explicit
  explicit -->|是| exec
  explicit -->|否| auto
  auto -->|选中 droid| exec
  exec --> ok
  ok -->|是| text
  ok -->|否| fail
  start --> doctor
```

S1 使用「显式 → exec → 成功文本或失败」以及 doctor 节点。S2 使用自动选择的两条结果：只有 droid 时选中它；claude 也在时选中 claude。S3 使用 exec 上「未配置则不传旗标」。S4 使用机器 note 分支。S5 无多步交互，选择阶段不因能力位拒绝，见第 6 节。

## 5. 信息架构与入口

没有新页面。入口是环境变量 `KAIRO_PROVIDER`、配置 `[provider.droid]`、命令 `kairo doctor`，以及既有的 digest、compose、机器 note、Project agent 选择。空配置不是错误：模型与推理留空即跟随 Droid 自己的默认。

## 6. Stories 与完整交互

### S1. 显式指定后正文只取结果行

- 角色：用户。前置：`droid` 可执行，`KAIRO_PROVIDER=droid`。
- 触发：一次 digest 或 compose。
- 成功：后端名为 droid；助手正文等于 JSON 里 `type=result` 且成功的 `result` 文本。过程行不进入正文。
- 失败：错误行、缺结果行、空文本或失败结束时，不写助手正文，也不改选其它后端。
- doctor：选中 droid 时输出含 `provider: droid`。
- 路径见第 4 节的显式与 doctor 节点。

### S2. 自动选择排在 claude 之后

- 角色：用户。前置：未设置 `KAIRO_PROVIDER`，任务要读材料。
- 只有 droid 可用：选中 droid。
- claude 与 droid 都可用：选中 claude。
- 选中的后端失败后不换另一个。
- 路径见第 4 节自动选择节点。定量：顺序为 Codex、Grok、Claude、Droid。

### S3. 未配置时不传两个旗标

- 角色：用户。前置：`KAIRO_PROVIDER=droid`，`[provider.droid]` 没有 model 与 reasoning_effort。
- 单步：查看这一次 `droid exec` 的参数。成功终点是参数中没有 `-m` 和 `-r`。两项都写了配置时分别传入。只写一项时只传那一项。
- 有「配置了 / 没配置」两个终点，已画在第 4 节 exec 节点的旗标说明里，不另作图。

### S4. 机器 note 走 Droid 默认

- 角色：用户。前置：该 Ref 的 digest 已就绪；未设 `KAIRO_STUB`；未改 `[agent] note_timeout_s`。
- 触发机器 note 后，后端是 droid，不传 `-m` / `-r`，不跟随 digest 的后端，也不跟随 `KAIRO_PROVIDER`。超时上限 120 秒。
- `KAIRO_STUB` 时机器 note 用 stub，不调用 droid。
- 路径见第 4 节机器 note 分支。

### S5. Project agent 不因能力位拒绝 droid

- 角色：用户。前置：`KAIRO_PROVIDER=droid`，未用 `KAIRO_PROJECT_AGENT` 改道。
- 单步且无分支：Project agent 选择得到 droid，不因缺少 Project CLI 能力被拒。不为 droid 增加授写旗标。省略单独的图。

## 7. 产品规则与边界

| ID | 规则 |
|---|---|
| R1 | `KAIRO_PROVIDER=droid` 选中 droid，不走自动顺序。`KAIRO_STUB` 仍优先于显式后端。 |
| R2 | 未指定后端且要读材料时，顺序为 Codex、Grok、Claude、Droid，然后才是已配置的 OpenAI 兼容端点，最后是 stub。不可用的 CLI 跳过。 |
| R3 | 失败后不换后端。 |
| R4 | model 与 reasoning_effort 都为空时不传 `-m` 与 `-r`。有值的项才传入。 |
| R5 | 机器 note 在非 stub 时固定 droid，忽略 `KAIRO_PROVIDER` 与 digest 后端，并且不传 `-m` / `-r`。未配置 `note_timeout_s` 时上限 120 秒。 |
| R6 | `droid exec` 使用自动级别 medium、关闭内置 skills、JSON 输出。正文只取成功的 `result` 文本。 |
| R7 | droid 具备 Project CLI 能力位。不新增授写旗标。doctor 在选中 droid 时打印 `provider: droid`；落到 stub 时警告文案列出 droid CLI。 |

## 8. 验收与效果验证

验证对象是选择结果、传给 `droid exec` 的参数、结果行解析、note 超时和 doctor 文案。注入的命令替身证明参数与解析；`kairo doctor` 证明真实 CLI 选择。本票不调用真实模型，不跑 `kairo step` / `run` / `retry-ref`，因此不证明真实 Droid 服务的自然语言质量。功能文件：`.agents/skills/verify-kairo-web/features/droid-cli-provider.md`。

| ID / 关联 | 前置 | 路径 | 结果与禁止行为 | 证据 / 执行 / 属性 |
|---|---|---|---|---|
| S1.A1 / S1 / R1 R6 | `KAIRO_PROVIDER=droid` | 一次 digest 或 compose 边界调用，读取助手正文 | 正文等于成功 `result` 文本。过程行不进入正文。错误、缺行、空文本时不写正文 | 注入替身的 provider 测试观察参数与正文。不证明真实模型质量。必需 |
| S1.A2 / S1 / R7 | 同上，本机有 `droid` | 运行 `kairo doctor` | 输出含 `provider: droid` | 真实 CLI 输出。必需 |
| S2.A1 / S2 / R2 | 未设 `KAIRO_PROVIDER`；只有 droid 可用；要读材料 | 自动选择 | 选中 droid，且未钉模型 | 注入可用性的选择测试。必需 |
| S2.A2 / S2 / R2 | claude 与 droid 都可用 | 自动选择 | 选中 claude，不选 droid | 同上。必需 |
| S2.A3 / S2 / R3 | 已选中 droid，执行返回失败 | 同一次调用结束 | 失败上抛，不改选第二个后端，不写正文 | 失败替身测试。必需 |
| S3.A1 / S3 / R4 | 显式 droid，model 与 reasoning 都为空 | 查看 `droid exec` 参数 | 不含 `-m` 与 `-r` 这两个旗标 | 注入替身断言参数。必需 |
| S3.A2 / S3 / R4 | 显式 droid，两项都已配置 | 查看参数 | `-m` 与 `-r` 各出现并带上配置值 | 注入替身。必需 |
| S4.A1 / S4 / R5 | digest 已就绪；非 stub；未改 note 超时 | 触发机器 note | 命令是 droid，不含 `-m` / `-r`，不跟随 digest 后端 | 正式 note 路径的替身测试。必需 |
| S4.A2 / S4 / R5 | 未配置 `note_timeout_s` | 读取 note 超时上限 | 上限为 120 秒 | 配置缺省测试。必需 |
| S5.A1 / S5 / R7 | `KAIRO_PROVIDER=droid`，未设 `KAIRO_PROJECT_AGENT` | Project agent 选择 | 得到 droid，能力位为真，选择阶段不拒绝 | 选择测试。不证明 Project 任务跑完。必需 |
| S1.A3 / S1 / R7 | 显式后端名无法识别，落到 stub | `kairo doctor` | 警告文案含 `droid CLI` | 真实 CLI 输出。必需 |

没有后续效果观察项。

## 9. 折衷与开放问题

放弃让机器 note 继续跟随 digest 后端或钉死某个模型。放弃在 droid 上新增授写旗标；Project 能力位为真，目录权限沿用 `droid exec` 的 medium 自动级别。放弃把 droid 排到 claude 之前。

无未决产品问题。真实模型是否适合某份材料，不在本票。
