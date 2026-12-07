"""Testes da página (HTML + JavaScript) num navegador de verdade, com Playwright.

São pulados se o Playwright não estiver instalado. Para rodar:

    pip install -e ".[navegador]"
    playwright install chromium
    pytest tests/test_pagina.py
"""

import functools
import threading
from datetime import datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

from bcb_indicadores import banco
from bcb_indicadores.web import Aplicacao, criar_servidor, gerar_site
from tests.conftest import ClienteFalso, obs

sync_api = pytest.importorskip("playwright.sync_api")

DADOS = {
    432: [obs("2025-09-10", "15.00"), obs("2026-03-10", "14.75"), obs("2026-09-10", "14.00")],
    1: [obs("2025-09-10", "5.4000"), obs("2026-03-10", "5.6000"), obs("2026-09-10", "5.9400")],
    433: [obs(f"2025-{m:02d}-01", "0.40") for m in range(1, 13)]
    + [obs(f"2026-{m:02d}-01", "0.30") for m in range(1, 10)],
}


@pytest.fixture(scope="module")
def navegador():
    with sync_api.sync_playwright() as p:
        try:
            nav = p.chromium.launch()
        except sync_api.Error as erro:
            pytest.skip(f"Chromium do Playwright indisponível: {erro}")
        yield nav
        nav.close()


@pytest.fixture
def pagina(navegador):
    contexto = navegador.new_context(viewport={"width": 1280, "height": 900})
    pagina = contexto.new_page()
    erros: list[str] = []
    pagina.on("pageerror", lambda e: erros.append(str(e)))
    pagina.on("console", lambda m: m.type == "error" and erros.append(m.text))
    yield pagina
    contexto.close()
    assert erros == [], f"erros de JavaScript na página: {erros}"


def _servir(servidor):
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{servidor.server_address[1]}"


@pytest.fixture
def caminho_banco(tmp_path):
    caminho = tmp_path / "teste.db"
    with banco.abrir_banco(caminho) as conexao:
        for codigo, observacoes in DADOS.items():
            banco.gravar(conexao, codigo, observacoes)
    return caminho


@pytest.fixture
def url(caminho_banco):
    servidor = criar_servidor(Aplicacao(caminho_banco, lambda: ClienteFalso(DADOS)), porta=0)
    yield _servir(servidor)
    servidor.shutdown()
    servidor.server_close()


def test_carrega_destaques_abas_e_detalhe(pagina, url):
    pagina.goto(url)
    sync_api.expect(pagina.locator("#destaques .destaque")).not_to_have_count(0)
    sync_api.expect(pagina.locator("#abas .aba")).to_have_count(4)  # 3 grupos + simulador
    sync_api.expect(pagina.locator("#det-nome")).to_have_text("Selic meta")
    # O gráfico foi desenhado (linha da série).
    assert pagina.locator("#svg path").count() > 0


def test_troca_de_aba_e_de_cartao(pagina, url):
    pagina.goto(url)
    pagina.locator('.aba[data-aba="inflacao"]').click()
    sync_api.expect(pagina).to_have_url(f"{url}/#inflacao")
    sync_api.expect(pagina.locator("#grupo-nome")).to_have_text("Inflação")
    sync_api.expect(pagina.locator("#det-nome")).to_have_text("IPCA mensal")

    # IPCA 12 meses é calculado no servidor a partir do IPCA mensal.
    pagina.locator('.cartao[data-apelido="ipca12m"]').click()
    sync_api.expect(pagina.locator("#det-nome")).to_have_text("IPCA 12 meses")
    sync_api.expect(pagina.locator("#det-rotulo")).to_contain_text("indicador calculado")

    # Sem dados de IGP-M: o cartão fica desabilitado.
    sync_api.expect(pagina.locator('.cartao[data-apelido="igpm"]')).to_be_disabled()


def test_lembra_a_aba_ao_recarregar(pagina, url):
    pagina.goto(f"{url}/#cambio")
    sync_api.expect(pagina.locator("#det-nome")).to_have_text("Dólar PTAX venda")
    pagina.goto(url)
    sync_api.expect(pagina.locator("#grupo-nome")).to_have_text("Câmbio e atividade")


def test_botao_atualizar_mostra_resultado(pagina, url):
    pagina.goto(url)
    sync_api.expect(pagina.locator("#det-nome")).to_have_text("Selic meta")
    pagina.locator("#btn-coletar").click()
    sync_api.expect(pagina.locator("#avisos")).to_contain_text("Dados atualizados", timeout=10000)
    sync_api.expect(pagina.locator("#btn-coletar")).to_be_enabled()


def test_site_estatico(pagina, caminho_banco, tmp_path):
    pasta = tmp_path / "site"
    gerar_site(caminho_banco, pasta)
    manipulador = functools.partial(SimpleHTTPRequestHandler, directory=str(pasta))
    manipulador.log_message = lambda *_a: None
    servidor = ThreadingHTTPServer(("127.0.0.1", 0), manipulador)
    try:
        pagina.goto(_servir(servidor) + "/")
        sync_api.expect(pagina.locator("#det-nome")).to_have_text("Selic meta")
        # No site publicado não há coleta nem caminho do banco local.
        sync_api.expect(pagina.locator("#btn-coletar")).to_be_hidden()
        sync_api.expect(pagina.locator("#banco")).to_have_text("")
    finally:
        servidor.shutdown()
        servidor.server_close()


def test_site_estatico_avisa_serie_desatualizada_com_a_data_de_hoje(
    pagina, caminho_banco, tmp_path
):
    # O site é gerado com dados até 10/09/2026, mas quem decide se a série está
    # desatualizada é o navegador, com a data de hoje: se a publicação parar, o
    # aviso aparece mesmo com o JSON antigo.
    pasta = tmp_path / "site"
    gerar_site(caminho_banco, pasta)
    manipulador = functools.partial(SimpleHTTPRequestHandler, directory=str(pasta))
    manipulador.log_message = lambda *_a: None
    servidor = ThreadingHTTPServer(("127.0.0.1", 0), manipulador)
    try:
        endereco = _servir(servidor) + "/"
        pagina.clock.set_fixed_time(datetime(2026, 9, 15, 12))
        pagina.goto(endereco)
        sync_api.expect(pagina.locator("#det-nome")).to_have_text("Selic meta")
        sync_api.expect(pagina.locator("#avisos")).not_to_contain_text("Sem dados novos")

        pagina.clock.set_fixed_time(datetime(2026, 12, 20, 12))
        pagina.reload()
        sync_api.expect(pagina.locator("#avisos")).to_contain_text("Sem dados novos")
        sync_api.expect(pagina.locator('.cartao[data-apelido="selic"]')).to_contain_text(
            "Desatualizada"
        )
    finally:
        servidor.shutdown()
        servidor.server_close()
