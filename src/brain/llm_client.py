import json
import os
import re
import time
from typing import Any
from google import genai
from google.genai import types
from groq import Groq
from src.brain.memory_store import DEFAULT_STALE_SECONDS, MemoryStore
from src.brain.prompt import load_system_prompt
from src.tools.memory_tools import set_memory_store
from src.tools.registry import AVAILABLE_TOOLS, execute_tool, get_groq_tools_schema
from src.utils.logger import get_logger
from src.utils.metrics import record_llm_call, set_initial_provider

logger = get_logger("jarvis.brain")

MAX_HISTORY_MESSAGES = 8

GROQ_TOOLS_SCHEMA = get_groq_tools_schema()

_MEMORY_SYSTEM_DIRECTIVE = (
    "\n\n[INSTRUÇÕES DE MEMÓRIA PERSISTENTE]\n"
    "- Você possui memória persistente entre sessões via ferramentas remember_fact, forget_fact e search_memory.\n"
    "- Quando o usuário pedir para lembrar algo fixo ou preferência durável, salve com remember_fact (chave curta sem acento e conteúdo conciso).\n"
    "- Quando o usuário pedir para esquecer um fato salvo, remova com forget_fact.\n"
    "- Quando o usuário mencionar conversas, decisões ou problemas de sessões passadas ausentes no contexto recente, busque com search_memory."
)

_SUMMARY_PROMPT = (
    "Resuma a conversa abaixo em JSON estrito com exatamente duas chaves: "
    '"title" (título curto de até 60 caracteres) e "summary" (3 a 5 frases objetivas em português '
    "cobrindo assunto principal, decisões, problemas resolvidos e próximos passos). "
    "Não invente informações e não inclua texto fora do JSON.\n\n"
    "Conversa:\n{transcript}"
)


def _is_configured_key(value: str) -> bool:
    """Verifica se a chave de API informada não é vazia nem placeholder de exemplo."""
    cleaned = value.strip()
    return bool(cleaned) and not cleaned.lower().startswith("sua_chave")


def _parse_summary_payload(raw_text: str) -> tuple[str, str] | None:
    """Extrai (title, summary) de uma resposta JSON gerada pelo modelo."""
    cleaned = (raw_text or "").strip()
    if not cleaned:
        return None
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE).strip()
    match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    title = str(data.get("title", "")).strip()[:120]
    summary = str(data.get("summary", "")).strip()[:1500]
    if not title or not summary:
        return None
    return title, summary


