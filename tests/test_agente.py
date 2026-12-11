"""Testes do fluxo completo com Claude e WhatsApp simulados (não gastam créditos)."""
from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx
import pytest
from fastapi.testclient import TestClient

from app.agent import MSG_FALHA, MSG_RECUSA, MSG_SAIR, Agente
from app.config import Settings
from app.db import Database
from app.knowledge import carregar_empresas
from app.main import create_app

SEGREDO = "segredo-de-teste"
EMPRESAS_DIR = str(Path(__file__).resolve().parent.parent / "empresas")
ACAI = "100000000000001"
SALAO = "100000000000002"


# ---------- simuladores ----------
class Bloco(SimpleNamespace):
    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def texto(t: str) -> Bloco:
    return Bloco(type="text", text=t)


def ferramenta(id_: str, nome: str, entrada: dict) -> Bloco:
    return Bloco(type="tool_use", id=id_, name=nome, input=entrada)


def resposta(*blocos: Bloco, stop: str = "end_turn") -> SimpleNamespace:
    return SimpleNamespace(content=list(blocos), stop_reason=stop)


class ClaudeFalso:
    def __init__(self, roteiro: list[Any]):
        self.roteiro = list(roteiro)
        self.chamadas: list[dict[str, Any]] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw: Any) -> Any:
        self.chamadas.append(json.loads(json.dumps(kw, default=str)))
        item = self.roteiro.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class WhatsAppFalso:
    def __init__(self) -> None:
        self.enviadas: list[tuple[str, str, str]] = []

    def enviar_texto(self, phone_number_id: str, para: str, texto: str) -> bool:
        self.enviadas.append((phone_number_id, para, texto))
        return True


# ---------- montagem ----------
def montar(roteiro: list[Any], **ajustes: Any):
    base: dict[str, Any] = dict(whatsapp_app_secret=SEGREDO, whatsapp_verify_token="verifica",
                                admin_token="admin123", claude_model="claude-opus-5-5")
    base.update(ajustes)
    s = replace(Settings(), **base)
    db = Database(":memory:")
    claude = ClaudeFalso(roteiro)
    wa = WhatsAppFalso()
    app = create_app(settings=s, db=db, agente=Agente(claude, db, s), enviador=wa,
                     empresas=carregar_empresas(EMPRESAS_DIR))
    return TestClient(app), db, claude, wa


def evento(texto_msg: str, wamid: str = "wamid.1", de: str = "5585999990000", para: str = ACAI) -> bytes:
    return json.dumps({
        "object": "whatsapp_business_account",
        "entry": [{"changes": [{"value": {
            "metadata": {"phone_number_id": para},
            "contacts": [{"wa_id": de, "profile": {"name": "Maria"}}],
            "messages": [{"id": wamid, "from": de, "type": "text", "text": {"body": texto_msg}}],
        }}]}],
    }).encode()


def assinar(corpo: bytes, segredo: str = SEGREDO) -> dict[str, str]:
    sig = hmac.new(segredo.encode(), corpo, hashlib.sha256).hexdigest()
    return {"X-Hub-Signature-256": f"sha256={sig}", "Content-Type": "application/json"}


def enviar(cliente: TestClient, corpo: bytes):
    return cliente.post("/webhook", content=corpo, headers=assinar(corpo))


ADMIN = {"Authorization": "Bearer admin123"}


# ---------- webhook ----------
def test_verificacao_do_webhook():
    c, *_ = montar([])
    ok = c.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "verifica", "hub.challenge": "42"})
    assert ok.status_code == 200 and ok.text == "42"
    ruim = c.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "errado", "hub.challenge": "42"})
    assert ruim.status_code == 403


def test_rejeita_assinatura_invalida_ou_ausente():
    c, db, claude, wa = montar([])
    corpo = evento("oi")
    assert c.post("/webhook", content=corpo).status_code == 401
    assert c.post("/webhook", content=corpo, headers=assinar(corpo, "outro")).status_code == 401
    assert claude.chamadas == [] and wa.enviadas == []


def test_recusa_sem_app_secret_e_corpo_grande():
    c, *_ = montar([], whatsapp_app_secret="")
    assert enviar(c, evento("oi")).status_code == 503
    c2, *_ = montar([], max_body_bytes=100)
    assert enviar(c2, evento("x" * 500)).status_code == 413


