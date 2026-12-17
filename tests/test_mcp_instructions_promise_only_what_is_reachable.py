"""The server's own instructions must not send an agent after an impossible action.

`roam_expand_toolset` is a lister. `_should_register_tool` is consulted exactly
once, at registration, so the tool surface is fixed when the server starts and
nothing reachable from inside a session can widen it. The tool's docstring says
"discover", which is accurate; the server instructions used to say it would
"scope tools to your task", which is not -- an agent that believed it spent a
turn on a call that returns an instruction only the human operator can carry
out.

An instruction is a claim about the program, and this one is checked against
the program.
"""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

from roam import mcp_server


def test_affected_tests_preset_metadata_matches_the_server():
    from roam.commands.cmd_affected_tests import affected_tests_cmd

    declared = set(affected_tests_cmd.__roam_capability__.mcp_preset)
    expected = {p for p, tools in mcp_server._PRESETS.items() if p == "full" or "roam_affected_tests" in tools}
    assert declared == expected


def _instruction_literal() -> str:
    # CLI-only installs still need the entire instruction, including the final sentence.
    for node in ast.walk(ast.parse(inspect.getsource(mcp_server))):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "FastMCP":
            return ast.literal_eval(next(arg.value for arg in node.keywords if arg.arg == "instructions"))
    raise AssertionError("FastMCP constructor missing")


def _instructions() -> str:
    server = getattr(mcp_server, "mcp", None)
    return _instruction_literal() if server is None else str(server.instructions)


def test_agent_guidance_does_not_promise_fixed_search_savings():
    skill = Path(__file__).resolve().parents[1] / "skills" / "roam" / "SKILL.md"
    for text in (_instruction_literal(), _instructions(), skill.read_text(encoding="utf-8")):
        assert not re.search(r"replaces\s+5\s*(?:-|–|to)\s*10\b", text, re.IGNORECASE)
        assert "always try roam first" not in text.lower()


def test_uses_tool_description_explains_qualified_lookup_in_core():
    # The explicit decorator description takes precedence over the docstring.
    module = ast.parse(inspect.getsource(mcp_server))
    uses = next(node for node in module.body if isinstance(node, ast.FunctionDef) and node.name == "roam_uses")
    tool = next(d for d in uses.decorator_list if isinstance(d, ast.Call) and getattr(d.func, "id", "") == "_tool")
    description = ast.literal_eval(next(arg.value for arg in tool.keywords if arg.arg == "description"))
    assert "app.py:Class.method" in description
    assert "roam_batch_get" not in description
    assert "zero comment" not in description


def test_default_instructions_recommend_tools_available_in_core():
    tools = set(re.findall(r"`(roam_\w+)`", _instructions()))
    assert tools <= mcp_server._CORE_TOOLS | {mcp_server._META_TOOL}


def test_the_toolset_filter_is_registration_time_only():
    # The fact the instruction has to respect. If this ever becomes a per-call
    # check, runtime expansion becomes reachable and the wording can change --
    # but then it will be TRUE, which is the point.
    source = inspect.getsource(mcp_server)
    call_sites = source.count("_should_register_tool(")
    definition = source.count("def _should_register_tool(")
    assert call_sites - definition == 1, (
        "the active-tool filter is consulted at more than one site; re-check whether "
        "the surface can now change after startup before trusting the instructions"
    )


def test_the_instructions_do_not_promise_in_session_expansion():
    text = _instructions().lower()
    assert "expand_toolset" in text, "the meta-tool should still be mentioned"
    # The specific false promise, and its close relatives. The tool cannot
    # scope, switch, enable or expand anything from inside a session.
    for claim in ("scope tools to your task", "to expand the toolset", "to switch presets"):
        assert claim not in text, f"instructions promise an action the server cannot perform: {claim!r}"


def test_the_instructions_say_how_a_preset_is_actually_selected():
    # Removing the false promise is not enough on its own -- a reader still
    # needs the true route, or the narrow default surface looks like a dead end.
    text = _instructions()
    assert "ROAM_MCP_PRESET" in text
