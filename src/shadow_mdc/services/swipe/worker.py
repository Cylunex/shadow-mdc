"""One invocation per isolated interpreter. No Python callables are exposed to JS."""

import json
import sys
from pathlib import Path

import quickjs  # type: ignore[import-untyped]


def run() -> None:
    context = quickjs.Context()
    context.set_memory_limit(48 * 1024 * 1024)
    context.set_max_stack_size(512 * 1024)
    context.set_time_limit(0.65)
    # The binding assigns the name <input> to the ES module. Only that module
    # is available for the adapter's import. No filesystem loader is installed.
    context.module(json.loads(sys.stdin.buffer.readline()))
    context.set("invocation", sys.stdin.buffer.readline().decode())
    directory = Path(__file__).parent
    helpers = (directory / "host-data.js").read_text(encoding="utf-8")
    bridge = (directory / "bridge.js").read_text(encoding="utf-8")
    context.set("platform", {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux"))
    context.module(bridge.replace("// HOST_DATA", helpers))
    for _ in range(13):
        for _ in range(1024):
            if not context.execute_pending_job():
                break
        else:
            raise ValueError("job budget")
        packet = context.eval("takePacket()")
        if not isinstance(packet, str) or len(packet) > 1024 * 1024:
            raise ValueError("invalid output")
        sys.stdout.buffer.write(packet.encode() + b"\n")
        sys.stdout.buffer.flush()
        response = sys.stdin.buffer.readline()
        if not response:
            return
        context.set("reply", response.decode())
        context.eval("answerRequest(reply)")


if __name__ == "__main__":
    run()
