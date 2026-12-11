"""Integração com a WhatsApp Cloud API oficial (Meta)."""
from __future__ import annotations

import hashlib
import hmac
import logging
import ssl
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

log = logging.getLogger(__name__)


def assinatura_valida(app_secret: str, corpo: bytes, cabecalho: str | None) -> bool:
    """Confere o cabeçalho X-Hub-Signature-256 (HMAC-SHA256 do corpo com o App Secret)."""
    if not app_secret or not cabecalho or not cabecalho.startswith("sha256="):
        return False
    esperado = hmac.new(app_secret.encode(), corpo, hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperado, cabecalho.removeprefix("sha256="))


@dataclass(frozen=True)
class MensagemRecebida:
    wamid: str
    phone_number_id: str   # número da empresa que recebeu
    telefone: str          # número do cliente (wa_id)
    nome: str | None
    tipo: str              # text, audio, image, ...
    texto: str


_DESCRICOES = {
    "audio": "[o cliente enviou um áudio]",
    "image": "[o cliente enviou uma imagem]",
    "video": "[o cliente enviou um vídeo]",
    "document": "[o cliente enviou um documento]",
    "sticker": "[o cliente enviou uma figurinha]",
    "location": "[o cliente enviou uma localização]",
}


@dataclass
class FalhaEntrega:
    phone_number_id: str
    telefone_final: str     # só os 4 últimos dígitos (LGPD: o log não guarda o número inteiro)
    codigo: int | None
    titulo: str


def extrair_falhas_de_entrega(payload: dict[str, Any]) -> list[FalhaEntrega]:
    """Status 'failed' que a Meta manda DEPOIS de aceitar o envio (ex.: 130497 bloqueio de país,
    131047 janela de 24 h fechada). Sem isso a falha fica invisível: o envio tinha dado HTTP 200."""
    falhas: list[FalhaEntrega] = []
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            valor = change.get("value") or {}
            pnid = str((valor.get("metadata") or {}).get("phone_number_id", ""))
            for st in valor.get("statuses") or []:
                if st.get("status") != "failed":
                    continue
                erro = (st.get("errors") or [{}])[0]
                codigo = erro.get("code")
                falhas.append(FalhaEntrega(
                    phone_number_id=pnid,
                    telefone_final=str(st.get("recipient_id", ""))[-4:],
                    codigo=int(codigo) if isinstance(codigo, int) or str(codigo).isdigit() else None,
                    titulo=str(erro.get("title") or erro.get("message") or "")[:200],
                ))
    return falhas


def extrair_mensagens(payload: dict[str, Any]) -> list[MensagemRecebida]:
    """Extrai as mensagens de um evento do webhook. Ignora status de entrega e afins."""
    resultado: list[MensagemRecebida] = []
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            valor = change.get("value") or {}
            phone_number_id = str((valor.get("metadata") or {}).get("phone_number_id", ""))
            nomes = {
                c.get("wa_id"): (c.get("profile") or {}).get("name")
                for c in valor.get("contacts") or []
            }
            for m in valor.get("messages") or []:
                tipo = m.get("type", "")
                if tipo == "text":
                    texto = (m.get("text") or {}).get("body", "")
                elif tipo == "button":
                    texto = (m.get("button") or {}).get("text", "")
                elif tipo == "interactive":
                    inter = m.get("interactive") or {}
                    escolha = inter.get("button_reply") or inter.get("list_reply") or {}
                    texto = escolha.get("title", "")
                else:
                    texto = _DESCRICOES.get(tipo, f"[o cliente enviou uma mensagem do tipo {tipo}]")
                if not m.get("id") or not m.get("from") or not phone_number_id:
                    continue
                resultado.append(MensagemRecebida(
                    wamid=str(m["id"]),
                    phone_number_id=phone_number_id,
                    telefone=str(m["from"]),
                    nome=nomes.get(m["from"]),
                    tipo=tipo,
                    texto=texto,
                ))
    return resultado


class Enviador(Protocol):
    def enviar_texto(self, phone_number_id: str, para: str, texto: str) -> bool: ...


class WhatsAppCloud:
    """Envia mensagens de texto pela Cloud API. O token vai no cabeçalho, nunca na URL."""

    def __init__(self, token: str, api_version: str = "v23.0", timeout: float = 15.0,
                 http: httpx.Client | None = None):
        self._token = token
        self._base = f"https://graph.facebook.com/{api_version}"
        # Certificados do sistema operacional (verificação continua ligada). Necessário em redes
        # com antivírus/proxy que inspeciona HTTPS: o Windows confia no certificado deles, a lista
        # embutida do httpx (certifi) não.
        self._http = http or httpx.Client(timeout=timeout, verify=ssl.create_default_context())

    def enviar_texto(self, phone_number_id: str, para: str, texto: str) -> bool:
        if not self._token:
            log.error("WHATSAPP_TOKEN não configurado; mensagem não enviada")
            return False
        try:
            resp = self._http.post(
                f"{self._base}/{phone_number_id}/messages",
                headers={"Authorization": f"Bearer {self._token}"},
                json={
                    "messaging_product": "whatsapp",
                    "to": para,
                    "type": "text",
                    "text": {"body": texto[:4096], "preview_url": False},
                },
            )
        except httpx.HTTPError as e:
            log.error("Falha de rede ao enviar WhatsApp: %s", e)
            return False
        if resp.status_code >= 400:
            # Só o código e a mensagem de erro da Meta: o corpo enviado pode ter dados do cliente.
            try:
                erro = resp.json().get("error") or {}
            except ValueError:
                erro = {}
            log.error("Falha ao enviar WhatsApp (HTTP %s, código %s): %s",
                      resp.status_code, erro.get("code"), str(erro.get("message", ""))[:200])
            return False
        return True
