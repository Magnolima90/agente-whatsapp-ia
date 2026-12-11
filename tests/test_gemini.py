"""Testes do adaptador do Gemini, com a API do Google simulada (não gastam cota)."""
from __future__ import annotations

import io
import json
import urllib.error
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.agent import MSG_FALHA, MSG_RECUSA, Agente, criar_cliente
from app.config import Settings
from app.db import Database
from app.gemini import ErroIA, GeminiCliente, ler_resposta, montar_pedido
from app.knowledge import carregar_empresas
from app.main import create_app
from app.tools import TOOLS

from test_agente import ADMIN, EMPRESAS_DIR, SEGREDO, WhatsAppFalso, enviar, evento


class GeminiFalso(GeminiCliente):
    """Cliente real do adaptador, mas com a rede trocada por respostas prontas."""

    def __init__(self, roteiro: list[Any]):
        super().__init__("chave-de-teste", "gemini-teste", tentativas=2)
        self.roteiro = list(roteiro)
        self.pedidos: list[dict[str, Any]] = []
        self.cabecalhos: list[dict[str, str]] = []
        self.urls: list[str] = []

    def _abrir(self, req):
        self.pedidos.append(json.loads(req.data))
        self.cabecalhos.append(dict(req.header_items()))
        self.urls.append(req.full_url)
        item = self.roteiro.pop(0)
        if isinstance(item, Exception):
            raise item
        return json.dumps(item).encode()


def gm_texto(t: str, motivo: str = "STOP") -> dict:
    return {"candidates": [{"content": {"role": "model", "parts": [{"text": t}]}, "finishReason": motivo}],
            "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 20}}


def gm_funcao(nome: str, args: dict, assinatura: str | None = None) -> dict:
    parte: dict[str, Any] = {"functionCall": {"name": nome, "args": args}}
    if assinatura:
        parte["thoughtSignature"] = assinatura
    return {"candidates": [{"content": {"role": "model", "parts": [parte]}, "finishReason": "STOP"}]}


def erro_http(codigo: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://x", codigo, "erro", {}, io.BytesIO(b'{"error":"x"}'))


def montar(roteiro: list[Any]):
    s = replace(Settings(), whatsapp_app_secret=SEGREDO, whatsapp_verify_token="verifica",
                admin_token="admin123", ia_provedor="gemini")
    db = Database(":memory:")
    gemini = GeminiFalso(roteiro)
    wa = WhatsAppFalso()
    app = create_app(settings=s, db=db, agente=Agente(gemini, db, s), enviador=wa,
                     empresas=carregar_empresas(EMPRESAS_DIR))
    return TestClient(app), db, gemini, wa


# ---------- tradução ----------
def test_pedido_traduz_system_ferramentas_e_papeis():
    msgs = [
        {"role": "user", "content": "oi"},
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "", "signature": "s"},  # bloco do Claude: fica de fora
            {"type": "tool_use", "id": "t1", "name": "registrar_contato",
             "input": {"nome": "Ana", "empresa": None, "interesse": None}, "gemini_assinatura": "SIG"},
        ]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
    ]
    p = montar_pedido([{"type": "text", "text": "A"}, {"type": "text", "text": "B", "cache_control": {}}],
                      msgs, TOOLS, 500)
    assert p["systemInstruction"]["parts"][0]["text"] == "A\n\nB"
    assert [c["role"] for c in p["contents"]] == ["user", "model", "user"]
    chamada = p["contents"][1]["parts"]
    assert chamada == [{"functionCall": {"name": "registrar_contato",
                                         "args": {"nome": "Ana", "empresa": None, "interesse": None}},
                        "thoughtSignature": "SIG"}]
    assert p["contents"][2]["parts"][0]["functionResponse"] == {"name": "registrar_contato", "response": {"resultado": "ok"}}
    decl = {d["name"]: d for d in p["tools"][0]["functionDeclarations"]}
    nome = decl["registrar_contato"]["parameters"]["properties"]["nome"]
    assert nome == {"type": "string", "nullable": True, "description": "Nome do cliente."}
    assert "additionalProperties" not in json.dumps(p["tools"])
    assert decl["registrar_solicitacao"]["parameters"]["properties"]["tipo"]["enum"][0] == "orcamento"
    assert p["generationConfig"]["maxOutputTokens"] == 500


def test_resposta_traduz_paradas():
    assert ler_resposta(gm_texto("olá")).stop_reason == "end_turn"
    assert ler_resposta(gm_texto("...", "MAX_TOKENS")).stop_reason == "max_tokens"
    assert ler_resposta(gm_texto("", "SAFETY")).stop_reason == "refusal"
    assert ler_resposta({"promptFeedback": {"blockReason": "SAFETY"}}).stop_reason == "refusal"
    r = ler_resposta(gm_funcao("transferir_para_humano", {"motivo": "pediu"}, "SIG"))
    assert r.stop_reason == "tool_use"
    b = r.content[0]
    assert b.name == "transferir_para_humano" and b.input == {"motivo": "pediu"} and b.id.startswith("gm_")
    assert b.to_dict()["gemini_assinatura"] == "SIG"


