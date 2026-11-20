import os
import time
from collections import defaultdict

import mysql.connector
import psutil
from rich import print
from rich.markup import escape


CODIGO_RAM = "RAM_USO"
INTERVALO_PADRAO = 120
BYTES_POR_MB = 1024 * 1024
TAMANHO_MAX_NOME = 100
QUANTIDADE_EXIBIDA = 5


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
        print(f"[cyan]Processos e RAM serão lidos de {proc_do_host}.[/cyan]")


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


def coletar_processos():
    """Agrupa os processos pelo nome (como o Gerenciador de Tarefas: Firefox (16))
    e soma a memória RAM de cada grupo. Retorna [(nome, quantidade, memoria_mb)],
    do maior para o menor consumo."""
    grupos = defaultdict(lambda: [0, 0]) 

    for processo in psutil.process_iter(["name", "memory_info"]):
        nome = processo.info.get("name")
        memoria = processo.info.get("memory_info")

        if not nome or memoria is None or memoria.rss <= 0:
            continue

        grupo = grupos[nome[:TAMANHO_MAX_NOME]]
        grupo[0] += 1
        grupo[1] += memoria.rss

    processos = [
        (nome, quantidade, round(total_bytes / BYTES_POR_MB, 2))
        for nome, (quantidade, total_bytes) in grupos.items()
    ]
    return sorted(processos, key=lambda processo: processo[2], reverse=True)


def salvar_processos(conexao, cursor, configuracao_ram_id, uso_ram, processos):
    cursor.execute(
        "INSERT INTO captura (valor, fk_configuracao_maquina) VALUES (%s, %s)",
        (uso_ram, configuracao_ram_id),
    )
    captura_id = cursor.lastrowid

    cursor.executemany(
        """
        INSERT INTO captura_processo (fk_captura, nome, qtd_instancias, memoria_mb)
        VALUES (%s, %s, %s, %s)
        """,
        [(captura_id, nome, quantidade, memoria_mb) for nome, quantidade, memoria_mb in processos],
    )
    conexao.commit()
    return captura_id


def executar_coleta(maquina_id):
    processos = coletar_processos()
    uso_ram = psutil.virtual_memory().percent

    total_processos = sum(quantidade for _, quantidade, _ in processos)
    print(
        f"[bold cyan]{total_processos} processo(s) em {len(processos)} aplicativo(s) "
        f"| RAM: {uso_ram:.2f}%[/bold cyan]"
    )
    for nome, quantidade, memoria_mb in processos[:QUANTIDADE_EXIBIDA]:
        print(f"  {escape(nome)} ({quantidade}): [green]{memoria_mb:.1f} MB[/green]")

    conexao = conectar_banco()
    try:
        cursor = conexao.cursor(buffered=True)
        configuracao_ram_id = buscar_configuracao_ram(cursor, maquina_id)

        if configuracao_ram_id is None:
            print(f"[yellow]{CODIGO_RAM} não está ativa para a máquina {maquina_id}; coleta ignorada.[/yellow]\n")
            return

        captura_id = salvar_processos(conexao, cursor, configuracao_ram_id, uso_ram, processos)
        print(f"[blue]Captura {captura_id} salva com {len(processos)} aplicativo(s).[/blue]\n")
    finally:
        conexao.close()


def main():
    maquina_id = inteiro_positivo_do_ambiente("MAQUINA_ID")
    intervalo = inteiro_positivo_do_ambiente("INTERVALO_COLETA", INTERVALO_PADRAO)
    preparar_leitura_do_host()

    print(f"[bold cyan]Máquina {maquina_id} | Coleta de processos a cada {intervalo}s[/bold cyan]")

    try:
        while True:
            try:
                executar_coleta(maquina_id)
            except mysql.connector.Error as erro:
                print(f"[bold red]Erro ao salvar processos: {escape(str(erro))}[/bold red]\n")

            time.sleep(intervalo)
    except KeyboardInterrupt:
        print("\n[yellow]Coletor de processos encerrado.[/yellow]")


if __name__ == "__main__":
    main()