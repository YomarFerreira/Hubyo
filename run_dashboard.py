"""Sobe o dashboard do hub. Use este script em vez de chamar 'uvicorn' direto: ele garante
que a raiz do projeto entra no sys.path, nao importa de onde/como for executado
(evita o ModuleNotFoundError: No module named 'server' que pode ocorrer com o subprocesso
de reload do uvicorn no Windows)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import uvicorn

from server.config import load_settings

if __name__ == "__main__":
    settings = load_settings()
    uvicorn.run(
        "server.web_app:app",
        host="0.0.0.0",
        port=settings.dashboard_port,
        reload=True,
        reload_dirs=[str(ROOT / "server"), str(ROOT / "static")],
        app_dir=str(ROOT),
    )
