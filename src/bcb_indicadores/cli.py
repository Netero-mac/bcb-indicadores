"""Interface de linha de comando (argparse).

Uso:
    bcb-indicadores coletar [--series selic ipca] [--desde dd/mm/aaaa] [--ate dd/mm/aaaa]
    bcb-indicadores ultimos <série> [--n 10] [--json]
    bcb-indicadores resumo [--json]
    bcb-indicadores exportar <série> --csv arquivo.csv [--formato excel]
                             [--desde dd/mm/aaaa] [--ate dd/mm/aaaa]
    bcb-indicadores verificar [--sem-api]
    bcb-indicadores web [--porta 8000] [--nao-abrir]
    bcb-indicadores site --saida pasta
    bcb-indicadores agendar [--hora 19:00] [--remover]
    bcb-indicadores atalho [--remover]
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sys
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from pathlib import Path

from bcb_indicadores import __version__, banco
from bcb_indicadores.cliente import ClienteSGS, ErroAPI, Observacao, parse_data
from bcb_indicadores.coleta import Cliente, coletar_serie
from bcb_indicadores.formatacao import TRACO, data_br, numero_br, tabela
from bcb_indicadores.relatorios import (
    ResumoSerie,
    observacoes_do_indicador,
    resumo_do_banco,
    resumos_derivados,
)
from bcb_indicadores.series import DERIVADAS, SERIES, Derivada, Serie, buscar_derivada, buscar_serie

BANCO_PADRAO = "bcb_indicadores.db"
VARIAVEL_BANCO = "BCB_INDICADORES_DB"

# Marca, no resumo, as séries sem dado novo há mais tempo que o normal.
MARCA_DESATUALIZADA = "*"

# Casas decimais extras dos números calculados (média, variação) na saída JSON.
CASAS_EXTRAS_JSON = 4

# Códigos de saída
OK, ERRO = 0, 1


# ---------------------------------------------------------------------------
# Conversores usados pelo argparse (erros viram mensagens amigáveis)
# ---------------------------------------------------------------------------


def _tipo_serie(texto: str) -> Serie:
    try:
        return buscar_serie(texto)
    except KeyError as erro:
        raise argparse.ArgumentTypeError(erro.args[0]) from erro


def _tipo_indicador(texto: str) -> Serie | Derivada:
    """Como ``_tipo_serie``, mas aceita também os indicadores derivados (ex.: ipca12m)."""
    derivada = buscar_derivada(texto)
    if derivada is not None:
        return derivada
    try:
        return buscar_serie(texto)
    except KeyError as erro:
        extras = ", ".join(d.apelido for d in DERIVADAS)
        raise argparse.ArgumentTypeError(f"{erro.args[0]}; derivados: {extras}") from erro


def _tipo_data(texto: str) -> date:
    try:
        return parse_data(texto)
    except ValueError as erro:
        raise argparse.ArgumentTypeError(f"data inválida {texto!r}; use dd/mm/aaaa") from erro


def _tipo_positivo(texto: str) -> int:
    try:
        numero = int(texto)
    except ValueError:
        numero = 0
    if numero < 1:
        raise argparse.ArgumentTypeError(f"esperado um inteiro positivo, recebido {texto!r}")
    return numero


def _tipo_porta(texto: str) -> int:
    try:
        porta = int(texto)
    except ValueError:
        porta = -1
    if not 0 <= porta <= 65535:
        raise argparse.ArgumentTypeError(f"porta inválida {texto!r}; use um número de 0 a 65535")
    return porta


def criar_parser() -> argparse.ArgumentParser:
    apelidos = ", ".join(f"{s.apelido} ({s.codigo})" for s in SERIES)
    parser = argparse.ArgumentParser(
        prog="bcb-indicadores",
        description="Indicadores econômicos do Banco Central (API SGS) no terminal.",
        epilog=f"Séries disponíveis: {apelidos}.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--banco",
        type=Path,
        default=Path(os.environ.get(VARIAVEL_BANCO, BANCO_PADRAO)),
        help=f"arquivo SQLite (padrão: ${VARIAVEL_BANCO} ou {BANCO_PADRAO})",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="mostra detalhes das requisições"
    )
    sub = parser.add_subparsers(dest="comando", required=True, metavar="COMANDO")

    p = sub.add_parser("coletar", help="baixa as séries da API e grava no banco")
    p.add_argument(
        "--series",
        nargs="+",
        type=_tipo_serie,
        default=list(SERIES),
        metavar="SÉRIE",
        help="séries a coletar (padrão: todas)",
    )
    p.add_argument(
        "--desde",
        type=_tipo_data,
        metavar="DD/MM/AAAA",
        help="data inicial (padrão: continua de onde parou ou 01/01/2000)",
    )
    p.add_argument("--ate", type=_tipo_data, metavar="DD/MM/AAAA", help="data final (padrão: hoje)")
    p.set_defaults(funcao=cmd_coletar)

    p = sub.add_parser("ultimos", help="mostra as últimas observações de uma série")
    p.add_argument(
        "serie", type=_tipo_indicador, metavar="SÉRIE", help="apelido, código ou derivado"
    )
    p.add_argument("--n", type=_tipo_positivo, default=10, help="quantidade (padrão: 10)")
    _opcao_json(p)
    p.set_defaults(funcao=cmd_ultimos)

    p = sub.add_parser("resumo", help="último valor, variação e média de 12 meses de cada série")
    _opcao_json(p)
    p.set_defaults(funcao=cmd_resumo)

    p = sub.add_parser("exportar", help="exporta uma série para CSV")
    p.add_argument(
        "serie", type=_tipo_indicador, metavar="SÉRIE", help="apelido, código ou derivado"
    )
    p.add_argument("--csv", type=Path, required=True, metavar="ARQUIVO", help="arquivo de saída")
    p.add_argument(
        "--formato",
        choices=("padrao", "excel"),
        default="padrao",
        help="padrao: vírgula, ponto decimal e data ISO (pandas, R, bancos de dados); "
        "excel: ponto e vírgula, vírgula decimal e dd/mm/aaaa (Excel em português)",
    )
    p.add_argument("--desde", type=_tipo_data, metavar="DD/MM/AAAA", help="data inicial")
    p.add_argument("--ate", type=_tipo_data, metavar="DD/MM/AAAA", help="data final")
    p.set_defaults(funcao=cmd_exportar)

    p = sub.add_parser(
        "verificar", help="confere o banco (buracos, séries paradas) e se a API responde"
    )
    p.add_argument("--sem-api", action="store_true", help="não testa a conexão com a API")
    p.set_defaults(funcao=cmd_verificar)

    p = sub.add_parser("site", help="gera a interface como site estático (ex.: GitHub Pages)")
    p.add_argument("--saida", type=Path, required=True, metavar="PASTA", help="pasta de saída")
    p.set_defaults(funcao=cmd_site)

    p = sub.add_parser("agendar", help="agenda a coleta para rodar sozinha todo dia")
    p.add_argument("--hora", default="19:00", metavar="HH:MM", help="horário (padrão: 19:00)")
    p.add_argument("--remover", action="store_true", help="remove o agendamento")
    p.set_defaults(funcao=cmd_agendar)

    p = sub.add_parser("atalho", help="cria um atalho da interface no menu de aplicativos")
    p.add_argument("--remover", action="store_true", help="remove o atalho")
    p.set_defaults(funcao=cmd_atalho)

    p = sub.add_parser("web", help="abre uma interface no navegador para ver os dados")
    p.add_argument(
        "--porta", type=_tipo_porta, default=8000, help="porta local do servidor (padrão: 8000)"
    )
    p.add_argument("--nao-abrir", action="store_true", help="não abre o navegador automaticamente")
    p.set_defaults(funcao=cmd_web)

    return parser


def _opcao_json(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--json",
        action="store_true",
        help="saída em JSON (valores como texto, para não perder casas decimais)",
    )


# ---------------------------------------------------------------------------
# Comandos
# ---------------------------------------------------------------------------


def cmd_coletar(args: argparse.Namespace, cliente: Cliente | None) -> int:
    cliente = cliente or ClienteSGS()
    falhas = 0
    with banco.abrir_banco(args.banco) as conexao:
        for serie in args.series:
            print(f"Coletando {serie.nome} ({serie.codigo})...", flush=True)
            try:
                r = coletar_serie(conexao, cliente, serie, desde=args.desde, ate=args.ate)
            except (ErroAPI, ValueError) as erro:
                falhas += 1
                print(f"  ERRO: {erro}", file=sys.stderr)
                continue
            print(
                f"  {data_br(r.inicio)} a {data_br(r.fim)}: {r.recebidos} recebidos, "
                f"{r.inseridos} novos, {r.atualizados} atualizados"
            )
    print(f"Banco: {args.banco}")
    return ERRO if falhas else OK


def cmd_ultimos(args: argparse.Namespace, _cliente: Cliente | None) -> int:
    serie: Serie | Derivada = args.serie
    with banco.abrir_banco(args.banco) as conexao:
        if isinstance(serie, Derivada):
            observacoes = observacoes_do_indicador(conexao, serie)[-args.n :]
        else:
            observacoes = banco.ultimos(conexao, serie.codigo, args.n)
    if not observacoes:
        return _sem_dados(serie)

    if args.json:
        dados = {**_identificacao(serie), "observacoes": [_obs_json(o) for o in observacoes]}
        _imprimir_json(dados)
        return OK

    origem = "calculado" if isinstance(serie, Derivada) else f"código {serie.codigo}"
    print(f"{serie.nome} ({origem}) — em {serie.unidade}\n")
    linhas = [[data_br(o.data), numero_br(o.valor, serie.casas)] for o in observacoes]
    print(tabela(["Data", "Valor"], linhas, direita={1}))
    return OK


def cmd_resumo(args: argparse.Namespace, _cliente: Cliente | None) -> int:
    with banco.abrir_banco(args.banco) as conexao:
        resumos = [resumo_do_banco(conexao, serie) for serie in SERIES]
        if all(r.ultima is None for r in resumos):
            print("Banco vazio. Rode primeiro: bcb-indicadores coletar", file=sys.stderr)
            return ERRO
        resumos += resumos_derivados(conexao)

    if args.json:
        _imprimir_json([_resumo_json(r) for r in resumos])
        return OK

    cabecalho = ["Série", "Unidade", "Data", "Último", "Var. 12m", "Média 12m"]
    print(tabela(cabecalho, [_linha_resumo(r) for r in resumos], direita={3, 4, 5}))
    if any(r.desatualizada for r in resumos):
        print(
            f"\n{MARCA_DESATUALIZADA} Sem dados novos há mais tempo que o normal para a série. "
            "Confira se a coleta está rodando (bcb-indicadores coletar)."
        )
    return OK


def _linha_resumo(r: ResumoSerie) -> list[str]:
    s = r.serie
    if r.ultima is None:
        return [s.nome, s.unidade, TRACO, TRACO, TRACO, TRACO]

    if r.variacao_12m is None:
        variacao = TRACO
    elif s.eh_taxa:
        # Para taxas, a diferença está em pontos percentuais (p.p.).
        variacao = f"{numero_br(r.variacao_12m, s.casas, sinal=True)} p.p."
    else:
        relativa = numero_br(r.variacao_12m_pct, 2, sinal=True)
        variacao = f"{numero_br(r.variacao_12m, s.casas, sinal=True)} ({relativa}%)"

    return [
        s.nome,
        s.unidade,
        data_br(r.ultima.data) + (f" {MARCA_DESATUALIZADA}" if r.desatualizada else ""),
        numero_br(r.ultima.valor, s.casas),
        variacao,
        numero_br(r.media_12m, s.casas),
    ]


def _identificacao(serie: Serie | Derivada) -> dict[str, object]:
    return {
        "apelido": serie.apelido,
        "codigo": serie.codigo if isinstance(serie, Serie) else None,
        "nome": serie.nome,
        "unidade": serie.unidade,
        "periodicidade": serie.periodicidade,
    }


def _obs_json(o: Observacao) -> dict[str, str]:
    return {"data": o.data.isoformat(), "valor": str(o.valor)}


def _decimal_json(valor: Decimal | None, casas: int) -> str | None:
    if valor is None:
        return None
    return str(valor.quantize(Decimal(1).scaleb(-casas)))


def _resumo_json(r: ResumoSerie) -> dict[str, object]:
    casas = r.serie.casas + CASAS_EXTRAS_JSON
    return {
        **_identificacao(r.serie),
        "ultima": _obs_json(r.ultima) if r.ultima else None,
        "referencia_12m": _obs_json(r.referencia_12m) if r.referencia_12m else None,
        "variacao_12m": _decimal_json(r.variacao_12m, casas),
        "variacao_12m_pct": _decimal_json(r.variacao_12m_pct, CASAS_EXTRAS_JSON),
        "media_12m": _decimal_json(r.media_12m, casas),
        "desatualizada": r.desatualizada,
    }


def _imprimir_json(dados: object) -> None:
    print(json.dumps(dados, ensure_ascii=False, indent=2))


def cmd_exportar(args: argparse.Namespace, _cliente: Cliente | None) -> int:
    serie: Serie | Derivada = args.serie
    with banco.abrir_banco(args.banco) as conexao:
        observacoes = observacoes_do_indicador(conexao, serie)
    if not observacoes:
        return _sem_dados(serie)
    if args.desde and args.ate and args.desde > args.ate:
        print("A data inicial é posterior à data final.", file=sys.stderr)
        return ERRO
    observacoes = [
        o
        for o in observacoes
        if (args.desde is None or o.data >= args.desde) and (args.ate is None or o.data <= args.ate)
    ]
    if not observacoes:
        print(f"Nenhuma observação de {serie.nome} no período informado.", file=sys.stderr)
        return ERRO

    if args.formato == "excel":
        # Excel em português: ";" separa colunas porque a vírgula é decimal. O BOM
        # (utf-8-sig) faz o Excel reconhecer o UTF-8 em vez de estragar os acentos.
        with args.csv.open("w", newline="", encoding="utf-8-sig") as arquivo:
            escritor = csv.writer(arquivo, delimiter=";")
            escritor.writerow(["data", "valor"])
            escritor.writerows(
                (data_br(o.data), str(o.valor).replace(".", ",")) for o in observacoes
            )
    else:
        # CSV "universal": separador vírgula, ponto decimal e data ISO, fácil de
        # ler no pandas, R, planilhas e bancos de dados.
        with args.csv.open("w", newline="", encoding="utf-8") as arquivo:
            escritor = csv.writer(arquivo)
            escritor.writerow(["data", "valor"])
            escritor.writerows((o.data.isoformat(), str(o.valor)) for o in observacoes)

    print(f"{len(observacoes)} linhas de {serie.nome} exportadas para {args.csv}")
    return OK


# Buracos listados por série no ``verificar``; o resto vira "e mais N".
MAX_BURACOS_LISTADOS = 5


def cmd_verificar(args: argparse.Namespace, cliente: Cliente | None) -> int:
    from bcb_indicadores import verificacao

    if not args.banco.exists():
        print(f"Banco não encontrado: {args.banco}. Rode primeiro: bcb-indicadores coletar")
        return ERRO

    with banco.abrir_banco(args.banco) as conexao:
        situacoes = verificacao.verificar_banco(conexao)

    linhas = []
    for s in situacoes:
        if s.ultima is None:
            situacao = "sem dados"
        elif s.ok:
            situacao = "ok"
        else:
            defeitos = []
            if s.desatualizada:
                defeitos.append("desatualizada")
            if s.buracos:
                defeitos.append(f"{len(s.buracos)} buraco{'s' if len(s.buracos) > 1 else ''}")
            situacao = ", ".join(defeitos)
        linhas.append(
            [
                s.serie.nome,
                f"{s.total:,}".replace(",", "."),
                data_br(s.primeira),
                data_br(s.ultima),
                situacao,
            ]
        )
    print(f"Banco: {args.banco}\n")
    print(tabela(["Série", "Observações", "Desde", "Até", "Situação"], linhas, direita={1}))

    for s in situacoes:
        if not s.buracos:
            continue
        print(f"\nBuracos em {s.serie.nome} (sem dados entre as datas):")
        for b in s.buracos[:MAX_BURACOS_LISTADOS]:
            print(f"  {data_br(b.antes)} e {data_br(b.depois)}")
        if len(s.buracos) > MAX_BURACOS_LISTADOS:
            print(f"  e mais {len(s.buracos) - MAX_BURACOS_LISTADOS}")
    if any(s.buracos for s in situacoes):
        print(
            "\nPara preencher, colete de novo o período: "
            "bcb-indicadores coletar --series SÉRIE --desde DD/MM/AAAA"
        )

    problemas = any(not s.ok for s in situacoes if s.ultima is not None)
    if all(s.ultima is None for s in situacoes):
        print("\nO banco está vazio. Rode: bcb-indicadores coletar")
        problemas = True

    if not args.sem_api:
        api = verificacao.verificar_api(cliente or ClienteSGS())
        if api.ok:
            print(f"\nAPI do BCB: respondendo ({api.milissegundos} ms)")
        else:
            print(f"\nAPI do BCB: falhou ({api.erro})")
            problemas = True

    print("\nTudo certo." if not problemas else "\nHá problemas; veja acima.")
    return ERRO if problemas else OK


def cmd_web(args: argparse.Namespace, cliente: Cliente | None) -> int:
    from bcb_indicadores import web  # importado só aqui: os outros comandos não precisam

    try:
        web.servir(args.banco, args.porta, abrir_navegador=not args.nao_abrir, cliente=cliente)
    except OSError as erro:
        print(f"Não foi possível iniciar o servidor na porta {args.porta}: {erro}", file=sys.stderr)
        print("Tente outra porta, por exemplo: bcb-indicadores web --porta 8080", file=sys.stderr)
        return ERRO
    return OK


def cmd_site(args: argparse.Namespace, _cliente: Cliente | None) -> int:
    from bcb_indicadores import web

    total = web.gerar_site(args.banco, args.saida)
    print(f"Site com {total} indicadores gerado em {args.saida}")
    return OK


def cmd_agendar(args: argparse.Namespace, _cliente: Cliente | None) -> int:
    from bcb_indicadores import sistema

    try:
        if args.remover:
            print(sistema.desagendar())
        else:
            print(sistema.agendar(args.banco, args.hora))
    except sistema.ErroSistema as erro:
        print(f"Não foi possível configurar o agendamento: {erro}", file=sys.stderr)
        return ERRO
    return OK


def cmd_atalho(args: argparse.Namespace, _cliente: Cliente | None) -> int:
    from bcb_indicadores import sistema

    try:
        print(sistema.remover_atalho() if args.remover else sistema.criar_atalho(args.banco))
    except sistema.ErroSistema as erro:
        print(f"Não foi possível criar o atalho: {erro}", file=sys.stderr)
        return ERRO
    return OK


def _sem_dados(serie: Serie | Derivada) -> int:
    comando = "coletar" if isinstance(serie, Derivada) else f"coletar --series {serie.apelido}"
    print(
        f"Nenhum dado de {serie.nome} no banco. Rode primeiro: bcb-indicadores {comando}",
        file=sys.stderr,
    )
    return ERRO


# ---------------------------------------------------------------------------
# Ponto de entrada
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None, cliente: Cliente | None = None) -> int:
    """Executa a CLI. ``cliente`` permite injetar um cliente falso nos testes."""
    args = criar_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    try:
        return int(args.funcao(args, cliente))
    except KeyboardInterrupt:
        print("\nInterrompido pelo usuário.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
