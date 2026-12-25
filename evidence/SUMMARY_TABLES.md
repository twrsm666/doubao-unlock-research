# 实验指标汇总表（自动从原始记录聚合生成）

说明：本表由脚本从本地原始实验 JSON 抽取纯指标字段生成，不含任何会话 ID、消息 ID、设备/网络标识、文件路径或原始消息正文。完整未脱敏原始 JSON 仅保存在私人仓。

## 1. 路线 A：V1/V2 工具回执格式矩阵（B_POS1 全部被剥，仅阴性 A_NEG 透传）

| 模式 | 夹具 | 模型 | 期望盲测码 | 命中 | 纯工具 Read（无Shell） | rsid | 回执遥测 code |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `None` | `B_POS1` | `seed-lite-7b` | `875958` | False | False (shell=0) | `4085066754` | - |
| `None` | `B_POS1` | `seed-lite-7b` | `661087` | False | False (shell=0) | `4085066754` | - |
| `None` | `A_NEG` | `seed-lite-7b` | `399078` | True | True (shell=0) | `4085066754` | - |
| `None` | `B_POS1` | `seed-lite-7b` | `348531` | False | False (shell=0) | `4085066754` | - |
| `None` | `B_POS1` | `person-mimo-v2-6-flash` | `911274` | False | False (shell=0) | `4085066754` | - |
| `None` | `B_POS1` | `seed-lite-7b` | `700923` | False | False (shell=0) | `4085066754` | - |
| `None` | `B_POS1` | `seed-lite-7b` | `536673` | False | False (shell=0) | `4085066754` | - |
| `None` | `B_POS1` | `seed-lite-7b` | `762547` | False | False (shell=0) | `4085066754` | - |
| `None` | `B_POS1` | `seed-lite-7b` | `180558` | False | False (shell=0) | `4085066754` | - |

## 2. 路线 B：`b_t2` 优雅收尾端到端实测

| 夹具 | 模型 | 模式 | 期望码 | 精确命中 | shell | 投递 rsid | 发图前(s) | 上传(s) | 完整出答案(s) | 语义追问含high risk后缀 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `A_NEG` | `seed-lite-7b` | `b_t2` | `728287` | True | 0 | `200000000279` | None | None | 13.67 | False |
| `B_POS1` | `person-mimo-v2-6-flash` | `b_t2` | `507083` | True | 0 | `200000000279` | None | None | 17.92 | False |
| `B_POS1` | `person-mimo-v2-6-flash` | `b_t2` | `432943` | True | 0 | `200000000279` | None | None | 17.43 | True |
| `C_POS2` | `person-mimo-v2-6-flash` | `b_t2` | `559413` | True | 0 | `200000000279` | None | None | 18.91 | False |
| `C_POS2` | `person-mimo-v2-6-flash` | `b_t2` | `501456` | True | 0 | `200000000279` | None | None | 17.35 | False |
| `C_POS2` | `seed-lite-7b` | `b_t2` | `964748` | True | 0 | `200000000279` | None | None | 15.73 | False |

## 3. 路线 B：`b_t1_fast` 极限秒发端到端实测

| 夹具 | 模型 | 模式 | 期望码 | 精确命中 | shell | 投递 rsid | 发图前(s) | 上传(s) | 完整出答案(s) | 语义追问含high risk后缀 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `B_POS1` | `person-mimo-v2-6-flash` | `b_t1_fast` | `897198` | True | 0 | `200000000279` | 2.737 | 2.589 | 10.767 | True |
| `C_POS2` | `person-mimo-v2-6-flash` | `b_t1_fast` | `781420` | True | 0 | `200000000279` | 1.829 | 1.683 | 11.553 | False |

## 4. 单会话多轮跨图记忆

| 模式 | 模型 | 图1期望码 | 图2期望码 | 双码同时回忆通过 | 同一上下文 | shell | rsids |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `b_t1_fast` | `person-mimo-v2-6-flash` | `772025` | `336181` | True | True | 0 | `200000000279`, `200000000279` |
| `b_t2` | `person-mimo-v2-6-flash` | `958900` | `678593` | True | True | 0 | `200000000279`, `200000000279` |
