"""Interface web local: mostra o banco no navegador, sem precisar do terminal.

Usa só a biblioteca padrão (``http.server``). O servidor escuta apenas em
127.0.0.1, então a página só é acessível no próprio computador.

Rotas:
    GET  /                          página (index.html)
    GET  /api/resumo                resumo de todas as séries
    GET  /api/series/<apelido>      todas as observações da série
    GET  /api/series/<apelido>.csv  a série em CSV (mesmo formato do comando ``exportar``)
    POST /api/coletar               começa a baixar da API o que for novo (em segundo plano)
    GET  /api/coletar               andamento da coleta e, ao terminar, o resultado

``gerar_site`` produz a mesma página como site estático (para GitHub Pages),
com os dados em arquivos JSON e sem o botão de coleta.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import threading
import webbrowser
from collections.abc import Callable
from datetime import datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import urlsplit

from bcb_indicadores import banco
from bcb_indicadores.cliente import ClienteSGS, ErroAPI
from bcb_indicadores.coleta import Cliente, coletar_serie
from bcb_indicadores.formatacao import data_br, numero_br
from bcb_indicadores.relatorios import (
    ResumoSerie,
    data_de_corte,
    derivadas_do_banco,
    observacoes_do_indicador,
    resumir,
    resumo_do_banco,
)
from bcb_indicadores.series import DERIVADAS, SERIES, Derivada, Serie, buscar_derivada, buscar_serie

HOST = "127.0.0.1"
PORTA_PADRAO = 8000

# Cabeçalho exigido no POST. Um site de terceiros não consegue enviá-lo sem
# uma permissão de CORS que este servidor nunca concede, o que impede que
# outra página aberta no navegador dispare coletas.
CABECALHO_ACAO = "X-BCB-Indicadores"

# Grupos (abas da página) e ordem dos cartões: (id, nome, descrição, apelidos).
GRUPOS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    (
        "juros",
        "Juros",
        "A taxa básica da economia, quanto rendem CDI e poupança, o juro acima da inflação e a TR.",
        ("selic", "cdi", "juroreal", "poupanca", "tr"),
    ),
    (
        "inflacao",
        "Inflação",
        "Quanto os preços sobem: IPCA, sua prévia (IPCA-15), INPC e IGP-M (atacado).",
        ("ipca", "ipca12m", "ipca15", "inpc", "igpm", "igpm12m"),
    ),
    (
        "cambio",
        "Câmbio e atividade",
        "Dólar, euro e reservas internacionais; o ritmo da economia (IBC-Br) e o desemprego.",
        ("dolar", "euro", "reservas", "ibcbr", "desemprego"),
    ),
)

# Pontos de cada minigráfico (últimos 12 meses) enviados no resumo.
PONTOS_MINIGRAFICO = 60

# Marcador no HTML trocado por ``gerar_site`` para ligar o modo estático.
MARCADOR_MODO = "<!-- modo -->"

MESES = ("jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez")

Indicador = Serie | Derivada

logger = logging.getLogger(__name__)


class Aplicacao:
    """Regras da interface, separadas do HTTP para facilitar os testes."""

    def __init__(self, caminho_banco: str | Path, fabrica_cliente: Callable[[], Cliente]) -> None:
        self.caminho_banco = caminho_banco
        self._fabrica_cliente = fabrica_cliente
        self._coletando = threading.Lock()
        # Andamento da última coleta, consultado pela página enquanto ela roda.
        self._progresso_trava = threading.Lock()
        self._progresso: dict = {"andamento": False, "resultados": None}

    def resumo(self) -> dict:
        with banco.abrir_banco(self.caminho_banco) as conexao:
            itens = {}
            for s in SERIES:
                r = resumo_do_banco(conexao, s)
                # Mesma janela da média 12m: (D - 12 meses, D], sem a data de corte.
                ultimos_12m = (
                    banco.listar(
                        conexao, s.codigo, desde=data_de_corte(r.ultima.data) + timedelta(days=1)
                    )
                    if r.ultima
                    else []
                )
                itens[s.apelido] = _resumo_json(r, banco.contar(conexao, s.codigo), ultimos_12m)
            derivadas = derivadas_do_banco(conexao)
        for d in DERIVADAS:
            observacoes = derivadas[d.apelido]
            r = resumir(d, observacoes)
            ultimos_12m = (
                [o for o in observacoes if o.data > data_de_corte(r.ultima.data)]
                if r.ultima
                else []
            )
            itens[d.apelido] = _resumo_json(r, len(observacoes), ultimos_12m)
        _detalhes_derivados(itens)
        series = []
        for grupo_id, grupo, _descricao, apelidos in GRUPOS:
            for apelido in apelidos:
                series.append({**itens[apelido], "grupo": grupo, "grupo_id": grupo_id})
        return {
            "banco": str(self.caminho_banco),
            "gerado_em": datetime.now().astimezone().isoformat(timespec="minutes"),
            "grupos": [
                {"id": gid, "nome": nome, "descricao": desc, "series": list(apelidos)}
                for gid, nome, desc, apelidos in GRUPOS
            ],
            "series": series,
        }

    def _listar(self, serie: Indicador) -> list:
        with banco.abrir_banco(self.caminho_banco) as conexao:
            return observacoes_do_indicador(conexao, serie)

    def observacoes(self, serie: Indicador) -> dict:
        observacoes = self._listar(serie)
        return {
            "apelido": serie.apelido,
            # Valores como texto para não perder casas decimais; o navegador converte.
            "observacoes": [[o.data.isoformat(), str(o.valor)] for o in observacoes],
        }

    def csv(self, serie: Indicador) -> bytes:
        observacoes = self._listar(serie)
        saida = io.StringIO(newline="")
        escritor = csv.writer(saida)
        escritor.writerow(["data", "valor"])
        escritor.writerows((o.data.isoformat(), str(o.valor)) for o in observacoes)
        return saida.getvalue().encode("utf-8")

    def progresso(self) -> dict:
        """Situação da coleta: em andamento (série atual, quantas faltam) ou o último resultado."""
        with self._progresso_trava:
            return dict(self._progresso)

    def _atualizar_progresso(self, **campos: object) -> None:
        with self._progresso_trava:
            self._progresso.update(campos)

    def iniciar_coleta(self) -> bool:
        """Começa a coleta em segundo plano. ``False`` se já houver uma em andamento.

        A primeira coleta baixa o histórico desde 2000 e leva alguns minutos; em
        segundo plano a requisição responde na hora e a página acompanha o
        andamento por ``progresso``.
        """
        if not self._coletando.acquire(blocking=False):
            return False
        self._atualizar_progresso(
            andamento=True, atual=None, feitas=0, total=len(SERIES), resultados=None, erro=None
        )
        threading.Thread(target=self._coletar_em_segundo_plano, daemon=True).start()
        return True

    def _coletar_em_segundo_plano(self) -> None:
        try:
            resultado = self._coletar()
        except Exception as erro:
            logger.exception("Falha na coleta em segundo plano")
            resultado = {"resultados": [], "erro": str(erro)}
        finally:
            self._coletando.release()
        self._atualizar_progresso(andamento=False, atual=None, **resultado)

    def coletar(self) -> dict | None:
        """Coleta todas as séries e espera terminar.

        Devolve ``None`` se já houver uma coleta em andamento.
        """
        if not self._coletando.acquire(blocking=False):
            return None
        try:
            return self._coletar()
        finally:
            self._coletando.release()

    def _coletar(self) -> dict:
        """Coleta propriamente dita; quem chama deve estar com ``_coletando``."""
        cliente = self._fabrica_cliente()
        resultados: list[dict[str, object]] = []
        with banco.abrir_banco(self.caminho_banco) as conexao:
            for feitas, serie in enumerate(SERIES):
                self._atualizar_progresso(atual=serie.nome, feitas=feitas)
                try:
                    r = coletar_serie(conexao, cliente, serie)
                except (ErroAPI, ValueError) as erro:
                    resultados.append({"nome": serie.nome, "erro": str(erro)})
                    continue
                resultados.append(
                    {
                        "nome": serie.nome,
                        "inicio": data_br(r.inicio),
                        "fim": data_br(r.fim),
                        "recebidos": r.recebidos,
                        "inseridos": r.inseridos,
                        "atualizados": r.atualizados,
                    }
                )
        self._atualizar_progresso(feitas=len(SERIES))
        return {"resultados": resultados}


def _minigrafico(observacoes: list) -> list[float]:
    """Até ``PONTOS_MINIGRAFICO`` valores igualmente espaçados, sempre com o último."""
    valores = [float(o.valor) for o in observacoes]
    if len(valores) <= PONTOS_MINIGRAFICO:
        return valores
    passo = (len(valores) - 1) / (PONTOS_MINIGRAFICO - 1)
    return [valores[round(i * passo)] for i in range(PONTOS_MINIGRAFICO)]


def _resumo_json(r: ResumoSerie, total: int, ultimos_12m: list | None = None) -> dict:
    serie = r.serie
    derivada = isinstance(serie, Derivada)
    dados: dict[str, object] = {
        "apelido": serie.apelido,
        "codigo": serie.codigo if isinstance(serie, Serie) else None,
        "derivada": derivada,
        "descricao": serie.descricao or None,
        "nome": serie.nome,
        "unidade": serie.unidade,
        "periodicidade": serie.periodicidade,
        "casas": serie.casas,
        "eh_taxa": serie.eh_taxa,
        # A página refaz a conta de "desatualizada" com a data de hoje: no site
        # estático o JSON fica parado se a publicação automática parar.
        "defasagem_maxima": serie.defasagem_maxima,
        "total": total,
        "ultima": None,
    }
    if r.ultima is None:
        return dados

    if r.variacao_12m is None:
        variacao = None
    elif serie.eh_taxa:
        variacao = f"{numero_br(r.variacao_12m, serie.casas, sinal=True)} p.p."
    else:
        relativa = numero_br(r.variacao_12m_pct, 2, sinal=True)
        variacao = f"{numero_br(r.variacao_12m, serie.casas, sinal=True)} ({relativa}%)"

    dados["desatualizada"] = r.desatualizada
    dados["ultima"] = {
        "data": r.ultima.data.isoformat(),
        "data_br": data_br(r.ultima.data),
        "valor_br": numero_br(r.ultima.valor, serie.casas),
    }
    dados["variacao_12m"] = variacao
    delta = r.variacao_12m
    dados["sinal_variacao"] = (delta > 0) - (delta < 0) if delta is not None else 0
    dados["media_12m"] = numero_br(r.media_12m, serie.casas)
    dados["detalhe"] = ["Média 12m", dados["media_12m"]]
    dados["minigrafico"] = _minigrafico(ultimos_12m or [])
    return dados


def _mes_br(iso: str) -> str:
    ano, mes, _ = iso.split("-")
    return f"{MESES[int(mes) - 1]}/{ano[2:]}"


def _detalhes_derivados(itens: dict[str, dict]) -> None:
    """Troca a "média 12m" dos derivados por uma linha que explica de onde vem o número."""
    for apelido in ("ipca12m", "igpm12m"):
        item = itens[apelido]
        if item["ultima"]:
            fim = item["ultima"]["data"]
            ano, mes = int(fim[:4]), int(fim[5:7])
            inicio = f"{ano - 1 if mes < 12 else ano}-{mes % 12 + 1:02d}-01"
            item["detalhe"] = ["Janela", f"{_mes_br(inicio)} a {_mes_br(fim)}"]
    ipca12m, juro = itens["ipca12m"], itens["juroreal"]
    if juro["ultima"] and itens["selic"]["ultima"] and ipca12m["ultima"]:
        selic = itens["selic"]["ultima"]["valor_br"]
        juro["detalhe"] = ["Selic ÷ IPCA 12m", f"{selic} ÷ {ipca12m['ultima']['valor_br']}"]


def _pagina(estatico: bool = False) -> bytes:
    html = resources.files("bcb_indicadores").joinpath("web_index.html").read_text("utf-8")
    if estatico:
        html = html.replace(MARCADOR_MODO, "<script>window.BCB_ESTATICO = true;</script>", 1)
    return html.encode("utf-8")


def gerar_site(caminho_banco: str | Path, pasta: str | Path) -> int:
    """Gera o site estático em ``pasta``: index.html + dados/*.json e dados/*.csv.

    Devolve a quantidade de indicadores exportados.
    """
    pasta = Path(pasta)
    dados = pasta / "dados"
    dados.mkdir(parents=True, exist_ok=True)
    aplicacao = Aplicacao(caminho_banco, ClienteSGS)

    resumo = aplicacao.resumo()
    resumo["banco"] = None  # não publica o caminho do arquivo local
    _gravar_json(dados / "resumo.json", resumo)

    indicadores: list[Indicador] = [*SERIES, *DERIVADAS]
    for serie in indicadores:
        _gravar_json(dados / f"{serie.apelido}.json", aplicacao.observacoes(serie))
        (dados / f"{serie.apelido}.csv").write_bytes(aplicacao.csv(serie))
    (pasta / "index.html").write_bytes(_pagina(estatico=True))
    # Sem isto o GitHub Pages trata a pasta com Jekyll, o que é desnecessário aqui.
    (pasta / ".nojekyll").write_text("")
    return len(indicadores)


def _gravar_json(caminho: Path, dados: object) -> None:
    caminho.write_text(json.dumps(dados, ensure_ascii=False, separators=(",", ":")), "utf-8")


def criar_servidor(aplicacao: Aplicacao, porta: int = PORTA_PADRAO) -> ThreadingHTTPServer:
    """Cria o servidor (sem iniciar). Com ``porta=0`` o sistema escolhe uma porta livre."""

    class Manipulador(BaseHTTPRequestHandler):
        server_version = "bcb-indicadores"
        _respondido = False

        def do_GET(self) -> None:
            self._com_tratamento(self._get)

        def do_POST(self) -> None:
            self._com_tratamento(self._post)

        def _com_tratamento(self, rota: Callable[[], None]) -> None:
            """Executa a rota; um erro inesperado vira HTTP 500 com mensagem em JSON.

            Sem isso a conexão seria cortada sem resposta e a página mostraria
            só um erro genérico de rede.
            """
            try:
                rota()
            except (BrokenPipeError, ConnectionResetError):
                pass  # o navegador desistiu da requisição; não há a quem responder
            except Exception as erro:
                logger.exception("Erro ao atender %s %s", self.command, self.path)
                if self._respondido:
                    return  # cabeçalhos já enviados: não dá para trocar por 500
                self._json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"erro": f"Erro interno do servidor: {erro}"},
                )

        def _get(self) -> None:
            if not self._host_valido():
                return
            caminho = urlsplit(self.path).path
            if caminho in ("/", "/index.html"):
                self._responder(HTTPStatus.OK, _pagina(), "text/html; charset=utf-8")
            elif caminho == "/api/coletar":
                self._json(HTTPStatus.OK, aplicacao.progresso())
            elif caminho == "/api/resumo":
                self._json(HTTPStatus.OK, aplicacao.resumo())
            elif caminho.startswith("/api/series/"):
                nome = caminho.removeprefix("/api/series/")
                em_csv = nome.endswith(".csv")
                serie = self._serie(nome.removesuffix(".csv"))
                if serie is None:
                    return
                if em_csv:
                    self._responder(
                        HTTPStatus.OK,
                        aplicacao.csv(serie),
                        "text/csv; charset=utf-8",
                        {"Content-Disposition": f'attachment; filename="{serie.apelido}.csv"'},
                    )
                else:
                    self._json(HTTPStatus.OK, aplicacao.observacoes(serie))
            else:
                self._json(HTTPStatus.NOT_FOUND, {"erro": "Página não encontrada."})

        def _post(self) -> None:
            if not self._host_valido():
                return
            if urlsplit(self.path).path != "/api/coletar":
                self._json(HTTPStatus.NOT_FOUND, {"erro": "Página não encontrada."})
                return
            if self.headers.get(CABECALHO_ACAO) != "1":
                self._json(HTTPStatus.FORBIDDEN, {"erro": "Requisição recusada."})
                return
            if aplicacao.iniciar_coleta():
                self._json(HTTPStatus.ACCEPTED, aplicacao.progresso())
            else:
                self._json(HTTPStatus.CONFLICT, {"erro": "Já existe uma coleta em andamento."})

        def _host_valido(self) -> bool:
            # Protege contra "DNS rebinding": só aceita o próprio endereço local.
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            if host in ("127.0.0.1", "localhost"):
                return True
            self._json(HTTPStatus.FORBIDDEN, {"erro": "Host não permitido."})
            return False

        def _serie(self, nome: str) -> Indicador | None:
            derivada = buscar_derivada(nome)
            if derivada is not None:
                return derivada
            try:
                return buscar_serie(nome)
            except KeyError as erro:
                self._json(HTTPStatus.NOT_FOUND, {"erro": erro.args[0]})
                return None

        def _json(self, status: HTTPStatus, dados: object) -> None:
            corpo = json.dumps(dados, ensure_ascii=False).encode("utf-8")
            self._responder(status, corpo, "application/json; charset=utf-8")

        def _responder(
            self,
            status: HTTPStatus,
            corpo: bytes,
            tipo: str,
            extras: dict[str, str] | None = None,
        ) -> None:
            self._respondido = True
            self.send_response(status)
            self.send_header("Content-Type", tipo)
            self.send_header("Content-Length", str(len(corpo)))
            self.send_header("Cache-Control", "no-store")
            for nome, valor in (extras or {}).items():
                self.send_header(nome, valor)
            self.end_headers()
            self.wfile.write(corpo)

        def log_message(self, formato: str, *args: object) -> None:
            logger.debug("%s - %s", self.address_string(), formato % args)

    return ThreadingHTTPServer((HOST, porta), Manipulador)


def ja_esta_rodando(porta: int) -> bool:
    """Verifica se a interface do bcb-indicadores já responde nessa porta."""
    import requests

    try:
        r = requests.get(f"http://{HOST}:{porta}/api/resumo", timeout=2)
        return r.ok and "series" in r.json()
    except (requests.RequestException, ValueError):
        return False


def servir(
    caminho_banco: str | Path,
    porta: int = PORTA_PADRAO,
    abrir_navegador: bool = True,
    cliente: Cliente | None = None,
) -> None:
    """Inicia o servidor e bloqueia até Ctrl+C."""
    aplicacao = Aplicacao(caminho_banco, lambda: cliente or ClienteSGS())
    try:
        servidor = criar_servidor(aplicacao, porta)
    except OSError:
        # Porta ocupada. Se for a própria interface (aberta antes, por exemplo
        # pelo atalho do menu), só abre o navegador em vez de falhar.
        if not ja_esta_rodando(porta):
            raise
        endereco = f"http://{HOST}:{porta}/"
        print(f"A interface já está aberta em {endereco}")
        if abrir_navegador:
            webbrowser.open(endereco)
        return
    with servidor:
        endereco = f"http://{HOST}:{servidor.server_address[1]}/"
        print(f"Interface disponível em {endereco}")
        print("Pressione Ctrl+C para encerrar.", flush=True)
        if abrir_navegador:
            webbrowser.open(endereco)
        servidor.serve_forever()
