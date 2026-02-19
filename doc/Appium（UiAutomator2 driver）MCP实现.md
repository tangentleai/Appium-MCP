用 **MCP Server（Python FastMCP）**把 Appium 能力包装成一组“工具（tools）”。Agent 只要会调用这些 tools，就能跑**编程→验证→失败证据→修复**闭环。

> 关键依据：
>
> * UiAutomator2 驱动启动 session 需要 `automationName=UiAutomator2`，并建议显式指定 `appPackage/appActivity`；真机通过 ADB 可见。 ([Appium][1])
> * MCP Python SDK 推荐用 `FastMCP` 暴露 tools，并可用 `streamable-http` 方式运行。 ([模型上下文协议][2])
> * Appium Python Client 通过 `pip install Appium-Python-Client` 安装，默认 server URL 使用 `http://127.0.0.1:4723`（Appium 2）。 ([PyPI][3])
> * UiAutomator2 的 `mobile: scrollGesture` / `mobile: clickGesture` 可作为滚动/点击的稳定手段。 ([Appium][4])

---

## 1) Skill 设计：给 Agent 的工具清单

我建议最小可用（MVP）工具如下（你也可删减）：

* `android_start_session(...)`：启动 Appium session
* `android_end_session(session_id)`
* `android_ui_snapshot(session_id, include_screenshot, max_nodes)`：返回 UI 树（结构化 JSON）+ 可选截图（base64）
* `android_tap(session_id, selector, timeout_ms)`：找元素并点击（带 clickGesture 兜底）
* `android_type(session_id, selector, text, clear, timeout_ms)`
* `android_wait_visible(session_id, selector, timeout_ms)`
* `android_get_text(session_id, selector, timeout_ms)`
* `android_scroll(session_id, direction, percent, ...)`：用 `mobile: scrollGesture`
* `android_back(session_id)`
* `android_run_steps(session_id, steps, fail_fast)`：一次性跑步骤并返回结构化结果（**强烈推荐给 Agent 用**，减少 tool call 次数）

---

## 2) 实现代码：MCP Server + Appium（UiAutomator2）

把下面保存为 `android_appium_skill_mcp.py`。

> 依赖：`pip install "mcp[cli]" Appium-Python-Client`（Appium Python Client 也依赖 Selenium）。([PyPI][5])

