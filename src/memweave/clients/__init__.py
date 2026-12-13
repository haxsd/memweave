"""One host adapter per supported client; the MCP core never changes per host."""

from memweave.diagnostics import CLIENT_BOOTSTRAP_CHANNELS, DiagnosticError

from memweave.clients.base import ClientAdapter


def _registry() -> dict[str, ClientAdapter]:
    from memweave.clients.claude_code import check_claude_code, setup_claude_code
    from memweave.codex_installation import check_codex, setup_codex
    from memweave.devin_installation import check_devin, setup_devin
    from memweave.installation import check_installation, setup_cursor

    entries = (
        ClientAdapter(
            name="cursor",
            bootstrap_channel=CLIENT_BOOTSTRAP_CHANNELS["cursor"],
            project_dir=".cursor",
            config_relative=".cursor/mcp.json",
            manifest_relative=".cursor/memweave.json",
            setup=setup_cursor,
            check=check_installation,
        ),
        ClientAdapter(
            name="codex",
            bootstrap_channel=CLIENT_BOOTSTRAP_CHANNELS["codex"],
            project_dir=".codex",
            config_relative=".codex/config.toml",
            manifest_relative=".codex/memweave.json",
            setup=setup_codex,
            check=check_codex,
        ),
        ClientAdapter(
            name="devin",
            bootstrap_channel=CLIENT_BOOTSTRAP_CHANNELS["devin"],
            project_dir=".devin",
            config_relative=".devin/memweave.json",
            manifest_relative=".devin/memweave.json",
            setup=setup_devin,
            check=check_devin,
        ),
        ClientAdapter(
            name="claude-code",
            bootstrap_channel=CLIENT_BOOTSTRAP_CHANNELS["claude-code"],
            project_dir=".claude",
            config_relative=".mcp.json",
            manifest_relative=".claude/memweave.json",
            setup=setup_claude_code,
            check=check_claude_code,
        ),
    )
    return {entry.name: entry for entry in entries}


def get_adapter(client: str) -> ClientAdapter:
    """Return the adapter for one managed host, or reject an unknown name."""
    adapters = _registry()
    if client not in adapters:
        raise DiagnosticError(
            "RECORD_INVALID",
            "Managed clients are: " + ", ".join(sorted(adapters)) + ".",
        )
    return adapters[client]


def managed_clients() -> tuple[str, ...]:
    return tuple(sorted(_registry()))