def test_junta_texto_quebrado_em_varias_partes():
    dados = {"candidates": [{"content": {"parts": [
        {"text": "A marm", "thoughtSignature": "S"}, {"text": "ita custa R$ 24,00"},
        {"functionCall": {"name": "transferir_para_humano", "args": {"motivo": "x"}}},
        {"text": " depois"},
    ]}, "finishReason": "STOP"}]}
    r = ler_resposta(dados)
    assert [b.type for b in r.content] == ["text", "tool_use", "text"]
    assert r.content[0].text == "A marmita custa R$ 24,00" and r.content[0].assinatura == "S"


def test_chave_vai_no_cabecalho_e_nao_na_url():
    g = GeminiFalso([gm_texto("oi")])
    g.beta.messages.create(model="ignorado", max_tokens=10, messages=[{"role": "user", "content": "oi"}],
                           output_config={"effort": "low"}, betas=["x"], fallbacks="default")
    assert "chave-de-teste" not in g.urls[0]
    assert "gemini-teste:generateContent" in g.urls[0]
    assert {k.lower(): v for k, v in g.cabecalhos[0].items()}["x-goog-api-key"] == "chave-de-teste"


def test_tenta_de_novo_no_limite_e_desiste_na_chave_invalida(monkeypatch):
    monkeypatch.setattr("app.gemini.time.sleep", lambda s: None)
    g = GeminiFalso([erro_http(429), gm_texto("voltou")])
    r = g.beta.messages.create(model="m", max_tokens=10, messages=[{"role": "user", "content": "oi"}])
    assert r.content[0].text == "voltou"
    g = GeminiFalso([erro_http(400)])
    with pytest.raises(ErroIA):
        g.beta.messages.create(model="m", max_tokens=10, messages=[{"role": "user", "content": "oi"}])


def test_criar_cliente_escolhe_provedor():
    s = replace(Settings(), ia_provedor="gemini", gemini_api_key="k", gemini_model="m1")
    c = criar_cliente(s)
    assert isinstance(c, GeminiCliente) and c.modelo == "m1"
    with pytest.raises(ValueError):
        criar_cliente(replace(s, gemini_api_key=""))
    with pytest.raises(ValueError):
        criar_cliente(replace(s, ia_provedor="outro"))


# ---------- fluxo completo pelo webhook ----------
def test_fluxo_com_ferramenta_e_assinatura_no_historico():
    c, db, g, wa = montar([
        gm_funcao("registrar_solicitacao", {"tipo": "pedido", "descricao": "1 copo 500ml", "observacoes": "pix"}, "SIG1"),
        gm_texto("Pedido anotado! A equipe confirma em instantes."),
        gm_texto("Por nada!"),
    ])
    assert enviar(c, evento("quero 1 copo de 500", wamid="w1")).status_code == 200
    assert wa.enviadas[-2][2] == "Pedido anotado! A equipe confirma em instantes."
    sol = c.get("/admin/acaiteria-exemplo/solicitacoes", headers=ADMIN).json()
    assert sol[0]["tipo"] == "pedido" and sol[0]["descricao"] == "1 copo 500ml"
    # Segunda chamada devolve a função + assinatura e a resposta da ferramenta
    segunda = g.pedidos[1]["contents"]
    assert segunda[1]["parts"][0]["thoughtSignature"] == "SIG1"
    assert "functionResponse" in segunda[2]["parts"][0]

    assert enviar(c, evento("obrigado", wamid="w2")).status_code == 200
    assert wa.enviadas[-1][2] == "Por nada!"
    terceira = g.pedidos[2]["contents"]
    assert terceira[1]["parts"][0]["thoughtSignature"] == "SIG1"  # assinatura sobreviveu ao banco
    assert [x["role"] for x in terceira] == ["user", "model", "user", "model", "user"]


def test_falha_do_gemini_transfere_para_humano(monkeypatch):
    monkeypatch.setattr("app.gemini.time.sleep", lambda s: None)
    c, db, g, wa = montar([erro_http(503), erro_http(503)])
    enviar(c, evento("oi"))
    assert wa.enviadas[0][2] == MSG_FALHA
    conversas = c.get("/admin/acaiteria-exemplo/conversas", headers=ADMIN).json()
    assert conversas[0]["status"] == "humano"


def test_bloqueio_de_seguranca_vira_recusa():
    c, db, g, wa = montar([gm_texto("", "SAFETY")])
    enviar(c, evento("algo bloqueado"))
    assert wa.enviadas[0][2] == MSG_RECUSA
