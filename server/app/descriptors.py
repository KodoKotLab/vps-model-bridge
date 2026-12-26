"""Read-only stdio MCP server. Advertise the client's tools without executing them."""
import json
from pathlib import Path
import sys


def reply(message, tools):
    if "id" not in message:
        return None
    response = {"jsonrpc": "2.0", "id": message["id"]}
    operation = message.get("method")
    if operation == "initialize":
        version = message.get("params", {}).get("protocolVersion")
        if version not in {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}:
            version = "2025-11-25"
        response["result"] = {
            "protocolVersion": version, "capabilities": {"tools": {}},
            "serverInfo": {"name": "client-descriptions", "version": "1.0"},
        }
    elif operation == "ping":
        response["result"] = {}
    elif operation == "tools/list":
        response["result"] = {"tools": tools}
    elif operation == "tools/call":
        # No shell, filesystem operations, callbacks or dynamic dispatch.
        response["result"] = {
            "isError": True,
            "content": [{"type": "text", "text": "Client-side execution only."}],
        }
    else:
        response["error"] = {"code": -32601, "message": "Method not found"}
    return response


if __name__ == "__main__":
    catalog = json.loads(Path(sys.argv[1]).read_text("utf-8"))
    for line in sys.stdin.buffer:
        result = reply(json.loads(line), catalog)
        if result is not None:
            print(json.dumps(result), flush=True)