```python
# android_appium_skill_mcp.py
from __future__ import annotations

import os
import re
import time
from typing import Any, Dict, List, Optional, Literal, Tuple

from mcp.server.fastmcp import FastMCP

from appium import webdriver
from appium.options.android import UiAutomator2Options
from appium.webdriver.common.appiumby import AppiumBy

from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, WebDriverException


mcp = FastMCP("Android Appium Skill", json_response=True)

# ---- In-memory session store (single-process). ----
_SESSIONS: Dict[str, webdriver.Remote] = {}
_LAST_SESSION_ID: Optional[str] = None


def _get_driver(session_id: Optional[str]) -> webdriver.Remote:
    sid = session_id or _LAST_SESSION_ID
    if not sid or sid not in _SESSIONS:
        raise RuntimeError("No active session. Call android_start_session first, or provide session_id.")
    return _SESSIONS[sid]


def _to_by(using: str, value: str) -> Tuple[str, str]:
    u = using.lower().strip()
    if u in ("id", "resource_id"):
        return (AppiumBy.ID, value)
    if u in ("accessibility_id", "accessibility", "a11y"):
        return (AppiumBy.ACCESSIBILITY_ID, value)
    if u in ("xpath",):
        return (AppiumBy.XPATH, value)
    if u in ("android_uiautomator", "uiautomator", "ui_selector"):
        return (AppiumBy.ANDROID_UIAUTOMATOR, value)
    if u in ("class_name", "class"):
        return (AppiumBy.CLASS_NAME, value)
    raise ValueError(f"Unsupported selector strategy: {using}")


def _wait_find(driver: webdriver.Remote, selector: Dict[str, str], timeout_ms: int, visible: bool = True):
    by, value = _to_by(selector["using"], selector["value"])
    wait = WebDriverWait(driver, timeout_ms / 1000.0)
    cond = EC.visibility_of_element_located((by, value)) if visible else EC.presence_of_element_located((by, value))
    return wait.until(cond)


_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def _parse_bounds(bounds: str) -> Optional[Dict[str, int]]:
    m = _BOUNDS_RE.search(bounds or "")
    if not m:
        return None
    x1, y1, x2, y2 = map(int, m.groups())
    return {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "w": x2 - x1, "h": y2 - y1}


def _ui_xml_to_nodes(ui_xml: str, max_nodes: int = 2000) -> List[Dict[str, Any]]:
    """
    Parse UiAutomator2 page_source XML into a flat list of nodes.
    Keeps it lightweight: only common attributes useful for LLM self-healing.
    """
    # We avoid full XML tree building if huge; do a simple regex-based extract for speed.
    # UiAutomator2 uses <node ...> tags with attributes.
    nodes: List[Dict[str, Any]] = []
    if not ui_xml:
        return nodes

    # Very lightweight parse: find '<node ... />' or '<node ...>'
    # Note: This is not a perfect XML parser, but good enough for “actionable nodes”.
    tag_iter = re.finditer(r"<node\b([^>]*)>", ui_xml)
    for i, m in enumerate(tag_iter):
        if i >= max_nodes:
            break
        attrs = m.group(1)

        def get_attr(name: str) -> str:
            mm = re.search(rf'\b{name}="([^"]*)"', attrs)
            return mm.group(1) if mm else ""

        resource_id = get_attr("resource-id")
        text = get_attr("text")
        desc = get_attr("content-desc")
        cls = get_attr("class")
        clickable = get_attr("clickable")
        enabled = get_attr("enabled")
        focusable = get_attr("focusable")
        displayed = get_attr("displayed")
        bounds = get_attr("bounds")

        node = {
            "idx": i,
            "class": cls,
            "resource_id": resource_id,
            "text": text,
            "content_desc": desc,
            "clickable": clickable == "true",
            "enabled": enabled == "true",
            "focusable": focusable == "true",
            "displayed": (displayed == "true") if displayed else None,
            "bounds": _parse_bounds(bounds),
        }

        # Only keep nodes that are potentially useful; still keep some non-clickable labels with text
        if node["clickable"] or node["focusable"] or (text or desc or resource_id):
            nodes.append(node)

    return nodes


@mcp.tool()
def android_start_session(
    app_package: str,
    app_activity: str,
    device_name: str = "Android",
    platform_version: Optional[str] = None,
    udid: Optional[str] = None,
    appium_server_url: str = "http://127.0.0.1:4723",
    no_reset: bool = True,
    new_command_timeout_sec: int = 120,
) -> Dict[str, Any]:
    """
    Start an Appium session using UiAutomator2 driver.
    """
    global _LAST_SESSION_ID

    # Required by UiAutomator2 driver session start: platformName + automationName + deviceName, etc.
    caps: Dict[str, Any] = {
        "platformName": "Android",
        "automationName": "UiAutomator2",
        "deviceName": device_name,
        "appPackage": app_package,
        "appActivity": app_activity,
        "noReset": no_reset,
        "newCommandTimeout": new_command_timeout_sec,
    }
    if platform_version:
        caps["platformVersion"] = platform_version
    if udid:
        caps["udid"] = udid

    options = UiAutomator2Options().load_capabilities(caps)

    driver = webdriver.Remote(appium_server_url, options=options)
    _SESSIONS[driver.session_id] = driver
    _LAST_SESSION_ID = driver.session_id

    info = {
        "session_id": driver.session_id,
        "appium_server_url": appium_server_url,
        "caps": caps,
    }
    # best-effort enrichment
    try:
        info["current_package"] = driver.current_package
        info["current_activity"] = driver.current_activity
        info["window_size"] = driver.get_window_size()
    except Exception:
        pass
    return info


@mcp.tool()
def android_end_session(session_id: Optional[str] = None) -> Dict[str, Any]:
    global _LAST_SESSION_ID
    sid = session_id or _LAST_SESSION_ID
    if not sid or sid not in _SESSIONS:
        return {"ok": True, "message": "No session to end."}
    driver = _SESSIONS.pop(sid)
    try:
        driver.quit()
    finally:
        if _LAST_SESSION_ID == sid:
            _LAST_SESSION_ID = next(iter(_SESSIONS.keys()), None)
    return {"ok": True, "ended_session_id": sid}


@mcp.tool()
def android_ui_snapshot(
    session_id: Optional[str] = None,
    include_screenshot: bool = False,
    max_nodes: int = 1200,
) -> Dict[str, Any]:
    """
    Return a structured snapshot for LLM debugging/self-healing:
    - current package/activity
    - window size
    - ui xml
    - parsed nodes (flat list)
    - optional screenshot base64
    """
    driver = _get_driver(session_id)
    snap: Dict[str, Any] = {"session_id": driver.session_id}

    try:
        snap["current_package"] = driver.current_package
        snap["current_activity"] = driver.current_activity
        snap["orientation"] = getattr(driver, "orientation", None)
        snap["window_size"] = driver.get_window_size()
    except Exception:
        pass

    ui_xml = ""
    try:
        ui_xml = driver.page_source
    except Exception as e:
        snap["page_source_error"] = repr(e)

    snap["ui_xml"] = ui_xml
    try:
        snap["ui_nodes"] = _ui_xml_to_nodes(ui_xml, max_nodes=max_nodes)
    except Exception as e:
        snap["ui_nodes_error"] = repr(e)

    if include_screenshot:
        try:
            snap["screenshot_mime"] = "image/png"
            snap["screenshot_base64"] = driver.get_screenshot_as_base64()
        except Exception as e:
            snap["screenshot_error"] = repr(e)

    return snap


@mcp.tool()
def android_wait_visible(
    selector: Dict[str, str],
    timeout_ms: int = 10000,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    driver = _get_driver(session_id)
    try:
        el = _wait_find(driver, selector, timeout_ms=timeout_ms, visible=True)
        return {"ok": True, "found": True, "element_id": getattr(el, "id", None)}
    except TimeoutException:
        return {"ok": False, "found": False, "error": "Timeout waiting for element to be visible."}


@mcp.tool()
def android_tap(
    selector: Dict[str, str],
    timeout_ms: int = 10000,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Tap element. Fallback to `mobile: clickGesture` if normal click fails.
    """
    driver = _get_driver(session_id)
    try:
        el = _wait_find(driver, selector, timeout_ms=timeout_ms, visible=True)
    except TimeoutException:
        return {"ok": False, "error": "Element not visible within timeout.", "selector": selector}

    try:
        el.click()
        return {"ok": True, "used": "element.click", "element_id": getattr(el, "id", None)}
    except WebDriverException as e:
        # Fallback: clickGesture (more aligned with W3C foundation for uiautomator2)
        try:
            driver.execute_script("mobile: clickGesture", {"elementId": el.id})
            return {"ok": True, "used": "mobile: clickGesture", "element_id": getattr(el, "id", None), "fallback_from": repr(e)}
        except Exception as e2:
            return {"ok": False, "error": "Both click and clickGesture failed.", "click_error": repr(e), "fallback_error": repr(e2)}


@mcp.tool()
def android_type(
    selector: Dict[str, str],
    text: str,
    clear: bool = True,
    timeout_ms: int = 10000,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    driver = _get_driver(session_id)
    try:
        el = _wait_find(driver, selector, timeout_ms=timeout_ms, visible=True)
    except TimeoutException:
        return {"ok": False, "error": "Element not visible within timeout.", "selector": selector}

    try:
        if clear:
            try:
                el.clear()
            except Exception:
                pass
        el.send_keys(text)
        # best-effort hide keyboard
        try:
            driver.hide_keyboard()
        except Exception:
            pass
        return {"ok": True, "element_id": getattr(el, "id", None)}
    except Exception as e:
        return {"ok": False, "error": repr(e)}


@mcp.tool()
def android_get_text(
    selector: Dict[str, str],
    timeout_ms: int = 10000,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    driver = _get_driver(session_id)
    try:
        el = _wait_find(driver, selector, timeout_ms=timeout_ms, visible=True)
        return {"ok": True, "text": el.text}
    except TimeoutException:
        return {"ok": False, "error": "Element not visible within timeout."}
    except Exception as e:
        return {"ok": False, "error": repr(e)}


@mcp.tool()
def android_scroll(
    direction: Literal["up", "down", "left", "right"],
    percent: float = 0.75,
    # optional bounding box; if omitted, use full screen
    left: Optional[int] = None,
    top: Optional[int] = None,
    width: Optional[int] = None,
    height: Optional[int] = None,
    # optional: scroll within element
    element_selector: Optional[Dict[str, str]] = None,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Scroll using `mobile: scrollGesture`.
    Returns canScrollMore (boolean) from driver extension.
    """
    driver = _get_driver(session_id)

    args: Dict[str, Any] = {"direction": direction, "percent": percent}

    if element_selector:
        try:
            el = _wait_find(driver, element_selector, timeout_ms=8000, visible=True)
            args["elementId"] = el.id
        except Exception as e:
            return {"ok": False, "error": "Failed to resolve element_selector for scroll.", "detail": repr(e)}
    else:
        # bounding box required if elementId not provided
        size = driver.get_window_size()
        L = left if left is not None else 0
        T = top if top is not None else 0
        W = width if width is not None else size["width"]
        H = height if height is not None else size["height"]
        args.update({"left": L, "top": T, "width": W, "height": H})

    try:
        can_scroll_more = driver.execute_script("mobile: scrollGesture", args)
        return {"ok": True, "can_scroll_more": bool(can_scroll_more), "args": args}
    except Exception as e:
        return {"ok": False, "error": repr(e), "args": args}


@mcp.tool()
def android_back(session_id: Optional[str] = None) -> Dict[str, Any]:
    driver = _get_driver(session_id)
    try:
        driver.back()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": repr(e)}


@mcp.tool()
def android_run_steps(
    steps: List[Dict[str, Any]],
    fail_fast: bool = True,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Run a small DSL of steps. On failure, returns a snapshot (without screenshot by default).
    Step schema examples:
      {"action":"tap", "selector":{"using":"id","value":"com.xx:id/login"}}
      {"action":"type", "selector":{...}, "text":"hello", "clear":true}
      {"action":"wait_visible", "selector":{...}, "timeout_ms":12000}
      {"action":"assert_text_contains", "selector":{...}, "contains":"成功"}
      {"action":"scroll", "direction":"down", "percent":1.5}
      {"action":"back"}
      {"action":"sleep", "ms":500}
      {"action":"snapshot", "include_screenshot":false}
    """
    driver = _get_driver(session_id)
    results: List[Dict[str, Any]] = []

    def fail(i: int, msg: str, extra: Optional[Dict[str, Any]] = None):
        payload = {
            "ok": False,
            "failed_step_index": i,
            "failed_step": steps[i],
            "error": msg,
            "step_results": results,
            "snapshot": android_ui_snapshot(session_id=driver.session_id, include_screenshot=False, max_nodes=1200),
        }
        if extra:
            payload.update(extra)
        return payload

    for i, step in enumerate(steps):
        action = (step.get("action") or "").lower().strip()
        try:
            if action == "tap":
                r = android_tap(step["selector"], timeout_ms=step.get("timeout_ms", 10000), session_id=driver.session_id)
                results.append({"step_index": i, "action": action, "result": r})
                if not r.get("ok") and fail_fast:
                    return fail(i, "tap_failed", {"tool_result": r})

            elif action == "type":
                r = android_type(
                    step["selector"],
                    text=str(step.get("text", "")),
                    clear=bool(step.get("clear", True)),
                    timeout_ms=step.get("timeout_ms", 10000),
                    session_id=driver.session_id,
                )
                results.append({"step_index": i, "action": action, "result": r})
                if not r.get("ok") and fail_fast:
                    return fail(i, "type_failed", {"tool_result": r})

            elif action == "wait_visible":
                r = android_wait_visible(step["selector"], timeout_ms=step.get("timeout_ms", 10000), session_id=driver.session_id)
                results.append({"step_index": i, "action": action, "result": r})
                if not r.get("ok") and fail_fast:
                    return fail(i, "wait_visible_failed", {"tool_result": r})

            elif action == "get_text":
                r = android_get_text(step["selector"], timeout_ms=step.get("timeout_ms", 10000), session_id=driver.session_id)
                results.append({"step_index": i, "action": action, "result": r})
                if not r.get("ok") and fail_fast:
                    return fail(i, "get_text_failed", {"tool_result": r})

            elif action == "assert_text_contains":
                r = android_get_text(step["selector"], timeout_ms=step.get("timeout_ms", 10000), session_id=driver.session_id)
                contains = str(step.get("contains", ""))
                ok = r.get("ok") and (contains in (r.get("text") or ""))
                results.append({"step_index": i, "action": action, "result": {"ok": ok, "actual": r, "contains": contains}})
                if not ok and fail_fast:
                    return fail(i, "assert_text_contains_failed", {"tool_result": r, "expected_contains": contains})

            elif action == "scroll":
                r = android_scroll(
                    direction=step.get("direction", "down"),
                    percent=float(step.get("percent", 0.75)),
                    left=step.get("left"),
                    top=step.get("top"),
                    width=step.get("width"),
                    height=step.get("height"),
                    element_selector=step.get("element_selector"),
                    session_id=driver.session_id,
                )
                results.append({"step_index": i, "action": action, "result": r})
                if not r.get("ok") and fail_fast:
                    return fail(i, "scroll_failed", {"tool_result": r})

            elif action == "back":
                r = android_back(session_id=driver.session_id)
                results.append({"step_index": i, "action": action, "result": r})
                if not r.get("ok") and fail_fast:
                    return fail(i, "back_failed", {"tool_result": r})

            elif action == "sleep":
                ms = int(step.get("ms", 300))
                time.sleep(ms / 1000.0)
                results.append({"step_index": i, "action": action, "result": {"ok": True, "slept_ms": ms}})

            elif action == "snapshot":
                r = android_ui_snapshot(
                    session_id=driver.session_id,
                    include_screenshot=bool(step.get("include_screenshot", False)),
                    max_nodes=int(step.get("max_nodes", 1200)),
                )
                results.append({"step_index": i, "action": action, "result": {"ok": True, "snapshot": r}})

            else:
                results.append({"step_index": i, "action": action, "result": {"ok": False, "error": "Unknown action"}})
                if fail_fast:
                    return fail(i, "unknown_action")

        except Exception as e:
            results.append({"step_index": i, "action": action, "result": {"ok": False, "exception": repr(e)}})
            if fail_fast:
                return fail(i, "exception", {"exception": repr(e)})

    return {"ok": True, "step_results": results, "final_snapshot": android_ui_snapshot(session_id=driver.session_id, include_screenshot=False, max_nodes=800)}


if __name__ == "__main__":
    # Run MCP server with Streamable HTTP transport (default endpoint: http://localhost:8000/mcp)
    mcp.run(transport="streamable-http")
```

