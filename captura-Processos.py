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
JANELA_AMOSTRAGEM_S = 1.0
JANELA_CAPTURA_RECENTE_S = 60
BYTES_POR_MB = 1024 * 1024
TAMANHO_MAX_NOME = 100
QUANTIDADE_EXIBIDA = 5
LIMIAR_ALERTA_RAM = 60.0
COOLDOWN_ALERTA_SLACK_S = 300

STATUS_ATIVOS = {
    psutil.STATUS_RUNNING,
    psutil.STATUS_SLEEPING,
    psutil.STATUS_DISK_SLEEP,
    psutil.STATUS_IDLE,
}

ultimo_alerta_slack = 0.0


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


def buscar_dados_alerta(cursor, maquina_id):
    nome_empresa = "Não identificada"
    nome_maquina = f"Máquina {maquina_id}"

    try:
        cursor.execute(
            "SELECT nome, fk_empresa FROM maquina WHERE id = %s",
            (maquina_id,),
        )
        linha_maquina = cursor.fetchone()
        if linha_maquina:
            if linha_maquina[0]:
                nome_maquina = linha_maquina[0]
            fk_empresa = linha_maquina[1]
            if fk_empresa:
                for coluna in ("nome_fantasia", "razao_social", "nome"):
                    try:
                        cursor.execute(
                            f"SELECT {coluna} FROM empresa WHERE id = %s",
                            (fk_empresa,),
                        )
                        linha_empresa = cursor.fetchone()
                        if linha_empresa and linha_empresa[0]:
                            nome_empresa = linha_empresa[0]
                            break
                    except mysql.connector.Error:
                        continue
    except mysql.connector.Error:
        pass

    return nome_empresa, nome_maquina


def enviar_alerta_slack(nome_empresa, nome_maquina, uso_ram_total, top_aplicativos):
    webhook_url = os.getenv("SLACK_WEBHOOK_URL", "").strip()

    if not webhook_url:
        print("[yellow]SLACK_WEBHOOK_URL não configurado; alerta no Slack ignorado.[/yellow]")
        return False

    data_hora = datetime.now().strftime("%d/%m/%Y %H:%M:%S")

    linhas_top = "\n".join(
        f"• {nome} ({qtd}x): {mem_mb:.2f} MB | CPU {cpu:.2f} %"
        for nome, qtd, _status, cpu, mem_mb, _disco, _rede in top_aplicativos[:3]
    )

    texto = (
        f":red_circle: *Alerta Crítico - MonFire*\n"
        f"*Empresa:* {nome_empresa}\n"
        f"*Máquina:* {nome_maquina}\n"
        f"*Componente:* Memória RAM ({CODIGO_RAM})\n"
        f"*Valor capturado:* {uso_ram_total:.2f} %\n"
        f"*Limite atingido:* {LIMIAR_ALERTA_RAM:.2f} %\n"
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
                print("[bold green]Alerta de Risco Alto enviado ao Slack com sucesso.[/bold green]")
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


def buscar_configuracao_ram(cursor, maquina_id):
    cursor.execute(
        """
        SELECT cm.id
        FROM configuracao_maquina AS cm
        INNER JOIN componente AS comp ON comp.id = cm.fk_componente
        INNER JOIN tipo_componente AS tc ON tc.id = comp.fk_tipo_componente
        WHERE cm.fk_maquina = %s
            AND cm.ativa = 1
            AND comp.status_atividade = 1
            AND tc.codigo = %s
        """,
        (maquina_id, CODIGO_RAM),
    )
    linha = cursor.fetchone()
    return linha[0] if linha else None


def ler_bytes_disco_processo(processo):
    try:
        io = processo.io_counters()
        return io.read_bytes + io.write_bytes
    except (psutil.NoSuchProcess, psutil.AccessDenied, AttributeError):
        return None


def mapear_status(status_psutil):
    if status_psutil in STATUS_ATIVOS:
        return "Ativo"
    return "Suspenso"


def coletar_aplicativos():
    """
    Coleta métricas de CPU (%), Memória (MB), Disco (MB/s), Rede (Mbps) e Status
    em duas passagens para calcular taxas instantâneas e agrupar por aplicativo.
    """
    nucleos_logicos = psutil.cpu_count(logical=True) or 1
    snapshot_inicial = {}

    for processo in psutil.process_iter(["pid", "name"]):
        try:
            nome = processo.info.get("name")
            if not nome:
                continue

            processo.cpu_percent(interval=None)
            bytes_disco = ler_bytes_disco_processo(processo)
            snapshot_inicial[processo.pid] = (processo, bytes_disco)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    inicio = time.monotonic()
    time.sleep(JANELA_AMOSTRAGEM_S)
    duracao = max(time.monotonic() - inicio, 0.1)

    grupos = defaultdict(lambda: [0, "Suspenso", 0.0, 0, 0.0, 0.0])

    for pid, (processo, bytes_disco_inicial) in snapshot_inicial.items():
        try:
            with processo.oneshot():
                nome = processo.name()
                memoria = processo.memory_info()
                if not nome or memoria is None or memoria.rss <= 0:
                    continue

                cpu_pct = processo.cpu_percent(interval=None) / nucleos_logicos
                status = mapear_status(processo.status())

                bytes_disco_atual = ler_bytes_disco_processo(processo)
                if bytes_disco_inicial is not None and bytes_disco_atual is not None:
                    delta_disco = max(bytes_disco_atual - bytes_disco_inicial, 0)
                    taxa_disco_bytes_s = delta_disco / duracao
                else:
                    taxa_disco_bytes_s = 0.0

                rede_mbps = 0.0

                chave = nome[:TAMANHO_MAX_NOME]
                grupo = grupos[chave]
                grupo[0] += 1
                if status == "Ativo":
                    grupo[1] = "Ativo"
                grupo[2] += cpu_pct
                grupo[3] += memoria.rss
                grupo[4] += taxa_disco_bytes_s
                grupo[5] += rede_mbps
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    aplicativos = [
        (
            nome,
            dados[0],
            dados[1],
            round(min(dados[2], 100.0), 2),
            round(dados[3] / BYTES_POR_MB, 2),
            round(dados[4] / BYTES_POR_MB, 2),
            round(dados[5], 2),
        )
        for nome, dados in grupos.items()
    ]

    return sorted(aplicativos, key=lambda item: item[4], reverse=True)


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
            uso_cpu,
            memoria_mb,
            disco_mb_s,
            rede_mbps
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        [
            (captura_id, nome, qtd, status, cpu, mem_mb, disco, rede)
            for nome, qtd, status, cpu, mem_mb, disco, rede in aplicativos
        ],
    )
    conexao.commit()
    return captura_id, captura_criada


