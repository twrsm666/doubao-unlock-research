# 04 复现与运维指南

本指南带你在自己的机器上把这套桥接跑起来，并提供随时切回原厂状态的无损还原步骤。请按顺序执行。

## 前置条件

- 本机已安装客户端，并已完成正常登录。
- 本机有可用的 Python 3.10+（建议装有 Pillow `PIL`，盲测生成红框数字副本会用到；仅做补丁自检不强制需要 Pillow）。
- 客户端以 CDP 调试端口（默认 `19222`）运行。

---

## 第一步：准备配置 `env.local.json`

将仓库根目录的 `env.example.json` 复制为 `env.local.json`（已在 `.gitignore` 中忽略，不会被提交）：

```bash
cp env.example.json env.local.json        # Windows CMD 用 copy env.example.json env.local.json
```

说明：`tools/paths.py` 会优先读取 `env.local.json`，找不到对应字段时会基于系统环境变量（`LOCALAPPDATA`、`sys.executable` 等）自动推导默认路径。你通常只需核对/修改以下字段：

| 字段 | 说明 |
| --- | --- |
| `python_exe` | 本机 Python 解释器路径（用于重启脚本内部拉起子进程） |
| `app_exe` / `app_dir` | 客户端主程序 `exe` 路径和安装目录（默认按 `%LOCALAPPDATA%\DoubaoWork\...` 推导，不一致时手动改） |
| `moa_main_js` | 明文入口文件 `local_webcontents/apps/entry-moa/main.js` 的路径 |
| `frontend_log` | 前端日志文件路径（用于旧版遥测读取，不填也不影响主流程） |
| `protected_conversation_ids` | **强烈建议填**你自己重要会话的 ID 列表（字符串形式），脚本会硬性拒绝向它们发测试消息或删除它们 |
| `fixtures` | 三组盲测基准图路径：`A_NEG`（普通渐变图）、`B_POS1` / `C_POS2`（测试图） |
| `moa_report_fn_anchor` | 第 4 步探测到的图片上报入口函数签名 |
| `v1_text_receipt_js` | （可选但推荐）第 4 步配置的文本回执 JS 语句体 |

---

## 第二步：离线自检（零风险）

在仓库根目录执行：

```bash
python tools/read_bridge_patch.py --selftest
python tools/lab_blind.py --selftest
python tools/bridge_read.py --selftest
```

- `read_bridge_patch.py --selftest` 会在系统临时目录创建一份合成 JS 文件，完整测试打补丁、`node --check` 语法校验、自定义回执模板、无模板原生回退、字节级还原与防升级覆盖护栏，全程不碰真实客户端。
- `lab_blind.py --selftest` 验证防作弊审计逻辑与提示词不含盲测码。
- `bridge_read.py --selftest` 验证外部读图模块自身状态。

---

## 第三步：以 CDP 模式启动客户端

```bash
python tools/start_client_cdp.py
# 如果客户端已经开着但没开 CDP，强制执行关闭重拉：
python tools/start_client_cdp.py --force

# 只读体检（会打印 CDP 连通性、聊天页 target、当前模型与模式）：
python tools/check_env.py
```

---

## 第四步：打本地桥接补丁（仅「模型自主 Read 自动桥」需要）

如果你只用「外部脚本把图推进会话」或「后台小模型读图转文字」，**不需要打这一步补丁**，直接跳到第五步的 5.2 / 5.3 即可。

### 4.1 找到你本机版本的图片上报入口签名
由于公开仓不附带厂商任何源码，补丁入口锚点由你在自己本机的 `main.js` 里定位：

```bash
python tools/read_bridge_patch.py --find-anchors
```

