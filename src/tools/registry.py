import inspect
import re
import types
from typing import Any, Callable, Union, get_args, get_origin
from src.tools.system_info import get_system_telemetry
from src.tools.app_launcher import (
    open_application,
    list_allowed_applications,
    revoke_temporary_permission,
)
from src.tools.monitor import (
    start_background_monitor,
    get_monitoring_report,
    get_jarvis_health,
)
from src.tools.web_tools import (
    search_web,
    fetch_web_page,
)
from src.tools.smart_home import (
    list_smart_home_devices,
    control_smart_home_device,
)
from src.tools.memory_tools import (
    remember_fact,
    forget_fact,
    search_memory,
)

# Lista de funções expostas ao modelo de linguagem
AVAILABLE_TOOLS: list[Callable[..., dict]] = [
    get_system_telemetry,
    open_application,
    list_allowed_applications,
    revoke_temporary_permission,
    start_background_monitor,
    get_monitoring_report,
    get_jarvis_health,
    search_web,
    fetch_web_page,
    list_smart_home_devices,
    control_smart_home_device,
    remember_fact,
    forget_fact,
    search_memory,
]

# Mapa rápido para invocação segura pelo nome
TOOL_EXECUTORS: dict[str, Callable[..., dict]] = {func.__name__: func for func in AVAILABLE_TOOLS}

_TYPE_MAP: dict[Any, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
}


def _annotation_to_json_type(annotation: Any) -> str:
    """Converte uma anotação de tipo Python para o tipo correspondente em JSON Schema."""
    if annotation is inspect.Parameter.empty:
        return "string"

    origin = get_origin(annotation)
    if origin in (Union, types.UnionType):
        non_none = [arg for arg in get_args(annotation) if arg is not type(None)]
        if non_none:
            return _annotation_to_json_type(non_none[0])
    if origin in _TYPE_MAP:
        return _TYPE_MAP[origin]

    return _TYPE_MAP.get(annotation, "string")


def _parse_docstring(func: Callable[..., Any]) -> tuple[str, dict[str, str]]:
    """Extrai a descrição principal e as descrições da seção Args de uma docstring Google-style."""
    doc = inspect.getdoc(func) or ""
    if not doc:
        return func.__name__, {}

    summary_lines: list[str] = []
    arg_descriptions: dict[str, str] = {}
    in_args = False
    current_arg: str | None = None

    for raw_line in doc.splitlines():
        stripped = raw_line.strip()
        if stripped in {"Args:", "Returns:", "Raises:"}:
            in_args = stripped == "Args:"
            current_arg = None
            continue

        if not in_args:
            if stripped:
                summary_lines.append(stripped)
            elif summary_lines:
                break
            continue

        if not stripped:
            continue

        match = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s*:\s*(.+)$", stripped)
        if match:
            current_arg = match.group(1)
            arg_descriptions[current_arg] = match.group(2).strip()
        elif current_arg:
            arg_descriptions[current_arg] = f"{arg_descriptions[current_arg]} {stripped}".strip()

    summary = " ".join(summary_lines).strip() or func.__name__
    return summary, arg_descriptions


def build_tool_schema(func: Callable[..., Any]) -> dict[str, Any]:
    """Gera o schema OpenAI/Groq garantindo parameters.properties e parameters.required explícitos."""
    summary, arg_descriptions = _parse_docstring(func)
    sig = inspect.signature(func)

    properties: dict[str, dict[str, str]] = {}
    required: list[str] = []

    for param in sig.parameters.values():
        prop: dict[str, str] = {"type": _annotation_to_json_type(param.annotation)}
        if param.name in arg_descriptions:
            prop["description"] = arg_descriptions[param.name]
        properties[param.name] = prop

        if param.default is inspect.Parameter.empty:
            required.append(param.name)

    return {
        "type": "function",
        "function": {
            "name": func.__name__,
            "description": summary,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
    }


def get_groq_tools_schema(tools: list[Callable[..., Any]] | None = None) -> list[dict[str, Any]]:
    """Retorna a lista de schemas compatível com Groq/OpenAI a partir da fonte única de ferramentas."""
    source_tools = AVAILABLE_TOOLS if tools is None else tools
    return [build_tool_schema(func) for func in source_tools]


def execute_tool(name: str, args: dict | None = None) -> dict:
    """Executa uma ferramenta registrada de forma isolada e retorna um dicionário estruturado."""
    if name not in TOOL_EXECUTORS:
        return {"status": "error", "details": f"Ferramenta '{name}' não registrada."}

    safe_args = {
        k.strip(): v
        for k, v in (args or {}).items()
        if isinstance(k, str) and k.strip()
    }
    try:
        return TOOL_EXECUTORS[name](**safe_args)
    except Exception as e:
        return {"status": "error", "details": f"Falha ao executar '{name}': {e}"}
