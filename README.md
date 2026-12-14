# ARA 436 — Encanamento

![demo](assets/demo.gif)

![logo](assets/logo.svg)

**O pipeline, sem vazamento.**

O ARA 436 é o **auditor de CI do GitHub Actions** da família 4xx: ele lê o
texto YAML dos seus workflows na sua própria máquina e monta a **casa de
máquinas** do pipeline — cada workflow é uma tubulação horizontal com
flanges e parafusos, válvula-volante e manômetro analógico de pressão, e
cada achado pinga como uma gota com poça embaixo do cano. **Ele nunca chama
a API do GitHub, nunca executa comandos e nunca sai da sua máquina**: só lê
YAML local. Python 3 só com a biblioteca padrão, 100% local, servidor apenas
em `127.0.0.1:4360`.

![print](assets/print.png)

![gráfico](assets/grafico.svg)

## O que é conferido

| Conferência | O que procura |
|---|---|
| Pin por SHA | `uses:` sem nenhuma referência (erro), preso a branch como `@main` (erro), preso a tag móvel como `@v4` (aviso), imagem `docker://` sem digest (aviso). SHA completo de 40 hex e actions locais (`./...`) passam; vale também para workflow reutilizável |
| Permissões | `permissions: write-all` (erro), escopos com `: write` para conferir (aviso) e ausência total do bloco — nem no topo, nem no job — herdando o padrão do repositório (aviso) |
| Segredos no log | `echo`/`printf` de `${{ secrets.X }}` ou de variável alimentada por segredo (erro; `::add-mask::` é isento), segredo interpolado direto no `run:` em vez de `env:` (aviso), título/corpo/`head_ref` interpolados no `run:` — injeção de script (erro) e `curl ... \| sh` (erro) |
| Timeout | Job sem `timeout-minutes` (aviso — um passo travado segura o runner por até 6 horas) e timeout acima de 120 minutos (observação) |
| Cache | `setup-node`/`setup-python`/`setup-ruby`/`setup-dotnet`/`setup-java` sem `cache:` ou instalação de dependências (`npm ci`, `pip install`, `cargo build`…) sem `actions/cache` (observação) |
| Triggers perigosos | `pull_request_target` (aviso) e, pior, combinado com checkout do head do PR — código de fora rodando com os seus segredos (erro); `workflow_run` (observação); runner `self-hosted` disparado por pull request (aviso) |
| Estrutura | Arquivo vazio, nenhum job sob `jobs:`, job sem `runs-on` e sem `uses:`, workflow sem trigger `on:` reconhecido |

A **pressão** de cada workflow vai de 0 a 100: começa em 100 e desconta 10
por erro, 4 por aviso e 1 por observação (**ESTANQUE** ≥ 90, **SUANDO** ≥ 60,
**VAZANDO** ≥ 35, **JORRANDO** abaixo disso). A pressão geral é a média das
tubulações, com conceito de A (≥ 90) a E (< 40).

## Valores-âncora da demo

O exemplo embutido (o mesmo da pasta
[`exemplo/workflows`](exemplo/workflows), 3 workflows) é determinístico e
produz sempre:

- **Pressão geral 68/100, conceito C** — 7 erros, 6 avisos, 1 observação,
  14 vazamentos no total;
- `ci.yml` **ESTANQUE, 96/100**: só o `setup-python@v5` preso a tag (o
  checkout já está pinado por SHA, há `permissions: contents: read`,
  timeout e cache de pip);
- `deploy.yml` **VAZANDO, 42/100**: `pull_request_target` com checkout do
  head do PR, `permissions: write-all`, `checkout@main`, segredo ecoado no
  log, `curl | bash` e nenhum timeout;
- `legado.yml` **SUANDO, 67/100**: sem `permissions`, sem timeout, runner
  self-hosted em pull request, `setup-node` sem referência e sem cache, e
  `echo $TOKEN` com a variável alimentada por segredo.

## Como rodar

Requer Python 3.12 (só biblioteca padrão; Pillow apenas para regerar os
assets de imagem em `tools/`).