class JarvisBrain:
    """Gerencia comunicação com o LLM, failover bidirecional, memória persistente e tool calling."""

    def __init__(
        self,
        memory_store: MemoryStore | None = None,
        enable_memory: bool | None = None,
        session_stale_seconds: float | None = None,
    ):
        self.provider = os.getenv("LLM_PROVIDER", "gemini").lower().strip()
        self.last_provider = self.provider
        self.base_system_prompt = load_system_prompt()
        self.system_prompt = self.base_system_prompt
        self.max_output_tokens = int(os.getenv("MAX_OUTPUT_TOKENS", "450"))
        self.thinking_budget = int(os.getenv("GEMINI_THINKING_BUDGET", "0"))
        self.gemini_client = None
        self.gemini_model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash-lite").strip()
        self.gemini_history: list[types.Content] = []
        self.gemini_cooldown_until: float = 0.0
        self.groq_client = None
        self.groq_model = ""
        self.groq_history: list[dict] = []
        self.groq_cooldown_until: float = 0.0

        env_mem_enabled = os.getenv("JARVIS_MEMORY_ENABLED", "true").lower().strip() not in {"0", "false", "no", "off"}
        self._enable_memory = env_mem_enabled if enable_memory is None else bool(enable_memory)
        self.session_stale_seconds = float(
            session_stale_seconds
            if session_stale_seconds is not None
            else os.getenv("JARVIS_SESSION_STALE_SECONDS", str(DEFAULT_STALE_SECONDS))
        )
        self.memory_store: MemoryStore | None = None
        self.session_id: str | None = None
        self._latest_msg_id: int = 0
        self._provider_last_msg_id: dict[str, int] = {"gemini": 0, "groq": 0}

        self._initialize_provider()
        self._initialize_memory(memory_store)

    def _has_fallback(self) -> bool:
        return bool(self.gemini_client and self.groq_client)

    def _resolve_groq_model(self) -> str:
        """Descobre automaticamente um modelo de chat/tools ativo na conta Groq."""
        env_model = os.getenv("GROQ_MODEL", "").strip()
        if env_model:
            return env_model

        try:
            available = self.groq_client.models.list().data
            excluded = ("whisper", "tts", "orpheus", "guard", "safeguard", "embed")
            chat_models = [
                m.id
                for m in available
                if getattr(m, "active", True)
                and not any(kw in m.id.lower() for kw in excluded)
            ]

            preferred_prefixes = (
                "llama-3.3",
                "meta-llama/llama-4",
                "llama-4",
                "llama-3.1",
                "openai/gpt-oss",
                "qwen/",
            )
            for prefix in preferred_prefixes:
                for model_id in chat_models:
                    if model_id.lower().startswith(prefix):
                        return model_id

            if chat_models:
                return chat_models[0]
        except Exception as e:
            logger.warning("Falha ao listar modelos ativos no Groq: %s", e)

        return "llama-3.1-8b-instant"

    def _initialize_provider(self) -> None:
        gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
        groq_key = os.getenv("GROQ_API_KEY", "").strip()

        if _is_configured_key(gemini_key):
            self.gemini_client = genai.Client(api_key=gemini_key)
            self.gemini_history = []

        if _is_configured_key(groq_key):
            self.groq_client = Groq(api_key=groq_key)
            self.groq_model = self._resolve_groq_model()
            self.groq_history = [{"role": "system", "content": self.system_prompt}]

        if self.provider == "gemini" and not self.gemini_client:
            raise ValueError("GEMINI_API_KEY não configurada corretamente no arquivo .env.")
        if self.provider == "groq" and not self.groq_client:
            raise ValueError("GROQ_API_KEY não configurada corretamente no arquivo .env.")
        if self.provider == "auto" and not (self.groq_client or self.gemini_client):
            raise ValueError("Nenhuma chave válida (GROQ_API_KEY ou GEMINI_API_KEY) configurada no .env.")
        if self.provider not in {"gemini", "groq", "auto"}:
            raise ValueError(f"Provedor '{self.provider}' não suportado. Use 'gemini', 'groq' ou 'auto'.")

        effective_provider = (
            ("groq" if self.groq_client else "gemini")
            if self.provider == "auto"
            else self.provider
        )
        self.last_provider = effective_provider
        initial_model = self.gemini_model if effective_provider == "gemini" else self.groq_model
        set_initial_provider(effective_provider, initial_model)
        logger.info(
            "JarvisBrain inicializado (provedor=%s, thinking_budget=%d, max_tokens=%d, gemini_model=%s, groq_model=%s)",
            self.provider,
            self.thinking_budget,
            self.max_output_tokens,
            self.gemini_model,
            self.groq_model or "N/A",
        )

    def _initialize_memory(self, memory_store: MemoryStore | None) -> None:
        if not self._enable_memory:
            return
        self.memory_store = memory_store if memory_store is not None else MemoryStore()
        set_memory_store(self.memory_store)
        self._boot_or_rotate_session()

    def _refresh_system_prompt(self) -> None:
        """Atualiza o system prompt com fatos fixos e apenas a última página de resumo."""
        if not self.memory_store:
            self.system_prompt = self.base_system_prompt
        else:
            mem_ctx = self.memory_store.build_memory_context()
            parts = [self.base_system_prompt + _MEMORY_SYSTEM_DIRECTIVE]
            if mem_ctx:
                parts.append(mem_ctx)
            self.system_prompt = "\n\n".join(parts)

        if self.groq_history and self.groq_history[0].get("role") == "system":
            self.groq_history[0]["content"] = self.system_prompt

    def _normalize_loaded_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        start = 0
        while start < len(messages) and messages[start].get("role") != "user":
            start += 1
        return messages[start:]

    def _load_messages_into_histories(self, messages: list[dict[str, Any]]) -> None:
        clean = self._normalize_loaded_messages(messages)
        self.gemini_history = [
            types.Content(
                role="user" if m["role"] == "user" else "model",
                parts=[types.Part(text=m["content"])],
            )
            for m in clean
        ]
        self.groq_history = [{"role": "system", "content": self.system_prompt}] + [
            {"role": m["role"], "content": m["content"]}
            for m in clean
        ]

    def _sync_provider_history_from_store(self, target_provider: str) -> None:
        """Sincroniza o histórico do provedor alvo caso o outro provedor tenha gravado turnos novos."""
        if not self.memory_store or not self.session_id:
            return
        if self._provider_last_msg_id.get(target_provider, 0) >= self._latest_msg_id:
            return

        messages = self._normalize_loaded_messages(
            self.memory_store.get_recent_messages(self.session_id, limit=MAX_HISTORY_MESSAGES)
        )
        if target_provider == "gemini":
            self.gemini_history = [
                types.Content(
                    role="user" if m["role"] == "user" else "model",
                    parts=[types.Part(text=m["content"])],
                )
                for m in messages
            ]
        elif target_provider == "groq":
            self.groq_history = [{"role": "system", "content": self.system_prompt}] + [
                {"role": m["role"], "content": m["content"]}
                for m in messages
            ]
        self._provider_last_msg_id[target_provider] = self._latest_msg_id

    def _boot_or_rotate_session(self) -> None:
        if not self.memory_store:
            return

        existing = self.memory_store.get_latest_active_session()
        if existing and self.memory_store.is_session_stale(existing, stale_after_seconds=self.session_stale_seconds):
            self.session_id = existing["id"]
            self.archive_current_session()
            existing = None

        if existing:
            self.session_id = existing["id"]
            self._refresh_system_prompt()
            recent = self.memory_store.get_recent_messages(self.session_id, limit=MAX_HISTORY_MESSAGES)
            self._load_messages_into_histories(recent)
            logger.info("Sessão persistida restaurada (id=%s, msgs=%d).", self.session_id, len(recent))
        else:
            new_session = self.memory_store.create_session()
            self.session_id = new_session["id"]
            self._refresh_system_prompt()
            self._load_messages_into_histories([])
            logger.info("Nova sessão persistida criada (id=%s).", self.session_id)

        self._latest_msg_id = 0
        self._provider_last_msg_id = {"gemini": 0, "groq": 0}

    def _build_local_fallback_summary(self, session_id: str) -> tuple[str, str]:
        """Fallback local determinístico caso Groq/Gemini falhem ao gerar o resumo."""
        transcript = self.memory_store.get_session_transcript(session_id, max_chars=4000)
        user_lines = [
            line.split(":", 1)[1].strip()
            for line in transcript.splitlines()
            if line.startswith("Usuário:") and ":" in line
        ]
        assistant_lines = [
            line.split(":", 1)[1].strip()
            for line in transcript.splitlines()
            if line.startswith("Jarvis:") and ":" in line
        ]
        first_user = user_lines[0] if user_lines else "Conversa salva"
        title = (first_user[:57].rstrip() + "...") if len(first_user) > 60 else first_user
        parts = []
        if user_lines:
            joined_topics = " | ".join(u[:120] for u in user_lines[:3])
            parts.append(f"Assuntos tratados: {joined_topics}.")
        if assistant_lines:
            parts.append(f"Último retorno: {assistant_lines[-1][:240]}")
        summary = " ".join(parts).strip() or "Sessão arquivada automaticamente sem resumo da API."
        return title[:120], summary[:1500]

    def _generate_session_summary(self, session_id: str) -> tuple[str, str]:
        transcript = self.memory_store.get_session_transcript(session_id, max_chars=10000)
        prompt = _SUMMARY_PROMPT.format(transcript=transcript)
        now_mono = time.monotonic()

        candidates: list[str] = []
        if self.groq_client and now_mono >= self.groq_cooldown_until:
            candidates.append("groq")
        if self.gemini_client and now_mono >= self.gemini_cooldown_until:
            candidates.append("gemini")

        for provider in candidates:
            try:
                if provider == "groq":
                    completion = self.groq_client.chat.completions.create(
                        model=self.groq_model,
                        messages=[
                            {"role": "system", "content": "Você é um sumarizador técnico conciso. Responda apenas JSON válido."},
                            {"role": "user", "content": prompt},
                        ],
                        temperature=0.2,
                        max_tokens=320,
                    )
                    raw = (completion.choices[0].message.content or "").strip()
                else:
                    cfg_kwargs: dict[str, Any] = {
                        "system_instruction": "Você é um sumarizador técnico conciso. Responda apenas JSON válido.",
                        "temperature": 0.2,
                        "max_output_tokens": 320,
                    }
                    try:
                        response = self.gemini_client.models.generate_content(
                            model=self.gemini_model,
                            contents=prompt,
                            config=types.GenerateContentConfig(
                                **cfg_kwargs,
                                thinking_config=types.ThinkingConfig(thinking_budget=0),
                            ),
                        )
                    except Exception:
                        response = self.gemini_client.models.generate_content(
                            model=self.gemini_model,
                            contents=prompt,
                            config=types.GenerateContentConfig(**cfg_kwargs),
                        )
                    raw = (response.text or "").strip()

                parsed = _parse_summary_payload(raw)
                if parsed:
                    return parsed
            except Exception as e:
                logger.warning("Falha ao resumir sessão %s via %s: %s", session_id, provider, e)

        logger.info("Usando fallback local determinístico para resumir a sessão %s.", session_id)
        return self._build_local_fallback_summary(session_id)

    def archive_current_session(self) -> dict[str, Any]:
        """Fecha a sessão ativa: cria página de resumo se relevante ou descarta sessões triviais."""
        if not self.memory_store or not self.session_id:
            return {"archived": False, "reason": "memory_disabled"}

        current_id = self.session_id
        if not self.memory_store.is_session_worth_summarizing(current_id):
            self.memory_store.discard_session(current_id)
            logger.info("Sessão trivial descartada sem criar página (id=%s).", current_id)
            return {"archived": False, "reason": "too_short", "session_id": current_id}

        title, summary = self._generate_session_summary(current_id)
        saved = self.memory_store.save_session_summary(current_id, title, summary)
        logger.info("Página de resumo salva (id=%s, título=%s).", saved["id"], saved["title"])
        return {"archived": True, "summary": saved}

    def _persist_turn(self, user_input: str, reply: str, used_provider: str) -> None:
        if not self.memory_store or not self.session_id:
            return
        if not user_input.strip() or not reply.strip():
            return
        self.memory_store.append_message(self.session_id, "user", user_input, provider=used_provider)
        assistant_msg_id = self.memory_store.append_message(self.session_id, "assistant", reply, provider=used_provider)
        self._latest_msg_id = assistant_msg_id
        self._provider_last_msg_id[used_provider] = assistant_msg_id
        self._refresh_system_prompt()

    def _trim_gemini_history(self) -> None:
        """Mantém janela deslizante enxuta sem quebrar pares function_call/function_response."""
        if len(self.gemini_history) <= MAX_HISTORY_MESSAGES:
            return

        cut_idx = len(self.gemini_history) - MAX_HISTORY_MESSAGES
        while cut_idx < len(self.gemini_history):
            item = self.gemini_history[cut_idx]
            if item.role == "user" and item.parts and getattr(item.parts[0], "text", None):
                del self.gemini_history[:cut_idx]
                return
            cut_idx += 1

    def _trim_groq_history(self) -> None:
        """Mantém system prompt + janela deslizante recente sem órfãos de tool_call."""
        if len(self.groq_history) <= MAX_HISTORY_MESSAGES + 1:
            return

        cut_idx = len(self.groq_history) - MAX_HISTORY_MESSAGES
        while cut_idx < len(self.groq_history):
            if self.groq_history[cut_idx].get("role") == "user":
                self.groq_history = [self.groq_history[0]] + self.groq_history[cut_idx:]
                return
            cut_idx += 1

    def _call_with_retry(self, func, max_retries: int = 3):
        """Executa chamadas à API com backoff para falhas transitórias e tool_use_failed."""
        delay = 1.5
        for attempt in range(1, max_retries + 1):
            try:
                return func()
            except Exception as e:
                err_str = str(e)
                if "PerDay" in err_str:
                    raise

                if "tool_use_failed" in err_str and attempt < max_retries:
                    logger.warning(
                        "Groq gerou tool_call malformada (tentativa %d/%d). Reexecutando...",
                        attempt,
                        max_retries,
                    )
                    time.sleep(0.35)
                    continue

                is_transient = any(
                    code in err_str for code in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED")
                )
                if is_transient and attempt < max_retries:
                    logger.warning(
                        "Falha transitória na tentativa %d/%d. Nova tentativa em %.1fs.",
                        attempt,
                        max_retries,
                        delay,
                    )
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise

    @staticmethod
    def _format_clean_error(error: Exception) -> str:
        """Converte exceções técnicas em respostas curtas e naturais para terminal e TTS."""
        err_str = str(error)

        if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
            if "PerDay" in err_str:
                return "Senhor, atingimos o limite diário gratuito da API. Aguarde a renovação da cota ou utilize um provedor alternativo."
            return "Senhor, atingimos o limite temporário de requisições por minuto. Tente novamente em alguns segundos."

        if "503" in err_str or "UNAVAILABLE" in err_str:
            return "Senhor, os servidores neurais estão sobrecarregados no momento. Tente novamente em alguns segundos."

        if "tool_use_failed" in err_str:
            return "Senhor, o modelo secundário falhou ao formatar o comando da ferramenta. Tente reformular a solicitação."

        if any(code in err_str for code in ("401", "403", "API_KEY_INVALID", "invalid_api_key", "authentication")):
            return "Senhor, a chave de autenticação da API foi recusada. Verifique suas credenciais no arquivo de ambiente."

        if any(code in err_str for code in ("404", "NOT_FOUND", "model_not_found")):
            return "Senhor, o modelo de linguagem configurado não está disponível no servidor."

        if any(code in err_str for code in ("ConnectError", "ConnectionError", "Timeout", "timed out", "getaddrinfo", "NameResolutionError")):
            return "Senhor, não consegui estabelecer conexão com a rede externa. Verifique o acesso à internet."

        return "Senhor, ocorreu uma falha inesperada na comunicação neural. Os detalhes técnicos foram registrados no log do sistema."

    def _build_gemini_config(self, use_thinking_budget: bool = True) -> types.GenerateContentConfig:
        kwargs = {
            "system_instruction": self.system_prompt,
            "temperature": 0.7,
            "max_output_tokens": self.max_output_tokens,
            "tools": AVAILABLE_TOOLS,
            "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
        }
        if use_thinking_budget:
            kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=self.thinking_budget)
        return types.GenerateContentConfig(**kwargs)

    def _generate_gemini_fast(self):
        """Chama o Gemini com thinking_budget=0 e failover rápido quando há provedor secundário."""
        retries = 1 if self._has_fallback() else 3
        try:
            return self._call_with_retry(
                lambda: self.gemini_client.models.generate_content(
                    model=self.gemini_model,
                    contents=self.gemini_history,
                    config=self._build_gemini_config(use_thinking_budget=True),
                ),
                max_retries=retries,
            )
        except Exception as e:
            err_lower = str(e).lower()
            if "thinking" in err_lower and ("400" in err_lower or "invalid" in err_lower or "not supported" in err_lower):
                logger.info("Modelo %s não suporta thinking_budget; executando sem thinking_config.", self.gemini_model)
                return self._call_with_retry(
                    lambda: self.gemini_client.models.generate_content(
                        model=self.gemini_model,
                        contents=self.gemini_history,
                        config=self._build_gemini_config(use_thinking_budget=False),
                    ),
                    max_retries=retries,
                )
            raise

    def _think_gemini(self, user_input: str) -> str:
        self._trim_gemini_history()
        checkpoint = len(self.gemini_history)
        self.gemini_history.append(
            types.Content(role="user", parts=[types.Part(text=user_input)])
        )

        try:
            response = self._generate_gemini_fast()

            while response.function_calls:
                model_content = response.candidates[0].content
                self.gemini_history.append(model_content)

                tool_response_parts = []
                for fc in response.function_calls:
                    args = dict(fc.args) if fc.args else {}
                    print(f"  [SISTEMA -> TOOL]: executando {fc.name}({json.dumps(args, ensure_ascii=False)})")
                    logger.info("Tool executada (Gemini): %s(%s)", fc.name, json.dumps(args, ensure_ascii=False))
                    result = execute_tool(fc.name, args)
                    tool_response_parts.append(
                        types.Part.from_function_response(
                            name=fc.name,
                            response=result,
                        )
                    )

                self.gemini_history.append(
                    types.Content(role="user", parts=tool_response_parts)
                )

                response = self._generate_gemini_fast()

            reply = (response.text or "").strip()
            self.gemini_history.append(
                types.Content(role="model", parts=[types.Part(text=reply)])
            )
            return reply

        except Exception:
            del self.gemini_history[checkpoint:]
            raise

    def _think_groq(self, user_input: str) -> str:
        self._trim_groq_history()
        checkpoint = len(self.groq_history)
        self.groq_history.append({"role": "user", "content": user_input})
        retries = 1 if self._has_fallback() else 3

        try:
            completion = self._call_with_retry(
                lambda: self.groq_client.chat.completions.create(
                    model=self.groq_model,
                    messages=self.groq_history,
                    tools=GROQ_TOOLS_SCHEMA,
                    tool_choice="auto",
                    temperature=0.7,
                    max_tokens=self.max_output_tokens,
                ),
                max_retries=retries,
            )

            message = completion.choices[0].message

            while message.tool_calls:
                assistant_msg = {
                    "role": "assistant",
                    "content": message.content or "",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments,
                            },
                        }
                        for tc in message.tool_calls
                    ],
                }
                self.groq_history.append(assistant_msg)

                for tc in message.tool_calls:
                    args = json.loads(tc.function.arguments or "{}")
                    print(f"  [SISTEMA -> TOOL]: executando {tc.function.name}({json.dumps(args, ensure_ascii=False)})")
                    logger.info("Tool executada (Groq): %s(%s)", tc.function.name, json.dumps(args, ensure_ascii=False))
                    result = execute_tool(tc.function.name, args)
                    self.groq_history.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": json.dumps(result, ensure_ascii=False),
                        }
                    )

                completion = self._call_with_retry(
                    lambda: self.groq_client.chat.completions.create(
                        model=self.groq_model,
                        messages=self.groq_history,
                        tools=GROQ_TOOLS_SCHEMA,
                        tool_choice="auto",
                        temperature=0.7,
                        max_tokens=self.max_output_tokens,
                    ),
                    max_retries=retries,
                )
                message = completion.choices[0].message

            reply = (message.content or "").strip()
            self.groq_history.append({"role": "assistant", "content": reply})
            return reply

        except Exception:
            del self.groq_history[checkpoint:]
            raise

    def think(self, user_input: str) -> str:
        """Processa a entrada do usuário, persiste turnos e aciona failover bidirecional sincronizado."""
        start_time = time.perf_counter()
        primary = ("groq" if self.groq_client else "gemini") if self.provider == "auto" else self.provider

        if self.memory_store and self.session_id:
            stats = self.memory_store.get_session_stats(self.session_id)
            if stats and stats["message_count"] > 0 and self.memory_store.is_session_stale(stats, self.session_stale_seconds):
                self.reset_memory()
            else:
                self._refresh_system_prompt()

        try:
            if primary == "gemini":
                if self.groq_client and time.monotonic() < self.gemini_cooldown_until:
                    self._sync_provider_history_from_store("groq")
                    fallback_start = time.perf_counter()
                    reply = self._think_groq(user_input)
                    latency_ms = (time.perf_counter() - fallback_start) * 1000
                    self.last_provider = "groq"
                    self._persist_turn(user_input, reply, "groq")
                    record_llm_call("groq", self.groq_model, latency_ms, used_fallback=True, failed=False)
                    print(f"  [LATÊNCIA]: {latency_ms:.0f} ms (GROQ / {self.groq_model})")
                    return reply

                try:
                    self._sync_provider_history_from_store("gemini")
                    reply = self._think_gemini(user_input)
                    latency_ms = (time.perf_counter() - start_time) * 1000
                    self.last_provider = "gemini"
                    self._persist_turn(user_input, reply, "gemini")
                    record_llm_call("gemini", self.gemini_model, latency_ms, used_fallback=False, failed=False)
                    print(f"  [LATÊNCIA]: {latency_ms:.0f} ms (GEMINI / {self.gemini_model})")
                    return reply
                except Exception as e:
                    err_str = str(e)
                    should_fallback = any(
                        code in err_str for code in ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE")
                    )
                    if should_fallback and self.groq_client:
                        cooldown_sec = 3600.0 if "PerDay" in err_str else 60.0
                        self.gemini_cooldown_until = time.monotonic() + cooldown_sec
                        logger.warning("Failover acionado (Gemini -> Groq/%s): %s", self.groq_model, e)
                        print(f"  [SISTEMA -> FALLBACK]: Alternando para Groq ({self.groq_model})...")
                        self._sync_provider_history_from_store("groq")
                        fallback_start = time.perf_counter()
                        reply = self._think_groq(user_input)
                        latency_ms = (time.perf_counter() - fallback_start) * 1000
                        self.last_provider = "groq"
                        self._persist_turn(user_input, reply, "groq")
                        record_llm_call("groq", self.groq_model, latency_ms, used_fallback=True, failed=False)
                        print(f"  [LATÊNCIA]: {latency_ms:.0f} ms (GROQ / {self.groq_model})")
                        return reply
                    raise

            # Primário: Groq (baixa latência LPU) com failover automático para Gemini
            if self.gemini_client and time.monotonic() < self.groq_cooldown_until:
                self._sync_provider_history_from_store("gemini")
                fallback_start = time.perf_counter()
                reply = self._think_gemini(user_input)
                latency_ms = (time.perf_counter() - fallback_start) * 1000
                self.last_provider = "gemini"
                self._persist_turn(user_input, reply, "gemini")
                record_llm_call("gemini", self.gemini_model, latency_ms, used_fallback=True, failed=False)
                print(f"  [LATÊNCIA]: {latency_ms:.0f} ms (GEMINI / {self.gemini_model})")
                return reply

            try:
                self._sync_provider_history_from_store("groq")
                reply = self._think_groq(user_input)
                latency_ms = (time.perf_counter() - start_time) * 1000
                self.last_provider = "groq"
                self._persist_turn(user_input, reply, "groq")
                record_llm_call("groq", self.groq_model, latency_ms, used_fallback=False, failed=False)
                print(f"  [LATÊNCIA]: {latency_ms:.0f} ms (GROQ / {self.groq_model})")
                return reply
            except Exception as e:
                err_str = str(e)
                should_fallback = any(
                    code in err_str for code in ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE", "tool_use_failed")
                )
                if should_fallback and self.gemini_client:
                    self.groq_cooldown_until = time.monotonic() + 60.0
                    logger.warning("Failover acionado (Groq -> Gemini/%s): %s", self.gemini_model, e)
                    print(f"  [SISTEMA -> FALLBACK]: Alternando para Gemini ({self.gemini_model})...")
                    self._sync_provider_history_from_store("gemini")
                    fallback_start = time.perf_counter()
                    reply = self._think_gemini(user_input)
                    latency_ms = (time.perf_counter() - fallback_start) * 1000
                    self.last_provider = "gemini"
                    self._persist_turn(user_input, reply, "gemini")
                    record_llm_call("gemini", self.gemini_model, latency_ms, used_fallback=True, failed=False)
                    print(f"  [LATÊNCIA]: {latency_ms:.0f} ms (GEMINI / {self.gemini_model})")
                    return reply
                raise

        except Exception as e:
            latency_ms = (time.perf_counter() - start_time) * 1000
            record_llm_call(primary, "error", latency_ms, used_fallback=False, failed=True)
            logger.error("Falha na comunicação neural (provedor=%s): %s", primary, e, exc_info=True)
            return self._format_clean_error(e)

    def reset_memory(self) -> dict[str, Any]:
        """Vira a página da sessão atual (arquivando se relevante) sem apagar fatos nem páginas antigas."""
        logger.info("Rotacionando sessão de chat (preservando memória persistente).")
        archive_result = self.archive_current_session()
        if self.memory_store:
            new_session = self.memory_store.create_session()
            self.session_id = new_session["id"]
        self._refresh_system_prompt()
        self._load_messages_into_histories([])
        self._latest_msg_id = 0
        self._provider_last_msg_id = {"gemini": 0, "groq": 0}
        return archive_result

    def close(self) -> None:
        """Encerra conexões HTTP preservando a sessão ativa para retomada após reinício."""
        if self.gemini_client and hasattr(self.gemini_client, "close"):
            self.gemini_client.close()
        logger.info("Sessão do JarvisBrain encerrada (sessão ativa mantida em disco).")
