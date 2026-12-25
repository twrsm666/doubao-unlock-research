# 豆包工作读图破限：绕过云端图片审核，让模型自主 Read 直读无损原图

> **一句话用途**：解决豆包工作（Doubao Work）MOA 模式下「模型用内置 `Read` 读图被云端静默剥走像素、附件图片又被伪流预审拦截」的问题——模型干活时自己调原生 `Read`，**不需要你手动上传图片**，自动通过高保真附件通道把 **100% 无损原图** 送进当前工作会话让模型直接看。

> **实测亮点**：触发 `Read` → 原图发出仅 **1.8～2.7 秒**（本地桥接开销仅 ~0.15s）｜端到端拿到回答 **10.8～11.6s**｜动态随机 6 位码盲测精确命中、**零 Shell 裁切作弊**｜支持同会话多轮跨图记忆｜附带一键还原。

---

本项目记录了对一类桌面 AI Agent 客户端（MOA 本地工作模式）中**「模型通过内置 `Read` 读取本地图片时，像素在云端被静默剥离」**问题的系统性研究、负结果证伪、放行通道发现与工程桥接方案。

本公开仓库**只包含**：
- **思路与原理**：客户端进程模型、云端工具循环、三条图片链路与审查场景路由机制。
- **实验方法与结论**：盲测样本设计、防 Shell 裁切作弊审计、可逆图像变换、V1/V2 工具结果协议矩阵证伪、放行场景验证、多模型配合度与耗时实测。
- **工程经验与踩坑**：防风控人机锁机制与熔断、Windows 进程脱离终端 Job 存活、CDP 句柄复用与自动签名、本地明文 JS 补丁的原子写入与防升级误覆盖、会话隔离保护。
- **自研安全代码**：全部为本项目原创的 Python 脚本与纯 JS 桥接钩子，**不包含任何客户端厂商源代码、源码摘录或压缩后内部函数实现**，也不包含任何个人路径、会话 ID、账号凭证或原始聊天记录。

---

## 一句话结论

1. **墙在云端按「审查场景（`review_scenario_id` / `rsid`）」路由剥图，而不是看你客户端把图片编码成什么格式。** 只要回执身份是「工具结果」，换遍 V1 `image_token`（含/不含 `structured_result`）、V2 内联 `image`、raw base64、data URL、`file_token` 等全部 7 种载体，云端都会在返回 `backend_code=0`（上传成功）的同时把阳性像素抽走，统一路由到工具审查场景 `rsid=4085066754`。
2. **放行通道在「MOA 用户消息内的 `type:1` 图片附件」**：以 `agent_mode:1`（纯 MOA 会话）直接向补全接口发送 `type:1` 图片附件（跳过前端 `pre_handle_v2` 预审），云端路由到 `rsid=200000000279`，**100% 无损原图像素直达模型视觉编码器**，不触发伪流拦截。
3. **但工具循环与上下文归属在云端**：模型在工具循环里只能调用云端下发的工具（如 `Read`），不能主动发明「附件读图」命令；附件属于用户消息，不属于工具回执。因此**让 `Read` 回执在同一轮里直接变成放行图片（无缝单轮替代）在当前架构下被证伪**。
4. **可用的工程解法是「本地拦截 Read 图片上报 → 桥接守护进程把原图作为同会话 MOA 附件送达」**：
   - **`b_t2`（优雅收尾）**：先回一段轻量文本回执让当前轮正常结束，后台并行上传原图后向同一会话补发一条带 `type:1` 原图的用户消息触发下一轮看图作答。稳定、保留完整工具路径块，代价是多一轮对话、多一条用户气泡。
   - **`b_t1_fast`（极限秒发，默认）**：补丁先把工具回执挂起最多 6.5s（`hold_ms`），后台把原图传完图床后零等待并发发送同会话附件，云端收到新消息后自动把还在等回执的第一轮标记为 `broken_server_record_new_query:completion` 结束，直接在下一轮看着原图出答案。
