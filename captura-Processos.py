import json
import os
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime

import mysql.connector
import psutil
from rich import print
from rich.markup import escape


CODIGO_RAM = "RAM_USO"
INTERVALO_PADRAO = 10
JANELA_CAPTURA_RECENTE_S = 60
BYTES_POR_MB = 1024 * 1024
TAMANHO_MAX_NOME = 100
QUANTIDADE_EXIBIDA = 5
LIMIAR_ALERTA_RAM_PADRAO = 60.0
COOLDOWN_ALERTA_SLACK_S = 300

STATUS_ATIVOS = {
    psutil.STATUS_RUNNING,
    psutil.STATUS_SLEEPING,
    psutil.STATUS_DISK_SLEEP,
    psutil.STATUS_IDLE,
}

ultimo_alerta_slack = {
    "timestamp": 0.0,
    "nivel": None,
}


def inteiro_positivo_do_ambiente(nome, padrao=None):
    valor = os.getenv(nome, "").strip()

    if not valor and padrao is not None:
        return padrao

    try:
        numero = int(valor)
    except ValueError as erro:
        raise ValueError(f"A variável {nome} deve ser um inteiro positivo.") from erro

    if numero <= 0:
        raise ValueError(f"A variável {nome} deve ser um inteiro positivo.")

    return numero


def conectar_banco():
    return mysql.connector.connect(
        host=os.getenv("DB_HOST", "localhost"),
        port=int(os.getenv("DB_PORT", "3306")),
        database=os.getenv("DB_NAME", "MonFire"),
        user=os.getenv("DB_USER", "aluno"),
        password=os.getenv("DB_PASS", "sptech"),
    )


def preparar_leitura_do_host():
    proc_do_host = "/host/proc"

    if os.path.isdir(proc_do_host):
        psutil.PROCFS_PATH = proc_do_host
        print(f"[cyan]Processos e recursos serão lidos de {proc_do_host}.[/cyan]")


def buscar_identificacao_maquina(cursor, maquina_id):
    try:
        cursor.execute(
            """
            SELECT m.nome, COALESCE(NULLIF(e.unidade, ''), e.razao_social)
            FROM maquina AS m
            LEFT JOIN empresa AS e ON e.id = m.fk_empresa
            WHERE m.id = %s
            """,
            (maquina_id,),
        )
        linha = cursor.fetchone()
        if linha:
            nome_maquina = linha[0] or f"Máquina {maquina_id}"
            nome_empresa = linha[1] or "MonFire"
            return nome_maquina, nome_empresa
    except mysql.connector.Error:
        pass

    return f"Máquina {maquina_id}", "MonFire"


def enviar_alerta_slack(
    nome_maquina,
    nome_empresa,
    nivel_alerta,
    uso_ram_total,
    limite_atingido,
    top_aplicativos,
):
    webhook_url = os.getenv("SLACK_WEBHOOK_URL", "").strip()

    if not webhook_url:
        print("[yellow]SLACK_WEBHOOK_URL não configurado; alerta no Slack ignorado.[/yellow]")
        return False

    data_hora = datetime.now().strftime("%d/%m/%Y %H:%M:%S")

    linhas_top = "\n".join(
        f"• {nome} ({qtd}x): {mem_mb:.2f} MB"
        for nome, qtd, _status, mem_mb in top_aplicativos[:3]
    )

    if nivel_alerta == "Crítico":
        cabecalho = ":red_circle: *Alerta Crítico - MonFire*"
    else:
        cabecalho = ":warning: *Alerta de Atenção - MonFire*"

    texto = (
        f"{cabecalho}\n"
        f"*Empresa:* {nome_empresa}\n"
        f"*Máquina:* {nome_maquina}\n"
        f"*Componente:* Memória RAM ({CODIGO_RAM})\n"
        f"*Nível:* {nivel_alerta}\n"
        f"*Valor capturado:* {uso_ram_total:.2f} %\n"
        f"*Limite configurado ({nivel_alerta}):* {limite_atingido:.2f} %\n"
        f"*Data e hora:* {data_hora}\n\n"
        f"*Principais consumidores de RAM:*\n{linhas_top}"
    )

    payload = json.dumps({"text": texto}).encode("utf-8")
    requisicao = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(requisicao, timeout=10) as resposta:
            corpo = resposta.read().decode("utf-8").strip()
            if resposta.status == 200 and corpo == "ok":
                print(
                    f"[bold green]Alerta de nível {nivel_alerta} enviado ao Slack com sucesso.[/bold green]"
                )
                return True
            print(f"[bold red]Slack recusou o alerta: {escape(corpo)}[/bold red]")
            return False
    except urllib.error.HTTPError as erro:
        detalhe = erro.read().decode("utf-8", errors="replace").strip()
        print(f"[bold red]Slack recusou o alerta (HTTP {erro.code}): {escape(detalhe)}[/bold red]")
        return False
    except (urllib.error.URLError, TimeoutError) as erro:
        print(f"[bold red]Falha de rede ao enviar alerta ao Slack: {escape(str(erro))}[/bold red]")
        return False


