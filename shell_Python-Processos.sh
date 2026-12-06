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

echo "== 3. Construindo a imagem Docker do coletor de processos =="
cat > "$PASTA_REPO/Dockerfile" << 'EOF'
FROM python:3.10-slim
WORKDIR /app
RUN mkdir -p /host/proc
RUN pip install --no-cache-dir mysql-connector-python psutil rich
COPY . .
CMD ["python", "captura-Processos.py"]
EOF

sudo docker build -t monfire-python-processos:latest "./$PASTA_REPO"

echo "== 4. Obtendo automaticamente o MAQUINA_ID desta instância =="
sudo mkdir -p /Monfire/python
sudo chown -R "$USER:$USER" /Monfire/python

if [ -f "$AGENTE_ENV" ] && grep -q '^MAQUINA_ID=[1-9][0-9]*$' "$AGENTE_ENV"; then
  MAQUINA_ID=$(sed -n 's/^MAQUINA_ID=//p' "$AGENTE_ENV")
  echo "Reutilizando MAQUINA_ID=$MAQUINA_ID encontrado em $AGENTE_ENV."
elif [ -n "$ID_INFORMADO" ]; then
  MAQUINA_ID="$ID_INFORMADO"
  if ! [[ "$MAQUINA_ID" =~ ^[1-9][0-9]*$ ]]; then
    echo "Erro: MAQUINA_ID deve ser um número inteiro positivo."
    exit 1
  fi
  printf 'MAQUINA_ID=%s\n' "$MAQUINA_ID" > "$AGENTE_ENV"
  echo "Arquivo $AGENTE_ENV criado com MAQUINA_ID=$MAQUINA_ID informado."
