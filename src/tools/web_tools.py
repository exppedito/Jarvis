import ipaddress
import json
import re
import socket
from html.parser import HTMLParser
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote_plus, urlparse
from urllib.request import Request, urlopen

from src.utils.logger import get_logger

logger = get_logger("jarvis.tools.web")

_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) JarvisAssistant/2.0"
_MAX_DOWNLOAD_BYTES = 262_144  # 256 KB max em RAM por página
_BLOCKED_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "ip6-localhost",
        "ip6-loopback",
        "0.0.0.0",
    }
)
_IGNORED_HTML_TAGS: frozenset[str] = frozenset(
    {
        "script",
        "style",
        "noscript",
        "svg",
        "canvas",
        "iframe",
        "nav",
        "footer",
        "header",
        "aside",
    }
)


class _ReadableHTMLParser(HTMLParser):
    """Extrai texto legível e título de HTML ignorando scripts, estilos e blocos de navegação."""

    def __init__(self) -> None:
        super().__init__()
        self._ignore_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower in _IGNORED_HTML_TAGS:
            self._ignore_depth += 1
        elif tag_lower == "title" and self._ignore_depth == 0:
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if tag_lower in _IGNORED_HTML_TAGS and self._ignore_depth > 0:
            self._ignore_depth -= 1
        elif tag_lower == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._ignore_depth > 0:
            return
        cleaned = data.strip()
        if not cleaned:
            return
        if self._in_title:
            self.title_parts.append(cleaned)
        else:
            self.text_parts.append(cleaned)


