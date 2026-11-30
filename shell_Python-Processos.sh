#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")"

IP_VM1=${1:?Uso: ./shell_Python-Processos.sh <IP_PRIVADO_DA_VM1> [MAQUINA_ID]}
ID_INFORMADO=${2:-}

AGENTE_ENV="/Monfire/python/agente.env"
SLACK_ENV="/Monfire/slack.env"
REPO_URL="https://github.com/MonFire-2026/Python-Processos.git"
PASTA_REPO="Python-Processos"

DB_PORT=3306
DB_NAME="MonFire"
DB_USER="adm_monfire"
DB_PASS="Monfire@2026"
INTERVALO_COLETA=10

echo "== 1. Instalando Docker e Git (se necessário) =="
if ! command -v docker &> /dev/null || ! command -v git &> /dev/null; then
  sudo apt update
  sudo apt install -y docker.io git
fi
sudo systemctl enable --now docker

echo "== 2. Baixando ou atualizando o repositório Python-Processos =="
if [ -d "$PASTA_REPO/.git" ]; then
  git -C "$PASTA_REPO" pull
else
  git clone "$REPO_URL" "$PASTA_REPO"
fi

if [ ! -f "$PASTA_REPO/captura-Processos.py" ]; then
  echo "Erro: captura-Processos.py não encontrado dentro de $PASTA_REPO."
  exit 1
fi

echo "== 3. Configurando o MAQUINA_ID =="
sudo mkdir -p /Monfire/python
sudo chown -R "$USER:$USER" /Monfire/python

if [ -f "$AGENTE_ENV" ] && grep -q '^MAQUINA_ID=[1-9][0-9]*$' "$AGENTE_ENV"; then
  MAQUINA_ID=$(sed -n 's/^MAQUINA_ID=//p' "$AGENTE_ENV")
  echo "Reutilizando MAQUINA_ID=$MAQUINA_ID encontrado em $AGENTE_ENV."
else
  if [ -n "$ID_INFORMADO" ]; then
    MAQUINA_ID="$ID_INFORMADO"
  else
    read -rp "Informe o ID desta máquina cadastrado no banco (MAQUINA_ID): " MAQUINA_ID
  fi

  if ! [[ "$MAQUINA_ID" =~ ^[1-9][0-9]*$ ]]; then
    echo "Erro: MAQUINA_ID deve ser um número inteiro positivo."
    exit 1
  fi

  printf 'MAQUINA_ID=%s\n' "$MAQUINA_ID" > "$AGENTE_ENV"
  echo "Arquivo $AGENTE_ENV criado com MAQUINA_ID=$MAQUINA_ID."
fi

echo "== 4. Configurando alertas do Slack =="
if sudo test -f "$SLACK_ENV" && sudo grep -q '^SLACK_WEBHOOK_URL=https://hooks\.slack\.com/' "$SLACK_ENV"; then
  echo "Reutilizando configuração existente do Slack em $SLACK_ENV."
else
  read -rsp "Cole a URL do Incoming Webhook do Slack (https://hooks.slack.com/...): " SLACK_WEBHOOK_URL
  echo

  if [[ "$SLACK_WEBHOOK_URL" != https://hooks.slack.com/* ]]; then
    echo "Erro: A URL do Webhook informada é inválida."
    exit 1
  fi

  printf 'SLACK_WEBHOOK_URL=%s\n' "$SLACK_WEBHOOK_URL" \
    | sudo tee "$SLACK_ENV" > /dev/null
  sudo chmod 600 "$SLACK_ENV"
fi

echo "== 5. Construindo a imagem Docker do coletor de processos =="
cat > "$PASTA_REPO/Dockerfile" << 'EOF'
FROM python:3.10-slim
WORKDIR /app
RUN mkdir -p /host/proc
RUN pip install --no-cache-dir mysql-connector-python psutil rich
COPY . .
CMD ["python", "captura-Processos.py"]
EOF

sudo docker build -t monfire-python-processos:latest "./$PASTA_REPO"

echo "== 6. Iniciando o container ctr-python-processos =="
sudo docker rm -f ctr-python-processos 2>/dev/null || true

sudo docker run -d \
  --name ctr-python-processos \
  --restart unless-stopped \
  --network host \
  -v /:/host:ro \
  -v /proc:/host/proc:ro \
  --env-file "$AGENTE_ENV" \
  --env-file "$SLACK_ENV" \
  -e "DB_HOST=$IP_VM1" \
  -e "DB_PORT=$DB_PORT" \
  -e "DB_NAME=$DB_NAME" \
  -e "DB_USER=$DB_USER" \
  -e "DB_PASS=$DB_PASS" \
  -e "INTERVALO_COLETA=$INTERVALO_COLETA" \
  monfire-python-processos:latest

echo "== Pronto! Coletor ativo para a Máquina ID $MAQUINA_ID =="
sudo docker ps --filter "name=ctr-python-processos"