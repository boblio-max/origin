import argparse
import json
import os
import requests

# Generic MCP over Streamable HTTP. Configure via env vars or constructor args:
#   MCP_URL    - MCP server endpoint (required unless passed to MCPClient)
#   MCP_TOKEN  - bearer token for Authorization header (optional)


def _env_url() -> str | None:
    return os.environ.get("MCP_URL")


def _env_token() -> str | None:
    return os.environ.get("MCP_TOKEN")


class MCPClient:
    """Thin OpenAI-style MCP client over Streamable HTTP.

    Works with any MCP server that speaks Streamable HTTP, not just GitHub.

    Methods you can call from Origin (or any Python code):

        client = MCPClient(url, token)
        client.initialize()
        tools = client.list_tools()
        names = client.get_tool_names()
        result = client.call_tool("get_me", {})
    """

    def __init__(
        self,
        url: str | None = None,
        token: str | None = None,
        protocol_version: str = "2024-11-05",
        client_name: str = "origin-mcp-client",
        client_version: str = "1.0.0",
        extra_headers: dict | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.url = url or _env_url()
        if not self.url:
            raise ValueError(
                "MCP URL is required. Pass it to MCPClient() or set the MCP_URL env var."
            )
        self.token = token or _env_token()
        self.timeout = timeout

        self.headers: dict = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.token:
            self.headers["Authorization"] = f"Bearer {self.token}"
        if extra_headers:
            self.headers.update(extra_headers)

        self.protocol_version = protocol_version
        self.client_name = client_name
        self.client_version = client_version

        self.session_id: str | None = None
        self._request_id = 0
        self._initialized = False

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #
    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def _request_headers(self) -> dict:
        headers = dict(self.headers)
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        return headers

    @staticmethod
    def _parse_response(response: requests.Response) -> dict:
        content_type = response.headers.get("Content-Type", "")
        if "text/event-stream" in content_type:
            for line in response.text.splitlines():
                line = line.strip()
                if line.startswith("data: "):
                    return json.loads(line[len("data: ") :])
            return response.json()
        return response.json()

    def _post(self, payload: dict) -> dict:
        resp = requests.post(
            self.url,
            headers=self._request_headers(),
            json=payload,
            timeout=self.timeout,
        )
        resp.raise_for_status()

        if self.session_id is None:
            sid = resp.headers.get("Mcp-Session-Id")
            if sid:
                self.session_id = sid

        return self._parse_response(resp)

    # ------------------------------------------------------------------ #
    # Protocol steps
    # ------------------------------------------------------------------ #
    def initialize(self) -> dict:
        """Perform the MCP initialize handshake."""
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "initialize",
            "params": {
                "protocolVersion": self.protocol_version,
                "capabilities": {},
                "clientInfo": {"name": self.client_name, "version": self.client_version},
            },
        }
        result = self._post(payload)
        self._initialized = True
        return result

    def send_initialized_notification(self) -> None:
        """Send the required notifications/initialized handshake (no id)."""
        payload = {
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
        }
        resp = requests.post(
            self.url,
            headers=self._request_headers(),
            json=payload,
            timeout=self.timeout,
        )
        resp.raise_for_status()

    def handshake(self) -> dict:
        """Run initialize + notifications/initialized in one call."""
        self.initialize()
        self.send_initialized_notification()
        return {"session_id": self.session_id}

    def list_tools(self) -> list[dict]:
        """Return every tool advertised by the server (handles pagination)."""
        self.handshake()
        all_tools = []
        cursor = None
        while True:
            params = {"cursor": cursor} if cursor else {}
            payload = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/list",
                "params": params,
            }
            data = self._post(payload)
            result = data.get("result", {})
            all_tools.extend(result.get("tools", []))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return all_tools

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        """Invoke a single tool by name via tools/call.

        Returns the server's `result` dict. Raises RuntimeError on JSON-RPC errors.
        """
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        }
        data = self._post(payload)
        if data is None:
            raise RuntimeError(f"Tool '{name}' returned an empty response.")
        if "error" in data:
            err = data["error"]
            raise RuntimeError(
                f"Tool '{name}' failed: code={err.get('code')} "
                f"message={err.get('message')} data={err.get('data')}"
            )
        return data.get("result", {})

    def get_tool_names(self) -> list[str]:
        """Return a sorted list of tool name strings."""
        return sorted(t["name"] for t in self.list_tools())


# ---------------------------------------------------------------------- #
# Module-level default client + convenience functions (drop-in importable)
# ---------------------------------------------------------------------- #
_default_client: MCPClient | None = None


def _client() -> MCPClient:
    global _default_client
    if _default_client is None:
        _default_client = MCPClient()
    return _default_client


def initialize() -> dict:
    return _client().initialize()


def list_tools() -> list[dict]:
    return _client().list_tools()


def call_tool(name: str, arguments: dict | None = None) -> dict:
    return _client().call_tool(name, arguments)


def get_tool_names() -> list[str]:
    return _client().get_tool_names()


def print_tool_info(tools: list[dict]) -> None:
    print(f"Found {len(tools)} total tools:\n")
    for tool in sorted(tools, key=lambda t: t["name"]):
        schema = tool.get("inputSchema", {})
        required_args = schema.get("required", [])
        all_args = list(schema.get("properties", {}).keys())
        desc = tool.get("description", "").splitlines()[0] if tool.get("description") else ""

        print(f"• {tool['name']}")
        print(f"  Description : {desc}")
        print(f"  Arguments   : {all_args} (Required: {required_args})\n")


# ---------------------------------------------------------------------- #
# CLI
# ---------------------------------------------------------------------- #
if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="List and call MCP tools over Streamable HTTP."
    )
    parser.add_argument(
        "-u", "--url", metavar="URL", help="MCP server endpoint (or set MCP_URL)."
    )
    parser.add_argument(
        "-t", "--token", metavar="TOKEN", help="Bearer token (or set MCP_TOKEN)."
    )
    parser.add_argument(
        "-n", "--names-only", action="store_true",
        help="Print only tool names, one per line (easy to pipe/parse).",
    )
    parser.add_argument(
        "--call", metavar="TOOL_NAME", help="Name of tool to invoke via tools/call."
    )
    parser.add_argument(
        "--args",
        metavar="JSON",
        default="{}",
        help="JSON object of arguments to pass to --call (default '{}').",
    )
    parser.add_argument(
        "-d", "--describe", metavar="TOOL_NAME",
        help="Print a tool's input schema so you know what payload to build.",
    )
    args = parser.parse_args()

    client = MCPClient(url=args.url, token=args.token)

    def list_tools() -> list[dict]:
        return client.list_tools()

    def call_tool(name: str, arguments: dict | None = None) -> dict:
        return client.call_tool(name, arguments)

    def get_tool_names() -> list[str]:
        return client.get_tool_names()

    tools = list_tools()

    if args.names_only:
        for name in get_tool_names():
            print(name)
    elif args.describe:
        tool = next((t for t in tools if t["name"] == args.describe), None)
        if tool is None:
            raise SystemExit(f"Tool '{args.describe}' not found.")
        schema = tool.get("inputSchema", {})
        print(f"Tool: {tool['name']}")
        print(f"Description: {tool.get('description', '')}")
        print(f"Required: {schema.get('required', [])}")
        print("Properties:")
        for name, spec in schema.get("properties", {}).items():
            print(f"  {name}: {spec.get('type', '?')}  {spec.get('description', '')}")
    elif args.call:
        try:
            arguments = json.loads(args.args)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"Invalid --args JSON: {exc}")
        result = call_tool(args.call, arguments)
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print_tool_info(tools)