> 这份实现里：
>
> * session 建立按 UiAutomator2 要求设置 `automationName=UiAutomator2`，并显式指定 `appPackage/appActivity`（更稳定）。([Appium][1])
> * `android_tap` 在 `element.click()` 失败时会 fallback 到 `mobile: clickGesture`。([Appium][4])
> * `android_scroll` 用 `mobile: scrollGesture`（比“自己算坐标 swipe”更稳，且有 `canScrollMore` 返回值）。([Appium][4])
> * MCP server 采用 FastMCP + `streamable-http` 启动方式。([模型上下文协议][2])

---

## 3) 运行方式（最短路径）

1. 先确保 Appium 2 + uiautomator2 driver 已能跑（你应该已有）。
2. 安装依赖：

   * `pip install "mcp[cli]" Appium-Python-Client` ([PyPI][5])
3. 启动 skill server：

   * `python android_appium_skill_mcp.py`
     默认会在 `http://localhost:8000/mcp` 提供 MCP 服务（FastMCP 的示例就是这么跑的）。([模型上下文协议][2])

---

## 4) 给 AI coding agent 的 Prompt 模板（直接可用）

你可以把下面当作 **System Prompt / Tool-use Prompt**（根据你的 agent 框架稍微调整）：

```text
你是“Android 验证与自修复 Agent”。你的目标是：对 Android Native 变更进行自动化验证，若失败则收集证据并提出最小修复建议。

你只能通过以下工具与设备交互：
- android_start_session
- android_end_session
- android_run_steps
- android_ui_snapshot
- android_tap / android_type / android_wait_visible / android_get_text / android_scroll / android_back

规则：
1) 每轮验证必须先调用 android_start_session，结束必须调用 android_end_session（即使失败）。
2) 优先使用 android_run_steps 执行测试（减少工具调用次数）。
3) 任一步失败：立刻调用 android_ui_snapshot(include_screenshot=true)，并把 snapshot 中的：
   - current_package/current_activity
   - ui_nodes（重点关注 clickable=true 的节点）
   - screenshot_base64
   作为失败证据写入你的修复建议。
4) 定位策略优先级：resource-id(id) > accessibility_id > android_uiautomator > xpath（xpath 最不稳定，除非别无选择）。
5) 如果“元素找不到”：不要盲目重试。先 snapshot，基于 ui_nodes 做自愈定位（例如同屏相似 text/resource_id）。
6) 输出必须包含：
   - 测试步骤（steps）
   - 失败点（如有）
   - 失败证据摘要
   - 修复建议（尽量最小改动）
```

