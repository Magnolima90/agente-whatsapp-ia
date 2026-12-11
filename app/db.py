"""Banco SQLite com separação por empresa (empresa_id em todas as tabelas de dados)."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS contatos (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    empresa_id       TEXT NOT NULL,
    telefone         TEXT NOT NULL,
    nome             TEXT,
    empresa_cliente  TEXT,
    interesse        TEXT,
    primeiro_contato TEXT NOT NULL,
    ultimo_contato   TEXT NOT NULL,
    opt_out          INTEGER NOT NULL DEFAULT 0,
    UNIQUE (empresa_id, telefone)
);

CREATE TABLE IF NOT EXISTS conversas (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    empresa_id  TEXT NOT NULL,
    contato_id  INTEGER NOT NULL REFERENCES contatos(id) ON DELETE CASCADE,
    status      TEXT NOT NULL DEFAULT 'bot',     -- bot | humano | encerrada
    motivo_humano TEXT,
    criada_em   TEXT NOT NULL,
    atualizada_em TEXT NOT NULL
);

-- Histórico exatamente como enviado à API do Claude (para reenviar sem alterar).
CREATE TABLE IF NOT EXISTS mensagens (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    conversa_id INTEGER NOT NULL REFERENCES conversas(id) ON DELETE CASCADE,
    papel       TEXT NOT NULL,                   -- user | assistant
    conteudo    TEXT NOT NULL,                   -- JSON (string ou lista de blocos)
    texto       TEXT,                            -- texto legível para o painel
    criada_em   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS solicitacoes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    empresa_id  TEXT NOT NULL,
    contato_id  INTEGER NOT NULL REFERENCES contatos(id) ON DELETE CASCADE,
    tipo        TEXT NOT NULL,                   -- orcamento | pedido | agendamento | outro
    descricao   TEXT NOT NULL,
    detalhes    TEXT,                            -- JSON
    status      TEXT NOT NULL DEFAULT 'nova',    -- nova | em_andamento | concluida | cancelada
    criada_em   TEXT NOT NULL
);

-- Mensagens do WhatsApp já processadas (a Meta pode reenviar o mesmo evento).
CREATE TABLE IF NOT EXISTS whatsapp_ids (
    wamid      TEXT PRIMARY KEY,
    recebida_em TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eventos (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    empresa_id  TEXT NOT NULL,
    conversa_id INTEGER,
    tipo        TEXT NOT NULL,
    dados       TEXT,
    criado_em   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_conversas_contato ON conversas(contato_id, id);
CREATE INDEX IF NOT EXISTS idx_mensagens_conversa ON mensagens(conversa_id, id);
CREATE INDEX IF NOT EXISTS idx_solicitacoes_empresa ON solicitacoes(empresa_id, status);
"""