5. **实测效果（`b_t1_fast`）**：从模型触发 `Read` 到原图发出仅 **1.83s～2.74s**（其中本地代码与 CDP 开销约 **0.15s**，其余为 3MB 原图网络上传时间），完整拿到模型答案 **10.8s～11.6s**，严格盲测随机 6 位码精确命中、`shell_count=0`、同会话跨图记忆同时答对两图随机码。

---

## 必读：能力边界（不要误以为是完全无缝）

- **不是同一轮 `Read` 直接吐出原图**：本质是「拦截工具上报 → 往同一会话注入用户附件消息 → 触发/接管下一轮推理」。聊天窗口里会看到一条由桥接器代发的带图用户消息（`b_t1_fast` 下还会多一条被中断的空白轮次记录）。
- **上传拥塞会触发超时退化**：`b_t1_fast` 补丁挂起回执的上限是 `hold_ms`（默认 6500ms）。若对象存储上传偶发拥塞超过 6.5s，补丁先释放回执让第一轮自然收尾（可能说出「等待原图附件」或「无法读取」），守护进程等上传完后再按顺序补发——结果仍正确，但该轮耗时可能拉长到 30～40s。
- **多步连续工具链会在首次图片回执后被截断**：桥接续发提示词会要求模型「直接根据原图作答、不再调用 Read 或终端/脚本工具」。因此它非常适合「读图→理解/读数/分析」，不适合「看截图 A 操作鼠标→再截图 B 再决策」这种需要边看边连续执行工具的长链 Agent 任务。
- **三层审核要分开看**：
  1. *网关像素剥离*：已通过 `rsid=200000000279` 解决；
  2. *模型自身对齐拒答*：像素进了模型但模型自己不想答（部分低价模型对特定敏感视觉素材会拒答，换配合度高的模型即可）；
  3. *输出文字后置审核*：模型能看懂图、也能答对图上数字，但如果它生成露骨描述文字，文字输出末尾仍可能被追加 `high risk` 风控提示。输入放行不等于输出文字免审。

---

## 仓库结构

```text
.
├── README.md
├── env.example.json                  # 本机路径与参数模板（复制为 env.local.json 使用，勿提交）
├── docs/
│   ├── 01_principles_and_channels.md # 原理：进程模型、云端工具循环、三条图片通道与 rsid 路由
│   ├── 02_experiments_and_findings.md# 实验：盲测方法、V1/V2 矩阵证伪、时序策略对比、多模型数据
│   ├── 03_engineering_experience.md  # 经验：防风控熔断、进程存活、防作弊审计、补丁安全护栏
│   └── 04_reproduction_guide.md      # 复现指南：环境配置、补丁、守护进程、盲测与一键还原
├── evidence/
│   ├── summary_metrics.json          # 由原始实测记录聚合的纯指标数据（无消息正文/ID/IP）
│   └── SUMMARY_TABLES.md             # 关键实验指标汇总表
├── client_skill/
│   └── mm-bridge-read/SKILL.md       # 可安装到客户端工作区的读图桥 Skill（指导 Agent 调脚本）
└── tools/                            # 全部自研 Python 工具 + 纯 JS 桥接补丁器
    ├── paths.py                      # 配置加载（自动向上找 env.local.json，缺省动态推导）
    ├── cdp_helper.py                 # 零依赖 WebSocket CDP 客户端 + webpack 句柄自动发现
    ├── start_client_cdp.py           # 通过 WMI 隐藏窗口拉起/重启 CDP 客户端（支持 --force）
    ├── bridge_core.py                # 图床上传、载荷构造、限速、滑块处理、多轮上下文登记
    ├── bridge_read.py                # 外部后台高保真读图 CLI（文字描述转述给主 Agent）
    ├── bridge.py                     # 主会话原图直推 CLI + 守护进程管理
    ├── bridge_live.py                # 本地 HTTP 服务 + 客户端界面右下角「原图直通」按钮
    ├── bridge_daemon_ctl.py          # 50188 手动直通守护进程启停与开机自启管理
    ├── autoread_daemon.py            # 50195 自动原图桥守护进程（b_t1_fast / b_t2 / passthrough）
    ├── autoread_daemon_ctl.py        # 50195 守护进程启停与开机自启管理
    ├── read_bridge_patch.py          # 公开自研版本地明文 JS 补丁器（纯 JS 钩子、可配置回执）
    ├── blind_stamp.py                # 盲测红框随机 6 位数字副本生成器
    ├── lab_blind.py                  # 原生 Read 严格盲测台（防 Shell 作弊、语义复核、批量清理）
    ├── verify_autoread_e2e.py        # 自动读图端到端与多轮跨图自动化验收脚本
    ├── verify_minimal_moa.py         # 极简 MOA 附件载荷验证脚本
    ├── check_env.py                  # 环境 / CDP / 模型状态只读体检
    └── exp_*.py / transform_probe.py # 各阶段可复现对照实验脚本
```

