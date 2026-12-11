"""Base de conhecimento por empresa: um arquivo YAML por cliente em empresas/."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class Empresa:
    id: str
    nome: str
    segmento: str
    phone_number_id: str            # ID do número na WhatsApp Cloud API
    numero_responsavel: str | None  # recebe avisos de transferência e novos pedidos
    dados: dict[str, Any] = field(default_factory=dict)

    def base_conhecimento(self) -> str:
        """Texto estável (mesmo a cada mensagem) para aproveitar o cache de prompt."""
        d = self.dados
        partes = [f"# Empresa: {self.nome}", f"Segmento: {self.segmento}"]
        for chave, titulo in (
            ("apresentacao", "Sobre a empresa"),
            ("endereco", "Endereço"),
            ("horario", "Horário de atendimento"),
            ("entrega", "Entrega"),
            ("pagamento", "Formas de pagamento"),
            ("tom", "Tom de voz"),
        ):
            if d.get(chave):
                partes.append(f"\n## {titulo}\n{str(d[chave]).strip()}")

        if d.get("catalogo"):
            partes.append("\n## Produtos e serviços (preços oficiais)")
            for item in d["catalogo"]:
                linha = f"- {item['nome']}"
                if item.get("preco") is not None:
                    linha += f" — {item['preco']}"
                if item.get("descricao"):
                    linha += f": {item['descricao']}"
                partes.append(linha)

        if d.get("faq"):
            partes.append("\n## Perguntas frequentes")
            for f in d["faq"]:
                partes.append(f"P: {f['pergunta']}\nR: {f['resposta']}")

        if d.get("regras"):
            partes.append("\n## Regras específicas desta empresa")
            partes.extend(f"- {r}" for r in d["regras"])

        return "\n".join(partes)


def carregar_empresas(diretorio: str) -> dict[str, Empresa]:
    """Retorna as empresas indexadas pelo phone_number_id do WhatsApp."""
    empresas: dict[str, Empresa] = {}
    for arquivo in sorted(Path(diretorio).glob("*.yaml")):
        d = yaml.safe_load(arquivo.read_text(encoding="utf-8")) or {}
        if d.get("ativo") is False:
            continue
        obrigatorios = ("id", "nome", "segmento", "phone_number_id")
        faltando = [k for k in obrigatorios if not d.get(k)]
        if faltando:
            raise ValueError(f"{arquivo.name}: campos obrigatórios ausentes: {', '.join(faltando)}")
        e = Empresa(
            id=str(d["id"]),
            nome=str(d["nome"]),
            segmento=str(d["segmento"]),
            phone_number_id=str(d["phone_number_id"]),
            numero_responsavel=str(d["numero_responsavel"]) if d.get("numero_responsavel") else None,
            dados=d,
        )
        if e.phone_number_id in empresas:
            raise ValueError(f"{arquivo.name}: phone_number_id repetido ({e.phone_number_id})")
        empresas[e.phone_number_id] = e
    return empresas
