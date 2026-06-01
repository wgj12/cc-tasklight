<p align="center">
  <img src="icon.png" width="200" />
</p>

<h1 align="center">cc-tasklight</h1>

<p align="center">
  macOS 悬浮交通灯 — 统一展示和响应 AI 编码工具的确认弹窗
</p>

---

在使用 AI 编码工具时，确认弹窗经常被埋在 IDE 或终端里，容易错过。TaskLight 在屏幕上显示一个常驻悬浮交通灯，实时反映所有 AI 工具的待确认状态，并支持直接点击操作。

## 支持的工具

| 工具 | 检测方式 | 双向操作 |
|------|----------|----------|
| **Claude Code** (CLI) | PermissionRequest Hook | 点击灯 ↔ CLI 选择 |
| **Aone Copilot** (IDEA/PyCharm) | macOS Accessibility + CDP | 点击灯 ↔ IDE 弹窗 |
| **QoderWork** | audit.jsonl 事件流 + MCP | 点击灯 ↔ MCP 响应 |
| **悟空** (DingTalk Real) | macOS Accessibility | 点击灯 ↔ 应用按钮 |

## 状态含义

- **绿色** — 空闲 / AI 正在工作 / 无需操作
- **黄色** — 有待确认的操作（点击可展开详情并操作）
- **红色** — 危险操作待确认（如 `rm -rf`、删除文件等）

## 功能特点

- **双向同步**：在 TaskLight 上点击 Allow/Deny，对应工具立即收到响应；在 CLI/IDE 中操作，TaskLight 立即更新状态
- **多工具聚合**：同时监控多个 AI 工具的确认状态，一个灯看全局
- **Fail-open 设计**：TaskLight 未运行时，所有工具回退到原生确认流程，不影响正常使用
- **悬浮置顶**：始终可见，可拖拽定位，右键退出

## 安装 & 使用

### 依赖

- macOS（使用了 Accessibility API 和 tkinter）
- Python 3.9+
- tkinter（macOS 自带）

### 启动

```bash
python3 tasklight.py
```

首次启动时，如果 Claude Code 的 hook 尚未配置，会打印安装指引。将以下内容合并到 `~/.claude/settings.json` 的 `hooks` 字段中：

```json
{
  "hooks": {
    "PermissionRequest": [{
      "hooks": [{
        "type": "command",
        "command": "/usr/bin/env python3 /path/to/tasklight_hook.py",
        "timeout": 180
      }]
    }]
  }
}
```

> 将 `/path/to/tasklight_hook.py` 替换为实际路径。

### 后台运行

```bash
nohup python3 tasklight.py > /tmp/tasklight.log 2>&1 &
```

## 工作原理

### Claude Code

1. Claude Code 调用工具时触发 `PermissionRequest` hook
2. `tasklight_hook.py` 将请求通过 Unix socket 发送给 TaskLight
3. TaskLight 显示黄色/红色卡片，等待用户操作
4. **用户在 TaskLight 点击** → hook 响应 Claude Code → 卡片消失
5. **用户在 CLI 选择** → hook 检测到 transcript 文件变化 → 自动退出 → 卡片消失

### IDEA / PyCharm

通过 macOS Accessibility API 轮询 Aone Copilot 的 Swing 确认弹窗（`命令安全确认`、`工具执行确认`），以及通过 Chrome DevTools Protocol 监听 JCEF WebView 中的确认按钮。点击 TaskLight 时通过 AX 坐标点击或 CDP 执行 JavaScript 来响应。

### QoderWork

通过 tail `~/.qoderwork/audit/audit.jsonl` 实时监听事件流，检测 `AskUserQuestion` 等 PreToolUse 事件并展示为卡片。用户点击时，通过 MCP socket 调用 QoderWork 的工具接口完成响应。会话与 chat_id 的映射通过 QoderWork 本地 SQLite 数据库查询。

### 悟空 (DingTalk Real)

通过 macOS Accessibility API 检测 Electron WebView 中的确认按钮（`确认并继续`、`允许执行`等），利用 AXPress action 直接点击。

## 项目结构

```
tasklight.py          # 主程序：状态机、UI、各工具的监控循环
tasklight_hook.py     # Claude Code PermissionRequest hook 桥接脚本
idea_ax_probe.py      # IDEA Accessibility 调试探针（开发工具）
icon.png              # 项目图标
```

## License

MIT
