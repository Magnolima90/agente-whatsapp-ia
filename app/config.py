"""Configuração lida das variáveis de ambiente (.env). Nenhum segredo fica no código."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """Carrega um .env simples (CHAVE=valor) sem sobrescrever o ambiente."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv(BASE_DIR / ".env")


@dataclass(frozen=True)
class Settings:
    # WhatsApp Cloud API (Meta)
    whatsapp_token: str = os.environ.get("WHATSAPP_TOKEN", "")
    whatsapp_app_secret: str = os.environ.get("WHATSAPP_APP_SECRET", "")
    whatsapp_verify_token: str = os.environ.get("WHATSAPP_VERIFY_TOKEN", "")
    whatsapp_api_version: str = os.environ.get("WHATSAPP_API_VERSION", "v23.0")

    # Provedor de IA: "claude" (padrão, para clientes reais) ou "gemini" (testes no plano gratuito)
    ia_provedor: str = os.environ.get("AGENTE_PROVEDOR", "claude").strip().lower()
    gemini_api_key: str = os.environ.get("GEMINI_API_KEY", "")
    gemini_model: str = os.environ.get("GEMINI_MODELO", "gemini-3.5-flash-lite")

    # Claude
    claude_model: str = os.environ.get("AGENTE_MODELO", "claude-opus-5-5")
    claude_effort: str = os.environ.get("AGENTE_ESFORCO", "low")
    claude_max_tokens: int = int(os.environ.get("AGENTE_MAX_TOKENS", "4000"))
    max_tool_rounds: int = int(os.environ.get("AGENTE_MAX_RODADAS", "5"))


    # Painel/administração
    admin_token: str = os.environ.get("ADMIN_TOKEN", "")

    # Armazenamento
    database_path: str = os.environ.get("DATABASE_PATH", str(BASE_DIR / "data" / "agente.db"))
    empresas_dir: str = os.environ.get("EMPRESAS_DIR", str(BASE_DIR / "empresas"))

    # Limites de segurança
    max_body_bytes: int = int(os.environ.get("MAX_BODY_BYTES", str(256 * 1024)))
    max_message_chars: int = int(os.environ.get("MAX_MESSAGE_CHARS", "2000"))


settings = Settings()
