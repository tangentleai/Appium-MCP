# Agent 标准调用脚本与请求体

本文件提供一套可直接对接现有 AI coding agent 的标准做法：

- 用 MCP Streamable HTTP 客户端脚本执行工具链
- 用 workflow JSON 描述工具调用序列
- 在失败时自动补充快照、匹配建议、日志证据

## 1. 目录与文件

- 标准调用脚本：`examples/agent_standard_client.py`
- 登录验证样例：`examples/workflow_login_check.json`
- 失败排查样例：`examples/workflow_failure_debug.json`
- 通用请求体模板：`examples/agent_tool_request_template.json`

## 2. 脚本运行

先启动 MCP Server：

```bash
python android_appium_skill_mcp.py
```

再运行 workflow：

```bash
python examples/agent_standard_client.py \
  --server-url http://127.0.0.1:8000/mcp \
  --workflow examples/workflow_login_check.json \
  --out out/login_result.json
```

调试失败证据采集流程：

```bash
python examples/agent_standard_client.py \
  --server-url http://127.0.0.1:8000/mcp \
  --workflow examples/workflow_failure_debug.json \
  --out out/debug_result.json
```

## 3. Workflow 结构说明

脚本读取如下结构：

```json
{
  "auto_end_session": true,
  "calls": [
    {
      "tool": "android_start_session",
      "arguments": {
        "app_package": "com.example",
        "app_activity": ".MainActivity"
      }
    },
    {
      "tool": "android_run_steps",
      "arguments": {
        "steps": [],
        "fail_fast": true
      }
    }
  ]
}
```

字段约定：

- `auto_end_session=true` 时，若流程里调用了 `android_start_session` 但未显式调用 `android_end_session`，脚本会自动补一个结束调用。
- 每个 `calls[i]` 都是一次 MCP `call_tool`。
- 脚本会自动把上一步拿到的 `session_id` 注入到后续调用（若后续参数中未手动传 `session_id`）。

## 4. 给 Agent 的标准执行策略

建议你的 Agent 框架按以下策略编排：

1. `android_start_session`
2. `android_run_steps`
3. 失败则执行：
   - `android_ui_snapshot(include_screenshot=true)`
   - `android_find_best_match(query_text=失败控件语义)`
   - `android_collect_logs(grep_regex="(?i)(error|exception|fatal)")`
4. 输出失败证据摘要与最小修复建议
5. `android_end_session`（无论成功失败）

## 5. 请求体模板用途

`examples/agent_tool_request_template.json` 适用于：

- 你现有 Agent Orchestrator 需要一份“动作意图 + 工具参数 + 条件调用”模板
- 作为 Prompt 中的标准 tool-call policy
- 作为 CI 中自动回归任务的输入蓝本