def agora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(SCHEMA)
        self._lock = threading.RLock()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    # ---- idempotência ----
    def marcar_processada(self, wamid: str) -> bool:
        """Retorna False se a mensagem já tinha sido processada."""
        with self.tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO whatsapp_ids (wamid, recebida_em) VALUES (?, ?)",
                (wamid, agora()),
            )
            return cur.rowcount == 1

    # ---- contatos ----
    def obter_ou_criar_contato(self, empresa_id: str, telefone: str, nome: str | None) -> sqlite3.Row:
        with self.tx() as c:
            c.execute(
                """INSERT INTO contatos (empresa_id, telefone, nome, primeiro_contato, ultimo_contato)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (empresa_id, telefone) DO UPDATE SET ultimo_contato = excluded.ultimo_contato""",
                (empresa_id, telefone, nome, agora(), agora()),
            )
            return c.execute(
                "SELECT * FROM contatos WHERE empresa_id = ? AND telefone = ?", (empresa_id, telefone)
            ).fetchone()

    def atualizar_contato(self, contato_id: int, **campos: Any) -> None:
        permitidos = {"nome", "empresa_cliente", "interesse", "opt_out"}
        campos = {k: v for k, v in campos.items() if k in permitidos and v not in (None, "")}
        if not campos:
            return
        sets = ", ".join(f"{k} = ?" for k in campos)
        with self.tx() as c:
            c.execute(f"UPDATE contatos SET {sets} WHERE id = ?", (*campos.values(), contato_id))

    def contato(self, contato_id: int) -> sqlite3.Row | None:
        with self.tx() as c:
            return c.execute("SELECT * FROM contatos WHERE id = ?", (contato_id,)).fetchone()

    def apagar_contato(self, empresa_id: str, telefone: str) -> bool:
        """LGPD: remove o contato e tudo ligado a ele (conversas, mensagens, solicitações)."""
        with self.tx() as c:
            cur = c.execute(
                "DELETE FROM contatos WHERE empresa_id = ? AND telefone = ?", (empresa_id, telefone)
            )
            return cur.rowcount > 0

    # ---- conversas ----
    def conversa_ativa(self, empresa_id: str, contato_id: int, inatividade_horas: int = 24) -> sqlite3.Row:
        """Conversa em andamento do contato. Depois de 24h parado, o robô começa uma conversa nova
        (o histórico antigo continua salvo, só não é reenviado à IA)."""
        limite = (datetime.now(timezone.utc) - timedelta(hours=inatividade_horas)).isoformat(timespec="seconds")
        with self.tx() as c:
            row = c.execute(
                """SELECT * FROM conversas WHERE contato_id = ? AND status != 'encerrada'
                   ORDER BY id DESC LIMIT 1""",
                (contato_id,),
            ).fetchone()
            if row and row["status"] == "bot" and row["atualizada_em"] < limite:
                c.execute("UPDATE conversas SET status = 'encerrada' WHERE id = ?", (row["id"],))
                row = None
            if row:
                return row
            cur = c.execute(
                "INSERT INTO conversas (empresa_id, contato_id, criada_em, atualizada_em) VALUES (?, ?, ?, ?)",
                (empresa_id, contato_id, agora(), agora()),
            )
            return c.execute("SELECT * FROM conversas WHERE id = ?", (cur.lastrowid,)).fetchone()

    def definir_status_conversa(self, conversa_id: int, status: str, motivo: str | None = None) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE conversas SET status = ?, motivo_humano = ?, atualizada_em = ? WHERE id = ?",
                (status, motivo, agora(), conversa_id),
            )

    def conversa(self, conversa_id: int) -> sqlite3.Row | None:
        with self.tx() as c:
            return c.execute("SELECT * FROM conversas WHERE id = ?", (conversa_id,)).fetchone()

    # ---- mensagens ----
    def adicionar_mensagem(self, conversa_id: int, papel: str, conteudo: Any, texto: str | None) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO mensagens (conversa_id, papel, conteudo, texto, criada_em) VALUES (?, ?, ?, ?, ?)",
                (conversa_id, papel, json.dumps(conteudo, ensure_ascii=False), texto, agora()),
            )
            c.execute("UPDATE conversas SET atualizada_em = ? WHERE id = ?", (agora(), conversa_id))

    def historico(self, conversa_id: int) -> list[dict[str, Any]]:
        with self.tx() as c:
            rows = c.execute(
                "SELECT papel, conteudo FROM mensagens WHERE conversa_id = ? ORDER BY id", (conversa_id,)
            ).fetchall()
        return [{"role": r["papel"], "content": json.loads(r["conteudo"])} for r in rows]

    # ---- solicitações ----
    def criar_solicitacao(
        self, empresa_id: str, contato_id: int, tipo: str, descricao: str, detalhes: dict | None
    ) -> int:
        with self.tx() as c:
            cur = c.execute(
                """INSERT INTO solicitacoes (empresa_id, contato_id, tipo, descricao, detalhes, criada_em)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (empresa_id, contato_id, tipo, descricao,
                 json.dumps(detalhes or {}, ensure_ascii=False), agora()),
            )
            return int(cur.lastrowid)

    def solicitacoes_abertas_da_conversa(self, empresa_id: str, conversa_id: int, tipo: str | None = None) -> list[sqlite3.Row]:
        """Solicitações ainda 'nova' criadas nesta conversa (para corrigir em vez de duplicar)."""
        sql = """SELECT * FROM solicitacoes WHERE empresa_id = ? AND status = 'nova' AND id IN (
                     SELECT CAST(json_extract(dados, '$.id') AS INTEGER) FROM eventos
                     WHERE empresa_id = ? AND conversa_id = ? AND tipo = 'solicitacao_criada')"""
        params: list[Any] = [empresa_id, empresa_id, conversa_id]
        if tipo:
            sql += " AND tipo = ?"
            params.append(tipo)
        with self.tx() as c:
            return c.execute(sql + " ORDER BY id", params).fetchall()

    def atualizar_solicitacao(
        self, sid: int, empresa_id: str, contato_id: int, descricao: str, detalhes: dict | None
    ) -> bool:
        """Só altera solicitação ainda 'nova', da mesma empresa e do mesmo cliente."""
        with self.tx() as c:
            cur = c.execute(
                """UPDATE solicitacoes SET descricao = ?, detalhes = ?
                   WHERE id = ? AND empresa_id = ? AND contato_id = ? AND status = 'nova'""",
                (descricao, json.dumps(detalhes or {}, ensure_ascii=False), sid, empresa_id, contato_id),
            )
            return cur.rowcount == 1

    def listar_solicitacoes(self, empresa_id: str, status: str | None = None) -> list[dict]:
        sql = """SELECT s.*, ct.nome, ct.telefone FROM solicitacoes s
                 JOIN contatos ct ON ct.id = s.contato_id WHERE s.empresa_id = ?"""
        params: list[Any] = [empresa_id]
        if status:
            sql += " AND s.status = ?"
            params.append(status)
        with self.tx() as c:
            return [dict(r) for r in c.execute(sql + " ORDER BY s.id DESC", params).fetchall()]

    def listar_conversas(self, empresa_id: str, status: str | None = None) -> list[dict]:
        sql = """SELECT cv.*, ct.nome, ct.telefone FROM conversas cv
                 JOIN contatos ct ON ct.id = cv.contato_id WHERE cv.empresa_id = ?"""
        params: list[Any] = [empresa_id]
        if status:
            sql += " AND cv.status = ?"
            params.append(status)
        with self.tx() as c:
            return [dict(r) for r in c.execute(sql + " ORDER BY cv.atualizada_em DESC", params).fetchall()]

    # ---- eventos / relatório ----
    def registrar_evento(self, empresa_id: str, conversa_id: int | None, tipo: str, dados: dict | None = None) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO eventos (empresa_id, conversa_id, tipo, dados, criado_em) VALUES (?, ?, ?, ?, ?)",
                (empresa_id, conversa_id, tipo, json.dumps(dados or {}, ensure_ascii=False), agora()),
            )

    def relatorio(self, empresa_id: str, desde: str) -> dict[str, Any]:
        with self.tx() as c:
            def um(sql: str, *p: Any) -> int:
                return int(c.execute(sql, p).fetchone()[0])
            return {
                "desde": desde,
                "novos_contatos": um(
                    "SELECT COUNT(*) FROM contatos WHERE empresa_id = ? AND primeiro_contato >= ?", empresa_id, desde),
                "conversas": um(
                    "SELECT COUNT(*) FROM conversas WHERE empresa_id = ? AND criada_em >= ?", empresa_id, desde),
                "transferidas_humano": um(
                    "SELECT COUNT(*) FROM eventos WHERE empresa_id = ? AND tipo = 'transferido_humano' AND criado_em >= ?",
                    empresa_id, desde),
                "mensagens_nao_entregues": um(
                    "SELECT COUNT(*) FROM eventos WHERE empresa_id = ? AND tipo = 'falha_entrega' AND criado_em >= ?",
                    empresa_id, desde),
                "solicitacoes": {
                    r[0]: r[1] for r in c.execute(
                        """SELECT tipo, COUNT(*) FROM solicitacoes WHERE empresa_id = ? AND criada_em >= ?
                           GROUP BY tipo""", (empresa_id, desde)).fetchall()
                },
            }