else
  echo "Consultando/registrando esta instância no banco ($IP_VM1)..."
  MAQUINA_ID=$(sudo docker run --rm \
    --network host \
    -v /:/host:ro \
    -e "DB_HOST=$IP_VM1" \
    -e "DB_PORT=$DB_PORT" \
    -e "DB_NAME=$DB_NAME" \
    -e "DB_USER=$DB_USER" \
    -e "DB_PASS=$DB_PASS" \
    monfire-python-processos:latest python -c '
import os
import socket
import mysql.connector

db_host = os.environ["DB_HOST"]
db_port = int(os.environ.get("DB_PORT", "3306"))
db_name = os.environ["DB_NAME"]
db_user = os.environ["DB_USER"]
db_pass = os.environ["DB_PASS"]

ip_atual = ""
try:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((db_host, db_port))
        ip_atual = s.getsockname()[0]
except Exception:
    ip_atual = socket.gethostbyname(socket.gethostname())

hostname_atual = ""
for caminho_host in ("/host/etc/hostname", "/etc/hostname"):
    if os.path.isfile(caminho_host):
        with open(caminho_host, "r", encoding="utf-8") as f:
            hostname_atual = f.read().strip()
        if hostname_atual:
            break
if not hostname_atual:
    hostname_atual = socket.gethostname().strip()

so_atual = "Linux"
for caminho_os in ("/host/etc/os-release", "/etc/os-release"):
    if os.path.isfile(caminho_os):
        with open(caminho_os, "r", encoding="utf-8") as f:
            for linha in f:
                if linha.startswith("PRETTY_NAME="):
                    so_atual = linha.split("=", 1)[1].strip().strip("\"")
                    break
        if so_atual != "Linux":
            break

macs = []
net_dir = "/sys/class/net"
if os.path.isdir(net_dir):
    for iface in sorted(os.listdir(net_dir)):
        if iface == "lo" or iface.startswith(("docker", "veth", "br-", "virbr")):
            continue
        addr_file = os.path.join(net_dir, iface, "address")
        if os.path.isfile(addr_file):
            with open(addr_file, "r", encoding="utf-8") as f:
                mac = f.read().strip().upper().replace("-", ":")
            if mac and mac != "00:00:00:00:00:00" and len(mac) == 17:
                macs.append(mac)

mac_principal = macs[0] if macs else "02:00:00:00:00:01"

conn = mysql.connector.connect(
    host=db_host,
    port=db_port,
    database=db_name,
    user=db_user,
    password=db_pass,
)
try:
    cur = conn.cursor()
    maquina_id = None

    if macs:
        placeholders = ",".join(["%s"] * len(macs))
        cur.execute(
            f"""
            SELECT id FROM maquina
            WHERE UPPER(REPLACE(TRIM(mac), "-", ":")) IN ({placeholders})
            ORDER BY FIELD(situacao, "ATIVA", "PENDENTE", "INATIVA"), id DESC
            LIMIT 1
            """,
            tuple(macs),
        )
        row = cur.fetchone()
        if row:
            maquina_id = row[0]

    if maquina_id is None and ip_atual:
        cur.execute(
            """
            SELECT id FROM maquina
            WHERE TRIM(ip) = %s
            ORDER BY FIELD(situacao, "ATIVA", "PENDENTE", "INATIVA"), id DESC
            LIMIT 1
            """,
            (ip_atual,),
        )
        row = cur.fetchone()
        if row:
            maquina_id = row[0]

    if maquina_id is None and hostname_atual:
        cur.execute(
            """
            SELECT id FROM maquina
            WHERE TRIM(hostname) = %s
            ORDER BY FIELD(situacao, "ATIVA", "PENDENTE", "INATIVA"), id DESC
            LIMIT 1
            """,
            (hostname_atual,),
        )
        row = cur.fetchone()
        if row:
            maquina_id = row[0]

    if maquina_id is not None:
        cur.execute(
            """
            UPDATE maquina
            SET hostname = COALESCE(NULLIF(hostname, ""), %s),
                mac = COALESCE(NULLIF(mac, ""), %s),
                ip = %s,
                sistema_operacional = COALESCE(NULLIF(sistema_operacional, ""), %s),
                situacao = "ATIVA",
                dtHr_atualizacao = CURRENT_TIMESTAMP
            WHERE id = %s
            """,
            (hostname_atual[:255], mac_principal, ip_atual[:45], so_atual[:100], maquina_id),
        )
    else:
        cur.execute("SELECT id FROM empresa WHERE id = 2 UNION SELECT id FROM empresa ORDER BY id DESC LIMIT 1")
        emp_row = cur.fetchone()
        fk_empresa = emp_row[0] if emp_row else 1

        cur.execute(
            """
            INSERT INTO maquina (
                nome, hostname, mac, ip, sistema_operacional,
                situacao, dtHr_ativacao, fk_empresa
            ) VALUES (%s, %s, %s, %s, %s, "ATIVA", CURRENT_TIMESTAMP, %s)
            """,
            (
                (hostname_atual or f"Maquina-{ip_atual}")[:50],
                hostname_atual[:255],
                mac_principal,
                ip_atual[:45],
                so_atual[:100],
                fk_empresa,
            ),
        )
        maquina_id = cur.lastrowid

    cur.execute(
        """
        INSERT IGNORE INTO configuracao_maquina (fk_maquina, fk_componente, ativa)
        SELECT %s, id, 1 FROM componente WHERE status_atividade = 1
        """,
        (maquina_id,),
    )

    cur.execute(
        """
        INSERT IGNORE INTO metrica_alerta (fk_configuracao_maquina, fk_nivel_alerta, limite)
        SELECT cm.id, na.id, CASE WHEN na.estado = "Atenção" THEN 45.00 ELSE 60.00 END
        FROM configuracao_maquina AS cm
        INNER JOIN componente AS comp ON comp.id = cm.fk_componente
        INNER JOIN tipo_componente AS tc ON tc.id = comp.fk_tipo_componente
        CROSS JOIN nivel_alerta AS na
        WHERE cm.fk_maquina = %s
          AND tc.codigo = "RAM_USO"
          AND na.estado IN ("Atenção", "Crítico")
          AND NOT EXISTS (
              SELECT 1 FROM metrica_alerta AS ma2 WHERE ma2.fk_configuracao_maquina = cm.id
          )
        """,
        (maquina_id,),
    )

    conn.commit()
    print(maquina_id)
finally:
    conn.close()
')

  if ! [[ "$MAQUINA_ID" =~ ^[1-9][0-9]*$ ]]; then
    echo "Erro: Não foi possível identificar ou cadastrar o MAQUINA_ID automaticamente (retorno: '$MAQUINA_ID')."
    exit 1
  fi

  printf 'MAQUINA_ID=%s\n' "$MAQUINA_ID" > "$AGENTE_ENV"
  echo "Identificado automaticamente MAQUINA_ID=$MAQUINA_ID e salvo em $AGENTE_ENV."
fi

echo "== 5. Configurando alertas do Slack =="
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