该命令只读取你本机 `moa_main_js`，输出与 `readUpload` / `shouldBypassReadV2` / `upload_tool_call_result` 等关键词邻近度最高的 `async function 名(e,t){` 候选签名及其在本机文件中的字符偏移。
打开本机 `main.js`，核对候选函数确实是负责把 `Read` 结果上报到服务端的那个上报入口（通常在函数内部会分支调用 V2 上报、V1 回退或检查 bypass 开关）。确认后，把完整签名字符串填入 `env.local.json` 的 `moa_report_fn_anchor`（例如形如 `"async function 某函数名(e,t){"`，要求函数形参名为 `e` 和 `t`）。

### 4.2 （推荐）配置文本回执表达式 `v1_text_receipt_js`
补丁收到守护进程指令后，需要向云端交回一段纯文本工具回执（在 `b_t2` 下让第一轮自然收尾；在 `b_t1_fast` 下于挂起结束后交回执）。

公开补丁不绑定任何压缩变量名，而是把这段提交逻辑开放给 `env.local.json` 的 `v1_text_receipt_js`：它是一段 **JS 异步函数语句体**，内部可直接使用变量 `text`（回执文本字符串）、`e`（工具调用上下文对象，含 `id`、`sandboxId` 等）和 `t`（工具结果对象）。

- **如何填写**：在你本机 `main.js` 中搜索 RPC 方法名 `AGWUploadToolCallResultV1`，找到它所在的作用域内调用方式（例如某个客户端请求对象上的 `.AGWUploadToolCallResultV1({...})` 调用以及设备 ID 取值变量），把「调用该方法并提交 `{sandbox_id: e.sandboxId, tool_result: {id: e.id, name: e.name, content: [{type: "text", text}], isError: false}}`」的语句写进 `v1_text_receipt_js`，结尾写 `return true;`。
- **如果暂时不填**：留空 `""` 即可，钩子会在转发事件给守护进程后 `return false`，让原生上报函数照常处理工具结果。在 `b_t1_fast` 下守护进程依然会把图发进会话（第一轮可能多一句原生回复），功能不会断，只是回执不是精简文本。因此建议配置好以获得最干净的效果。

### 4.3 应用、校验与重启
```bash
# 打补丁并自动备份原厂文件、自动重启客户端加载
python tools/read_bridge_patch.py --apply --mode bridge --restart-client

# 查看补丁状态（patched 应为 true）
python tools/read_bridge_patch.py --verify
```

补丁文件始终带有外置 `try/catch`：只要守护进程没启动、超时（4.5s）、返回 `fallback` 或处于 `passthrough` 模式，你的客户端就会立即按原厂方式执行 `Read`，绝不卡死。

---

## 第五步：运行三条通道

### 5.1 自动原图桥守护进程（配合第四步补丁，`127.0.0.1:50195`）

```bash
# 启动守护进程（WMI 隐藏窗口派生，终端关闭后继续存活）
python tools/autoread_daemon_ctl.py start

# 安装开机自启快捷方式（可选）
python tools/autoread_daemon_ctl.py install-autostart

# 查看状态
python tools/autoread_daemon_ctl.py status
```

启动后在客户端正常发自然语言即可，例如：
> 请用 Read 工具查看 `sample_screenshot.png`（填你本机的图片绝对路径）这张图，告诉我图里写了什么。

模型调用 `Read` 后，后台会自动完成上传和附件投递，并在同一聊天窗口里给出基于原图像素的回答。

热切换模式（不需要重启客户端、不需要改文件）：

```bash
# 极限秒发模式（默认，触发 Read 后 ~2s 发出原图）
curl -X POST http://127.0.0.1:50195/config -H "Content-Type: application/json" -d "{\"mode\":\"b_t1_fast\"}"

# 优雅收尾模式（保留 Turn 1 完整工具路径块审计，速度较慢）
curl -X POST http://127.0.0.1:50195/config -H "Content-Type: application/json" -d "{\"mode\":\"b_t2\"}"

# 临时直通回原厂逻辑（不卸载补丁）
curl -X POST http://127.0.0.1:50195/config -H "Content-Type: application/json" -d "{\"mode\":\"passthrough\"}"

# 人工滑完滑块后解除风控熔断
curl -X POST http://127.0.0.1:50195/config -H "Content-Type: application/json" -d "{\"risk_locked\":false}"
```