def _is_blocked_ip(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _validate_public_http_url(url: str) -> tuple[bool, str]:
    """Valida esquema http/https e bloqueia destinos locais ou privados (proteção SSRF)."""
    if not isinstance(url, str) or not url.strip():
        return False, "URL vazia ou inválida."

    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return False, f"Esquema '{parsed.scheme or 'vazio'}' não permitido. Use http:// ou https://."

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        return False, "URL inválida: host ausente."

    if (
        hostname in _BLOCKED_HOSTNAMES
        or hostname.endswith(".local")
        or hostname.endswith(".internal")
        or hostname.endswith(".localhost")
    ):
        return False, "Acesso a endereços locais ou de rede interna bloqueado por segurança."

    try:
        ipaddress.ip_address(hostname)
        if _is_blocked_ip(hostname):
            return False, "Acesso a endereço IP privado ou reservado bloqueado por segurança."
        return True, ""
    except ValueError:
        pass

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        addr_info = socket.getaddrinfo(hostname, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return False, f"Não foi possível resolver o domínio '{hostname}'."

    if not addr_info:
        return False, f"Nenhum endereço IP encontrado para '{hostname}'."

    for entry in addr_info:
        resolved_ip = entry[4][0]
        if _is_blocked_ip(resolved_ip):
            return False, "Destino resolve para endereço IP privado ou reservado (bloqueado)."

    return True, ""


def _truncate_text(text: str, limit: int) -> tuple[str, bool]:
    normalized = re.sub(r"\s+", " ", text).strip()
    if len(normalized) <= limit:
        return normalized, False
    return normalized[: limit - 3].rstrip() + "...", True


def _get_ddgs_class() -> Any:
    try:
        from ddgs import DDGS

        return DDGS
    except ImportError:
        from duckduckgo_search import DDGS

        return DDGS


def _search_via_ddgs(query: str, max_results: int) -> list[dict[str, str]]:
    ddgs_cls = _get_ddgs_class()
    results: list[dict[str, str]] = []
    with ddgs_cls() as ddgs:
        raw_items = ddgs.text(query, region="br-pt", safesearch="moderate", max_results=max_results)
        for item in raw_items or []:
            title, _ = _truncate_text(str(item.get("title", "")), 120)
            snippet, _ = _truncate_text(str(item.get("body", "")), 260)
            href = str(item.get("href", "")).strip()
            if title or snippet:
                results.append({"title": title, "url": href, "snippet": snippet})
    return results


def _search_via_instant_answer(query: str, max_results: int) -> list[dict[str, str]]:
    api_url = (
        f"https://api.duckduckgo.com/?q={quote_plus(query)}"
        "&format=json&no_html=1&skip_disambig=1"
    )
    req = Request(api_url, headers={"User-Agent": _USER_AGENT})
    with urlopen(req, timeout=8) as resp:
        payload = json.loads(resp.read(_MAX_DOWNLOAD_BYTES).decode("utf-8", errors="replace"))

    results: list[dict[str, str]] = []
    abstract = str(payload.get("AbstractText", "")).strip()
    abstract_url = str(payload.get("AbstractURL", "")).strip()
    heading = str(payload.get("Heading", query)).strip()
    if abstract:
        snippet, _ = _truncate_text(abstract, 260)
        results.append({"title": heading, "url": abstract_url, "snippet": snippet})

    for topic in payload.get("RelatedTopics", []):
        if len(results) >= max_results:
            break
        if isinstance(topic, dict) and "Text" in topic:
            snippet, _ = _truncate_text(str(topic.get("Text", "")), 260)
            first_url = str(topic.get("FirstURL", "")).strip()
            if snippet:
                results.append({"title": snippet[:60], "url": first_url, "snippet": snippet})

    return results[:max_results]


def search_web(query: str, max_results: int = 5) -> dict[str, Any]:
    """Pesquisa informações atualizadas na internet a custo zero.

    Args:
        query: Termo, pergunta ou assunto para pesquisar na web.
        max_results: Número máximo de resultados retornados (entre 1 e 8).
    """
    if not isinstance(query, str) or not query.strip():
        return {"status": "error", "message": "Informe um termo de pesquisa válido."}

    clean_query = query.strip()[:300]
    limit = max(1, min(int(max_results), 8))

    try:
        items = _search_via_ddgs(clean_query, limit)
        engine = "ddgs"
    except Exception as ddgs_err:
        logger.warning("Busca primária DDGS falhou (%s). Tentando fallback Instant Answer.", ddgs_err)
        try:
            items = _search_via_instant_answer(clean_query, limit)
            engine = "duckduckgo_instant_answer"
        except Exception as fallback_err:
            logger.error("Falha na busca web para '%s': %s", clean_query, fallback_err, exc_info=True)
            return {
                "status": "error",
                "query": clean_query,
                "message": "Não foi possível consultar a internet no momento.",
            }

    logger.info("Pesquisa web concluída (query='%s', engine=%s, resultados=%d)", clean_query, engine, len(items))
    return {
        "status": "ok",
        "query": clean_query,
        "engine": engine,
        "count": len(items),
        "results": items,
    }


def fetch_web_page(url: str, max_chars: int = 1500) -> dict[str, Any]:
    """Lê e extrai o texto principal limpo de uma página web pública (http/https).

    Args:
        url: Endereço completo http:// ou https:// da página web a ser lida.
        max_chars: Limite máximo de caracteres do conteúdo extraído (entre 300 e 3000).
    """
    is_valid, reason = _validate_public_http_url(url)
    if not is_valid:
        logger.warning("Leitura web bloqueada (url='%s'): %s", url, reason)
        return {"status": "blocked", "url": str(url), "message": reason}

    clean_url = url.strip()
    char_limit = max(300, min(int(max_chars), 3000))
    req = Request(clean_url, headers={"User-Agent": _USER_AGENT})

    try:
        with urlopen(req, timeout=8) as resp:
            final_url = resp.geturl()
            final_ok, final_reason = _validate_public_http_url(final_url)
            if not final_ok:
                logger.warning("Redirecionamento SSRF bloqueado (final_url='%s'): %s", final_url, final_reason)
                return {"status": "blocked", "url": final_url, "message": final_reason}

            content_type = resp.headers.get("Content-Type", "").lower()
            allowed_types = ("text/html", "text/plain", "application/json", "application/xml", "text/markdown")
            if content_type and not any(t in content_type for t in allowed_types):
                return {
                    "status": "unsupported_content",
                    "url": final_url,
                    "message": f"Tipo de conteúdo não textual não suportado ({content_type}).",
                }

            raw_bytes = resp.read(_MAX_DOWNLOAD_BYTES)
            charset = resp.headers.get_content_charset() or "utf-8"
            decoded = raw_bytes.decode(charset, errors="replace")

        if "text/html" in content_type or "<html" in decoded[:500].lower():
            parser = _ReadableHTMLParser()
            parser.feed(decoded)
            title, _ = _truncate_text(" ".join(parser.title_parts), 140)
            extracted_raw = " ".join(parser.text_parts)
        else:
            title = urlparse(final_url).netloc
            extracted_raw = decoded

        content, truncated = _truncate_text(extracted_raw, char_limit)
        logger.info("Página web lida com sucesso (url='%s', chars=%d, truncated=%s)", final_url, len(content), truncated)
        return {
            "status": "ok",
            "url": final_url,
            "title": title,
            "content": content,
            "truncated": truncated,
        }
    except (HTTPError, URLError, TimeoutError, OSError) as net_err:
        logger.warning("Erro ao acessar URL '%s': %s", clean_url, net_err)
        return {
            "status": "error",
            "url": clean_url,
            "message": f"Falha ao acessar a página ({net_err}).",
        }
