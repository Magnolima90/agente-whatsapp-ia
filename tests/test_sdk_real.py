"""Usa o SDK oficial de verdade contra um servidor falso local: confere o formato
das requisições e o tratamento das respostas, sem chamar a API nem gastar créditos."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import anthropic
import httpx2

from app.agent import Agente
from app.config import Settings
from app.db import Database
from app.knowledge import carregar_empresas

EMPRESAS_DIR = str(Path(__file__).resolve().parent.parent / "empresas")


def _msg(content, stop):
    return {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
        "content": content, "stop_reason": stop, "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }


def test_fluxo_com_sdk_real():
    respostas = [
        _msg([
            {"type": "thinking", "thinking": "", "signature": "sig-abc"},
            {"type": "tool_use", "id": "toolu_1", "name": "registrar_contato",
             "input": {"nome": "Ana", "empresa": None, "interesse": "escova"}},
        ], "tool_use"),
        _msg([{"type": "text", "text": "Prazer, Ana! Qual dia fica melhor?"}], "end_turn"),
    ]
    pedidos: list[dict] = []

    def tratar(req: httpx2.Request) -> httpx2.Response:
        pedidos.append({"url": str(req.url), "headers": dict(req.headers), "body": json.loads(req.content)})
        return httpx2.Response(200, json=respostas[len(pedidos) - 1])

    client = anthropic.Anthropic(
        api_key="teste", base_url="http://local.teste",
        http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(tratar)),
    )
    s = replace(Settings(), claude_model="claude-opus-5-5", claude_effort="low")
    db = Database(":memory:")
    empresa = carregar_empresas(EMPRESAS_DIR)["100000000000002"]
    contato = db.obter_ou_criar_contato(empresa.id, "5585911112222", None)
    conversa = db.conversa_ativa(empresa.id, contato["id"])

    r = Agente(client, db, s).responder(empresa, contato["id"], conversa["id"], "5585911112222", "oi, sou a Ana")

    assert r.texto == "Prazer, Ana! Qual dia fica melhor?"
    assert db.contato(contato["id"])["nome"] == "Ana"

    primeiro = pedidos[0]
    assert primeiro["url"].endswith("/v1/messages")
    assert "server-side-fallback-2026-07-01" in primeiro["headers"]["anthropic-beta"]
    assert primeiro["body"]["fallbacks"] == "default"
    assert primeiro["body"]["output_config"] == {"effort": "low"}

    # o bloco de thinking volta exatamente igual (com a assinatura) na rodada seguinte
    segundo = pedidos[1]["body"]["messages"]
    assert segundo[1]["content"][0] == {"type": "thinking", "thinking": "", "signature": "sig-abc"}
    assert segundo[2]["content"][0]["tool_use_id"] == "toolu_1"

    # e o histórico salvo reproduz a mesma sequência
    hist = db.historico(conversa["id"])
    assert hist[:3] == segundo
