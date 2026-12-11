"""Adaptador do Google Gemini com a mesma "cara" do cliente do Claude.

O agente foi escrito para a API do Claude (`client.beta.messages.create`). Este módulo
traduz a chamada para a API do Gemini e devolve a resposta no mesmo formato, para que
a lógica de atendimento (ferramentas, transferência para humano, histórico) seja a mesma
nos dois provedores.

Uso recomendado: TESTES com dados fictícios. No plano gratuito, o Google pode usar o
conteúdo das conversas para melhorar os produtos dele, o que não combina com dados
reais de clientes (LGPD). Para clientes reais, use o Claude ou o plano pago do Gemini.

Sem dependências novas: usa só a biblioteca padrão do Python.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent"

# Motivos de término do Gemini que significam "não vou responder isso".
BLOQUEIOS = {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY", "LANGUAGE"}


class ErroIA(Exception):
    """Falha ao falar com o provedor de IA (rede, chave inválida, limite de uso...)."""


# ---------- objetos de resposta no formato que o agente espera ----------

@dataclass
class Bloco:
    type: str
    text: str = ""
    id: str = ""
    name: str = ""
    input: dict[str, Any] = field(default_factory=dict)
    assinatura: str | None = None  # thoughtSignature do Gemini: precisa voltar junto no histórico

    def to_dict(self) -> dict[str, Any]:
        if self.type == "text":
            d: dict[str, Any] = {"type": "text", "text": self.text}
        else:
            d = {"type": "tool_use", "id": self.id, "name": self.name, "input": self.input}
        if self.assinatura:
            d["gemini_assinatura"] = self.assinatura
        return d


@dataclass
class Uso:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0


@dataclass
class RespostaIA:
    content: list[Bloco]
    stop_reason: str
    usage: Uso


# ---------- tradução Claude -> Gemini ----------

def _schema(s: Any) -> Any:
    """JSON Schema do Claude -> schema OpenAPI aceito pelo Gemini."""
    if isinstance(s, list):
        return [_schema(x) for x in s]
    if not isinstance(s, dict):
        return s
    out: dict[str, Any] = {}
    for k, v in s.items():
        if k in ("additionalProperties", "strict", "$schema"):
            continue
        if k == "type" and isinstance(v, list):
            tipos = [t for t in v if t != "null"]
            out["type"] = tipos[0] if tipos else "string"
            if "null" in v:
                out["nullable"] = True
        elif k == "properties":
            out[k] = {nome: _schema(p) for nome, p in v.items()}
        else:
            out[k] = _schema(v)
    return out


def _texto_system(system: Any) -> str:
    if isinstance(system, str):
        return system
    return "\n\n".join(b.get("text", "") for b in system or [] if b.get("type") == "text")


def _partes(conteudo: Any, nomes_ferramentas: dict[str, str]) -> list[dict[str, Any]]:
    if isinstance(conteudo, str):
        return [{"text": conteudo}] if conteudo else []
    partes: list[dict[str, Any]] = []
    for b in conteudo:
        tipo = b.get("type")
        if tipo == "text" and b.get("text"):
            parte_texto: dict[str, Any] = {"text": b["text"]}
            if b.get("gemini_assinatura"):
                parte_texto["thoughtSignature"] = b["gemini_assinatura"]
            partes.append(parte_texto)
        elif tipo == "tool_use":
            nomes_ferramentas[b["id"]] = b["name"]
            parte: dict[str, Any] = {"functionCall": {"name": b["name"], "args": b.get("input") or {}}}
            if b.get("gemini_assinatura"):
                parte["thoughtSignature"] = b["gemini_assinatura"]
            partes.append(parte)
        elif tipo == "tool_result":
            resultado = b.get("content")
            if isinstance(resultado, list):
                resultado = "\n".join(x.get("text", "") for x in resultado if isinstance(x, dict))
            chave = "erro" if b.get("is_error") else "resultado"
            partes.append({"functionResponse": {
                "name": nomes_ferramentas.get(b.get("tool_use_id", ""), "ferramenta"),
                "response": {chave: resultado},
            }})
        # Outros tipos (ex.: blocos de raciocínio do Claude) não têm equivalente: ficam de fora.
    return partes


def montar_pedido(system: Any, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None,
                  max_tokens: int) -> dict[str, Any]:
    nomes: dict[str, str] = {}
    contents = []
    for m in messages:
        partes = _partes(m["content"], nomes)
        if not partes:
            continue
        papel = "model" if m["role"] == "assistant" else "user"
        if contents and contents[-1]["role"] == papel:
            contents[-1]["parts"].extend(partes)  # o Gemini prefere papéis alternados
        else:
            contents.append({"role": papel, "parts": partes})

    pedido: dict[str, Any] = {
        "contents": contents,
        "generationConfig": {"maxOutputTokens": max_tokens},
    }
    texto_system = _texto_system(system)
    if texto_system:
        pedido["systemInstruction"] = {"parts": [{"text": texto_system}]}
    if tools:
        pedido["tools"] = [{"functionDeclarations": [
            {"name": t["name"], "description": t.get("description", ""), "parameters": _schema(t["input_schema"])}
            for t in tools
        ]}]
    return pedido


# ---------- tradução Gemini -> Claude ----------

def ler_resposta(dados: dict[str, Any]) -> RespostaIA:
    meta = dados.get("usageMetadata") or {}
    uso = Uso(
        input_tokens=int(meta.get("promptTokenCount") or 0),
        output_tokens=int(meta.get("candidatesTokenCount") or 0) + int(meta.get("thoughtsTokenCount") or 0),
    )
    candidatos = dados.get("candidates") or []
    if not candidatos:
        # Pedido bloqueado antes de gerar qualquer coisa (promptFeedback.blockReason).
        return RespostaIA([], "refusal", uso)

    c = candidatos[0]
    blocos: list[Bloco] = []
    for p in (c.get("content") or {}).get("parts") or []:
        if p.get("thought"):
            continue  # resumo de raciocínio: não vai para o cliente
        if "functionCall" in p:
            fc = p["functionCall"]
            blocos.append(Bloco(
                type="tool_use", id=fc.get("id") or f"gm_{uuid.uuid4().hex[:16]}",
                name=fc.get("name", ""), input=dict(fc.get("args") or {}),
                assinatura=p.get("thoughtSignature"),
            ))
        elif p.get("text"):
            anterior = blocos[-1] if blocos else None
            if anterior is not None and anterior.type == "text":
                # O Gemini pode quebrar um texto em várias partes (até no meio da palavra):
                # junta de volta, senão o agente separaria os pedaços com quebra de linha.
                anterior.text += p["text"]
                anterior.assinatura = anterior.assinatura or p.get("thoughtSignature")
            else:
                blocos.append(Bloco(type="text", text=p["text"], assinatura=p.get("thoughtSignature")))

    motivo = c.get("finishReason") or "STOP"
    if motivo in BLOQUEIOS:
        parada = "refusal"
    elif motivo == "MAX_TOKENS":
        parada = "max_tokens"
    elif any(b.type == "tool_use" for b in blocos):
        parada = "tool_use"
    else:
        parada = "end_turn"
    return RespostaIA(blocos, parada, uso)


# ---------- cliente ----------

class _Mensagens:
    def __init__(self, cliente: "GeminiCliente"):
        self._c = cliente

    def create(self, *, model: str, max_tokens: int, messages: list[dict[str, Any]],
               system: Any = None, tools: list[dict[str, Any]] | None = None, **_ignorados: Any) -> RespostaIA:
        # `_ignorados`: opções só do Claude (effort, fallbacks, betas...), sem equivalente aqui.
        pedido = montar_pedido(system, messages, tools, max_tokens)
        return ler_resposta(self._c.enviar(self._c.modelo or model, pedido))


class _Beta:
    def __init__(self, cliente: "GeminiCliente"):
        self.messages = _Mensagens(cliente)


class GeminiCliente:
    """Imita `anthropic.Anthropic()` no que o agente usa: `client.beta.messages.create(...)`."""

    def __init__(self, api_key: str, modelo: str, timeout: float = 60.0, tentativas: int = 3):
        if not api_key:
            raise ValueError("GEMINI_API_KEY não configurada no .env")
        self.api_key = api_key
        self.modelo = modelo
        self.timeout = timeout
        self.tentativas = tentativas
        self.beta = _Beta(self)

    def _abrir(self, req: urllib.request.Request) -> bytes:  # separado para os testes
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return r.read()

    def enviar(self, modelo: str, pedido: dict[str, Any]) -> dict[str, Any]:
        corpo = json.dumps(pedido).encode()
        ultimo_erro = ""
        for tentativa in range(self.tentativas):
            # A chave vai no cabeçalho, nunca na URL (URLs aparecem em logs).
            req = urllib.request.Request(
                API_URL.format(modelo=modelo), data=corpo, method="POST",
                headers={"Content-Type": "application/json", "x-goog-api-key": self.api_key},
            )
            try:
                return json.loads(self._abrir(req))
            except urllib.error.HTTPError as e:
                detalhe = e.read()[:500].decode("utf-8", "replace")
                ultimo_erro = f"HTTP {e.code}: {detalhe}"
                # 429 = limite do plano gratuito; 500/503 = instabilidade. Vale tentar de novo.
                if e.code in (429, 500, 503) and tentativa + 1 < self.tentativas:
                    time.sleep(2 * (tentativa + 1))
                    continue
                raise ErroIA(ultimo_erro) from None
            except (urllib.error.URLError, TimeoutError) as e:
                ultimo_erro = f"rede: {e}"
                if tentativa + 1 < self.tentativas:
                    time.sleep(2 * (tentativa + 1))
                    continue
                raise ErroIA(ultimo_erro) from None
        raise ErroIA(ultimo_erro)
