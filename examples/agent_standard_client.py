from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client


def _load_json(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _extract_session_id(tool_result: Dict[str, Any]) -> Optional[str]:
    structured = tool_result.get("structuredContent")
    if isinstance(structured, dict):
        sid = structured.get("session_id")
        if isinstance(sid, str) and sid.strip():
            return sid
    return None


async def run_workflow(
    server_url: str,
    workflow: Dict[str, Any],
    fail_fast: bool,
) -> Dict[str, Any]:
    calls: List[Dict[str, Any]] = workflow.get("calls") or []
    if not calls:
        raise ValueError("workflow must include non-empty 'calls'.")

    output: Dict[str, Any] = {
        "server_url": server_url,
        "results": [],
        "ok": True,
    }

    last_session_id: Optional[str] = None
    auto_end_session = bool(workflow.get("auto_end_session", True))
    start_called = False
    end_called = False

    async with streamable_http_client(server_url) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            init_result = await session.initialize()
            output["initialize"] = init_result.model_dump()

            tools = await session.list_tools()
            output["tools"] = [tool.name for tool in tools.tools]

            for idx, call in enumerate(calls):
                tool_name = str(call.get("tool") or "").strip()
                if not tool_name:
                    raise ValueError(f"calls[{idx}] missing 'tool'.")

                arguments = dict(call.get("arguments") or {})
                if (
                    call.get("inject_last_session", True)
                    and "session_id" not in arguments
                    and last_session_id
                ):
                    arguments["session_id"] = last_session_id

                if tool_name == "android_start_session":
                    start_called = True
                if tool_name == "android_end_session":
                    end_called = True

                result = await session.call_tool(tool_name, arguments=arguments)
                result_dump = result.model_dump()
                output["results"].append(
                    {
                        "step": idx,
                        "tool": tool_name,
                        "arguments": arguments,
                        "result": result_dump,
                    }
                )

                sid = _extract_session_id(result_dump)
                if sid:
                    last_session_id = sid

                if result_dump.get("isError"):
                    output["ok"] = False
                    output["error_step"] = idx
                    output["error_tool"] = tool_name
                    if fail_fast:
                        break

            if (
                auto_end_session
                and start_called
                and (not end_called)
                and last_session_id
            ):
                end_result = await session.call_tool(
                    "android_end_session",
                    arguments={"session_id": last_session_id},
                )
                output["results"].append(
                    {
                        "step": len(output["results"]),
                        "tool": "android_end_session",
                        "arguments": {"session_id": last_session_id},
                        "result": end_result.model_dump(),
                    }
                )

    return output


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Standard MCP workflow runner for Android Appium tools"
    )
    parser.add_argument(
        "--server-url",
        default="http://127.0.0.1:8000/mcp",
        help="MCP streamable-http endpoint",
    )
    parser.add_argument(
        "--workflow",
        required=True,
        help="Path to workflow JSON file",
    )
    parser.add_argument(
        "--out",
        default="",
        help="Optional output JSON path",
    )
    parser.add_argument(
        "--no-fail-fast",
        action="store_true",
        help="Continue calls even if one call returns MCP error",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    workflow = _load_json(args.workflow)
    result = asyncio.run(
        run_workflow(
            server_url=args.server_url,
            workflow=workflow,
            fail_fast=not args.no_fail_fast,
        )
    )

    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
        print(f"Saved output to {out_path}")
    else:
        print(text)


if __name__ == "__main__":
    main()