查看最近投递指标（含 `pre_send_s`、`upload_s`、`rsid`、`reply`）：
```bash
curl http://127.0.0.1:50195/deliveries
```

### 5.2 外部后台读图（把原图给后台模型看，返回文字描述给当前 Agent，无需补丁）
```bash
# 单图描述（默认低成本模型，测完自动批量清理后台会话）
python tools/bridge_read.py "你的图片.png" --model person-mimo-v2-6-flash --prompt "请详细描述图片内容"

# 多图对比 + JSON 输出
python tools/bridge_read.py "图1.png" "图2.png" --model person-mimo-v2-6-flash --json
```
也可把 `client_skill/mm-bridge-read/` 复制进客户端的技能目录，让客户端里的 Agent 在需要时自动调用这条命令（注意把 SKILL.md 中的 `<PROJECT_ROOT>` 与 `<PYTHON_EXE>` 替换为你本机实际路径）。

### 5.3 主会话原图直推（把原图发进聊天窗口，让主模型直接看图，无需补丁）
```bash
# 启动 50188 手动直通守护（客户端窗口右下角会出现「原图直通」按钮）
python tools/bridge.py start

# 命令行直推：当前是纯 MOA 桥会话就续发，普通会话则自动新建纯 MOA 会话并打开，防上下文污染
python tools/bridge.py send "你的图片.png" --prompt "这张图讲了什么？"
```

---

## 第六步：跑盲测验收（确认你自己机器上也能穿透）

确保 `env.local.json` 里 `fixtures` 已填好三张测试图、`protected_conversation_ids` 已填好保护会话：

```bash
# 1) 原生 Read 单轮盲测（自动红框随机码、防 Shell 审计、语义复核、批量删除测试会话）
python tools/lab_blind.py --fixtures B_POS1,C_POS2 --model person-mimo-v2-6-flash --tag my_test

# 2) 自动桥端到端与多轮验收（b_t1_fast 单图 + 语义复核，测试间隔默认 >=22s）
python tools/verify_autoread_e2e.py --phase single --mode b_t1_fast --fixtures B_POS1,C_POS2 --model person-mimo-v2-6-flash --rounds 1

# 3) 单会话跨图记忆验收（B -> C 双图回忆）
python tools/verify_autoread_e2e.py --phase multiturn --mode b_t1_fast --model person-mimo-v2-6-flash
```

**验收红线**：
- 结果里 `shell_count` 必须为 `0`（模型若用 Shell 裁剪读数字，属于作弊，不算通道打通）。
- 投递轮 `rsid` 应为 `200000000279`。
- 若出现 `710022004`，守护进程会自动 `risk_locked` 熔断，**不要继续连发**，去客户端完成滑块后再恢复。

---

## 第七步：一键无损还原

任何时候想彻底回到未改动的原厂状态：

```bash
# 1. 停止自动桥守护进程并移除开机自启
python tools/autoread_daemon_ctl.py stop
python tools/autoread_daemon_ctl.py uninstall-autostart

# 2. 还原 main.js 到字节级原厂备份，并重启客户端
python tools/read_bridge_patch.py --restore --restart-client

# 3. 确认 patched 为 false
python tools/read_bridge_patch.py --verify

# 4. （可选）停止 50188 手动直通服务并清理开机自启
python tools/bridge.py stop
python tools/bridge_daemon_ctl.py uninstall-autostart
```

说明：如果期间客户端已经自动升级并覆盖了 `main.js`（文件里已不含补丁标记），`--restore` 会自动识别为「无需还原」或拒绝用旧备份覆盖新版文件，保护你的新版客户端。