def executar_coleta(maquina_id):
    global ultimo_alerta_slack

    memoria_host = psutil.virtual_memory()
    uso_ram_total = round(memoria_host.percent, 2)
    ram_total_mb = memoria_host.total / BYTES_POR_MB

    aplicativos = coletar_aplicativos()
    total_processos = sum(item[1] for item in aplicativos)

    print(
        f"[bold cyan]{total_processos} processo(s) em {len(aplicativos)} aplicativo(s) "
        f"| RAM Total: {uso_ram_total:.2f}%[/bold cyan]"
    )

    for nome, qtd, status, cpu, mem_mb, disco, rede in aplicativos[:QUANTIDADE_EXIBIDA]:
        print(
            f"  {escape(nome)} ({qtd}) [{status}]: "
            f"CPU [yellow]{cpu:.1f}%[/yellow] | "
            f"RAM [green]{mem_mb:.1f} MB[/green] | "
            f"Disco {disco:.2f} MB/s | Rede {rede:.2f} Mbps"
        )

    ram_top3_mb = sum(item[4] for item in aplicativos[:3])
    pct_ram_top3 = (ram_top3_mb / ram_total_mb * 100) if ram_total_mb > 0 else 0.0
    risco_alto = uso_ram_total >= LIMIAR_ALERTA_RAM or pct_ram_top3 >= LIMIAR_ALERTA_RAM

    if risco_alto:
        print(
            f"[bold red]ALERTA: Uso de RAM em {uso_ram_total:.1f}% "
            f"(Top 3 processos consomem {pct_ram_top3:.1f}% da RAM total).[/bold red]"
        )

    conexao = conectar_banco()
    try:
        cursor = conexao.cursor(buffered=True)

        if risco_alto:
            agora = time.monotonic()
            if (agora - ultimo_alerta_slack) >= COOLDOWN_ALERTA_SLACK_S:
                nome_empresa, nome_maquina = buscar_dados_alerta(cursor, maquina_id)
                if enviar_alerta_slack(nome_empresa, nome_maquina, uso_ram_total, aplicativos):
                    ultimo_alerta_slack = agora

        configuracao_ram_id = buscar_configuracao_ram(cursor, maquina_id)

        if configuracao_ram_id is None:
            print(
                f"[yellow]{CODIGO_RAM} não está ativa para a máquina {maquina_id}; "
                "coleta ignorada.[/yellow]\n"
            )
            return

        captura_id, captura_criada = salvar_aplicativos(
            conexao, cursor, configuracao_ram_id, uso_ram_total, aplicativos
        )
        origem = "criada" if captura_criada else "reaproveitada"
        print(f"[blue]{len(aplicativos)} aplicativo(s) salvos na captura {captura_id} ({origem}).[/blue]\n")
    finally:
        conexao.close()


def main():
    maquina_id = inteiro_positivo_do_ambiente("MAQUINA_ID")
    intervalo = inteiro_positivo_do_ambiente("INTERVALO_COLETA", INTERVALO_PADRAO)
    preparar_leitura_do_host()

    print(f"[bold cyan]Máquina {maquina_id} | Coleta de aplicativos a cada {intervalo}s[/bold cyan]")

    try:
        while True:
            try:
                executar_coleta(maquina_id)
            except mysql.connector.Error as erro:
                print(f"[bold red]Erro ao salvar aplicativos: {escape(str(erro))}[/bold red]\n")

            time.sleep(intervalo)
    except KeyboardInterrupt:
        print("\n[yellow]Coletor de aplicativos encerrado.[/yellow]")


if __name__ == "__main__":
    main()