from __future__ import annotations

import re
import subprocess
import time
from difflib import SequenceMatcher
from typing import Any, Dict, List, Literal, Optional, Tuple

from appium.options.android.uiautomator2.base import UiAutomator2Options
from appium.webdriver.common.appiumby import AppiumBy
from appium.webdriver.webdriver import WebDriver as AppiumDriver
from mcp.server.fastmcp import FastMCP
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait


mcp = FastMCP("Android Appium Skill", json_response=True)

# In-memory session store (single process).
_SESSIONS: Dict[str, AppiumDriver] = {}
_last_session_id: Optional[str] = None


def _get_driver(session_id: Optional[str]) -> AppiumDriver:
    sid = session_id or _last_session_id
    if not sid or sid not in _SESSIONS:
        raise RuntimeError(
            "No active session. Call android_start_session first, or provide session_id."
        )
    return _SESSIONS[sid]


def _to_by(using: str, value: str) -> Tuple[str, str]:
    strategy = using.lower().strip()
    if strategy in ("id", "resource_id"):
        return (AppiumBy.ID, value)
    if strategy in ("accessibility_id", "accessibility", "a11y"):
        return (AppiumBy.ACCESSIBILITY_ID, value)
    if strategy == "xpath":
        return (AppiumBy.XPATH, value)
    if strategy in ("android_uiautomator", "uiautomator", "ui_selector"):
        return (AppiumBy.ANDROID_UIAUTOMATOR, value)
    if strategy in ("class_name", "class"):
        return (AppiumBy.CLASS_NAME, value)
    raise ValueError(f"Unsupported selector strategy: {using}")


def _normalize_selector(selector: Dict[str, str]) -> Dict[str, str]:
    using = (selector.get("using") or "").strip()
    value = (selector.get("value") or "").strip()
    if not using or not value:
        raise ValueError("selector must include non-empty 'using' and 'value'.")
    return {"using": using, "value": value}


def _wait_find(
    driver: AppiumDriver,
    selector: Dict[str, str],
    timeout_ms: int,
    visible: bool = True,
):
    normalized = _normalize_selector(selector)
    by, value = _to_by(normalized["using"], normalized["value"])
    wait = WebDriverWait(driver, timeout_ms / 1000.0)
    condition = (
        EC.visibility_of_element_located((by, value))
        if visible
        else EC.presence_of_element_located((by, value))
    )
    return wait.until(condition)


_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def _parse_bounds(bounds: str) -> Optional[Dict[str, int]]:
    match = _BOUNDS_RE.search(bounds or "")
    if not match:
        return None
    x1, y1, x2, y2 = map(int, match.groups())
    return {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "w": x2 - x1, "h": y2 - y1}


def _ui_xml_to_nodes(ui_xml: str, max_nodes: int = 2000) -> List[Dict[str, Any]]:
    nodes: List[Dict[str, Any]] = []
    if not ui_xml:
        return nodes

    safe_max_nodes = max(1, min(max_nodes, 5000))
    tag_iter = re.finditer(r"<node\b([^>]*)>", ui_xml)
    for index, match in enumerate(tag_iter):
        if index >= safe_max_nodes:
            break

        attrs = match.group(1)

        def get_attr(name: str) -> str:
            attr_match = re.search(rf'\b{name}="([^"]*)"', attrs)
            return attr_match.group(1) if attr_match else ""

        resource_id = get_attr("resource-id")
        text = get_attr("text")
        content_desc = get_attr("content-desc")
        class_name = get_attr("class")
        clickable = get_attr("clickable")
        enabled = get_attr("enabled")
        focusable = get_attr("focusable")
        displayed = get_attr("displayed")
        bounds = get_attr("bounds")

        node = {
            "idx": index,
            "class": class_name,
            "resource_id": resource_id,
            "text": text,
            "content_desc": content_desc,
            "clickable": clickable == "true",
            "enabled": enabled == "true",
            "focusable": focusable == "true",
            "displayed": (displayed == "true") if displayed else None,
            "bounds": _parse_bounds(bounds),
        }

        if (
            node["clickable"]
            or node["focusable"]
            or (text or content_desc or resource_id)
        ):
            nodes.append(node)

    return nodes


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _match_score(query: str, candidate: str) -> float:
    q = _norm_text(query)
    c = _norm_text(candidate)
    if not q or not c:
        return 0.0
    if q == c:
        return 1.0
    if q in c or c in q:
        return 0.9
    return SequenceMatcher(None, q, c).ratio()


