"""Confere a saúde do banco: buracos nas séries, séries paradas e se a API responde.

Usado pelo comando ``verificar``. As funções são puras (recebem datas e devolvem
o diagnóstico), exceto as que leem o banco ou consultam a API.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from itertools import pairwise

from bcb_indicadores.cliente import ErroAPI
from bcb_indicadores.coleta import Cliente
from bcb_indicadores.relatorios import esta_desatualizada
from bcb_indicadores.series import SERIES, Serie

# Nas séries diárias só há dado em dia útil; o maior intervalo normal é o de
# feriados emendados (Carnaval, Semana Santa), de 4 a 5 dias. Acima disto é
# sinal de que uma janela da coleta se perdeu.
MAX_DIAS_ENTRE_DIARIAS = 10

# Série usada para testar se a API responde (diária, sempre atualizada).
SERIE_TESTE_API = 432


@dataclass(frozen=True)
class Buraco:
    """Intervalo sem observações: ``antes`` e ``depois`` são as datas que o cercam."""

    antes: date
    depois: date


@dataclass(frozen=True)
class SituacaoSerie:
    serie: Serie
    total: int = 0
    primeira: date | None = None
    ultima: date | None = None
    desatualizada: bool = False
    buracos: list[Buraco] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.desatualizada and not self.buracos


@dataclass(frozen=True)
class SituacaoAPI:
    ok: bool
    milissegundos: int
    erro: str | None = None


def _indice_mes(data: date) -> int:
    return data.year * 12 + data.month


def encontrar_buracos(serie: Serie, datas: list[date]) -> list[Buraco]:
    """Intervalos sem dado maiores que o normal para a periodicidade da série.

    ``datas`` deve estar em ordem cronológica.
    """
    if serie.periodicidade == "mensal":
        return [Buraco(a, b) for a, b in pairwise(datas) if _indice_mes(b) - _indice_mes(a) > 1]
    return [Buraco(a, b) for a, b in pairwise(datas) if (b - a).days > MAX_DIAS_ENTRE_DIARIAS]


def verificar_serie(
    conexao: sqlite3.Connection, serie: Serie, hoje: date | None = None
) -> SituacaoSerie:
    datas = [
        date.fromisoformat(texto)
        for (texto,) in conexao.execute(
            "SELECT data FROM observacoes WHERE codigo = ? ORDER BY data", (serie.codigo,)
        )
    ]
    if not datas:
        return SituacaoSerie(serie)
    return SituacaoSerie(
        serie=serie,
        total=len(datas),
        primeira=datas[0],
        ultima=datas[-1],
        desatualizada=esta_desatualizada(serie, datas[-1], hoje),
        buracos=encontrar_buracos(serie, datas),
    )


def verificar_banco(conexao: sqlite3.Connection, hoje: date | None = None) -> list[SituacaoSerie]:
    return [verificar_serie(conexao, serie, hoje) for serie in SERIES]


def verificar_api(cliente: Cliente, hoje: date | None = None) -> SituacaoAPI:
    """Faz uma consulta pequena (últimos dias da Selic) e mede o tempo de resposta."""
    fim = hoje or date.today()
    inicio_relogio = time.perf_counter()
    try:
        cliente.buscar(SERIE_TESTE_API, fim - timedelta(days=10), fim)
    except ErroAPI as erro:
        decorrido = round((time.perf_counter() - inicio_relogio) * 1000)
        return SituacaoAPI(ok=False, milissegundos=decorrido, erro=str(erro))
    decorrido = round((time.perf_counter() - inicio_relogio) * 1000)
    return SituacaoAPI(ok=True, milissegundos=decorrido)
