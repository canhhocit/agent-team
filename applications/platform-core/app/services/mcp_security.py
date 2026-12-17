import re

SAFE_STDIO_COMMANDS = frozenset(
    {
        "node",
        "nodejs",
        "npx",
        "python",
        "python3",
        "uvx",
    }
)


def validate_stdio_command(command: str) -> str:
    if not isinstance(command, str) or not command.strip():
        raise ValueError("stdio MCP configuration requires a command.")
    executable = re.split(r"[\\/]", command.strip())[-1]
    if executable.casefold().endswith((".bat", ".cmd")):
        raise ValueError("MCP stdio commands cannot use batch or command scripts.")
    if executable.casefold().endswith(".exe"):
        executable = executable[:-4]
    if executable.casefold() not in SAFE_STDIO_COMMANDS:
        raise ValueError(
            "MCP stdio command must be one of the approved runners: "
            "npx, uvx, python, python3, node, or nodejs."
        )
    return command.strip()