def _escape_uiautomator_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _build_selector_candidates(node: Dict[str, Any]) -> List[Dict[str, str]]:
    selectors: List[Dict[str, str]] = []
    resource_id = str(node.get("resource_id") or "").strip()
    content_desc = str(node.get("content_desc") or "").strip()
    text = str(node.get("text") or "").strip()
    class_name = str(node.get("class") or "").strip()

    if resource_id:
        selectors.append({"using": "id", "value": resource_id})
    if content_desc:
        selectors.append({"using": "accessibility_id", "value": content_desc})
    if text:
        escaped = _escape_uiautomator_value(text)
        selectors.append(
            {
                "using": "android_uiautomator",
                "value": f'new UiSelector().text("{escaped}")',
            }
        )
    if class_name and text:
        escaped_text = _escape_uiautomator_value(text)
        escaped_class = _escape_uiautomator_value(class_name)
        selectors.append(
            {
                "using": "android_uiautomator",
                "value": f'new UiSelector().className("{escaped_class}").text("{escaped_text}")',
            }
        )
    if class_name and text:
        selectors.append(
            {
                "using": "xpath",
                "value": f'//{class_name}[@text="{text}"]',
            }
        )
    return selectors


def _infer_adb_serial(driver: AppiumDriver) -> Optional[str]:
    try:
        caps = getattr(driver, "capabilities", {}) or {}
        for key in ("udid", "appium:udid", "deviceUDID", "appium:deviceUDID"):
            value = caps.get(key)
            if value:
                return str(value)
    except Exception:
        return None
    return None


