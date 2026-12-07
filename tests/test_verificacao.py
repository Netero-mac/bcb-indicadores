"""Testes do comando ``verificar``: buracos, séries paradas e teste da API (sem internet)."""

from datetime import date

import pytest

from bcb_indicadores.cli import main
from bcb_indicadores.cliente import ErroAPI
from bcb_indicadores.series import buscar_serie
from bcb_indicadores.verificacao import Buraco, encontrar_buracos, verificar_api
from tests.conftest import ClienteFalso, obs

SELIC = buscar_serie("selic")
IPCA = buscar_serie("ipca")


def d(texto):
    return date.fromisoformat(texto)


def test_diaria_com_feriado_emendado_nao_e_buraco():
    # Carnaval: sexta 28/02 -> quarta 05/03 (5 dias) é normal.
    datas = [d("2025-02-27"), d("2025-02-28"), d("2025-03-05")]
    assert encontrar_buracos(SELIC, datas) == []


def test_diaria_com_janela_perdida():
    datas = [d("2025-01-02"), d("2025-01-03"), d("2025-03-03"), d("2025-03-04")]
    assert encontrar_buracos(SELIC, datas) == [Buraco(d("2025-01-03"), d("2025-03-03"))]


def test_mensal_com_mes_faltando_inclusive_na_virada_do_ano():
    datas = [d("2025-11-01"), d("2026-01-01"), d("2026-02-01"), d("2026-04-01")]
    assert encontrar_buracos(IPCA, datas) == [
        Buraco(d("2025-11-01"), d("2026-01-01")),
        Buraco(d("2026-02-01"), d("2026-04-01")),
    ]


def test_mensal_completa_na_virada_do_ano():
    assert encontrar_buracos(IPCA, [d("2025-12-01"), d("2026-01-01")]) == []


def test_api_respondendo_e_falhando():
    assert verificar_api(ClienteFalso({}), hoje=d("2026-12-07")).ok

    class ClienteForaDoAr:
        def buscar(self, codigo, inicio, fim):
            raise ErroAPI("HTTP 503 simulado")

    api = verificar_api(ClienteForaDoAr(), hoje=d("2026-12-07"))
    assert not api.ok
    assert "503" in api.erro


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "teste.db")


def _coletar(db, dados):
    assert (
        main(
            ["--banco", db, "coletar", "--desde", "01/01/2025"],
            cliente=ClienteFalso(dados),
        )
        == 0
    )


def test_comando_verificar_aponta_buraco(db, capsys):
    _coletar(db, {433: [obs("2026-01-01", "0.3"), obs("2026-03-01", "0.4")]})
    capsys.readouterr()
    assert main(["--banco", db, "verificar", "--sem-api"]) == 1
    saida = capsys.readouterr().out
    assert "1 buraco" in saida
    assert "01/01/2026 e 01/03/2026" in saida
    assert "API do BCB" not in saida  # --sem-api


def test_comando_verificar_sem_banco(tmp_path, capsys):
    assert main(["--banco", str(tmp_path / "nao_existe.db"), "verificar"]) == 1
    assert "Banco não encontrado" in capsys.readouterr().out
    assert not (tmp_path / "nao_existe.db").exists()  # não cria o banco à toa


def test_comando_verificar_com_api_fora_do_ar(db, capsys):
    _coletar(db, {})

    class ClienteForaDoAr:
        def buscar(self, codigo, inicio, fim):
            raise ErroAPI("HTTP 503 simulado")

    assert main(["--banco", db, "verificar"], cliente=ClienteForaDoAr()) == 1
    saida = capsys.readouterr().out
    assert "API do BCB: falhou (HTTP 503 simulado)" in saida
    assert "O banco está vazio" in saida


def test_comando_verificar_tudo_certo(db, capsys):
    hoje = date.today()
    _coletar(db, {432: [obs(hoje.isoformat(), "13.75")]})
    capsys.readouterr()
    assert main(["--banco", db, "verificar"], cliente=ClienteFalso({})) == 0
    saida = capsys.readouterr().out
    assert "API do BCB: respondendo" in saida
    assert "Tudo certo." in saida
