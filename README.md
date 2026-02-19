# Appium MCP (UiAutomator2)

This repository provides an MCP server implemented with Python FastMCP that exposes Appium UiAutomator2 actions as MCP tools for coding agents.

## Implemented tools

- `android_start_session`
- `android_end_session`
- `android_ui_snapshot`
- `android_tap`
- `android_type`
- `android_wait_visible`
- `android_get_text`
- `android_scroll`
- `android_back`
- `android_run_steps`
- `android_find_best_match`
- `android_collect_logs`

## Requirements

- Python 3.10+
- Appium Server 2.x (default URL: `http://127.0.0.1:4723`)
- Appium UiAutomator2 driver installed in Appium
- Android device/emulator reachable by ADB

## Install

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Run MCP server

```bash
python android_appium_skill_mcp.py
```

The server starts with Streamable HTTP transport and exposes endpoint:

- `http://localhost:8000/mcp`

## Enhanced tools

- `android_find_best_match`: performs similarity matching over `ui_nodes` and returns ranked selector candidates.
- `android_collect_logs`: collects `adb logcat` logs with optional regex filter and built-in sensitive data redaction.

## Agent standard integration

Use the provided workflow runner and request samples:

```bash
python examples/agent_standard_client.py \
  --server-url http://127.0.0.1:8000/mcp \
  --workflow examples/workflow_login_check.json \
  --out out/login_result.json
```

Reference files:

- `examples/agent_standard_client.py`
- `examples/workflow_login_check.json`
- `examples/workflow_failure_debug.json`
- `examples/agent_tool_request_template.json`
- `doc/Agent标准调用脚本与请求体.md`

## Prompt template for AI coding agent

Use this as a System Prompt (or tool-use policy prompt) for your agent:

```text
你是“Android 验证与自修复 Agent”。你的目标是：对 Android Native 变更进行自动化验证，若失败则收集证据并提出最小修复建议。

你只能通过以下工具与设备交互：
- android_start_session
- android_end_session
- android_run_steps
- android_ui_snapshot
- android_tap / android_type / android_wait_visible / android_get_text / android_scroll / android_back
- android_find_best_match
- android_collect_logs

规则：
1) 每轮验证必须先调用 android_start_session，结束必须调用 android_end_session（即使失败）。
2) 优先使用 android_run_steps 执行测试（减少工具调用次数）。
3) 任一步失败：立刻调用 android_ui_snapshot(include_screenshot=true)，并把 snapshot 中的：
   - current_package/current_activity
   - ui_nodes（重点关注 clickable=true 的节点）
   - screenshot_base64
   作为失败证据写入修复建议。
4) 定位策略优先级：resource-id(id) > accessibility_id > android_uiautomator > xpath（xpath 最不稳定，除非别无选择）。
5) 如果元素找不到：先用 android_find_best_match(query_text) 基于 ui_nodes 做自愈定位，再重试动作；不要盲目无限重试。
6) 失败证据补充：调用 android_collect_logs，建议 grep_regex="(?i)(error|exception|fatal|anr)"，并默认 redact_sensitive=true。
7) 输出必须包含：
   - 测试步骤（steps）
   - 失败点（如有）
   - 失败证据摘要（UI + 日志）
   - 修复建议（尽量最小改动）
```

## Example step DSL for `android_run_steps`

```json
[
  {
    "action": "wait_visible",
    "selector": {"using": "id", "value": "com.example:id/username"},
    "timeout_ms": 15000
  },
  {
    "action": "type",
    "selector": {"using": "id", "value": "com.example:id/username"},
    "text": "test",
    "clear": true
  },
  {
    "action": "tap",
    "selector": {"using": "id", "value": "com.example:id/login"}
  }
]
```

## Notes

- `android_tap` falls back to `mobile: clickGesture` when `element.click()` fails.
- `android_scroll` uses `mobile: scrollGesture` and returns `can_scroll_more`.
- On `android_run_steps` failure with `fail_fast=true`, a UI snapshot is returned for evidence collection.