def _redact_sensitive(text: str) -> Tuple[str, Dict[str, int]]:
    redaction_counts: Dict[str, int] = {}
    redacted = text
    patterns: List[Tuple[str, str]] = [
        ("bearer", r"(?i)\bBearer\s+[A-Za-z0-9\-_.=]+"),
        (
            "auth_header",
            r"(?i)(Authorization\s*[:=]\s*)(?:Basic|Bearer)?\s*[A-Za-z0-9\-_.=:/+]+",
        ),
        (
            "password",
            r"(?i)(password|passwd|pwd)\s*[:=]\s*[^\s,;\]\[\}\{]+",
        ),
        (
            "token",
            r"(?i)(access_token|refresh_token|id_token|token)\s*[:=]\s*[^\s,;\]\[\}\{]+",
        ),
        ("email", r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
        ("cn_mobile", r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    ]

    for name, pattern in patterns:
        redacted, count = re.subn(pattern, f"<redacted:{name}>", redacted)
        if count > 0:
            redaction_counts[name] = redaction_counts.get(name, 0) + count

    return redacted, redaction_counts


def _run_adb_command(args: List[str], timeout_sec: int = 20) -> Dict[str, Any]:
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "command": args,
        }
    except Exception as exc:
        return {
            "ok": False,
            "returncode": -1,
            "stdout": "",
            "stderr": repr(exc),
            "command": args,
        }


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
    """Start an Appium session using UiAutomator2 driver."""
    global _last_session_id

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
    driver = AppiumDriver(appium_server_url, options=options)
    sid = driver.session_id
    if not sid:
        try:
            driver.quit()
        finally:
            raise RuntimeError("Appium session started but no session_id was returned.")
    _SESSIONS[sid] = driver
    _last_session_id = sid

    info: Dict[str, Any] = {
        "session_id": sid,
        "appium_server_url": appium_server_url,
        "caps": caps,
    }
    try:
        info["current_package"] = driver.current_package
        info["current_activity"] = driver.current_activity
        info["window_size"] = driver.get_window_size()
    except Exception:
        pass
    return info


@mcp.tool()
def android_end_session(session_id: Optional[str] = None) -> Dict[str, Any]:
    global _last_session_id
    sid = session_id or _last_session_id
    if not sid or sid not in _SESSIONS:
        return {"ok": True, "message": "No session to end."}
    driver = _SESSIONS.pop(sid)
    try:
        driver.quit()
    finally:
        if _last_session_id == sid:
            _last_session_id = next(iter(_SESSIONS.keys()), None)
    return {"ok": True, "ended_session_id": sid}


@mcp.tool()
def android_ui_snapshot(
    session_id: Optional[str] = None,
    include_screenshot: bool = False,
    max_nodes: int = 1200,
) -> Dict[str, Any]:
    """Return package/activity/window size/page source/nodes and optional screenshot."""
    driver = _get_driver(session_id)
    snapshot: Dict[str, Any] = {"session_id": driver.session_id}

    try:
        snapshot["current_package"] = driver.current_package
        snapshot["current_activity"] = driver.current_activity
        snapshot["orientation"] = getattr(driver, "orientation", None)
        snapshot["window_size"] = driver.get_window_size()
    except Exception:
        pass

    ui_xml = ""
    try:
        ui_xml = driver.page_source
    except Exception as exc:
        snapshot["page_source_error"] = repr(exc)

    snapshot["ui_xml"] = ui_xml
    try:
        snapshot["ui_nodes"] = _ui_xml_to_nodes(ui_xml, max_nodes=max_nodes)
    except Exception as exc:
        snapshot["ui_nodes_error"] = repr(exc)

    if include_screenshot:
        try:
            snapshot["screenshot_mime"] = "image/png"
            snapshot["screenshot_base64"] = driver.get_screenshot_as_base64()
        except Exception as exc:
            snapshot["screenshot_error"] = repr(exc)

    return snapshot


@mcp.tool()
def android_wait_visible(
    selector: Dict[str, str],
    timeout_ms: int = 10000,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    driver = _get_driver(session_id)
    try:
        element = _wait_find(driver, selector, timeout_ms=timeout_ms, visible=True)
        return {"ok": True, "found": True, "element_id": getattr(element, "id", None)}
    except TimeoutException:
        return {
            "ok": False,
            "found": False,
            "error": "Timeout waiting for element to be visible.",
        }
    except Exception as exc:
        return {"ok": False, "found": False, "error": repr(exc)}


@mcp.tool()
def android_tap(
    selector: Dict[str, str],
    timeout_ms: int = 10000,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Tap element; fallback to mobile clickGesture when regular click fails."""
    driver = _get_driver(session_id)
    try:
        element = _wait_find(driver, selector, timeout_ms=timeout_ms, visible=True)
    except TimeoutException:
        return {
            "ok": False,
            "error": "Element not visible within timeout.",
            "selector": selector,
        }
    except Exception as exc:
        return {"ok": False, "error": repr(exc), "selector": selector}

    try:
        element.click()
        return {
            "ok": True,
            "used": "element.click",
            "element_id": getattr(element, "id", None),
        }
    except WebDriverException as click_error:
        try:
            driver.execute_script("mobile: clickGesture", {"elementId": element.id})
            return {
                "ok": True,
                "used": "mobile: clickGesture",
                "element_id": getattr(element, "id", None),
                "fallback_from": repr(click_error),
            }
        except Exception as fallback_error:
            return {
                "ok": False,
                "error": "Both click and clickGesture failed.",
                "click_error": repr(click_error),
                "fallback_error": repr(fallback_error),
            }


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
        element = _wait_find(driver, selector, timeout_ms=timeout_ms, visible=True)
    except TimeoutException:
        return {
            "ok": False,
            "error": "Element not visible within timeout.",
            "selector": selector,
        }
    except Exception as exc:
        return {"ok": False, "error": repr(exc), "selector": selector}

    try:
        if clear:
            try:
                element.clear()
            except Exception:
                pass
        element.send_keys(text)
        try:
            driver.hide_keyboard()
        except Exception:
            pass
        return {"ok": True, "element_id": getattr(element, "id", None)}
    except Exception as exc:
        return {"ok": False, "error": repr(exc)}


@mcp.tool()
def android_get_text(
    selector: Dict[str, str],
    timeout_ms: int = 10000,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    driver = _get_driver(session_id)
    try:
        element = _wait_find(driver, selector, timeout_ms=timeout_ms, visible=True)
        return {"ok": True, "text": element.text}
    except TimeoutException:
        return {"ok": False, "error": "Element not visible within timeout."}
    except Exception as exc:
        return {"ok": False, "error": repr(exc)}


@mcp.tool()
def android_scroll(
    direction: Literal["up", "down", "left", "right"],
    percent: float = 0.75,
    left: Optional[int] = None,
    top: Optional[int] = None,
    width: Optional[int] = None,
    height: Optional[int] = None,
    element_selector: Optional[Dict[str, str]] = None,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Scroll by mobile: scrollGesture and return can_scroll_more."""
    driver = _get_driver(session_id)
    args: Dict[str, Any] = {
        "direction": direction,
        "percent": percent,
    }

    if element_selector:
        try:
            element = _wait_find(
                driver, element_selector, timeout_ms=8000, visible=True
            )
            args["elementId"] = element.id
        except Exception as exc:
            return {
                "ok": False,
                "error": "Failed to resolve element_selector for scroll.",
                "detail": repr(exc),
            }
    else:
        size = driver.get_window_size()
        box_left = left if left is not None else 0
        box_top = top if top is not None else 0
        box_width = width if width is not None else size["width"]
        box_height = height if height is not None else size["height"]
        args.update(
            {
                "left": box_left,
                "top": box_top,
                "width": box_width,
                "height": box_height,
            }
        )

    try:
        can_scroll_more = driver.execute_script("mobile: scrollGesture", args)
        return {"ok": True, "can_scroll_more": bool(can_scroll_more), "args": args}
    except Exception as exc:
        return {"ok": False, "error": repr(exc), "args": args}


@mcp.tool()
def android_back(session_id: Optional[str] = None) -> Dict[str, Any]:
    driver = _get_driver(session_id)
    try:
        driver.back()
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "error": repr(exc)}


@mcp.tool()
def android_find_best_match(
    query_text: str,
    session_id: Optional[str] = None,
    max_nodes: int = 1200,
    top_k: int = 5,
    only_actionable: bool = True,
    min_score: float = 0.45,
) -> Dict[str, Any]:
    """Find best matching UI nodes by text/resource_id/content_desc and suggest selectors."""
    driver = _get_driver(session_id)
    snapshot = android_ui_snapshot(
        session_id=driver.session_id,
        include_screenshot=False,
        max_nodes=max_nodes,
    )
    nodes = snapshot.get("ui_nodes") or []
    if not isinstance(nodes, list):
        return {
            "ok": False,
            "error": "ui_nodes_unavailable",
            "query_text": query_text,
        }

    candidates: List[Dict[str, Any]] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        if only_actionable and not (
            bool(node.get("clickable"))
            or bool(node.get("focusable"))
            or bool(node.get("enabled"))
        ):
            continue

        rid = str(node.get("resource_id") or "")
        text = str(node.get("text") or "")
        desc = str(node.get("content_desc") or "")
        cls = str(node.get("class") or "")

        score_rid = _match_score(query_text, rid)
        score_text = _match_score(query_text, text)
        score_desc = _match_score(query_text, desc)
        score_cls = _match_score(query_text, cls)

        weighted_score = max(
            score_rid * 1.0,
            score_desc * 0.92,
            score_text * 0.88,
            score_cls * 0.35,
        )
        if bool(node.get("clickable")):
            weighted_score += 0.03
        if bool(node.get("enabled")):
            weighted_score += 0.02
        weighted_score = min(weighted_score, 1.0)

        if weighted_score < min_score:
            continue

        score_map = {
            "resource_id": score_rid,
            "content_desc": score_desc,
            "text": score_text,
            "class": score_cls,
        }
        dominant_field = max(score_map.items(), key=lambda item: item[1])[0]

        candidates.append(
            {
                "score": round(weighted_score, 4),
                "dominant_field": dominant_field,
                "node": {
                    "idx": node.get("idx"),
                    "class": cls,
                    "resource_id": rid,
                    "text": text,
                    "content_desc": desc,
                    "clickable": bool(node.get("clickable")),
                    "enabled": bool(node.get("enabled")),
                    "focusable": bool(node.get("focusable")),
                    "bounds": node.get("bounds"),
                },
                "selector_candidates": _build_selector_candidates(node),
            }
        )

    candidates.sort(key=lambda item: item["score"], reverse=True)
    best_matches = candidates[: max(1, min(top_k, 20))]

    return {
        "ok": True,
        "query_text": query_text,
        "session_id": driver.session_id,
        "current_package": snapshot.get("current_package"),
        "current_activity": snapshot.get("current_activity"),
        "total_nodes": len(nodes),
        "matched_count": len(candidates),
        "best_matches": best_matches,
        "recommended_selector": (
            (best_matches[0].get("selector_candidates") or [None])[0]
            if best_matches
            else None
        ),
    }


@mcp.tool()
def android_collect_logs(
    session_id: Optional[str] = None,
    lines: int = 300,
    adb_path: str = "adb",
    since_seconds: Optional[int] = None,
    grep_regex: Optional[str] = None,
    clear_before: bool = False,
    clear_after: bool = False,
    redact_sensitive: bool = True,
) -> Dict[str, Any]:
    """Collect logcat logs for current device with optional filtering and redaction."""
    driver = _get_driver(session_id)
    serial = _infer_adb_serial(driver)
    adb_prefix = [adb_path]
    if serial:
        adb_prefix.extend(["-s", serial])

    if clear_before:
        clear_result = _run_adb_command(adb_prefix + ["logcat", "-c"])
        if not clear_result.get("ok"):
            return {
                "ok": False,
                "error": "failed_to_clear_logcat_before_collect",
                "detail": clear_result,
            }

    base_cmd = adb_prefix + ["logcat", "-d", "-v", "threadtime"]
    command = list(base_cmd)
    if since_seconds is not None and since_seconds > 0:
        command.extend(["-T", f"{since_seconds}s"])

    result = _run_adb_command(command)
    fallback_used = False
    if not result.get("ok") and since_seconds is not None and since_seconds > 0:
        fallback_used = True
        result = _run_adb_command(base_cmd)

    if not result.get("ok"):
        return {
            "ok": False,
            "error": "adb_logcat_failed",
            "detail": result,
        }

    all_lines = [
        line for line in (result.get("stdout") or "").splitlines() if line.strip()
    ]
    filtered_lines = all_lines

    if grep_regex:
        try:
            pattern = re.compile(grep_regex)
            filtered_lines = [line for line in filtered_lines if pattern.search(line)]
        except re.error as exc:
            return {
                "ok": False,
                "error": "invalid_grep_regex",
                "detail": repr(exc),
            }

    safe_lines = max(1, min(int(lines), 5000))
    selected = filtered_lines[-safe_lines:]

    redaction_counts: Dict[str, int] = {}
    if redact_sensitive:
        redacted_lines: List[str] = []
        for line in selected:
            redacted_line, counts = _redact_sensitive(line)
            redacted_lines.append(redacted_line)
            for key, value in counts.items():
                redaction_counts[key] = redaction_counts.get(key, 0) + value
        selected = redacted_lines

    if clear_after:
        _run_adb_command(adb_prefix + ["logcat", "-c"])

    return {
        "ok": True,
        "session_id": driver.session_id,
        "serial": serial,
        "adb_command": command,
        "fallback_without_since": fallback_used,
        "stats": {
            "all_line_count": len(all_lines),
            "filtered_line_count": len(filtered_lines),
            "returned_line_count": len(selected),
            "redactions": redaction_counts,
        },
        "lines": selected,
    }


@mcp.tool()
def android_run_steps(
    steps: List[Dict[str, Any]],
    fail_fast: bool = True,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute an action DSL and return structured results and failure evidence."""
    driver = _get_driver(session_id)
    results: List[Dict[str, Any]] = []

    def fail(
        index: int, message: str, extra: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "ok": False,
            "failed_step_index": index,
            "failed_step": steps[index],
            "error": message,
            "step_results": results,
            "snapshot": android_ui_snapshot(
                session_id=driver.session_id,
                include_screenshot=False,
                max_nodes=1200,
            ),
        }
        if extra:
            payload.update(extra)
        return payload

    for index, step in enumerate(steps):
        action = (step.get("action") or "").lower().strip()
        try:
            if action == "tap":
                result = android_tap(
                    step["selector"],
                    timeout_ms=step.get("timeout_ms", 10000),
                    session_id=driver.session_id,
                )
                results.append(
                    {"step_index": index, "action": action, "result": result}
                )
                if not result.get("ok") and fail_fast:
                    return fail(index, "tap_failed", {"tool_result": result})

            elif action == "type":
                result = android_type(
                    step["selector"],
                    text=str(step.get("text", "")),
                    clear=bool(step.get("clear", True)),
                    timeout_ms=step.get("timeout_ms", 10000),
                    session_id=driver.session_id,
                )
                results.append(
                    {"step_index": index, "action": action, "result": result}
                )
                if not result.get("ok") and fail_fast:
                    return fail(index, "type_failed", {"tool_result": result})

            elif action == "wait_visible":
                result = android_wait_visible(
                    step["selector"],
                    timeout_ms=step.get("timeout_ms", 10000),
                    session_id=driver.session_id,
                )
                results.append(
                    {"step_index": index, "action": action, "result": result}
                )
                if not result.get("ok") and fail_fast:
                    return fail(index, "wait_visible_failed", {"tool_result": result})

            elif action == "get_text":
                result = android_get_text(
                    step["selector"],
                    timeout_ms=step.get("timeout_ms", 10000),
                    session_id=driver.session_id,
                )
                results.append(
                    {"step_index": index, "action": action, "result": result}
                )
                if not result.get("ok") and fail_fast:
                    return fail(index, "get_text_failed", {"tool_result": result})

            elif action == "assert_text_contains":
                text_result = android_get_text(
                    step["selector"],
                    timeout_ms=step.get("timeout_ms", 10000),
                    session_id=driver.session_id,
                )
                expected = str(step.get("contains", ""))
                ok = text_result.get("ok") and expected in (
                    text_result.get("text") or ""
                )
                result = {"ok": ok, "actual": text_result, "contains": expected}
                results.append(
                    {"step_index": index, "action": action, "result": result}
                )
                if not ok and fail_fast:
                    return fail(
                        index,
                        "assert_text_contains_failed",
                        {"tool_result": text_result, "expected_contains": expected},
                    )

            elif action == "scroll":
                result = android_scroll(
                    direction=step.get("direction", "down"),
                    percent=float(step.get("percent", 0.75)),
                    left=step.get("left"),
                    top=step.get("top"),
                    width=step.get("width"),
                    height=step.get("height"),
                    element_selector=step.get("element_selector"),
                    session_id=driver.session_id,
                )
                results.append(
                    {"step_index": index, "action": action, "result": result}
                )
                if not result.get("ok") and fail_fast:
                    return fail(index, "scroll_failed", {"tool_result": result})

            elif action == "back":
                result = android_back(session_id=driver.session_id)
                results.append(
                    {"step_index": index, "action": action, "result": result}
                )
                if not result.get("ok") and fail_fast:
                    return fail(index, "back_failed", {"tool_result": result})

            elif action == "sleep":
                milliseconds = int(step.get("ms", 300))
                time.sleep(milliseconds / 1000.0)
                results.append(
                    {
                        "step_index": index,
                        "action": action,
                        "result": {"ok": True, "slept_ms": milliseconds},
                    }
                )

            elif action == "snapshot":
                result = android_ui_snapshot(
                    session_id=driver.session_id,
                    include_screenshot=bool(step.get("include_screenshot", False)),
                    max_nodes=int(step.get("max_nodes", 1200)),
                )
                results.append(
                    {
                        "step_index": index,
                        "action": action,
                        "result": {"ok": True, "snapshot": result},
                    }
                )

            else:
                unknown = {"ok": False, "error": "Unknown action"}
                results.append(
                    {"step_index": index, "action": action, "result": unknown}
                )
                if fail_fast:
                    return fail(index, "unknown_action")

        except Exception as exc:
            step_exception = {"ok": False, "exception": repr(exc)}
            results.append(
                {"step_index": index, "action": action, "result": step_exception}
            )
            if fail_fast:
                return fail(index, "exception", {"exception": repr(exc)})

    return {
        "ok": True,
        "step_results": results,
        "final_snapshot": android_ui_snapshot(
            session_id=driver.session_id,
            include_screenshot=False,
            max_nodes=800,
        ),
    }


if __name__ == "__main__":
    # Exposes MCP endpoint at http://localhost:8000/mcp
    mcp.run(transport="streamable-http")
