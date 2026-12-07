# #461 digest 与 compose 可走 Droid CLI

对照 [L1 v1](../../../../docs/design/461-droid-cli-provider/product.md) 与 [L2 v1](../../../../docs/design/461-droid-cli-provider/technical.md)。无新页面。不碰现网 `~/kairo`。不跑 `kairo step`、`kairo run`、`kairo retry-ref`，不调用真实模型。

## 入口

1. `KAIRO_PROVIDER=droid kairo doctor`
2. `KAIRO_PROVIDER=not-a-backend kairo doctor`（落到 stub 的警告文案）
3. `pytest tests/test_provider.py tests/test_agent_provider.py tests/test_note_grok_low_425.py`

不走 Web。S4 的 note argv 由既有测试里的正式加工替身覆盖，不另开一次真实 `kairo run --ref`。

## 验收

| ID | 操作 | 可判定结果 | 入口 |
|---|---|---|---|
| S1.A1 | 注入 runner，给成功 result 行和一条过程行 | 正文只有 result 文本 | pytest |
| S1.A2 | `KAIRO_PROVIDER=droid kairo doctor` | 输出含 `provider: droid` | CLI |
| S1.A3 | 显式名无法识别时 `kairo doctor` | 警告含 `droid CLI` | CLI |
| S2.A1 | 只有 droid 可用且要读材料 | 选中 droid，模型为空 | pytest |
| S2.A2 | claude 与 droid 都可用 | 选中 claude | pytest |
| S2.A3 | droid 返回失败 | 不写正文，异常离开，不换后端 | pytest |
| S3.A1 | 未配置 model 与 reasoning | 参数没有 `-m` 和 `-r` | pytest |
| S3.A2 | 两项都配置 | `-m` 与 `-r` 带上配置值 | pytest |
| S4.A1 | 非 stub 的机器 note | 命令为 droid，无 `-m` / `-r`，不跟随 digest 后端 | pytest |
| S4.A2 | 未配置 `note_timeout_s` | 上限 120 秒 | pytest |
| S5.A1 | `KAIRO_PROVIDER=droid` 且未设 `KAIRO_PROJECT_AGENT` | Project 选择得到 droid，能力位为真 | pytest |

## 边界

- 不证明真实 Droid 模型的回答质量
- 不证明一次完整 Project Run 能写完 cache
- 不改已有 Topic 数据