def buscar_configuracao_e_limites_ram(cursor, maquina_id):
    cursor.execute(
        """
        SELECT
            cm.id,
            MAX(CASE WHEN na.estado = 'Atenção' THEN ma.limite END) AS limite_atencao,
            MAX(CASE WHEN na.estado = 'Crítico' THEN ma.limite END) AS limite_critico
        FROM configuracao_maquina AS cm
        INNER JOIN componente AS comp ON comp.id = cm.fk_componente
        INNER JOIN tipo_componente AS tc ON tc.id = comp.fk_tipo_componente
        LEFT JOIN metrica_alerta AS ma ON ma.fk_configuracao_maquina = cm.id
        LEFT JOIN nivel_alerta AS na ON na.id = ma.fk_nivel_alerta
        WHERE cm.fk_maquina = %s
            AND cm.ativa = 1
            AND comp.status_atividade = 1
            AND tc.codigo = %s
        GROUP BY cm.id
        """,
        (maquina_id, CODIGO_RAM),
    )
    linha = cursor.fetchone()
    if not linha:
        return None, None, None

    configuracao_id = linha[0]
    limite_atencao = float(linha[1]) if linha[1] is not None else None
    limite_critico = (
        float(linha[2]) if linha[2] is not None else LIMIAR_ALERTA_RAM_PADRAO
    )
    return configuracao_id, limite_atencao, limite_critico


def mapear_status(status_psutil):
    if status_psutil in STATUS_ATIVOS:
        return "Ativo"
    return "Suspenso"


def coletar_aplicativos():
    """
    Coleta o consumo de Memória RAM (MB) e o status dos processos em execução,
    agrupando por nome do aplicativo e ordenando do maior para o menor consumo.
    """
    grupos = defaultdict(lambda: [0, "Suspenso", 0])

    for processo in psutil.process_iter(["name", "memory_info", "status"]):
        try:
            nome = processo.info.get("name")
            memoria = processo.info.get("memory_info")
            if not nome or memoria is None or memoria.rss <= 0:
                continue

            status = mapear_status(processo.info.get("status"))
            chave = nome[:TAMANHO_MAX_NOME]

            grupo = grupos[chave]
            grupo[0] += 1
            if status == "Ativo":
                grupo[1] = "Ativo"
            grupo[2] += memoria.rss
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    aplicativos = [
        (
            nome,
            dados[0],
            dados[1],
            round(dados[2] / BYTES_POR_MB, 2),
        )
        for nome, dados in grupos.items()
    ]

    return sorted(aplicativos, key=lambda item: item[3], reverse=True)


def buscar_captura_recente(cursor, configuracao_ram_id):
    cursor.execute(
        """
        SELECT id
        FROM captura
        WHERE fk_configuracao_maquina = %s
            AND dtHr_captura >= DATE_SUB(CURRENT_TIMESTAMP, INTERVAL %s SECOND)
        ORDER BY dtHr_captura DESC, id DESC
        LIMIT 1
        """,
        (configuracao_ram_id, JANELA_CAPTURA_RECENTE_S),
    )
    linha = cursor.fetchone()
    return linha[0] if linha else None


def salvar_aplicativos(conexao, cursor, configuracao_ram_id, uso_ram_total, aplicativos):
    captura_id = buscar_captura_recente(cursor, configuracao_ram_id)
    captura_criada = captura_id is None

    if captura_criada:
        cursor.execute(
            "INSERT INTO captura (valor, fk_configuracao_maquina) VALUES (%s, %s)",
            (uso_ram_total, configuracao_ram_id),
        )
        captura_id = cursor.lastrowid

    cursor.executemany(
        """
        INSERT INTO captura_aplicativo (
            fk_captura,
            nome,
            qtd_instancias,
            status,
            memoria_mb
        )
        VALUES (%s, %s, %s, %s, %s)
        """,
        [
            (captura_id, nome, qtd, status, mem_mb)
            for nome, qtd, status, mem_mb in aplicativos
        ],
    )
    conexao.commit()
    return captura_id, captura_criada