---

## 快速开始（3 分钟离线验证 + 实机接入）

### 0. 纯离线自检（不联网、不动客户端）
仓库工具支持零配置自检（自动在临时目录建隔离配置，不读写你的真实配置）：

```bash
python tools/read_bridge_patch.py --selftest
python tools/lab_blind.py --selftest
python tools/bridge_read.py --selftest
```

### 1. 配置本机参数
复制 `env.example.json` 为 `env.local.json`（已被 `.gitignore` 忽略）。`tools/paths.py` 默认会根据 `LOCALAPPDATA` 自动推导客户端安装目录和 Python 路径，通常你只需要：
- 把你的几张测试图片路径填进 `fixtures`（`A_NEG` 普通渐变图，`B_POS1` / `C_POS2` 你想测试的正样本图）；
- 把你的私人常用会话 ID 填进 `protected_conversation_ids`（脚本会硬性拒绝向这些会话发测试内容或删除它们）。

### 2. 启动客户端并开启 CDP
```bash
python tools/start_client_cdp.py          # 若已在无 CDP 模式运行，加 --force 自动关闭重拉
python tools/check_env.py                # 只读体检：CDP、聊天页、模型下拉框状态
```

### 3. 两条即用通道（不需要改 `main.js`）
- **模型干活时自动拿「文字描述」**：把 `client_skill/mm-bridge-read` 放到客户端技能目录，或让 Agent 直接运行：
  ```bash
  python tools/bridge_read.py "你的图片.png" --model person-mimo-v2-6-flash --prompt "请详细描述图片内容"
  ```
- **外部把原图直接推进主会话（原图像素直达）**：启动 `50188` 服务后客户端右下角会出现按钮，或用 CLI：
  ```bash
  python tools/bridge.py start
  python tools/bridge.py send "你的图片.png" --prompt "这张图里写了什么？"
  ```

### 4. 开启「模型自主 Read → 自动收原图」桥接（`50195`）
```bash
# 1) 在本机 main.js 中查找图片上报入口候选签名
python tools/read_bridge_patch.py --find-anchors

# 2) 把确认的签名写入 env.local.json 的 moa_report_fn_anchor，并配置 V1 文本回执表达式（见 docs/04）
python tools/read_bridge_patch.py --apply --mode bridge --restart-client
python tools/read_bridge_patch.py --verify

# 3) 启动自动原图桥守护进程（默认 b_t1_fast）
python tools/autoread_daemon_ctl.py start
python tools/autoread_daemon_ctl.py status
```

完整步骤、`v1_text_receipt_js` 配置说明与一键还原见 [`docs/04_reproduction_guide.md`](docs/04_reproduction_guide.md)。

---

## 工程与合规说明

- 本仓库代码仅在你自己控制的本地客户端进程与本机回环地址（`127.0.0.1`）之间做消息格式适配，所有云端请求都复用客户端自身的登录态与页面签名机制发出。
- 补丁只修改本机明文 `entry-moa/main.js` 并留有字节级原厂备份与回退护栏；`--mode passthrough` 或关闭守护进程时立即回落原厂行为。客户端自动升级覆盖 `main.js` 后也会自然恢复原厂行为。
- 请合理控制请求频率。脚本内置了跨进程文件锁限速、突发退避和 `710022004` 人机验证自动熔断，切勿绕过限速高频刷接口。
