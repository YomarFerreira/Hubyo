"""Google Gemini REST API adapter (TransportType.API) — uses AI Studio key, no CLI needed."""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request

from server.providers.base import (
    DiagnosticResult,
    ModelInfo,
    RESTAdapter,
    _measure,
    _read_http_error,
)

_GEMINI_DEFAULT = "gemini-2.0-flash"
_PROVIDER  = "google"
_TRANSPORT = "api"

# Só queremos modelos de texto (gemini-X.Y-flash/pro e gemma).
# Excluimos: robotics, embedding, TTS, visao, musica (lyria), video (veo),
# imagens (imagen) e modelos experimentais/preview.
_GEMINI_INCLUDE_RE = re.compile(
    r"^(gemini-\d|gemma-)",
    re.IGNORECASE,
)
_GEMINI_EXCLUDE_RE = re.compile(
    r"(embedding|aqa|robotics|lyria|veo|imagen|tts|vision$|"
    r"-image|-preview|-exp-|nano-banana|-001$|-002$|gemini-1\.0)",
    re.IGNORECASE,
)

# Descrições para modelos conhecidos
_GEMINI_LABELS: dict[str, str] = {
    "gemini-2.5-pro":        "Gemini 2.5 Pro — mais capaz",
    "gemini-2.5-flash":      "Gemini 2.5 Flash — equilibrado",
    "gemini-2.5-flash-lite": "Gemini 2.5 Flash Lite — rápido",
    "gemini-2.0-flash":      "Gemini 2.0 Flash",
    "gemini-2.0-flash-lite": "Gemini 2.0 Flash Lite",
    "gemini-1.5-pro":        "Gemini 1.5 Pro",
    "gemini-1.5-flash":      "Gemini 1.5 Flash",
    "gemini-1.5-flash-8b":   "Gemini 1.5 Flash 8B — econômico",
}

# Fallback estático para quando a API não está acessível
_GEMINI_FALLBACK = [
    ModelInfo("gemini-2.5-pro",   _GEMINI_LABELS["gemini-2.5-pro"]),
    ModelInfo("gemini-2.5-flash", _GEMINI_LABELS["gemini-2.5-flash"]),
    ModelInfo("gemini-2.0-flash", _GEMINI_LABELS["gemini-2.0-flash"]),
    ModelInfo("gemini-1.5-pro",   _GEMINI_LABELS["gemini-1.5-pro"]),
    ModelInfo("gemini-1.5-flash", _GEMINI_LABELS["gemini-1.5-flash"]),
]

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
            f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}&pageSize=50"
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
            label = _GEMINI_LABELS.get(mid, mid)
            models.append(ModelInfo(mid, label))

        # Ordena: gemini antes de gemma, versões mais novas primeiro dentro de cada família
        def _sort_key(m: ModelInfo) -> tuple:
            is_gemma = m.id.startswith("gemma")
            return (is_gemma, tuple(-int(x) if x.isdigit() else x for x in re.split(r"[\.\-]", m.id)))
        models.sort(key=_sort_key)

        if models:
            _gemini_model_cache = (now, models)
            return models
    except Exception:
        pass

    return _GEMINI_FALLBACK


def _gemini_url(model: str, endpoint: str = "generateContent", ver: str = "v1beta") -> str:
    api_key = os.environ.get("GEMINI_API_KEY", "")
    return f"https://generativelanguage.googleapis.com/{ver}/models/{model}:{endpoint}?key={api_key}"


class GeminiApiAdapter(RESTAdapter):
    provider = "google"
    supports_model_discovery = True  # curated static list (+ live if key is set)

    @classmethod
    def key_env(cls) -> str:
        return "GEMINI_API_KEY"

    def execute(self, prompt: str, model: str | None) -> str:
        """Calls Gemini generateContent. Raises urllib.error.HTTPError on HTTP failures.
        Falls back to gemini-2.0-flash if the configured model returns 404."""
        api_key = os.environ.get("GEMINI_API_KEY", "")
        if not api_key:
            raise ValueError("GEMINI_API_KEY não configurada")

        model_id = model or _GEMINI_DEFAULT
        payload = json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": 8192},
        }).encode()

        def _do(url: str) -> str:
            req = urllib.request.Request(
                url, data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.loads(r.read())
            parts = (
                data.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])
            )
            return "".join(p.get("text", "") for p in parts).strip()

        try:
            return _do(_gemini_url(model_id))
        except urllib.error.HTTPError as e:
            if e.code == 404 and model_id != _GEMINI_DEFAULT:
                print(f"[gemini] modelo '{model_id}' não encontrado, usando fallback '{_GEMINI_DEFAULT}'", flush=True)
                return _do(_gemini_url(_GEMINI_DEFAULT))
            raise

    def test_connection(self) -> DiagnosticResult:
        api_key = os.environ.get("GEMINI_API_KEY", "")
        if not api_key:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message="GEMINI_API_KEY não configurada.",
                error_code="API_KEY_MISSING",
                suggestion="Acesse aistudio.google.com → Get API Key → Create API Key e cole acima.",
            )

        # Detect token type: AQ. prefix = OAuth (expires ~1h), AIza = stable API key
        is_oauth_token = api_key.startswith("AQ.")
        auth_method = "oauth_token" if is_oauth_token else "api_key"

        def _fetch():
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}&pageSize=10",
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read())

        try:
            _, latency_ms = _measure(_fetch)
            discovered = _fetch_gemini_models(api_key)
            auth_note = " (⚠ token OAuth expira em ~1h — prefira usar uma API Key do AI Studio)" if is_oauth_token else ""
            return DiagnosticResult(
                ok=True, provider=_PROVIDER, transport=_TRANSPORT,
                message=f"Conexão estabelecida ✓{auth_note}",
                error_code="OK",
                latency_ms=latency_ms,
                auth_method=auth_method,
                api_version="v1beta",
                model_used=discovered[0].id if discovered else _GEMINI_DEFAULT,
                models_available=[m.id for m in discovered[:5]],
            )
        except urllib.error.HTTPError as exc:
            body = _read_http_error(exc)
            if exc.code in (401, 403):
                if is_oauth_token:
                    return DiagnosticResult(
                        ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                        message="Token OAuth expirado (tokens AQ. expiram em ~1h).",
                        error_code="OAUTH_EXPIRED",
                        suggestion="Use uma API Key do AI Studio (aistudio.google.com → Get API Key) — não expira.",
                        auth_method=auth_method, technical_detail=body,
                    )
                return DiagnosticResult(
                    ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                    message="API Key do Gemini inválida ou sem permissão (HTTP 401/403).",
                    error_code="API_KEY_INVALID",
                    suggestion="Verifique a chave em aistudio.google.com",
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
        return _GEMINI_FALLBACK
