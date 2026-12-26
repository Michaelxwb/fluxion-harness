import re

import pytest
from muad_agent_core.tools import (
    ToolAlreadyRegisteredError,
    ToolDefinition,
    ToolEffect,
    ToolNotFoundError,
    ToolRegistry,
)


def _tool(name: str, effect: ToolEffect = ToolEffect.READ) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        description=f"{name} tool",
        input_schema={"type": "object", "properties": {}},
        effect=effect,
    )


def test_tool_effect_members() -> None:
    assert {member.value for member in ToolEffect} == {"READ", "WRITE", "EXTERNAL"}


def test_register_get_and_list() -> None:
    registry = ToolRegistry()
    definition = _tool("load_skill")
    registry.register(definition)

    assert registry.get("load_skill") is definition
    assert registry.list() == (definition,)


def test_duplicate_tool_name_is_rejected() -> None:
    registry = ToolRegistry()
    registry.register(_tool("load_skill"))

    with pytest.raises(ToolAlreadyRegisteredError) as error:
        registry.register(_tool("load_skill"))

    assert error.value.name == "load_skill"
    assert isinstance(error.value, ValueError)


def test_unknown_tool_raises_typed_error() -> None:
    registry = ToolRegistry()

    with pytest.raises(ToolNotFoundError) as error:
        registry.get("missing")

    assert error.value.name == "missing"
    assert isinstance(error.value, LookupError)


def test_list_preserves_registration_order() -> None:
    registry = ToolRegistry()
    first = _tool("load_skill")
    second = _tool("execute_skill", ToolEffect.EXTERNAL)
    registry.register(first)
    registry.register(second)

    assert registry.list() == (first, second)


def test_namespaced_mcp_tool_key() -> None:
    assert ToolRegistry.namespaced("knowledge", "search") == "mcp::knowledge::search"


def test_namespaced_mcp_tool_rejects_empty_parts() -> None:
    for server, tool in (("", "search"), ("knowledge", ""), ("", "")):
        with pytest.raises(ValueError):
            ToolRegistry.namespaced(server, tool)


def test_namespaced_key_is_registrable() -> None:
    registry = ToolRegistry()
    name = ToolRegistry.namespaced("knowledge", "search")
    registry.register(_tool(name, ToolEffect.EXTERNAL))

    assert registry.get(name).name == "mcp::knowledge::search"


def test_model_tools_sanitize_mcp_names_and_resolve_back() -> None:
    registry = ToolRegistry()
    name = ToolRegistry.namespaced("fake-mcp-bearer", "platform.ping")
    registry.register(_tool(name, ToolEffect.EXTERNAL))

    model_tool = registry.model_tools()[0]

    assert model_tool.name == name
    assert model_tool.model_name == "mcp__fake-mcp-bearer__platform_ping"
    assert registry.get_by_model_name(model_tool.model_name).name == name


def test_model_tools_keep_valid_names_and_avoid_collisions() -> None:
    registry = ToolRegistry()
    registry.register(_tool("load_skill"))
    registry.register(_tool("mcp::a::b.c", ToolEffect.EXTERNAL))
    registry.register(_tool("mcp::a::b_c", ToolEffect.EXTERNAL))

    model_tools = registry.model_tools()
    names = [definition.model_name for definition in model_tools]

    assert model_tools[0].model_name == "load_skill"
    assert len(set(names)) == len(names)
    assert all(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) for name in names)
    for definition in model_tools:
        assert registry.get_by_model_name(definition.model_name).name == definition.name



def test_model_tools_refresh_only_after_successful_registration() -> None:
    registry = ToolRegistry()
    assert registry.model_tools() == ()
    original = _tool("mcp::a::b.c")
    registry.register(original)
    first = registry.model_tools()
    assert first is registry.model_tools()
    assert first[0].input_schema is original.input_schema
    with pytest.raises(ToolAlreadyRegisteredError):
        registry.register(original)
    assert registry.model_tools() is first
    registry.register(_tool("mcp::a::b_c"))
    second = registry.model_tools()
    assert len(first) == 1 and len(second) == 2 and second[0] == first[0]
    assert second[0].model_name != second[1].model_name
    assert registry.get_by_model_name(first[0].model_name) is original


def test_model_tools_are_local_and_release_handlers_with_registry() -> None:
    import weakref
    from dataclasses import replace
    from unittest.mock import AsyncMock

    handler = AsyncMock()
    reference = weakref.ref(handler)
    first, second = ToolRegistry(), ToolRegistry()
    first.register(replace(_tool("echo"), handler=handler))
    second.register(_tool("echo"))
    assert first.model_tools()[0].handler is handler
    assert second.model_tools()[0].handler is None
    assert first.model_tools()[0].input_schema is not second.model_tools()[0].input_schema
    del first, handler
    import gc

    gc.collect()
    assert reference() is None
