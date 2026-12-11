# Implantação em produção (servidor 24 h)

Este guia põe o agente no ar numa VPS Linux com **HTTPS automático**. Tempo estimado: 30 a 40 minutos na primeira vez.

## O que você precisa

| Item | Opções | Custo aproximado |
|---|---|---|
| **VPS** com Ubuntu 22.04 ou 24.04, 1 GB de RAM | Hostinger, Contabo, Magalu Cloud, DigitalOcean, Oracle Cloud (camada gratuita) | R$ 0 a R$ 40/mês |
| **Domínio ou subdomínio** apontando para a VPS | Subdomínio de um domínio seu (ex.: `agente.seudominio.com.br`) ou grátis no [DuckDNS](https://www.duckdns.org) | R$ 0 a R$ 40/ano |
| **Chave da IA** | Claude (recomendado para clientes reais) | conforme o uso |
| **Conta do WhatsApp com forma de pagamento** e número próprio | Meta for Developers | respostas a clientes são gratuitas |

> O túnel `trycloudflare.com` serve só para testes: o endereço muda a cada vez que é ligado.

## 1. Preparar a VPS

Entre na VPS por SSH e instale o Docker:

```bash
sudo apt update && sudo apt upgrade -y
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER   # saia e entre de novo no SSH depois deste comando
```

Libere só as portas necessárias no firewall:

```bash
sudo ufw allow OpenSSH
sudo ufw allow 80
sudo ufw allow 443
sudo ufw enable
```

## 2. Apontar o domínio

No painel do seu domínio (ou no DuckDNS), crie um registro **A** com o nome escolhido (ex.: `agente`) apontando para o **IP da VPS**. Confira com:

```bash
ping agente.seudominio.com.br
```

## 3. Baixar o projeto e configurar

```bash
git clone https://github.com/Magnolima90/agente-whatsapp-ia.git
cd agente-whatsapp-ia
cp .env.example .env
nano .env
```

No `.env`, preencha no mínimo:

```env
DOMINIO=agente.seudominio.com.br
AGENTE_PROVEDOR=claude
ANTHROPIC_API_KEY=...
WHATSAPP_TOKEN=...              # token PERMANENTE (usuário do sistema), não o de teste
WHATSAPP_APP_SECRET=...
WHATSAPP_VERIFY_TOKEN=...       # invente um texto longo
WHATSAPP_API_VERSION=v25.0
ADMIN_TOKEN=...                 # gere com: openssl rand -base64 32
```

Proteja o arquivo: `chmod 600 .env`

Cadastre as empresas atendidas (fora do Git, porque têm telefones):

```bash
mkdir -p empresas-local data
cp empresas/acaiteria-exemplo.yaml empresas-local/minha-empresa.yaml
nano empresas-local/minha-empresa.yaml   # phone_number_id, numero_responsavel, cardápio...
sudo chown -R 1000:1000 data             # o agente roda sem root, com o usuário 1000
```

## 4. Ligar

```bash
docker compose up -d --build
docker compose ps                         # os dois serviços devem aparecer "running"/"healthy"
curl https://agente.seudominio.com.br/health
```

A primeira chamada pode levar alguns segundos enquanto o Caddy obtém o certificado HTTPS.

## 5. Cadastrar o webhook na Meta

No app da Meta: **WhatsApp → Configuração → Webhook**

- **URL de callback:** `https://agente.seudominio.com.br/webhook`
- **Verificar token:** o mesmo `WHATSAPP_VERIFY_TOKEN` do `.env`
- Assine o campo **messages**.

Mande uma mensagem para o número e acompanhe:

```bash
docker compose logs -f agente
```

Falhas de entrega avisadas pela Meta aparecem como `Meta não entregou mensagem ... (código NNN)`.

## Operação do dia a dia

| Tarefa | Comando |
|---|---|
| Ver os registros | `docker compose logs -f agente` |
| Reiniciar após mudar um cadastro em `empresas-local/` | `docker compose restart agente` |
| Atualizar para a versão nova do código | `git pull && docker compose up -d --build` |
| Backup do banco | `cp data/agente.db backup-$(date +%F).db` (guarde fora da VPS) |
| Relatório de uma empresa | `curl -H "Authorization: Bearer $ADMIN_TOKEN" https://agente.seudominio.com.br/admin/ID-DA-EMPRESA/relatorio` |

## Checklist de segurança

- [ ] `.env` com `chmod 600` e nunca enviado para o Git
- [ ] Token do WhatsApp **permanente**, de um usuário do sistema, com só as permissões `whatsapp_business_messaging` e `whatsapp_business_management`
- [ ] `ADMIN_TOKEN` longo e aleatório
- [ ] Firewall só com 22, 80 e 443
- [ ] Backup diário do `data/agente.db`
- [ ] Autenticação em dois fatores no portfólio da Meta
