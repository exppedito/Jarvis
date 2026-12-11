from src.brain.llm_client import GROQ_TOOLS_SCHEMA
from src.tools.registry import (
    AVAILABLE_TOOLS,
    TOOL_EXECUTORS,
    build_tool_schema,
    execute_tool,
    get_groq_tools_schema,
)


def test_all_available_tools_registered():
    names = [func.__name__ for func in AVAILABLE_TOOLS]
    assert set(names) == set(TOOL_EXECUTORS.keys())


def test_groq_schema_follows_strict_object_contract():
    schemas = get_groq_tools_schema()
    assert len(schemas) == len(AVAILABLE_TOOLS)
    assert schemas == GROQ_TOOLS_SCHEMA

    for entry in schemas:
        assert entry["type"] == "function"
        fn = entry["function"]
        assert fn["name"] in TOOL_EXECUTORS
        assert isinstance(fn["description"], str) and fn["description"].strip()
        params = fn["parameters"]
        assert params["type"] == "object"
        assert isinstance(params["properties"], dict)
        assert isinstance(params["required"], list)


def test_zero_arg_tools_have_empty_properties_and_required():
    for fn_name in (
        "get_system_telemetry",
        "list_allowed_applications",
        "get_monitoring_report",
        "get_jarvis_health",
    ):
        schema = build_tool_schema(TOOL_EXECUTORS[fn_name])
        assert schema["function"]["parameters"] == {
            "type": "object",
            "properties": {},
            "required": [],
        }


def test_no_llm_self_approval_tool_exists():
    for func in AVAILABLE_TOOLS:
        name = func.__name__.lower()
        assert "approve" not in name
        assert "grant" not in name


def test_parameterized_tool_schemas():
    open_app = build_tool_schema(TOOL_EXECUTORS["open_application"])
    assert open_app["function"]["parameters"]["properties"]["app_name"]["type"] == "string"
    assert open_app["function"]["parameters"]["required"] == ["app_name"]

    revoke_perm = build_tool_schema(TOOL_EXECUTORS["revoke_temporary_permission"])
    assert revoke_perm["function"]["parameters"]["properties"]["app_name"]["type"] == "string"
    assert revoke_perm["function"]["parameters"]["required"] == ["app_name"]

    monitor = build_tool_schema(TOOL_EXECUTORS["start_background_monitor"])
    props = monitor["function"]["parameters"]["properties"]
    assert props["duration_minutes"]["type"] == "integer"
    assert props["interval_seconds"]["type"] == "integer"
    assert monitor["function"]["parameters"]["required"] == []


def test_execute_tool_handles_unknown_and_exceptions(monkeypatch):
    unknown = execute_tool("non_existent_tool")
    assert unknown["status"] == "error"

    def boom():
        raise RuntimeError("falha simulada")

    monkeypatch.setitem(TOOL_EXECUTORS, "boom_tool", boom)
    failed = execute_tool("boom_tool")
    assert failed["status"] == "error"
    assert "falha simulada" in failed["details"]


def test_execute_tool_ignores_empty_argument_keys():
    res = execute_tool("list_allowed_applications", {"": {}, "   ": ""})
    assert res["status"] == "ok"
