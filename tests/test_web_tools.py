import io
import json
from unittest.mock import MagicMock, patch

import pytest

from src.tools.web_tools import fetch_web_page, search_web


def test_search_web_rejects_empty_query():
    res = search_web("   ")
    assert res["status"] == "error"


def test_search_web_uses_ddgs_and_clamps_results():
    fake_items = [
        {"title": f"Resultado {i}", "href": f"https://example.com/{i}", "body": "Resumo curto do item."}
        for i in range(12)
    ]

    class FakeDDGS:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def text(self, query, region=None, safesearch=None, max_results=5):
            return fake_items[:max_results]

    with patch("src.tools.web_tools._get_ddgs_class", return_value=FakeDDGS):
        res = search_web("cotação dólar hoje", max_results=20)

    assert res["status"] == "ok"
    assert res["engine"] == "ddgs"
    assert res["count"] == 8
    assert len(res["results"]) == 8


def test_search_web_falls_back_to_instant_answer_api():
    fake_payload = json.dumps(
        {
            "Heading": "Python",
            "AbstractText": "Python é uma linguagem de programação de alto nível.",
            "AbstractURL": "https://www.python.org/",
            "RelatedTopics": [],
        }
    ).encode("utf-8")

    fake_resp = MagicMock()
    fake_resp.read.return_value = fake_payload
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.__exit__.return_value = False

    with (
        patch("src.tools.web_tools._search_via_ddgs", side_effect=RuntimeError("DDGS indisponível")),
        patch("src.tools.web_tools.urlopen", return_value=fake_resp),
    ):
        res = search_web("Python", max_results=3)

    assert res["status"] == "ok"
    assert res["engine"] == "duckduckgo_instant_answer"
    assert res["count"] == 1
    assert res["results"][0]["title"] == "Python"


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "file:///C:/Windows/System32/drivers/etc/hosts",
        "javascript:alert(1)",
        "ftp://ftp.example.com/file.txt",
        "http://localhost:8000/admin",
        "http://127.0.0.1:8080",
        "http://192.168.1.1",
        "http://10.0.0.5",
        "http://169.254.169.254/latest/meta-data/",
        "http://router.local",
    ],
)
def test_fetch_web_page_blocks_unsafe_schemes_and_ssrf(bad_url):
    res = fetch_web_page(bad_url)
    assert res["status"] == "blocked"


def test_fetch_web_page_blocks_dns_resolving_to_private_ip():
    fake_addr_info = [(2, 1, 6, "", ("192.168.0.50", 80))]
    with patch("src.tools.web_tools.socket.getaddrinfo", return_value=fake_addr_info):
        res = fetch_web_page("http://intranet.empresa.com")
    assert res["status"] == "blocked"


def test_fetch_web_page_extracts_clean_text_and_truncates():
    html_doc = (
        "<html><head><title>Notícia Teste</title>"
        "<style>body { color: red; }</style></head>"
        "<body><nav>Menu oculto</nav>"
        "<script>console.log('ignorar');</script>"
        "<main><p>" + ("Conteúdo relevante da página. " * 40) + "</p></main>"
        "</body></html>"
    ).encode("utf-8")

    fake_headers = MagicMock()
    fake_headers.get.return_value = "text/html; charset=utf-8"
    fake_headers.get_content_charset.return_value = "utf-8"

    fake_resp = MagicMock()
    fake_resp.geturl.return_value = "https://example.com/artigo"
    fake_resp.headers = fake_headers
    fake_resp.read.side_effect = io.BytesIO(html_doc).read
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.__exit__.return_value = False

    public_addr_info = [(2, 1, 6, "", ("93.184.216.34", 443))]
    with (
        patch("src.tools.web_tools.socket.getaddrinfo", return_value=public_addr_info),
        patch("src.tools.web_tools.urlopen", return_value=fake_resp),
    ):
        res = fetch_web_page("https://example.com/artigo", max_chars=350)

    assert res["status"] == "ok"
    assert res["title"] == "Notícia Teste"
    assert "Conteúdo relevante da página." in res["content"]
    assert "Menu oculto" not in res["content"]
    assert "console.log" not in res["content"]
    assert res["truncated"] is True
    assert len(res["content"]) <= 350


def test_fetch_web_page_blocks_redirect_to_private_ip():
    fake_headers = MagicMock()
    fake_headers.get.return_value = "text/html"
    fake_headers.get_content_charset.return_value = "utf-8"

    fake_resp = MagicMock()
    fake_resp.geturl.return_value = "http://127.0.0.1:9000/secret"
    fake_resp.headers = fake_headers
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.__exit__.return_value = False

    public_addr_info = [(2, 1, 6, "", ("93.184.216.34", 443))]
    with (
        patch("src.tools.web_tools.socket.getaddrinfo", return_value=public_addr_info),
        patch("src.tools.web_tools.urlopen", return_value=fake_resp),
    ):
        res = fetch_web_page("https://example.com/redirect")

    assert res["status"] == "blocked"
