"""API HTTP: webhook do WhatsApp + rotas de administração."""
from __future__ import annotations

import hmac
import json
import logging
import threading
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from .agent import Agente, criar_cliente
from .config import Settings, settings as default_settings
from .db import Database
from .knowledge import Empresa, carregar_empresas
from .whatsapp import (
    Enviador, MensagemRecebida, WhatsAppCloud, assinatura_valida, extrair_falhas_de_entrega, extrair_mensagens,
)

log = logging.getLogger("agente")



class RespostaHumana(BaseModel):
    texto: str = Field(min_length=1, max_length=4000)


def create_app(
    settings: Settings | None = None,
    db: Database | None = None,
    agente: Agente | None = None,
    enviador: Enviador | None = None,
    empresas: dict[str, Empresa] | None = None,
) -> FastAPI:
    s = settings or default_settings
    db = db or Database(s.database_path)
    empresas = empresas if empresas is not None else carregar_empresas(s.empresas_dir)
    por_id = {e.id: e for e in empresas.values()}
    enviador = enviador or WhatsAppCloud(s.whatsapp_token, s.whatsapp_api_version)
    agente = agente or Agente(criar_cliente(s), db, s)

    # Uma conversa por vez por cliente: evita duas respostas embaralhadas no histórico.
    travas: defaultdict[tuple[str, str], threading.Lock] = defaultdict(threading.Lock)
    travas_guarda = threading.Lock()

    app = FastAPI(title="Agente de WhatsApp com IA", docs_url=None, redoc_url=None)
    app.state.db = db

    # ---------- processamento ----------
    def avisar_responsavel(empresa: Empresa, texto: str) -> None:
        if empresa.numero_responsavel:
            enviador.enviar_texto(empresa.phone_number_id, empresa.numero_responsavel, texto)

    def processar(msg: MensagemRecebida) -> None:
        empresa = empresas.get(msg.phone_number_id)
        if not empresa:
            log.warning("Mensagem para número não cadastrado (phone_number_id=%s)", msg.phone_number_id)
            return
        with travas_guarda:
            trava = travas[(empresa.id, msg.telefone)]
        with trava:
            contato = db.obter_ou_criar_contato(empresa.id, msg.telefone, msg.nome)
            conversa = db.conversa_ativa(empresa.id, contato["id"])

            if conversa["status"] == "humano":
                # Um atendente está cuidando: o robô só guarda a mensagem.
                db.adicionar_mensagem(conversa["id"], "user", msg.texto, msg.texto)
                return

            r = agente.responder(empresa, contato["id"], conversa["id"], msg.telefone, msg.texto)
            if r.texto:
                enviador.enviar_texto(empresa.phone_number_id, msg.telefone, r.texto)
            for aviso in r.avisos or []:
                avisar_responsavel(empresa, aviso)
            if r.transferido:
                db.definir_status_conversa(conversa["id"], "humano", r.motivo)
                nome = contato["nome"] or msg.nome or msg.telefone
                avisar_responsavel(
                    empresa,
                    f"🔔 {nome} ({msg.telefone}) precisa de atendimento humano.\nMotivo: {r.motivo}",
                )

    # ---------- webhook ----------
    @app.get("/webhook", response_class=PlainTextResponse)
    def verificar_webhook(
        mode: str = Query("", alias="hub.mode"),
        token: str = Query("", alias="hub.verify_token"),
        challenge: str = Query("", alias="hub.challenge"),
    ) -> str:
        if (
            mode == "subscribe"
            and s.whatsapp_verify_token
            and hmac.compare_digest(token, s.whatsapp_verify_token)
        ):
            return challenge
        raise HTTPException(status_code=403)

    @app.post("/webhook")
    async def receber_webhook(request: Request, tarefas: BackgroundTasks) -> dict[str, Any]:
        if not s.whatsapp_app_secret:
            # Sem o App Secret não há como provar que o evento veio da Meta.
            raise HTTPException(status_code=503, detail="Webhook não configurado")
        tamanho = request.headers.get("content-length")
        if tamanho and tamanho.isdigit() and int(tamanho) > s.max_body_bytes:
            raise HTTPException(status_code=413)
        corpo = await request.body()
        if len(corpo) > s.max_body_bytes:
            raise HTTPException(status_code=413)
        if not assinatura_valida(s.whatsapp_app_secret, corpo, request.headers.get("x-hub-signature-256")):
            raise HTTPException(status_code=401)
        try:
            payload = json.loads(corpo)
        except ValueError:
            raise HTTPException(status_code=400)

        payload = payload if isinstance(payload, dict) else {}
        for falha in extrair_falhas_de_entrega(payload):
            empresa = empresas.get(falha.phone_number_id)
            log.warning("Meta não entregou mensagem para ...%s (código %s): %s",
                        falha.telefone_final, falha.codigo, falha.titulo)
            if empresa:
                db.registrar_evento(empresa.id, None, "falha_entrega",
                                    {"codigo": falha.codigo, "titulo": falha.titulo})

        aceitas = 0
        for msg in extrair_mensagens(payload):
            if db.marcar_processada(msg.wamid):  # a Meta pode reenviar o mesmo evento
                tarefas.add_task(processar, msg)
                aceitas += 1
        # Responde rápido: a Meta reenvia se demorar.
        return {"ok": True, "aceitas": aceitas}

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "empresas": len(empresas)}

    # ---------- administração ----------
    def admin(authorization: str = Header("")) -> None:
        if not s.admin_token:
            raise HTTPException(status_code=503, detail="ADMIN_TOKEN não configurado")
        recebido = authorization.removeprefix("Bearer ").strip()
        if not hmac.compare_digest(recebido, s.admin_token):
            raise HTTPException(status_code=401)

    def empresa_ou_404(empresa_id: str) -> Empresa:
        e = por_id.get(empresa_id)
        if not e:
            raise HTTPException(status_code=404, detail="Empresa não encontrada")
        return e

    def conversa_da_empresa(empresa: Empresa, conversa_id: int):
        c = db.conversa(conversa_id)
        if not c or c["empresa_id"] != empresa.id:
            raise HTTPException(status_code=404, detail="Conversa não encontrada")
        return c

    @app.get("/admin/{empresa_id}/conversas", dependencies=[Depends(admin)])
    def listar_conversas(empresa_id: str, status: str | None = None) -> list[dict]:
        return db.listar_conversas(empresa_ou_404(empresa_id).id, status)

    @app.get("/admin/{empresa_id}/conversas/{conversa_id}/mensagens", dependencies=[Depends(admin)])
    def mensagens(empresa_id: str, conversa_id: int) -> list[dict]:
        conversa_da_empresa(empresa_ou_404(empresa_id), conversa_id)
        with db.tx() as c:
            rows = c.execute(
                "SELECT papel, texto, criada_em FROM mensagens WHERE conversa_id = ? AND texto IS NOT NULL ORDER BY id",
                (conversa_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    @app.post("/admin/{empresa_id}/conversas/{conversa_id}/responder", dependencies=[Depends(admin)])
    def responder_como_humano(empresa_id: str, conversa_id: int, corpo: RespostaHumana) -> dict:
        empresa = empresa_ou_404(empresa_id)
        conversa = conversa_da_empresa(empresa, conversa_id)
        contato = db.contato(conversa["contato_id"])
        if not enviador.enviar_texto(empresa.phone_number_id, contato["telefone"], corpo.texto):
            raise HTTPException(status_code=502, detail="Falha ao enviar pelo WhatsApp")
        db.adicionar_mensagem(conversa_id, "assistant", f"[atendente humano] {corpo.texto}", corpo.texto)
        return {"ok": True}

    @app.post("/admin/{empresa_id}/conversas/{conversa_id}/retomar", dependencies=[Depends(admin)])
    def devolver_ao_robo(empresa_id: str, conversa_id: int) -> dict:
        conversa_da_empresa(empresa_ou_404(empresa_id), conversa_id)
        db.definir_status_conversa(conversa_id, "bot")
        return {"ok": True}

    @app.get("/admin/{empresa_id}/solicitacoes", dependencies=[Depends(admin)])
    def listar_solicitacoes(empresa_id: str, status: str | None = None) -> list[dict]:
        return db.listar_solicitacoes(empresa_ou_404(empresa_id).id, status)

    @app.get("/admin/{empresa_id}/relatorio", dependencies=[Depends(admin)])
    def relatorio(empresa_id: str, dias: int = Query(7, ge=1, le=365)) -> dict:
        desde = (datetime.now(timezone.utc) - timedelta(days=dias)).isoformat(timespec="seconds")
        return db.relatorio(empresa_ou_404(empresa_id).id, desde)

    @app.delete("/admin/{empresa_id}/contatos/{telefone}", dependencies=[Depends(admin)])
    def apagar_contato(empresa_id: str, telefone: str) -> dict:
        # LGPD (art. 18): o titular pode pedir a eliminação dos dados.
        if not db.apagar_contato(empresa_ou_404(empresa_id).id, telefone):
            raise HTTPException(status_code=404, detail="Contato não encontrado")
        return {"ok": True}

    # Expostos para os testes.
    app.state.processar = processar
    return app
