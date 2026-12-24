"""DeepSeek REST API adapter (TransportType.API) — OpenAI-compatible endpoint, no CLI needed."""
from __future__ import annotations

import json
import os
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

_PROVIDER  = "deepseek"
_TRANSPORT = "api"
_BASE_URL = "https://api.deepseek.com"

_api_model_cache: tuple[float, list[ModelInfo]] | None = None
_MODEL_CACHE_TTL = 300


def _fetch_deepseek_models_api(api_key: str) -> list[ModelInfo]:
    global _api_model_cache
    now = time.monotonic()
    if _api_model_cache and now - _api_model_cache[0] < _MODEL_CACHE_TTL:
        return _api_model_cache[1]
    try:
        req = urllib.request.Request(
            f"{_BASE_URL}/models",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
        models = [
            ModelInfo(m["id"], m["id"])
            for m in data.get("data", [])
            if m.get("id")
        ]
        if models:
            _api_model_cache = (now, models)
            return models
    except Exception:
        pass
    return []


class DeepSeekApiAdapter(RESTAdapter):
    """Adapter REST para a API OpenAI-compatível do DeepSeek.
    Não depende de nenhum CLI — apenas da DEEPSEEK_API_KEY."""
    provider = "deepseek"
    supports_model_discovery = True

    @classmethod
    def key_env(cls) -> str:
        return "DEEPSEEK_API_KEY"

    def execute(self, prompt: str, model: str | None, timeout: int = 120, max_tokens: int = 8192) -> str:
        api_key = os.environ.get("DEEPSEEK_API_KEY", "")
        if not api_key:
            raise ValueError("DEEPSEEK_API_KEY não configurada")

        model_id = self.first_model(model)
        if not model_id:
            raise ValueError(NO_MODEL)

        def _do(mid: str) -> str:
            req = urllib.request.Request(
                f"{_BASE_URL}/chat/completions",
                data=json.dumps({
                    "model": mid,
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": max_tokens,
                    "stream": False,
                }).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read())
            return data["choices"][0]["message"]["content"].strip()

        return _do(model_id)

    def test_connection(self, cli_path: str | None = None) -> DiagnosticResult:
        api_key = os.environ.get("DEEPSEEK_API_KEY", "")
        if not api_key:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message="DEEPSEEK_API_KEY não configurada.",
                error_code="API_KEY_MISSING",
                suggestion="Crie sua chave em platform.deepseek.com/api_keys e cole acima.",
            )

        def _fetch():
            req = urllib.request.Request(
                f"{_BASE_URL}/models",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.read()

        try:
            _, latency_ms = _measure(_fetch)
            discovered = _fetch_deepseek_models_api(api_key)
            return DiagnosticResult(
                ok=True, provider=_PROVIDER, transport=_TRANSPORT,
                message="Conexão estabelecida ✓",
                error_code="OK",
                latency_ms=latency_ms,
                auth_method="api_key",
                api_version="v1",
                model_used=discovered[0].id if discovered else None,
                models_available=[m.id for m in discovered],
            )
        except urllib.error.HTTPError as exc:
            body = _read_http_error(exc)
            if exc.code in (401, 403):
                return DiagnosticResult(
                    ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                    message="API Key DeepSeek inválida ou expirada (HTTP 401/403).",
                    error_code="API_KEY_INVALID",
                    suggestion="Verifique sua chave em platform.deepseek.com/api_keys",
                    auth_method="api_key", technical_detail=body,
                )
            if exc.code == 429:
                return DiagnosticResult(
                    ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                    message="Rate limit atingido no DeepSeek. Aguarde antes de testar novamente.",
                    error_code="RATE_LIMIT", technical_detail=body,
                )
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message=f"Erro HTTP {exc.code} ao conectar com o DeepSeek.",
                error_code=f"HTTP_{exc.code}",
                suggestion="Verifique status.deepseek.com",
                technical_detail=body,
            )
        except TimeoutError:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message="Timeout ao conectar com o DeepSeek.",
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
        api_key = os.environ.get("DEEPSEEK_API_KEY", "")
        if api_key:
            return _fetch_deepseek_models_api(api_key)
        return []
