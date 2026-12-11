import json
import os
import time
from google import genai
from google.genai import types
from groq import Groq
from src.brain.prompt import load_system_prompt
from src.tools.registry import AVAILABLE_TOOLS, execute_tool, get_groq_tools_schema
from src.utils.logger import get_logger
from src.utils.metrics import record_llm_call, set_initial_provider

logger = get_logger("jarvis.brain")

MAX_HISTORY_MESSAGES = 8

GROQ_TOOLS_SCHEMA = get_groq_tools_schema()


def _is_configured_key(value: str) -> bool:
    """Verifica se a chave de API informada não é vazia nem placeholder de exemplo."""
    cleaned = value.strip()
    return bool(cleaned) and not cleaned.lower().startswith("sua_chave")


class JarvisBrain:
    """Gerencia a comunicação com o LLM, otimização de latência, fallback, memória e tool calling."""

    def __init__(self):
        self.provider = os.getenv("LLM_PROVIDER", "gemini").lower().strip()
        self.last_provider = self.provider
        self.system_prompt = load_system_prompt()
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

        self._initialize_provider()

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
        """Processa a entrada do usuário, mede latência em tempo real e aciona failover bidirecional."""
        start_time = time.perf_counter()
        primary = ("groq" if self.groq_client else "gemini") if self.provider == "auto" else self.provider

        try:
            if primary == "gemini":
                if self.groq_client and time.monotonic() < self.gemini_cooldown_until:
                    fallback_start = time.perf_counter()
                    reply = self._think_groq(user_input)
                    latency_ms = (time.perf_counter() - fallback_start) * 1000
                    self.last_provider = "groq"
                    record_llm_call("groq", self.groq_model, latency_ms, used_fallback=True, failed=False)
                    print(f"  [LATÊNCIA]: {latency_ms:.0f} ms (GROQ / {self.groq_model})")
                    return reply

                try:
                    reply = self._think_gemini(user_input)
                    latency_ms = (time.perf_counter() - start_time) * 1000
                    self.last_provider = "gemini"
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
                        fallback_start = time.perf_counter()
                        reply = self._think_groq(user_input)
                        latency_ms = (time.perf_counter() - fallback_start) * 1000
                        self.last_provider = "groq"
                        record_llm_call("groq", self.groq_model, latency_ms, used_fallback=True, failed=False)
                        print(f"  [LATÊNCIA]: {latency_ms:.0f} ms (GROQ / {self.groq_model})")
                        return reply
                    raise

            # Primário: Groq (baixa latência LPU) com failover automático para Gemini
            if self.gemini_client and time.monotonic() < self.groq_cooldown_until:
                fallback_start = time.perf_counter()
                reply = self._think_gemini(user_input)
                latency_ms = (time.perf_counter() - fallback_start) * 1000
                self.last_provider = "gemini"
                record_llm_call("gemini", self.gemini_model, latency_ms, used_fallback=True, failed=False)
                print(f"  [LATÊNCIA]: {latency_ms:.0f} ms (GEMINI / {self.gemini_model})")
                return reply

            try:
                reply = self._think_groq(user_input)
                latency_ms = (time.perf_counter() - start_time) * 1000
                self.last_provider = "groq"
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
                    fallback_start = time.perf_counter()
                    reply = self._think_gemini(user_input)
                    latency_ms = (time.perf_counter() - fallback_start) * 1000
                    self.last_provider = "gemini"
                    record_llm_call("gemini", self.gemini_model, latency_ms, used_fallback=True, failed=False)
                    print(f"  [LATÊNCIA]: {latency_ms:.0f} ms (GEMINI / {self.gemini_model})")
                    return reply
                raise

        except Exception as e:
            latency_ms = (time.perf_counter() - start_time) * 1000
            record_llm_call(primary, "error", latency_ms, used_fallback=False, failed=True)
            logger.error("Falha na comunicação neural (provedor=%s): %s", primary, e, exc_info=True)
            return self._format_clean_error(e)

    def reset_memory(self) -> None:
        """Reinicia o histórico da conversa atual."""
        logger.info("Memória de curto prazo reiniciada pelo usuário.")
        self._initialize_provider()

    def close(self) -> None:
        """Encerra o pool de conexões HTTP com segurança ao finalizar."""
        if self.gemini_client and hasattr(self.gemini_client, "close"):
            self.gemini_client.close()
        logger.info("Sessão do JarvisBrain encerrada.")