```sh
./bin/ara436 demo                          # casa de máquinas do exemplo
./bin/ara436 scan .github/workflows        # inspeciona a sua pasta
./bin/ara436 scan .                        # raiz do repo também serve
./bin/ara436 scan .github/workflows --json
./bin/ara436 serve                         # casa de máquinas em http://127.0.0.1:4360
./bin/ara436 grafico > assets/grafico.svg  # rede de tubulações (SVG)
./bin/ara436 help
make test                                  # suíte de testes
```

O `scan` aceita um arquivo `.yml`/`.yaml`, uma pasta de workflows ou a raiz
de um repositório (ele encontra `.github/workflows` sozinho). Códigos de
saída: `0` sem erros, `1` com erros, `2` uso errado ou pasta inválida — dá
para plugar no CI do seu projeto (o nosso próprio CI passa no Encanamento
sem erros; os avisos de pin por tag são o preço de usar actions oficiais
sem SHA, e ficam como lembrete).

## API local

Servidor somente em `127.0.0.1:4360` (nunca exposto à rede), JSON em UTF-8,
erros como `{"erro": "..."}` com 400/404/405 conforme o caso.

| Rota | Método | O que devolve |
|---|---|---|
| `/` | GET | A casa de máquinas: placa de latão, manômetro geral, tubulações com flanges, válvulas-volante, gotas e quadro de válvulas |
| `/api/saude` | GET | `{"ok": true, "versao": ..., "slogan": ..., "host": "127.0.0.1"}` |
| `/api/demo` | GET | Relatório do exemplo embutido |
| `/api/grafico.svg` | GET | Rede de tubulações da demo em SVG |
| `/api/scan` | POST `{"pasta": "/caminho/local"}` | Relatório da pasta indicada |
| `/api/analisar` | POST `{"arquivos": [{"nome": ..., "conteudo": ...}]}` | Relatório dos textos enviados (até 200 arquivos) |

O relatório traz `pressao`, `conceito`, `resumo` (erros, avisos, observações
e contagens por categoria: sem pin, permissões, segredos, timeouts, cache,
triggers), `workflows` (triggers, jobs, pressão, situação) e `achados`
(código, severidade, arquivo, linha, job e mensagem em pt-BR).

## Privacidade

Tudo roda na sua máquina: sem rede externa, sem telemetria, sem conta e
**sem chamar a API do GitHub** — o Encanamento só lê o texto YAML dos
arquivos que você indicar (até 2 MB cada, primeiro nível da pasta). O
servidor escuta só em `127.0.0.1`, e nenhum comando dos workflows é
executado.

## Limitações

- O parser de YAML é **simples e documentado**: linha a linha, por
  indentação. Ele entende o subconjunto comum de workflows — mapas, listas,
  escalares, listas inline (`on: [push, pull_request]`), `"on":` com aspas
  (e até o `true:` do YAML 1.1) e blocos `run: |`. **Âncoras e aliases**
  (`&ancora`/`*ancora`), tags (`!!str`), mapas de fluxo aninhados complexos
  e chaves multilinha ficam fora e podem gerar falso positivo ou negativo.
- É uma auditoria **textual e heurística**, não o validador do GitHub: ela
  não sabe se a action existe, se o SHA corresponde à tag, se o segredo
  está cadastrado nem quais são as permissões padrão do seu repositório.
- O eco de segredo é detectado em `echo`/`printf` e em variáveis de `env:`
  alimentadas por `secrets.` no mesmo arquivo; um segredo copiado para
  outra variável dentro do script, ou impresso por uma ferramenta, escapa.
- Cache é conferido por presença (`cache:` no setup ou `actions/cache` no
  job), não pela qualidade da chave; `setup-go` fica de fora porque já tem
  cache embutido ligado por padrão.
- A varredura não é recursiva: aponte para a pasta dos workflows ou para a
  raiz do repositório.

## Estrutura

```
bin/ara436              lançador (demo/scan/serve/grafico/help)
src/ara436.py           núcleo, casa de máquinas web, API e gráfico (só stdlib)
tests/test_ara436.py    testes do núcleo, do parser, da API, da CLI e do gráfico
exemplo/workflows/      os 3 workflows do exemplo embutido
tools/gerar_assets.py   gera demo.gif e print.png (820×460, Pillow)
assets/                 logo.svg, demo.gif, print.png, grafico.svg
```

## Licença

MIT © 2026 allyxzs — veja [LICENSE](LICENSE).