def executar_coleta(maquina_id):
    memoria_host = psutil.virtual_memory()
    uso_ram_total = round(memoria_host.percent, 2)
    ram_total_mb = memoria_host.total / BYTES_POR_MB

    aplicativos = coletar_aplicativos()
    total_processos = sum(item[1] for item in aplicativos)

    print(
        f"[bold cyan]{total_processos} processo(s) em {len(aplicativos)} aplicativo(s) "
        f"| RAM Total: {uso_ram_total:.2f}%[/bold cyan]"
    )

    for nome, qtd, status, mem_mb in aplicativos[:QUANTIDADE_EXIBIDA]:
        print(
            f"  {escape(nome)} ({qtd}) [{status}]: "
            f"RAM [green]{mem_mb:.1f} MB[/green]"
        )

    ram_top3_mb = sum(item[3] for item in aplicativos[:3])
    pct_ram_top3 = (ram_top3_mb / ram_total_mb * 100) if ram_total_mb > 0 else 0.0

    conexao = conectar_banco()
    try:
        cursor = conexao.cursor(buffered=True)

        configuracao_ram_id, limite_atencao, limite_critico = (
            buscar_configuracao_e_limites_ram(cursor, maquina_id)
        )

        if configuracao_ram_id is None:
            print(
                f"[yellow]{CODIGO_RAM} não está ativa para a máquina {maquina_id}; "
                "coleta ignorada.[/yellow]\n"
            )
            return

        nivel_alerta = None
        limite_atingido = None

        if limite_critico is not None and (
            uso_ram_total >= limite_critico or pct_ram_top3 >= limite_critico
        ):
            nivel_alerta = "Crítico"
            limite_atingido = limite_critico
        elif limite_atencao is not None and (
            uso_ram_total >= limite_atencao or pct_ram_top3 >= limite_atencao
        ):
            nivel_alerta = "Atenção"
            limite_atingido = limite_atencao

        if nivel_alerta is not None:
            cor_log = "bold red" if nivel_alerta == "Crítico" else "bold yellow"
            print(
                f"[{cor_log}]ALERTA ({nivel_alerta}): Uso de RAM em {uso_ram_total:.1f}% "
                f"(Limite configurado: {limite_atingido:.1f}% | Top 3: {pct_ram_top3:.1f}%).[/{cor_log}]"
            )

            agora = time.monotonic()
            expirou_cooldown = (
                agora - ultimo_alerta_slack["timestamp"]
            ) >= COOLDOWN_ALERTA_SLACK_S
            escalou_para_critico = (
                nivel_alerta == "Crítico"
                and ultimo_alerta_slack["nivel"] != "Crítico"
            )

            if expirou_cooldown or escalou_para_critico:
                nome_maquina, nome_empresa = buscar_identificacao_maquina(
                    cursor, maquina_id
                )
                if enviar_alerta_slack(
                    nome_maquina,
                    nome_empresa,
                    nivel_alerta,
                    uso_ram_total,
                    limite_atingido,
                    aplicativos,
                ):
                    ultimo_alerta_slack["timestamp"] = agora
                    ultimo_alerta_slack["nivel"] = nivel_alerta
        else:
            ultimo_alerta_slack["nivel"] = None

        captura_id, captura_criada = salvar_aplicativos(
            conexao, cursor, configuracao_ram_id, uso_ram_total, aplicativos
        )
        origem = "criada" if captura_criada else "reaproveitada"
        print(
            f"[blue]{len(aplicativos)} aplicativo(s) salvos na captura {captura_id} ({origem}).[/blue]\n"
        )
    finally:
        conexao.close()


def main():
    maquina_id = inteiro_positivo_do_ambiente("MAQUINA_ID")
    intervalo = inteiro_positivo_do_ambiente("INTERVALO_COLETA", INTERVALO_PADRAO)
    preparar_leitura_do_host()

    print(
        f"[bold cyan]Máquina {maquina_id} | Coleta de aplicativos a cada {intervalo}s[/bold cyan]"
    )

    try:
        while True:
            try:
                executar_coleta(maquina_id)
            except mysql.connector.Error as erro:
                print(
                    f"[bold red]Erro ao salvar aplicativos: {escape(str(erro))}[/bold red]\n"
                )

            time.sleep(intervalo)
    except KeyboardInterrupt:
        print("\n[yellow]Coletor de aplicativos encerrado.[/yellow]")


if __name__ == "__main__":
    main()