def test_responde_e_ignora_evento_repetido():
    c, db, claude, wa = montar([resposta(texto("Olá, Maria! 🍇 Como posso ajudar?"))])
    corpo = evento("oi")
    assert enviar(c, corpo).json()["aceitas"] == 1
    assert enviar(c, corpo).json()["aceitas"] == 0  # a Meta reenviou o mesmo wamid
    assert wa.enviadas == [(ACAI, "5585999990000", "Olá, Maria! 🍇 Como posso ajudar?")]
    assert len(claude.chamadas) == 1


def test_parametros_da_chamada_ao_claude():
    c, db, claude, wa = montar([resposta(texto("oi"))])
    enviar(c, evento("oi"))
    k = claude.chamadas[0]
    assert k["model"] == "claude-opus-5-5"
    assert k["output_config"] == {"effort": "low"}
    assert k["fallbacks"] == "default" and k["betas"] == ["server-side-fallback-2026-07-01"]
    assert "thinking" not in k and "tool_choice" not in k
    assert k["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert "Açaí do Bairro" in k["system"][-1]["text"]  # base da empresa certa
    assert all(t["strict"] and t["input_schema"]["additionalProperties"] is False for t in k["tools"])


def test_numero_nao_cadastrado_e_ignorado():
    c, db, claude, wa = montar([])
    enviar(c, evento("oi", para="999"))
    assert claude.chamadas == [] and wa.enviadas == []


# ---------- ferramentas ----------
def test_pedido_registrado_avisa_responsavel_e_historico_e_reenviado():
    roteiro = [
        resposta(ferramenta("tu_1", "registrar_contato", {"nome": "Maria", "empresa": None, "interesse": "açaí"}),
                 ferramenta("tu_2", "registrar_solicitacao", {
                     "tipo": "pedido", "descricao": "1 marmita 500 ml com morango",
                     "observacoes": "Rua A, 10 – Pix"}),
                 stop="tool_use"),
        resposta(texto("Pedido anotado! A equipe já confirma. 🍓")),
        resposta(texto("De nada!")),
    ]
    c, db, claude, wa = montar(roteiro)
    enviar(c, evento("quero 1 marmita 500 com morango, rua A 10, pix", wamid="w1"))

    # resultados das duas ferramentas voltam numa única mensagem, com os ids certos
    retorno = claude.chamadas[1]["messages"][-1]
    assert retorno["role"] == "user"
    assert [r["tool_use_id"] for r in retorno["content"]] == ["tu_1", "tu_2"]

    sol = db.listar_solicitacoes("acaiteria-exemplo")
    assert len(sol) == 1 and sol[0]["tipo"] == "pedido" and sol[0]["nome"] == "Maria"
    assert (ACAI, "5585999990000", "Pedido anotado! A equipe já confirma. 🍓") in wa.enviadas
    assert any(p == "5585900000001" and "Nova solicitação" in t for _, p, t in wa.enviadas)

    # próxima mensagem: o histórico completo (com as ferramentas) vai junto, sem alterações
    enviar(c, evento("obrigada", wamid="w2"))
    hist = claude.chamadas[2]["messages"]
    assert hist[:4] == claude.chamadas[1]["messages"] + [
        {"role": "assistant", "content": [{"type": "text", "text": "Pedido anotado! A equipe já confirma. 🍓"}]}]
    assert hist[-1] == {"role": "user", "content": "obrigada"}


def test_transferencia_para_humano_pausa_o_robo():
    roteiro = [
        resposta(ferramenta("tu_1", "transferir_para_humano", {"motivo": "cliente quer falar com o dono"}),
                 stop="tool_use"),
        resposta(texto("Claro! Um atendente vai continuar por aqui.")),
    ]
    c, db, claude, wa = montar(roteiro)
    enviar(c, evento("quero falar com uma pessoa", wamid="w1"))
    conversa = db.listar_conversas("acaiteria-exemplo")[0]
    assert conversa["status"] == "humano"
    assert any(p == "5585900000001" and "atendimento humano" in t for _, p, t in wa.enviadas)

    enviar(c, evento("alô?", wamid="w2"))
    assert len(claude.chamadas) == 2  # robô não responde mais
    msgs = c.get(f"/admin/acaiteria-exemplo/conversas/{conversa['id']}/mensagens", headers=ADMIN).json()
    assert msgs[-1]["texto"] == "alô?"

    # atendente responde e depois devolve ao robô
    assert c.post(f"/admin/acaiteria-exemplo/conversas/{conversa['id']}/responder",
                  json={"texto": "Oi, aqui é o João!"}, headers=ADMIN).status_code == 200
    assert wa.enviadas[-1] == (ACAI, "5585999990000", "Oi, aqui é o João!")
    assert c.post(f"/admin/acaiteria-exemplo/conversas/{conversa['id']}/retomar", headers=ADMIN).status_code == 200
    assert db.conversa(conversa["id"])["status"] == "bot"


def test_ferramenta_desconhecida_retorna_erro_ao_modelo():
    roteiro = [resposta(ferramenta("tu_x", "apagar_tudo", {}), stop="tool_use"), resposta(texto("ok"))]
    c, db, claude, wa = montar(roteiro)
    enviar(c, evento("oi"))
    r = claude.chamadas[1]["messages"][-1]["content"][0]
    assert r["is_error"] is True and "desconhecida" in r["content"]


# ---------- casos especiais ----------
def test_sair_funciona_sem_ia():
    c, db, claude, wa = montar([])
    enviar(c, evento("SAIR"))
    assert claude.chamadas == []
    assert wa.enviadas == [(ACAI, "5585999990000", MSG_SAIR)]
    with db.tx() as con:
        assert con.execute("SELECT opt_out FROM contatos").fetchone()[0] == 1


def test_recusa_do_modelo_transfere():
    c, db, claude, wa = montar([resposta(stop="refusal")])
    enviar(c, evento("algo estranho"))
    assert (ACAI, "5585999990000", MSG_RECUSA) in wa.enviadas
    assert db.listar_conversas("acaiteria-exemplo")[0]["status"] == "humano"


def test_erro_da_api_avisa_cliente():
    erro = anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com"))
    c, db, claude, wa = montar([erro])
    enviar(c, evento("oi"))
    assert (ACAI, "5585999990000", MSG_FALHA) in wa.enviadas
    assert db.listar_conversas("acaiteria-exemplo")[0]["status"] == "humano"


def test_resposta_cortada_nao_quebra_historico():
    cortada = resposta(ferramenta("tu_1", "registrar_solicitacao", {"tipo": "pedido"}), stop="max_tokens")
    c, db, claude, wa = montar([cortada, resposta(texto("oi de novo"))])
    enviar(c, evento("pedido grande", wamid="w1"))
    enviar(c, evento("oi", wamid="w2"))
    hist = claude.chamadas[1]["messages"]
    assert all(not (isinstance(m["content"], list) and any(b.get("type") == "tool_use" for b in m["content"]))
               for m in hist)
    assert db.listar_solicitacoes("acaiteria-exemplo") == []


# ---------- administração ----------
def test_admin_exige_token_e_isola_empresas():
    c, db, claude, wa = montar([resposta(texto("oi"))])
    enviar(c, evento("oi"))
    assert c.get("/admin/acaiteria-exemplo/conversas").status_code == 401
    assert c.get("/admin/acaiteria-exemplo/conversas", headers={"Authorization": "Bearer errado"}).status_code == 401
    conv = c.get("/admin/acaiteria-exemplo/conversas", headers=ADMIN).json()
    assert len(conv) == 1
    # a conversa da açaiteria não aparece nem é acessível pelo salão
    assert c.get("/admin/salao-exemplo/conversas", headers=ADMIN).json() == []
    assert c.get(f"/admin/salao-exemplo/conversas/{conv[0]['id']}/mensagens", headers=ADMIN).status_code == 404


def test_relatorio_e_exclusao_lgpd():
    c, db, claude, wa = montar([resposta(texto("oi"))])
    enviar(c, evento("oi"))
    rel = c.get("/admin/acaiteria-exemplo/relatorio?dias=7", headers=ADMIN).json()
    assert rel["novos_contatos"] == 1 and rel["conversas"] == 1
    assert c.delete("/admin/acaiteria-exemplo/contatos/5585999990000", headers=ADMIN).status_code == 200
    with db.tx() as con:
        assert con.execute("SELECT COUNT(*) FROM mensagens").fetchone()[0] == 0
    assert c.delete("/admin/acaiteria-exemplo/contatos/5585999990000", headers=ADMIN).status_code == 404


def test_empresas_de_exemplo_carregam():
    empresas = carregar_empresas(EMPRESAS_DIR)
    assert set(empresas) == {ACAI, SALAO}
    base = empresas[SALAO].base_conhecimento()
    assert "Escova" in base and "Perguntas frequentes" in base


# ---------- envio pelo WhatsApp ----------
def test_envio_whatsapp_trata_erros_sem_derrubar():
    from app.whatsapp import WhatsAppCloud

    def responde(req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"] == "Bearer tok" and "tok" not in str(req.url)
        if json.loads(req.content)["to"] == "erro":
            return httpx.Response(400, json={"error": {"code": 130497, "message": "restricted"}})
        if json.loads(req.content)["to"] == "rede":
            raise httpx.ConnectError("falhou")
        return httpx.Response(200, json={"messages": [{"id": "wamid.x"}]})

    wa = WhatsAppCloud("tok", http=httpx.Client(transport=httpx.MockTransport(responde)))
    assert wa.enviar_texto("1", "5585", "oi") is True
    assert wa.enviar_texto("1", "erro", "oi") is False
    assert wa.enviar_texto("1", "rede", "oi") is False
    assert WhatsAppCloud("").enviar_texto("1", "5585", "oi") is False


# ---------- correção de pedido sem duplicar ----------
def test_pedido_repetido_e_bloqueado_e_correcao_atualiza():
    pedido = {"tipo": "pedido", "descricao": "1 marmita 500g", "observacoes": "dinheiro"}
    c, db, claude, wa = montar([
        resposta(ferramenta("t1", "registrar_solicitacao", pedido), stop="tool_use"),
        resposta(texto("Pedido #1 anotado! Precisa de troco?")),
        # o modelo tenta registrar de novo: o servidor recusa e ele corrige o existente
        resposta(ferramenta("t2", "registrar_solicitacao", {**pedido, "observacoes": "troco p/ 50"}), stop="tool_use"),
        resposta(ferramenta("t3", "atualizar_solicitacao",
                            {"numero_solicitacao": 1, "descricao": "1 marmita 500g", "observacoes": "dinheiro, troco p/ 50"}),
                 stop="tool_use"),
        resposta(texto("Anotei o troco!")),
    ])
    enviar(c, evento("quero 1 marmita de 500, pago em dinheiro", wamid="a1"))
    enviar(c, evento("troco pra 50", wamid="a2"))

    sols = c.get("/admin/acaiteria-exemplo/solicitacoes", headers=ADMIN).json()
    assert len(sols) == 1
    assert json.loads(sols[0]["detalhes"])["observacoes"] == "dinheiro, troco p/ 50"
    resultado_bloqueio = claude.chamadas[3]["messages"][-1]["content"][0]
    assert resultado_bloqueio["is_error"] is True and "atualizar_solicitacao" in resultado_bloqueio["content"]
    avisos = [t for _, para, t in wa.enviadas if para != "5585999990000"]
    assert any("Nova solicitação #1" in t for t in avisos)
    assert any("#1 ATUALIZADA" in t and "troco p/ 50" in t for t in avisos)


def test_nao_atualiza_pedido_de_outra_conversa_ou_em_andamento():
    c, db, claude, wa = montar([
        resposta(ferramenta("t1", "atualizar_solicitacao",
                            {"numero_solicitacao": 999, "descricao": "x", "observacoes": None}), stop="tool_use"),
        resposta(texto("Vou chamar a equipe.")),
    ])
    outro = db.obter_ou_criar_contato("acaiteria-exemplo", "5585000000000", "Outro")["id"]
    sid = db.criar_solicitacao("acaiteria-exemplo", outro, "pedido", "pedido de outro cliente", {})
    assert sid != 999
    enviar(c, evento("muda meu pedido"))
    erro = claude.chamadas[1]["messages"][-1]["content"][0]
    assert erro["is_error"] is True
    assert db.atualizar_solicitacao(sid, "acaiteria-exemplo", outro + 1, "invadido", {}) is False
    assert db.listar_solicitacoes("acaiteria-exemplo")[0]["descricao"] == "pedido de outro cliente"


# ---------- falhas de entrega avisadas depois pela Meta ----------
def test_falha_de_entrega_e_registrada_sem_numero_completo(caplog):
    c, db, claude, wa = montar([])
    corpo = json.dumps({"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": ACAI},
        "statuses": [
            {"id": "w1", "status": "delivered", "recipient_id": "5585999990000"},
            {"id": "w2", "status": "failed", "recipient_id": "5585999990000",
             "errors": [{"code": 130497, "title": "Business account is restricted from messaging users in this country."}]},
        ]}}]}]}).encode()
    with caplog.at_level("WARNING"):
        r = enviar(c, corpo)
    assert r.status_code == 200 and r.json()["aceitas"] == 0
    assert "130497" in caplog.text and "...0000" in caplog.text and "5585999990000" not in caplog.text
    ev = db._conn.execute("SELECT dados FROM eventos WHERE tipo = 'falha_entrega'").fetchall()
    assert len(ev) == 1 and json.loads(ev[0][0])["codigo"] == 130497
    assert claude.chamadas == [] and wa.enviadas == []
