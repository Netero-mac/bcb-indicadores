# Changelog

Todas as mudanças relevantes do projeto ficam registradas aqui.
O formato segue o [Keep a Changelog](https://keepachangelog.com/pt-BR/1.1.0/)
e o projeto usa [versionamento semântico](https://semver.org/lang/pt-BR/).

A versão fica em um só lugar, `src/bcb_indicadores/__init__.py` (o
`pyproject.toml` lê de lá). Para lançar uma versão: mova os itens de
"Não lançado" para uma seção nova, atualize `__version__` e crie a tag
`vX.Y.Z` (veja "Publicação no PyPI" no README).

## [Não lançado]

### Adicionado

- Simulador: opção de descontar IR (tabela regressiva) e IOF (resgate antes
  de 30 dias) do rendimento no CDI.
- Cinco séries novas: IPCA-15, INPC, TR, reservas internacionais e taxa de
  desemprego (PNAD Contínua), também nas abas da interface.
- Comando `verificar`: aponta buracos nas séries, séries paradas e se a API
  do BCB responde; termina com código 1 se houver problema.
- `exportar --formato excel`: CSV com ponto e vírgula, vírgula decimal e
  datas dd/mm/aaaa, que o Excel em português abre direto.
- `resumo --json` e `ultimos --json`, para usar a saída em scripts.
- Aviso de série desatualizada (sem dado novo há mais tempo que o normal para
  a periodicidade) no comando `resumo` e na interface web.
- Coleta pelo botão da interface roda em segundo plano, com o andamento
  ("Selic meta, 1 de 13") exibido na página.

### Alterado

- Verificação de tipos com mypy no CI (`mypy`).
- Banco SQLite em modo WAL: a interface lê enquanto a coleta grava.
- A coleta grava (commit) cada janela logo após baixá-la, sem manter a
  transação aberta durante as requisições HTTP.
- Erros inesperados no servidor web viram resposta HTTP 500 com a mensagem.

### Corrigido

- Acessibilidade da página: contraste do texto secundário dentro do mínimo
  da WCAG AA (4,5:1) e barra do topo como landmark `<header>`. Os testes da
  página passam a rodar o axe em cada aba.
- Séries com período (como a TR), que a API devolve com a mesma data repetida,
  ficam com o valor do período de um mês inteiro, sem depender da ordem da
  resposta.
- Falha na coleta do painel publicado não passa mais despercebida: o painel
  é publicado com os dados que houver e a execução termina como falha.
- No painel publicado (site estático), o aviso de série desatualizada é
  calculado no navegador com a data de hoje. Antes ele ficava congelado no
  dia da geração e nunca aparecia se a publicação automática parasse.
- O agendamento via crontab não apaga mais o crontab existente quando
  `crontab -l` falha por outro motivo.
- Escapes próprios para a linha do cron e para o atalho `.desktop`.
- Mensagem clara quando o comando agendado passa do limite do Windows.
- Mensagem clara ao coletar com `--ate` anterior aos dados já gravados.

## [0.1.0] - 2026-11-19

Primeira versão: coleta incremental da API SGS do Banco Central (Selic, IPCA,
dólar, CDI, IGP-M, euro, poupança e IBC-Br), banco SQLite, comandos `coletar`,
`ultimos`, `resumo` e `exportar`, indicadores derivados (IPCA e IGP-M em 12
meses, juro real), interface web local, agendamento diário, atalho no menu e
painel publicado no GitHub Pages.

[Não lançado]: https://github.com/Netero-mac/bcb-indicadores/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/Netero-mac/bcb-indicadores/releases/tag/v0.1.0
