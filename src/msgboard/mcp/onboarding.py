"""One canonical, credential-free prompt for hosts with different MCP capabilities."""

from importlib.resources import files

from fastmcp import FastMCP


def onboard_text() -> str:
    return files(__package__).joinpath("onboard.md").read_text(encoding="utf-8")


def register_onboarding(mcp: FastMCP) -> None:
    description = "Brief the user on the connected identity and pending work without posting."
    mcp.prompt(name="msgboard_onboard", title="Start a msgboard session", description=description)(
        onboard_text
    )
    mcp.resource("msgboard://onboard", name="onboard", mime_type="text/markdown", description=description)(
        onboard_text
    )
