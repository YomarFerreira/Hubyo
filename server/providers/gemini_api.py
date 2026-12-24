"""Google Gemini REST API adapter (TransportType.API) — uses AI Studio key, no CLI needed."""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request

from server.providers.base import (
    NO_MODEL,
    DiagnosticResult,
    ModelInfo,
    RESTAdapter,
    _measure,
    _read_http_error,
)

_PROVIDER  = "google"
_TRANSPORT = "api"

# So modelos de conversa: ficam de fora voz, imagem, musica, video, transcricao, robotica etc.
_GEMINI_INCLUDE_RE = re.compile(r"^(gemini|gemma)-", re.IGNORECASE)
_GEMINI_EXCLUDE_RE = re.compile(
    r"(embedding|robotics|veo|imagen|tts|transcribe|computer-use|vision$|-image|nano-banana)",
    re.IGNORECASE,
)

_gemini_model_cache: tuple[float, list[ModelInfo]] | None = None
_MODEL_CACHE_TTL = 300


def _fetch_gemini_models(api_key: str) -> list[ModelInfo]:
    """Consulta /v1beta/models e retorna os modelos que suportam generateContent."""
    global _gemini_model_cache
    now = time.monotonic()
    if _gemini_model_cache and now - _gemini_model_cache[0] < _MODEL_CACHE_TTL:
        return _gemini_model_cache[1]

    try:
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}&pageSize=1000"
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())

        models: list[ModelInfo] = []
        for m in data.get("models", []):
            if "generateContent" not in m.get("supportedGenerationMethods", []):
                continue
            mid = m["name"].split("/")[-1]
            if not _GEMINI_INCLUDE_RE.match(mid):
                continue
            if _GEMINI_EXCLUDE_RE.search(mid):
                continue
            models.append(ModelInfo(mid, m.get("displayName") or mid))

        models.sort(key=_newest_first)

        if models:
            _gemini_model_cache = (now, models)
            return models
    except Exception as exc:
        print(f"[gemini] nao foi possivel buscar a lista de modelos: {type(exc).__name__}", flush=True)

    return []


def _newest_first(m: ModelInfo) -> tuple:
    """gemini antes de gemma; nomes sem versao (ex.: "latest") primeiro, depois a versao mais nova."""
    version = re.match(r"[a-z]+-(\d+(?:\.\d+)*)(?:-|$)", m.id, re.IGNORECASE)
    numbers = tuple(-int(n) for n in f"{version.group(1)}.0".split(".")[:2]) if version else ()
    return (m.id.startswith("gemma"), numbers, m.id)


def _gemini_url(model: str, endpoint: str = "generateContent", ver: str = "v1beta") -> str:
    api_key = os.environ.get("GEMINI_API_KEY", "")
    return f"https://generativelanguage.googleapis.com/{ver}/models/{model}:{endpoint}?key={api_key}"


class GeminiApiAdapter(RESTAdapter):
    provider = "google"
    supports_model_discovery = True

    @classmethod
    def key_env(cls) -> str:
        return "GEMINI_API_KEY"

    def execute(self, prompt: str, model: str | None, timeout: int = 120, max_tokens: int = 8192) -> str:
        """Calls Gemini generateContent. Raises urllib.error.HTTPError on HTTP failures."""
        api_key = os.environ.get("GEMINI_API_KEY", "")
        if not api_key:
            raise ValueError("GEMINI_API_KEY não configurada")

        model_id = self.first_model(model)
        if not model_id:
            raise ValueError(NO_MODEL)
        payload = json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": max_tokens},
        }).encode()

        def _do(url: str) -> str:
            req = urllib.request.Request(
                url, data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read())
            parts = (
                data.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])
            )
            return "".join(p.get("text", "") for p in parts).strip()

        return _do(_gemini_url(model_id))

    def test_connection(self, cli_path: str | None = None) -> DiagnosticResult:
        api_key = os.environ.get("GEMINI_API_KEY", "")
        if not api_key:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message="GEMINI_API_KEY não configurada.",
                error_code="API_KEY_MISSING",
                suggestion="Acesse aistudio.google.com → Get API Key → Create API Key e cole acima.",
            )

        auth_method = "api_key"

        def _fetch():
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}&pageSize=10",
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read())

        try:
            _, latency_ms = _measure(_fetch)
            discovered = _fetch_gemini_models(api_key)
            return DiagnosticResult(
                ok=True, provider=_PROVIDER, transport=_TRANSPORT,
                message="Conexão estabelecida ✓",
                error_code="OK",
                latency_ms=latency_ms,
                auth_method=auth_method,
                api_version="v1beta",
                model_used=discovered[0].id if discovered else None,
                models_available=[m.id for m in discovered[:5]],
            )
        except urllib.error.HTTPError as exc:
            body = _read_http_error(exc)
            if exc.code in (401, 403):
                return DiagnosticResult(
                    ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                    message="API Key do Gemini inválida ou sem permissão (HTTP 401/403).",
                    error_code="API_KEY_INVALID",
                    suggestion="Crie outra chave em aistudio.google.com → Get API Key e cole em API Key.",
                    auth_method=auth_method, technical_detail=body,
                )
            if exc.code == 429:
                return DiagnosticResult(
                    ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                    message="Rate limit atingido no Gemini. Aguarde antes de testar novamente.",
                    error_code="RATE_LIMIT", technical_detail=body,
                )
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message=f"Erro HTTP {exc.code} ao conectar com o Gemini.",
                error_code=f"HTTP_{exc.code}",
                suggestion="Verifique status.cloud.google.com",
                technical_detail=body,
            )
        except TimeoutError:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message="Timeout ao conectar com o Gemini.",
                error_code="TIMEOUT",
                suggestion="Verifique sua conexão com a internet.",
            )
        except Exception as exc:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message=f"Erro de rede: {type(exc).__name__}",
                error_code="NETWORK_ERROR",
                suggestion="Verifique sua conexão com a internet.",
                technical_detail=repr(exc),
            )

    def list_models(self) -> list[ModelInfo]:
        api_key = os.environ.get("GEMINI_API_KEY", "")
        if api_key:
            return _fetch_gemini_models(api_key)
        return []
