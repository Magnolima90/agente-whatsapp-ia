"""Ferramentas que o Claude pode chamar durante o atendimento.

Segurança: empresa, contato e conversa vêm sempre do servidor (do webhook validado),
nunca dos argumentos do modelo. Assim uma mensagem maliciosa não consegue gravar
dados em nome de outra empresa ou de outro cliente.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .db import Database
from .knowledge import Empresa

TIPOS_SOLICITACAO = ["orcamento", "pedido", "agendamento", "outro"]

# Ordem fixa e conteúdo estável: mudar as ferramentas invalida o cache de prompt.
TOOLS: list[dict[str, Any]] = [
    {
        "name": "registrar_contato",
        "description": (
            "Salva ou atualiza os dados do cliente com quem você está conversando. "
            "Use assim que o cliente informar o nome, a empresa dele ou o que procura. "
            "Envie null nos campos que o cliente não informou."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "nome": {"type": ["string", "null"], "description": "Nome do cliente."},
                "empresa": {"type": ["string", "null"], "description": "Empresa do cliente, se for pessoa jurídica."},
                "interesse": {"type": ["string", "null"], "description": "Produto ou serviço de interesse, em poucas palavras."},
            },
            "required": ["nome", "empresa", "interesse"],
            "additionalProperties": False,
        },
    },
    {
        "name": "registrar_solicitacao",
        "description": (
            "Registra um pedido, orçamento ou agendamento para a equipe da empresa dar andamento. "
            "Use só depois de confirmar os detalhes com o cliente (itens, quantidades, data, endereço). "
            "Não promete prazo nem confirma horário: a equipe confirma depois."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "tipo": {"type": "string", "enum": TIPOS_SOLICITACAO},
                "descricao": {"type": "string", "description": "Resumo claro do que o cliente quer."},
                "observacoes": {
                    "type": ["string", "null"],
                    "description": "Detalhes extras: endereço, data desejada, forma de pagamento etc.",
                },
            },
            "required": ["tipo", "descricao", "observacoes"],
            "additionalProperties": False,
        },
    },
    {
        "name": "atualizar_solicitacao",
        "description": (
            "Corrige ou completa uma solicitação que você JÁ registrou nesta conversa "
            "(ex.: o cliente trocou um item, informou o troco, o nome ou o endereço depois). "
            "Envie a descrição e as observações COMPLETAS e atualizadas, não só a mudança. "
            "Use isto em vez de registrar de novo: registrar duas vezes faz a loja preparar o pedido duas vezes."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "numero_solicitacao": {"type": "integer", "description": "Número devolvido por registrar_solicitacao."},
                "descricao": {"type": "string", "description": "Resumo completo e atualizado."},
                "observacoes": {
                    "type": ["string", "null"],
                    "description": "Detalhes completos e atualizados: endereço, pagamento, troco etc.",
                },
            },
            "required": ["numero_solicitacao", "descricao", "observacoes"],
            "additionalProperties": False,
        },
    },
    {
        "name": "transferir_para_humano",
        "description": (
            "Passa a conversa para um atendente humano. Use quando o cliente pedir para falar "
            "com uma pessoa, reclamar, tratar de pagamento ou cobrança, ou quando a resposta "
            "não estiver nas informações da empresa. Depois de usar, avise o cliente que um "
            "atendente vai continuar o atendimento."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "motivo": {"type": "string", "description": "Por que a conversa precisa de um humano."},
            },
            "required": ["motivo"],
            "additionalProperties": False,
        },
    },
]


@dataclass
class Contexto:
    empresa: Empresa
    contato_id: int
    conversa_id: int
    telefone: str
    transferido: bool = False
    motivo_transferencia: str | None = None
    avisos: list[str] = field(default_factory=list)  # avisos para o responsável da empresa


def _texto(v: Any, limite: int = 500) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    return s[:limite] or None


def executar(db: Database, ctx: Contexto, nome: str, entrada: dict[str, Any]) -> tuple[str, bool]:
    """Executa uma ferramenta. Retorna (resultado para o modelo, é_erro)."""
    if nome == "registrar_contato":
        db.atualizar_contato(
            ctx.contato_id,
            nome=_texto(entrada.get("nome"), 120),
            empresa_cliente=_texto(entrada.get("empresa"), 120),
            interesse=_texto(entrada.get("interesse"), 300),
        )
        db.registrar_evento(ctx.empresa.id, ctx.conversa_id, "contato_atualizado")
        return "Dados do cliente salvos.", False

    if nome == "registrar_solicitacao":
        tipo = entrada.get("tipo")
        descricao = _texto(entrada.get("descricao"), 2000)
        if tipo not in TIPOS_SOLICITACAO or not descricao:
            return "Erro: informe um tipo válido e uma descrição.", True
        abertas = db.solicitacoes_abertas_da_conversa(ctx.empresa.id, ctx.conversa_id, tipo)
        if abertas:
            # Proteção no servidor contra pedido duplicado (o modelo às vezes registra de novo).
            numeros = ", ".join(f"#{r['id']}" for r in abertas)
            return (
                f"Não registrado: já existe {tipo} aberto nesta conversa ({numeros}). "
                "Para corrigir ou completar, use atualizar_solicitacao com o número. "
                "Se o cliente quer mesmo um segundo pedido separado, inclua os dois itens "
                "na descrição atualizada do pedido existente."
            ), True
        sid = db.criar_solicitacao(
            ctx.empresa.id, ctx.contato_id, tipo, descricao,
            {"observacoes": _texto(entrada.get("observacoes"), 2000)},
        )
        db.registrar_evento(ctx.empresa.id, ctx.conversa_id, "solicitacao_criada", {"id": sid, "tipo": tipo})
        contato = db.contato(ctx.contato_id)
        quem = (contato["nome"] if contato and contato["nome"] else None) or ctx.telefone
        ctx.avisos.append(f"🆕 Nova solicitação #{sid} ({tipo}) de {quem} ({ctx.telefone}):\n{descricao}")
        return json.dumps({"ok": True, "numero_solicitacao": sid}), False

    if nome == "atualizar_solicitacao":
        sid = entrada.get("numero_solicitacao")
        descricao = _texto(entrada.get("descricao"), 2000)
        if not isinstance(sid, int) or isinstance(sid, bool) or not descricao:
            return "Erro: informe o número da solicitação e a descrição completa.", True
        if sid not in {r["id"] for r in db.solicitacoes_abertas_da_conversa(ctx.empresa.id, ctx.conversa_id)}:
            return (f"Erro: a solicitação #{sid} não foi registrada nesta conversa ou já está "
                    "em andamento com a equipe. Se precisar mudar, transfira para humano."), True
        ok = db.atualizar_solicitacao(
            sid, ctx.empresa.id, ctx.contato_id, descricao,
            {"observacoes": _texto(entrada.get("observacoes"), 2000)},
        )
        if not ok:
            return "Erro: não foi possível atualizar. Transfira para humano.", True
        db.registrar_evento(ctx.empresa.id, ctx.conversa_id, "solicitacao_atualizada", {"id": sid})
        obs = _texto(entrada.get("observacoes"), 2000)
        ctx.avisos.append(f"✏️ Solicitação #{sid} ATUALIZADA ({ctx.telefone}):\n{descricao}"
                          + (f"\n{obs}" if obs else ""))
        return json.dumps({"ok": True, "numero_solicitacao": sid}), False

    if nome == "transferir_para_humano":
        motivo = _texto(entrada.get("motivo"), 500) or "não informado"
        ctx.transferido = True
        ctx.motivo_transferencia = motivo
        return "Conversa transferida. Avise o cliente que um atendente vai continuar.", False

    return f"Erro: ferramenta desconhecida '{nome}'.", True