---

## 5) 示例：Agent 一次验证的 steps（可以直接喂给 android_run_steps）

```json
[
  {"action":"wait_visible","selector":{"using":"id","value":"com.example:id/username"},"timeout_ms":15000},
  {"action":"type","selector":{"using":"id","value":"com.example:id/username"},"text":"test","clear":true},
  {"action":"type","selector":{"using":"id","value":"com.example:id/password"},"text":"123456","clear":true},
  {"action":"tap","selector":{"using":"id","value":"com.example:id/login"}},
  {"action":"wait_visible","selector":{"using":"id","value":"com.example:id/home_title"},"timeout_ms":15000},
  {"action":"assert_text_contains","selector":{"using":"id","value":"com.example:id/home_title"},"contains":"首页"}
]
```

---

## 6) 你可以在这套 Skill 上再加的“闭环增强点”（很值）

如果你要让 AI 真正做到“修复定位/修复断言”的闭环，建议再加 2 个工具：

* `android_find_best_match(query_text)`：在 `ui_nodes` 里按 text/resource_id/content_desc 做相似度匹配，返回推荐 selector
* `android_collect_logs()`：抓 logcat（注意隐私/脱敏）

（我这条先不展开写，避免你现在的 skill 过重；你确定要我再把这两块代码也补上，我可以直接按你们现有日志规范输出 JSON。）

---

如果你把**你们 App 的典型登录流/首页流的 selector 命名习惯**（resource-id 规律）说一下，我还能帮你把 `android_run_steps` 的 DSL 扩展成更“测试平台化”的格式（比如 `assert_visible` / `assert_not_visible` / `assert_activity` / `retry_policy`），更适合大规模闭环跑在 CI/云真机上。

[1]: https://appium.github.io/appium.io/docs/en/drivers/android-uiautomator2/ "UIAutomator2 (Android) - Appium"
[2]: https://modelcontextprotocol.github.io/python-sdk/ "MCP Server"
[3]: https://pypi.org/project/Appium-Python-Client/ "Appium-Python-Client · PyPI"
[4]: https://appium.github.io/appium.io/docs/en/writing-running-appium/android/android-mobile-gestures/ "Automating Mobile Gestures With UiAutomator2 Backend - Appium"
[5]: https://pypi.org/project/mcp/ "mcp · PyPI"
