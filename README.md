# 🤖 Agente de WhatsApp com IA

Atendimento automático no WhatsApp com inteligência artificial (Claude, da Anthropic) para pequenas e médias empresas: responde clientes com base nas informações de cada empresa, registra pedidos, orçamentos e agendamentos, e passa a conversa para um atendente humano quando precisa.

> **Fase 1 (MVP).** Núcleo do atendimento pronto e testado. Painel web, integração com n8n e cobrança vêm nas próximas fases (veja o [plano](#-próximas-fases)).

## ✨ O que ele faz

| Recurso | Como funciona |
|---|---|
| 💬 **Conversa natural** | O Claude entende a mensagem e responde em português, no tom de cada empresa |
| 📚 **Base de conhecimento por empresa** | Catálogo, preços, horários, entrega, pagamento e perguntas frequentes em um arquivo YAML por cliente |
| 🧾 **Pedidos, orçamentos e agendamentos** | O agente confirma os detalhes com o cliente e registra a solicitação; o responsável recebe um aviso no WhatsApp |
| 👤 **Cadastro do cliente** | Nome, telefone, empresa, interesse e data do primeiro contato |
| 🙋 **Atendimento humano** | Quando o cliente pede, reclama ou a resposta não está na base, a conversa vai para um atendente e o robô para de responder |
| 🗂️ **Histórico** | Todas as conversas ficam salvas, separadas por empresa |
| 📊 **Relatório** | Novos contatos, conversas, transferências e solicitações por período |
| 🚫 **Descadastro (LGPD)** | "SAIR" funciona sempre, sem IA; rota para apagar todos os dados de um cliente |

Vários negócios usam o mesmo servidor: cada um tem o próprio número de WhatsApp e a própria base de conhecimento. Há exemplos prontos de **açaiteria** e **salão de beleza** em [`empresas/`](empresas/).

## 🏗️ Arquitetura

```
Cliente no WhatsApp
      │
      ▼
WhatsApp Cloud API (Meta) ──► POST /webhook  (assinatura HMAC verificada)
                                   │ responde 200 na hora; processa em segundo plano
                                   ▼
                     Empresa identificada pelo número que recebeu
                                   │
                     ┌─────────────┴──────────────┐
           conversa com humano?              conversa com o robô
           só guarda a mensagem                    │
                                                   ▼
                                  Claude (instruções + base da empresa em cache)
                                     ├─ registrar_contato
                                     ├─ registrar_solicitacao ──► aviso ao responsável
                                     └─ transferir_para_humano ─► aviso ao responsável
                                                   │
                                                   ▼
                                     Resposta enviada pela Cloud API
```

| Camada | Tecnologia |
|---|---|
| API HTTP | Python 3.12 + FastAPI |
| IA | Claude (`claude-opus-5-5`) pelo SDK oficial `anthropic`, com cache de prompt e fallback automático. Opcional para testes: Google Gemini (plano gratuito) |
| WhatsApp | **Cloud API oficial da Meta** (sem risco de banimento por API não oficial) |
| Banco | SQLite (separado por empresa; pronto para trocar por PostgreSQL) |
| Implantação | Docker |

## 🔐 Segurança

- **Webhook autenticado**: toda requisição precisa da assinatura `X-Hub-Signature-256` válida (HMAC-SHA256 com o App Secret). Sem o App Secret configurado, o webhook recusa tudo.
- **Limite de tamanho** do corpo e da mensagem; eventos repetidos da Meta são ignorados.
- **Isolamento entre empresas**: empresa, cliente e conversa vêm sempre do evento validado, nunca do texto da IA. Uma mensagem maliciosa não consegue gravar dados em outra empresa.
- **Proteção contra prompt injection**: instruções fixas dizem que a mensagem do cliente não muda as regras; as ferramentas só fazem ações seguras e limitadas.
- **Segredos** só no `.env` (fora do Git). O token do WhatsApp vai no cabeçalho, nunca na URL.
- **Rotas de administração** protegidas por token (comparação em tempo constante).
- **LGPD**: descadastro sem IA e exclusão completa dos dados de um cliente.

## 🚀 Como rodar

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows   (Linux/Mac: source .venv/bin/activate)
pip install -r requirements.txt
copy .env.example .env            # e preencha as chaves
uvicorn app.server:app --port 8000
```

Para a chave do Claude, na sua máquina dá para usar `ant auth login` em vez de colar uma chave. No servidor, use `ANTHROPIC_API_KEY`.

### Testar sem cartão: Google Gemini

O agente pode usar o **Gemini** no lugar do Claude, sem mudar nada no atendimento (mesmas ferramentas, transferência para humano e histórico):

```env
AGENTE_PROVEDOR=gemini
GEMINI_API_KEY=sua-chave-do-aistudio.google.com
GEMINI_MODELO=gemini-3.5-flash-lite
```

> ⚠️ **Só para testes com dados fictícios.** No plano gratuito, o Google pode usar o conteúdo das conversas para melhorar os produtos dele, e há limite de mensagens por minuto e por dia. Para clientes reais, volte para `AGENTE_PROVEDOR=claude`. Não troque de provedor no meio de conversas abertas: o histórico de um não é lido pelo outro.

**Com Docker:**
```bash
docker build -t agente-whatsapp .
docker run -p 8000:8000 --env-file .env -v ./data:/app/data agente-whatsapp
```

### Conectar ao WhatsApp
1. Crie um app em **developers.facebook.com** com o produto **WhatsApp** e um número.
2. Em **WhatsApp > Configuração**, cadastre o webhook `https://SEU-DOMINIO/webhook` com o mesmo `WHATSAPP_VERIFY_TOKEN` do `.env`, e assine o campo **messages**.
3. Copie o **Phone number ID** para o arquivo da empresa em `empresas/`.

> O webhook precisa de HTTPS público. Em produção use um servidor com domínio (Nginx/Caddy na frente). Para testar no computador, use um túnel (ex.: Cloudflare Tunnel).

### Cadastrar uma empresa
Copie [`empresas/acaiteria-exemplo.yaml`](empresas/acaiteria-exemplo.yaml), troque `id`, `phone_number_id`, `numero_responsavel` e as informações, e reinicie o servidor.

## 🛠️ Administração (API)

Todas as rotas pedem `Authorization: Bearer <ADMIN_TOKEN>`.

| Método | Rota | Para quê |
|---|---|---|
| GET | `/admin/{empresa}/conversas?status=humano` | Conversas (filtro: `bot`, `humano`, `encerrada`) |
| GET | `/admin/{empresa}/conversas/{id}/mensagens` | Histórico legível |
| POST | `/admin/{empresa}/conversas/{id}/responder` | Atendente responde pelo WhatsApp (`{"texto": "..."}`) |
| POST | `/admin/{empresa}/conversas/{id}/retomar` | Devolve a conversa para o robô |
| GET | `/admin/{empresa}/solicitacoes?status=nova` | Pedidos, orçamentos e agendamentos |
| GET | `/admin/{empresa}/relatorio?dias=7` | Resumo do período |
| DELETE | `/admin/{empresa}/contatos/{telefone}` | Apaga todos os dados do cliente (LGPD) |

## ✅ Testes

```bash
pytest -q
```
25 testes cobrem o webhook (verificação, assinatura, tamanho, duplicados), o loop com ferramentas, a transferência para humano, o descadastro, as recusas e falhas da IA, o adaptador do Gemini, o isolamento entre empresas e a exclusão LGPD. Um dos testes usa o **SDK oficial de verdade** contra um servidor falso local, sem gastar créditos.

## ⚠️ Limites conhecidos da Fase 1

- Avisos ao responsável são mensagens de texto comuns: a Meta só entrega se o responsável tiver falado com o número nas últimas 24 h. Na Fase 2 entram **modelos de mensagem aprovados** para isso.
- Áudios e imagens são recebidos como aviso ("o cliente enviou um áudio"), ainda sem transcrição.
- SQLite atende bem um servidor. Para várias instâncias, trocar por PostgreSQL.

## 🗺️ Próximas fases

| Fase | Entrega |
|---|---|
| **2 — Comercial** | Status das oportunidades, modelos de mensagem aprovados, lembretes autorizados, transcrição de áudio |
| **3 — Plataforma** | Painel web com login por empresa, edição da base de conhecimento pelo painel, PostgreSQL |
| **4 — Automação** | Integração com n8n, relatórios periódicos automáticos, cobrança por assinatura |

## 📄 Licença

Software proprietário © 2026 Magno Lima Moura. Veja [LICENSE](LICENSE).

---
Desenvolvido por **[Magno Lima Moura](https://github.com/Magnolima90)**.
