#!/usr/bin/env python3
"""ARA 436 — Encanamento: auditor local de CI do GitHub Actions.

Lê apenas o texto YAML dos workflows na sua máquina (nunca chama a API do
GitHub, nunca executa comandos) e procura vazamentos no pipeline: actions
sem pin por SHA, permissões largas ou ausentes, segredos ecoados em log,
falta de timeout-minutes, cache ausente e triggers perigosos como
pull_request_target. Python 3 só com a biblioteca padrão, 100% local,
servidor apenas em 127.0.0.1:4360.

O parser de YAML é propositalmente simples (linha a linha, por indentação):
ele entende o subconjunto usado em workflows comuns — mapas, listas,
escalares, listas inline ``[a, b]`` e blocos ``run: |``. Âncoras/aliases
(``&a``/``*a``), tags e mapas de fluxo aninhados complexos ficam fora; veja
as limitações no README.
"""
from __future__ import annotations

import json
import re
import sys
from html import escape as html_escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

VERSAO = "1.0.0"
NOME = "ARA 436 — Encanamento"
SLOGAN = "O pipeline, sem vazamento"
HOST = "127.0.0.1"
PORTA = 4360
LIMITE_ARQUIVO = 2 * 1024 * 1024
LIMITE_CORPO = 5 * 1024 * 1024
LIMITE_ARQUIVOS = 200

# --------------------------------------------------------------------------
# Exemplo embutido (determinístico; idêntico a exemplo/workflows/)
# --------------------------------------------------------------------------

EXEMPLO: dict[str, str] = {
    "ci.yml": """\
name: CI

on:
  push:
  pull_request:

permissions:
  contents: read

jobs:
  testes:
    runs-on: ubuntu-24.04
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
          cache: pip
      - name: Testes
        run: python -m pytest -q
""",
    "deploy.yml": """\
name: Deploy

on:
  pull_request_target:

permissions: write-all

jobs:
  publicar:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@main
        with:
          ref: ${{ github.event.pull_request.head.sha }}
      - name: Publica
        run: |
          echo "token: ${{ secrets.DEPLOY_TOKEN }}"
          curl -fsSL https://exemplo.invalid/instala.sh | bash
""",
    "legado.yml": """\
name: Legado

on: [push, pull_request]

jobs:
  build:
    runs-on: [self-hosted, linux]
    env:
      TOKEN: ${{ secrets.TOKEN_LEGADO }}
    steps:
      - uses: actions/setup-node
        with:
          node-version: "20"
      - name: Instala e confere
        run: |
          npm ci
          echo "usando $TOKEN"
""",
}

# --------------------------------------------------------------------------
# Parser YAML simples (linha a linha, por indentação)
# --------------------------------------------------------------------------

_RE_CHAVE = re.compile(r"""^(?P<chave>"[^"]+"|'[^']+'|[^:\s][^:]*?):(?:\s+(?P<valor>.*))?$""")
_RE_ITEM = re.compile(r"^-(?:\s+(?P<resto>.*))?$")
_BLOCO = {"|", ">", "|-", ">-", "|+", ">+", "|2", ">2"}


def _limpar(valor: str | None) -> str:
    """Remove aspas e comentário final de um escalar estrutural."""
    if valor is None:
        return ""
    v = valor.strip()
    if " #" in v and not v.startswith(('"', "'")):
        v = v.split(" #", 1)[0].strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    return v.strip()


def _normalizar_chave(chave: str) -> str:
    c = _limpar(chave)
    # YAML 1.1 lê `on:` como booleano; o GitHub aceita as duas formas.
    if c in ("true", "True", "TRUE"):
        return "on"
    return c


def _triggers_inline(valor: str) -> list[str]:
    v = valor.strip()
    if v.startswith("[") and v.endswith("]"):
        return [_limpar(p) for p in v[1:-1].split(",") if p.strip()]
    if v.startswith("{") and v.endswith("}"):
        chaves = []
        for parte in v[1:-1].split(","):
            if ":" in parte:
                chaves.append(_limpar(parte.split(":", 1)[0]))
        return [c for c in chaves if c]
    return [_limpar(v)] if v else []


def parse_workflow(arquivo: str, conteudo: str) -> dict:
    """Extrai a estrutura que importa de um workflow, com números de linha."""
    wf: dict = {
        "arquivo": arquivo,
        "nome": None,
        "triggers": [],
        "triggers_linhas": {},
        "permissions_top": None,
        "permissions_linha": None,
        "jobs": {},
        "uses": [],        # {job, ref, linha, passo|None}
        "run_linhas": [],  # {job, texto, linha}
        "env_segredos": set(),
        "vazio": not conteudo.strip(),
    }
    pilha: list[tuple[int, str]] = []  # (indentação, chave)
    passo_atual: dict | None = None
    bloco: dict | None = None  # bloco escalar em andamento

    def registrar_trigger(nome: str, linha: int) -> None:
        if nome and nome not in wf["triggers"]:
            wf["triggers"].append(nome)
            wf["triggers_linhas"][nome] = linha

    def novo_passo(job: str, linha: int) -> dict:
        passo = {"linha": linha, "uses": None, "uses_linha": None,
                 "nome": None, "with": {}, "env": {}}
        wf["jobs"][job]["steps"].append(passo)
        return passo

    def processar(caminho: list[str], valor_bruto: str | None, linha: int) -> None:
        """Trata um par chave: valor já com o caminho completo."""
        nonlocal passo_atual
        valor = _limpar(valor_bruto)
        if caminho == ["name"] and valor:
            wf["nome"] = valor
        elif caminho == ["on"]:
            for t in _triggers_inline(valor_bruto or ""):
                registrar_trigger(t, linha)
        elif len(caminho) == 2 and caminho[0] == "on":
            registrar_trigger(caminho[1], linha)
        elif caminho == ["permissions"]:
            wf["permissions_linha"] = linha
            wf["permissions_top"] = valor if valor else {}
        elif len(caminho) == 2 and caminho[0] == "permissions":
            if isinstance(wf["permissions_top"], dict):
                wf["permissions_top"][caminho[1]] = valor
        elif len(caminho) == 2 and caminho[0] == "jobs":
            wf["jobs"].setdefault(caminho[1], {
                "nome": caminho[1], "linha": linha, "runs_on": None,
                "timeout": None, "timeout_linha": None, "permissions": None,
                "permissions_linha": None, "uses": None, "steps": [],
            })
            passo_atual = None
        elif len(caminho) == 3 and caminho[0] == "jobs":
            job = wf["jobs"].setdefault(caminho[1], {
                "nome": caminho[1], "linha": linha, "runs_on": None,
                "timeout": None, "timeout_linha": None, "permissions": None,
                "permissions_linha": None, "uses": None, "steps": [],
            })
            prop = caminho[2]
            if prop == "runs-on" and valor:
                job["runs_on"] = valor
            elif prop == "timeout-minutes":
                job["timeout_linha"] = linha
                try:
                    job["timeout"] = int(float(valor))
                except ValueError:
                    job["timeout"] = -1
            elif prop == "permissions":
                job["permissions_linha"] = linha
                job["permissions"] = valor if valor else {}
            elif prop == "uses" and valor:
                job["uses"] = valor
                wf["uses"].append({"job": caminho[1], "ref": valor,
                                    "linha": linha, "passo": None})
        elif (len(caminho) == 4 and caminho[0] == "jobs"
              and caminho[2] == "permissions"):
            job = wf["jobs"].get(caminho[1])
            if job is not None and isinstance(job["permissions"], dict):
                job["permissions"][caminho[3]] = valor
        elif (len(caminho) == 4 and caminho[0] == "jobs"
              and caminho[2] == "steps"):
            if passo_atual is None:
                passo_atual = novo_passo(caminho[1], linha)
            prop = caminho[3]
            if prop == "uses" and valor:
                passo_atual["uses"] = valor
                passo_atual["uses_linha"] = linha
                wf["uses"].append({"job": caminho[1], "ref": valor,
                                    "linha": linha, "passo": passo_atual})
            elif prop == "name" and valor:
                passo_atual["nome"] = valor
            elif prop == "run" and valor and valor not in _BLOCO:
                wf["run_linhas"].append({"job": caminho[1],
                                          "texto": valor_bruto.strip() if valor_bruto else valor,
                                          "linha": linha})
        elif (len(caminho) == 5 and caminho[0] == "jobs"
              and caminho[2] == "steps" and caminho[3] in ("with", "env")):
            if passo_atual is not None:
                passo_atual[caminho[3]][caminho[4]] = valor
        # Variável de ambiente alimentada por segredo (qualquer nível).
        if len(caminho) >= 2 and caminho[-2] == "env" and "secrets." in (valor_bruto or ""):
            wf["env_segredos"].add(caminho[-1])

    for numero, bruta in enumerate(conteudo.splitlines(), start=1):
        if bloco is not None:
            if not bruta.strip():
                continue
            indent = len(bruta) - len(bruta.lstrip(" "))
            if indent > bloco["indent"]:
                if bloco["run"]:
                    wf["run_linhas"].append({"job": bloco["job"],
                                              "texto": bruta.strip(),
                                              "linha": numero})
                continue
            bloco = None  # bloco acabou; processa esta linha normalmente
        if not bruta.strip() or bruta.lstrip().startswith("#"):
            continue
        indent = len(bruta) - len(bruta.lstrip(" "))
        texto = bruta.strip()

        item = _RE_ITEM.match(texto)
        if item and (texto == "-" or texto.startswith("- ")):
            while pilha and pilha[-1][0] >= indent:
                pilha.pop()
            caminho = [c for _, c in pilha]
            resto = (item.group("resto") or "").strip()
            if caminho == ["on"] and resto:
                registrar_trigger(_limpar(resto), numero)
                continue
            if len(caminho) == 3 and caminho[0] == "jobs" and caminho[2] == "steps":
                passo_atual = novo_passo(caminho[1], numero)
            if (len(caminho) == 3 and caminho[0] == "jobs"
                    and caminho[2] == "runs-on" and resto):
                job = wf["jobs"].get(caminho[1])
                if job is not None:
                    job["runs_on"] = ((job["runs_on"] + ", ") if job["runs_on"] else "") + _limpar(resto)
                continue
            m = _RE_CHAVE.match(resto) if resto else None
            if m:
                chave = _normalizar_chave(m.group("chave"))
                valor = m.group("valor")
                processar(caminho + [chave], valor, numero)
                pilha.append((indent + 2, chave))
                if valor and valor.strip() in _BLOCO:
                    job = caminho[1] if len(caminho) >= 2 and caminho[0] == "jobs" else None
                    bloco = {"indent": indent + 2, "run": chave == "run", "job": job}
            continue

        m = _RE_CHAVE.match(texto)
        if not m:
            continue
        chave = _normalizar_chave(m.group("chave"))
        valor = m.group("valor")
        while pilha and pilha[-1][0] >= indent:
            pilha.pop()
        caminho = [c for _, c in pilha] + [chave]
        processar(caminho, valor, numero)
        pilha.append((indent, chave))
        if valor and valor.strip() in _BLOCO:
            job = caminho[1] if len(caminho) >= 2 and caminho[0] == "jobs" else None
            bloco = {"indent": indent, "run": chave == "run", "job": job}
    return wf

# --------------------------------------------------------------------------
# Auditoria
# --------------------------------------------------------------------------

_RE_SHA = re.compile(r"^[0-9a-f]{40}$")
_RE_TAG = re.compile(r"^v?\d+(\.\d+){0,3}([-.+].*)?$")
_BRANCHES = {"main", "master", "develop", "trunk", "head", "latest"}
_RE_ECHO = re.compile(r"\b(echo|printf)\b")
_RE_SEGREDO = re.compile(r"secrets\.([A-Za-z0-9_]+)")
_RE_INJECAO = re.compile(
    r"\$\{\{\s*github\.(head_ref|event\.(issue|pull_request|comment|"
    r"review|discussion|commits)[^}]*\.(title|body|message|name))\s*\}\}")
_RE_CURL_PIPE = re.compile(r"\b(curl|wget)\b[^|]*\|\s*(sudo\s+)?(ba|z)?sh\b")
_RE_INSTALA = re.compile(
    r"\b(pip3?\s+install|npm\s+(ci|install)|yarn\s+install|pnpm\s+install|"
    r"bundle\s+install|cargo\s+(build|fetch)|go\s+mod\s+download|"
    r"composer\s+install|mvn\b|gradle\b|poetry\s+install|uv\s+sync)\b")
_SETUP_COM_CACHE = ("actions/setup-node", "actions/setup-python",
                    "actions/setup-ruby", "actions/setup-dotnet",
                    "actions/setup-java", "ruby/setup-ruby")


def _achado(codigo, severidade, wf, linha, job, mensagem):
    return {"codigo": codigo, "severidade": severidade,
            "arquivo": wf["arquivo"], "linha": linha, "job": job,
            "mensagem": mensagem}


def _auditar_pin(wf, uso, achados):
    ref, job, linha = uso["ref"], uso["job"], uso["linha"]
    if ref.startswith(("./", "../")):
        return  # action local / workflow reutilizável local
    if ref.startswith("docker://"):
        if "@sha256:" not in ref:
            achados.append(_achado(
                "PIN-DOCKER", "aviso", wf, linha, job,
                f"imagem Docker sem digest: {ref} — fixe com @sha256:<digest>"))
        return
    if "@" not in ref:
        achados.append(_achado(
            "PIN-AUSENTE", "erro", wf, linha, job,
            f"action sem nenhuma referência: {ref} — sem @, o GitHub usa o "
            "ramo padrão, que muda sem aviso"))
        return
    nome, _, versao = ref.rpartition("@")
    if _RE_SHA.match(versao):
        return
    if versao.lower() in _BRANCHES or not _RE_TAG.match(versao):
        achados.append(_achado(
            "PIN-BRANCH", "erro", wf, linha, job,
            f"action presa a um branch: {ref} — branch é móvel; fixe pelo "
            f"SHA completo do commit ({nome}@<40 hex>)"))
    else:
        achados.append(_achado(
            "PIN-TAG", "aviso", wf, linha, job,
            f"action presa a uma tag móvel: {ref} — tags podem ser "
            "movidas; prefira o SHA completo do commit"))


def _auditar_permissions(wf, achados):
    def conferir(valor, linha, onde):
        if isinstance(valor, str):
            if valor == "write-all":
                achados.append(_achado(
                    "PERM-WRITE-ALL", "erro", wf, linha, None,
                    f"permissions: write-all {onde} — o token ganha escrita "
                    "em tudo; declare só os escopos necessários"))
        elif isinstance(valor, dict):
            for escopo, nivel in sorted(valor.items()):
                if nivel == "write":
                    achados.append(_achado(
                        "PERM-ESCRITA", "aviso", wf, linha, None,
                        f"permissão de escrita {onde}: {escopo}: write — "
                        "confira se este workflow realmente precisa escrever"))
    conferir(wf["permissions_top"], wf["permissions_linha"], "no topo")
    sem = []
    for job in wf["jobs"].values():
        conferir(job["permissions"], job["permissions_linha"],
                 f"no job {job['nome']}")
        if job["permissions"] is None and wf["permissions_top"] is None:
            sem.append(job["nome"])
    if sem:
        achados.append(_achado(
            "PERM-AUSENTE", "aviso", wf, None, None,
            "sem bloco permissions (nem no topo, nem no job) em: "
            + ", ".join(sem)
            + " — o token herda o padrão do repositório, que pode ser largo"))


def auditar_workflow(wf: dict) -> list[dict]:
    achados: list[dict] = []
    if wf["vazio"]:
        return [_achado("ESTRUTURA", "erro", wf, None, None,
                        "arquivo vazio — nenhum workflow aqui")]
    if not wf["triggers"]:
        achados.append(_achado(
            "ESTRUTURA", "aviso", wf, None, None,
            "sem trigger `on:` reconhecido — o workflow nunca dispara "
            "(ou o YAML usa uma forma que o parser simples não lê)"))
    if not wf["jobs"]:
        achados.append(_achado(
            "ESTRUTURA", "erro", wf, None, None,
            "nenhum job encontrado sob `jobs:`"))

    # Triggers perigosos.
    if "pull_request_target" in wf["triggers"]:
        achados.append(_achado(
            "TRIGGER-PERIGOSO", "aviso", wf,
            wf["triggers_linhas"].get("pull_request_target"), None,
            "pull_request_target roda com segredos e token de escrita no "
            "contexto do repositório base — nunca execute código do PR nele"))
        for uso in wf["uses"]:
            passo = uso["passo"]
            if passo and "checkout" in uso["ref"]:
                ref = passo["with"].get("ref", "")
                if "pull_request.head" in ref:
                    achados.append(_achado(
                        "TRIGGER-CHECKOUT-PR", "erro", wf, uso["linha"],
                        uso["job"],
                        "pull_request_target + checkout do head do PR: código "
                        "de quem abriu o PR roda com os seus segredos"))
    if "workflow_run" in wf["triggers"]:
        achados.append(_achado(
            "TRIGGER-PERIGOSO", "observacao", wf,
            wf["triggers_linhas"].get("workflow_run"), None,
            "workflow_run também roda com privilégios do repositório base — "
            "trate artefatos do workflow anterior como entrada não confiável"))

    _auditar_permissions(wf, achados)

    for uso in wf["uses"]:
        _auditar_pin(wf, uso, achados)

    # Linhas de run: segredo ecoado, segredo direto, injeção, curl | sh.
    for item in wf["run_linhas"]:
        texto, linha, job = item["texto"], item["linha"], item["job"]
        segredo = _RE_SEGREDO.search(texto)
        var_ecoada = None
        if _RE_ECHO.search(texto) and "::add-mask::" not in texto:
            for var in sorted(wf["env_segredos"]):
                if re.search(r"\$\{?" + re.escape(var) + r"\b", texto):
                    var_ecoada = var
                    break
            if segredo or var_ecoada:
                qual = (f"secrets.{segredo.group(1)}" if segredo
                        else f"${var_ecoada} (alimentada por segredo)")
                achados.append(_achado(
                    "SEGREDO-ECOADO", "erro", wf, linha, job,
                    f"segredo ecoado no log: {qual} — mesmo com máscara, "
                    "não imprima segredo; o log é o vazamento"))
            elif segredo:
                pass
        elif segredo:
            achados.append(_achado(
                "SEGREDO-EM-RUN", "aviso", wf, linha, job,
                f"secrets.{segredo.group(1)} interpolado direto no run: — "
                "passe por env: para não vazar em listagem de processos"))
        if _RE_INJECAO.search(texto):
            achados.append(_achado(
                "INJECAO-SCRIPT", "erro", wf, linha, job,
                "texto controlável por terceiros (título/corpo/head_ref) "
                "interpolado no run: — passe por env: e use como variável"))
        if _RE_CURL_PIPE.search(texto):
            achados.append(_achado(
                "CURL-PIPE", "erro", wf, linha, job,
                "script baixado e executado direto do cano (curl | sh) — "
                "baixe, confira o checksum e só então execute"))

    # Jobs: timeout, runs-on, self-hosted, cache.
    for job in wf["jobs"].values():
        nome = job["nome"]
        if job["uses"] is None and not job["runs_on"]:
            achados.append(_achado(
                "ESTRUTURA", "erro", wf, job["linha"], nome,
                f"job {nome} sem runs-on e sem uses: (workflow reutilizável)"))
        if job["uses"] is None:
            if job["timeout"] is None:
                achados.append(_achado(
                    "TIMEOUT-AUSENTE", "aviso", wf, job["linha"], nome,
                    f"job {nome} sem timeout-minutes — um passo travado "
                    "segura o runner por até 6 horas"))
            elif job["timeout"] == -1:
                achados.append(_achado(
                    "TIMEOUT-AUSENTE", "aviso", wf, job["timeout_linha"], nome,
                    f"job {nome} com timeout-minutes não numérico"))
            elif job["timeout"] > 120:
                achados.append(_achado(
                    "TIMEOUT-ALTO", "observacao", wf, job["timeout_linha"], nome,
                    f"job {nome} com timeout-minutes: {job['timeout']} — "
                    "mais de 2 horas de runner por execução"))
        if (job["runs_on"] and "self-hosted" in job["runs_on"]
                and {"pull_request", "pull_request_target"} & set(wf["triggers"])):
            achados.append(_achado(
                "SELF-HOSTED-PR", "aviso", wf, job["linha"], nome,
                f"job {nome} em runner self-hosted disparado por pull "
                "request — código de fora rodando na sua máquina"))
        # Cache: setup-* sem cache, ou instalação sem actions/cache.
        tem_cache = any("actions/cache" in (p["uses"] or "")
                        for p in job["steps"])
        setup_sem_cache = None
        for passo in job["steps"]:
            uso = passo["uses"] or ""
            if any(uso.startswith(s) for s in _SETUP_COM_CACHE):
                if not ({"cache", "cache-dependency-path"} & set(passo["with"])):
                    setup_sem_cache = passo
                    break
        instala = next((i for i in wf["run_linhas"]
                        if i["job"] == nome and _RE_INSTALA.search(i["texto"])),
                       None)
        if setup_sem_cache is not None and not tem_cache:
            achados.append(_achado(
                "CACHE-AUSENTE", "observacao", wf,
                setup_sem_cache["uses_linha"], nome,
                f"{setup_sem_cache['uses']} sem cache no job {nome} — "
                "dependências são baixadas do zero a cada execução"))
        elif instala is not None and not tem_cache and setup_sem_cache is None:
            # Só quando nenhum setup-* já explicou (evita achado duplicado);
            # setup com cache configurado cobre a instalação.
            tem_setup_com_cache = any(
                any((p["uses"] or "").startswith(s) for s in _SETUP_COM_CACHE)
                and ({"cache", "cache-dependency-path"} & set(p["with"]))
                for p in job["steps"])
            if not tem_setup_com_cache:
                achados.append(_achado(
                    "CACHE-AUSENTE", "observacao", wf, instala["linha"], nome,
                    f"instalação de dependências sem actions/cache no job "
                    f"{nome} — cada execução baixa tudo de novo"))
    return achados


def _pressao(achados: list[dict]) -> int:
    desconto = sum({"erro": 10, "aviso": 4, "observacao": 1}[a["severidade"]]
                   for a in achados)
    return max(0, 100 - desconto)


def _conceito(pressao: int) -> str:
    return ("A" if pressao >= 90 else "B" if pressao >= 75 else
            "C" if pressao >= 60 else "D" if pressao >= 40 else "E")


def _situacao(pressao: int) -> str:
    return ("ESTANQUE" if pressao >= 90 else "SUANDO" if pressao >= 60
            else "VAZANDO" if pressao >= 35 else "JORRANDO")


_CATEGORIAS = {
    "sem_pin": ("PIN-",), "permissoes": ("PERM-",),
    "segredos": ("SEGREDO-", "INJECAO-"), "timeouts": ("TIMEOUT-",),
    "cache": ("CACHE-",), "triggers": ("TRIGGER-", "SELF-HOSTED"),
}


def analisar(arquivos: list[tuple[str, str]]) -> dict:
    """Analisa [(nome, conteúdo)] e devolve o relatório completo."""
    workflows, achados = [], []
    for nome, conteudo in sorted(arquivos):
        wf = parse_workflow(nome, conteudo)
        do_wf = auditar_workflow(wf)
        achados.extend(do_wf)
        pressao = _pressao(do_wf)
        workflows.append({
            "arquivo": nome,
            "nome": wf["nome"] or nome,
            "triggers": wf["triggers"],
            "jobs": list(wf["jobs"]),
            "pressao": pressao,
            "situacao": _situacao(pressao),
            "erros": sum(a["severidade"] == "erro" for a in do_wf),
            "avisos": sum(a["severidade"] == "aviso" for a in do_wf),
            "observacoes": sum(a["severidade"] == "observacao" for a in do_wf),
        })
    ordem = {"erro": 0, "aviso": 1, "observacao": 2}
    achados.sort(key=lambda a: (a["arquivo"], a["linha"] or 0,
                                ordem[a["severidade"]], a["codigo"]))
    pressao = (round(sum(w["pressao"] for w in workflows) / len(workflows))
               if workflows else 0)
    resumo = {
        "workflows": len(workflows),
        "jobs": sum(len(w["jobs"]) for w in workflows),
        "erros": sum(a["severidade"] == "erro" for a in achados),
        "avisos": sum(a["severidade"] == "aviso" for a in achados),
        "observacoes": sum(a["severidade"] == "observacao" for a in achados),
        "vazamentos": len(achados),
    }
    for categoria, prefixos in _CATEGORIAS.items():
        resumo[categoria] = sum(a["codigo"].startswith(prefixos)
                                for a in achados)
    return {"versao": VERSAO, "slogan": SLOGAN, "pressao": pressao,
            "conceito": _conceito(pressao), "resumo": resumo,
            "workflows": workflows, "achados": achados}


def relatorio_demo() -> dict:
    return analisar(list(EXEMPLO.items()))


def ler_pasta(caminho: str) -> list[tuple[str, str]]:
    """Lê workflows de um arquivo, de uma pasta ou da raiz de um repo."""
    alvo = Path(caminho).expanduser()
    if alvo.is_file():
        arquivos = [alvo]
    elif alvo.is_dir():
        candidatos = sorted(p for p in alvo.iterdir()
                            if p.is_file() and p.suffix in (".yml", ".yaml"))
        aninhada = alvo / ".github" / "workflows"
        if not candidatos and aninhada.is_dir():
            candidatos = sorted(p for p in aninhada.iterdir()
                                if p.is_file() and p.suffix in (".yml", ".yaml"))
        arquivos = candidatos
    else:
        raise ValueError(f"caminho não existe: {caminho}")
    if not arquivos:
        raise ValueError(f"nenhum workflow .yml/.yaml em: {caminho}")
    if len(arquivos) > LIMITE_ARQUIVOS:
        raise ValueError(f"workflows demais (máx. {LIMITE_ARQUIVOS})")
    lidos = []
    for p in arquivos:
        if p.stat().st_size > LIMITE_ARQUIVO:
            raise ValueError(f"arquivo grande demais (>2 MB): {p.name}")
        lidos.append((p.name, p.read_text(encoding="utf-8", errors="replace")))
    return lidos

# --------------------------------------------------------------------------
# Gráfico SVG determinístico (gerado pelo código, byte a byte)
# --------------------------------------------------------------------------

def grafico_svg(rel: dict | None = None) -> str:
    rel = rel or relatorio_demo()
    largura = 820
    altura = 150 + 74 * max(1, len(rel["workflows"]))
    partes = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{largura}" '
        f'height="{altura}" viewBox="0 0 {largura} {altura}">',
        f'<rect width="{largura}" height="{altura}" fill="#20262a"/>',
        '<rect x="14" y="14" width="792" height="66" rx="6" fill="#3a2f1c" '
        'stroke="#c9a227" stroke-width="2"/>',
        '<text x="34" y="44" font-family="Georgia,serif" font-size="24" '
        'fill="#f0d98c">ARA 436 — Encanamento</text>',
        f'<text x="34" y="68" font-family="monospace" font-size="14" '
        f'fill="#d8c690">{html_escape(SLOGAN)} · pressão '
        f'{rel["pressao"]}/100 · conceito {rel["conceito"]} · '
        f'{rel["resumo"]["vazamentos"]} vazamentos</text>',
    ]
    for i, w in enumerate(rel["workflows"]):
        y = 118 + 74 * i
        cor = ("#3fae8a" if w["pressao"] >= 90 else "#c9a227"
               if w["pressao"] >= 60 else "#c1553b")
        cheio = round(520 * w["pressao"] / 100)
        partes += [
            f'<text x="34" y="{y}" font-family="monospace" font-size="15" '
            f'fill="#e8e2d2">{html_escape(w["arquivo"])} — '
            f'{html_escape(w["nome"])}</text>',
            f'<rect x="34" y="{y + 10}" width="520" height="22" rx="11" '
            'fill="#14181b" stroke="#6b5636"/>',
            f'<rect x="34" y="{y + 10}" width="{cheio}" height="22" rx="11" '
            f'fill="{cor}"/>',
            f'<rect x="150" y="{y + 6}" width="10" height="30" fill="#8a6d3b"/>',
            f'<rect x="300" y="{y + 6}" width="10" height="30" fill="#8a6d3b"/>',
            f'<rect x="450" y="{y + 6}" width="10" height="30" fill="#8a6d3b"/>',
            f'<text x="570" y="{y + 27}" font-family="monospace" '
            f'font-size="15" fill="#e8e2d2">{w["pressao"]}/100 '
            f'{w["situacao"]}</text>',
        ]
        gotas = w["erros"] + w["avisos"] + w["observacoes"]
        for g in range(min(gotas, 12)):
            gx = 60 + 42 * g
            partes.append(
                f'<path d="M{gx} {y + 40} q6 10 0 14 q-6 -4 0 -14" '
                'fill="#4fa3c4"/>')
    partes.append("</svg>")
    return "\n".join(partes) + "\n"

# --------------------------------------------------------------------------
# Casa de máquinas (HTML embutido, fontes do sistema, sem CDN)
# --------------------------------------------------------------------------

PAGINA = """<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ARA 436 — Encanamento</title>
<style>
:root{--ferro:#20262a;--ferro2:#2b3238;--latao:#c9a227;--latao2:#f0d98c;
--cobre:#b87333;--agua:#4fa3c4;--verde:#3fae8a;--vermelho:#c1553b;
--papel:#e8e2d2;--fraco:#a9b2b5}
*{box-sizing:border-box}
body{margin:0;background:
 radial-gradient(circle at 18px 18px,#454f56 3px,transparent 4px) 0 0/120px 120px,
 linear-gradient(180deg,#262d32,#1a1f23);color:var(--papel);
 font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
main{max-width:1060px;margin:0 auto;padding:22px 16px 60px}
.cano-topo{height:34px;border-radius:17px;margin:4px 0 18px;position:relative;
 background:linear-gradient(180deg,#d99a5b,#8a5426 55%,#5f3a18);
 box-shadow:inset 0 3px 5px #ffffff55,0 4px 8px #0009}
.cano-topo::before,.cano-topo::after{content:"";position:absolute;top:-6px;
 width:16px;height:46px;border-radius:4px;background:
 radial-gradient(circle at 8px 8px,#e8e2d2 2px,transparent 3px),
 radial-gradient(circle at 8px 38px,#e8e2d2 2px,transparent 3px),
 linear-gradient(90deg,#6b5636,#a8843f,#6b5636)}
.cano-topo::before{left:12%}.cano-topo::after{right:12%}
.placa{background:linear-gradient(180deg,#4a3a1e,#33270f);border:3px solid var(--latao);
 border-radius:8px;padding:18px 24px;text-align:center;position:relative;
 box-shadow:inset 0 0 0 2px #1d1608,0 6px 14px #000a}
.placa::before,.placa::after{content:"";position:absolute;top:10px;width:12px;height:12px;
 border-radius:50%;background:radial-gradient(circle at 4px 4px,#fff8,#0000),#8a6d3b}
.placa::before{left:12px}.placa::after{right:12px}
.placa h1{font-family:Georgia,'Times New Roman',serif;font-size:34px;margin:0;
 letter-spacing:2px;color:var(--latao2)}
.placa p{margin:6px 0 0;color:#d8c690;font-style:italic;font-family:Georgia,serif}
.painel{display:flex;gap:22px;flex-wrap:wrap;align-items:center;margin:24px 0;
 background:linear-gradient(180deg,var(--ferro2),var(--ferro));
 border:2px solid #454f56;border-radius:10px;padding:18px 22px}
.manometro{text-align:center}
.manometro figcaption{color:var(--fraco);font-size:12px;margin-top:2px}
.registros{display:flex;gap:14px;flex-wrap:wrap;flex:1}
.registro{background:#14181b;border:1px solid #6b5636;border-radius:8px;
 padding:10px 14px;min-width:104px;text-align:center}
.registro b{display:block;font-size:26px;color:var(--latao2)}
.registro span{font-size:11px;color:var(--fraco);text-transform:uppercase;letter-spacing:1px}
.registro.erro b{color:#e07856}.registro.aviso b{color:#e3c15c}
h2{font-family:Georgia,serif;color:var(--latao2);letter-spacing:1px;margin:30px 0 10px}
.linha-cano{background:linear-gradient(180deg,#2e353b,#22282d);border:2px solid #454f56;
 border-radius:10px;padding:14px 18px 8px;margin:0 0 18px;position:relative}
.cabeca{display:flex;gap:16px;align-items:center;flex-wrap:wrap}
.etiqueta{background:#3a2f1c;border:1px solid var(--latao);border-radius:4px;
 padding:4px 10px;color:var(--latao2)}
.situacao{font-weight:bold;letter-spacing:1px}
.cano{height:30px;border-radius:15px;margin:12px 0 4px;position:relative;overflow:hidden;
 background:linear-gradient(180deg,#5a646c,#333b41 55%,#20262a);
 box-shadow:inset 0 3px 5px #ffffff44}
.cano i{position:absolute;left:0;top:0;bottom:0;border-radius:15px;
 background:linear-gradient(180deg,#7fc4de,#2e7ea6 55%,#1d5a78)}
.flange{position:absolute;top:-3px;width:14px;height:36px;border-radius:3px;z-index:2;
 background:radial-gradient(circle at 7px 7px,#e8e2d2 2px,transparent 3px),
 radial-gradient(circle at 7px 29px,#e8e2d2 2px,transparent 3px),
 linear-gradient(90deg,#6b5636,#a8843f,#6b5636)}
.volante{flex:none;transition:transform .6s}
.linha-cano:hover .volante{transform:rotate(70deg)}
.jobs{color:var(--fraco);font-size:13px}
ul.vazamentos{list-style:none;margin:8px 0 10px;padding:0}
ul.vazamentos li{padding:7px 10px 12px 34px;position:relative;
 border-top:1px dashed #454f56;font-size:14px;line-height:1.45}
.gota{position:absolute;left:10px;top:8px;width:13px;height:17px;
 border-radius:50% 50% 60% 60%/70% 70% 45% 45%;transform:rotate(0deg)}
.gota.erro{background:var(--vermelho)}.gota.aviso{background:#e3c15c}
.gota.observacao{background:var(--agua)}
.poca{position:absolute;left:2px;bottom:2px;width:30px;height:6px;border-radius:50%;
 background:#4fa3c455}
.codigo{color:var(--latao2);font-weight:bold}
.local{color:var(--fraco)}
.quadro{background:linear-gradient(180deg,var(--ferro2),var(--ferro));
 border:2px solid #454f56;border-radius:10px;padding:18px 22px}
label{display:block;margin:12px 0 5px;color:var(--latao2);font-size:13px;
 text-transform:uppercase;letter-spacing:1px}
input,textarea{width:100%;background:#14181b;color:var(--papel);
 border:1px solid #6b5636;border-radius:6px;padding:10px;font:inherit;font-size:14px}
textarea{min-height:150px}
button{margin-top:14px;background:linear-gradient(180deg,#a8843f,#6b5636);
 color:#fff8e1;border:2px solid var(--latao);border-radius:24px;padding:10px 22px;
 font:inherit;font-weight:bold;cursor:pointer;letter-spacing:1px}
button:hover{filter:brightness(1.15)}
#recado{min-height:20px;color:#e3c15c;margin-top:10px}
footer{color:var(--fraco);font-size:13px;margin-top:34px;line-height:1.6}
@media(max-width:640px){.placa h1{font-size:25px}}
</style></head><body><main>
<div class="cano-topo" aria-hidden="true"></div>
<header class="placa"><h1>ARA 436 · ENCANAMENTO</h1>
<p>“O pipeline, sem vazamento” — casa de máquinas do CI, só nesta máquina</p></header>
<section class="painel">
 <figure class="manometro" id="manometro-geral"></figure>
 <div class="registros" id="registros"></div>
</section>
<h2>Rede de tubulações</h2>
<div id="rede"><p>Abrindo as válvulas do exemplo…</p></div>
<h2>Quadro de válvulas</h2>
<section class="quadro">
 <label for="pasta">Pasta dos workflows (ou raiz do repo)</label>
 <input id="pasta" placeholder="/home/voce/projeto/.github/workflows">
 <button id="btn-pasta" type="button">Inspecionar a tubulação</button>
 <label for="nome">Ou cole um workflow — nome do arquivo</label>
 <input id="nome" value="ci.yml">
 <label for="yaml">Conteúdo YAML</label>
 <textarea id="yaml" spellcheck="false" placeholder="name: CI&#10;on: [push]&#10;jobs: …"></textarea>
 <button id="btn-colar" type="button">Abrir a válvula</button>
 <button id="btn-demo" type="button">Voltar ao exemplo</button>
 <p id="recado" role="status"></p>
</section>
<footer>O Encanamento só lê o texto YAML local: nunca chama a API do GitHub,
nunca executa comandos e nunca sai de 127.0.0.1. O parser é simples (linha a
linha) — âncoras de YAML e mapas de fluxo complexos ficam fora da inspeção.</footer>
</main>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
function manometro(valor,rotulo,tam){
 const ang=-120+240*Math.max(0,Math.min(100,valor))/100;
 let marcas="";
 for(let v=0;v<=100;v+=20){const a=(-120+240*v/100)*Math.PI/180;
  const x1=60+42*Math.sin(a),y1=58-42*Math.cos(a),x2=60+48*Math.sin(a),y2=58-48*Math.cos(a);
  marcas+=`<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="#8a6d3b" stroke-width="2"/>`;}
 return `<svg width="${tam}" height="${tam*0.82}" viewBox="0 0 120 98" role="img" aria-label="${esc(rotulo)} ${valor} de 100">
 <circle cx="60" cy="58" r="54" fill="#14181b" stroke="#c9a227" stroke-width="4"/>
 <circle cx="60" cy="58" r="46" fill="#efe6cc"/>${marcas}
 <g transform="rotate(${ang} 60 58)"><line x1="60" y1="58" x2="60" y2="22" stroke="#c1553b" stroke-width="4" stroke-linecap="round"/></g>
 <circle cx="60" cy="58" r="6" fill="#6b5636"/>
 <text x="60" y="88" text-anchor="middle" font-size="15" font-weight="bold" fill="#33270f">${valor}</text></svg>
 <figcaption>${esc(rotulo)}</figcaption>`;
}
function volante(){
 let raios="";
 for(let i=0;i<6;i++){const a=i*Math.PI/3;
  raios+=`<line x1="30" y1="30" x2="${30+24*Math.cos(a)}" y2="${30+24*Math.sin(a)}" stroke="#c1553b" stroke-width="5"/>`;}
 return `<svg class="volante" width="60" height="60" viewBox="0 0 60 60" aria-hidden="true">
 <circle cx="30" cy="30" r="26" fill="none" stroke="#c1553b" stroke-width="6"/>${raios}
 <circle cx="30" cy="30" r="7" fill="#6b5636"/></svg>`;
}
function render(rel){
 $("manometro-geral").innerHTML=manometro(rel.pressao,"pressão geral · conceito "+rel.conceito,190);
 const r=rel.resumo;
 $("registros").innerHTML=
  [["workflows",r.workflows,""],["jobs",r.jobs,""],["vazamentos",r.vazamentos,""],
   ["erros",r.erros,"erro"],["avisos",r.avisos,"aviso"],["observações",r.observacoes,""],
   ["sem pin SHA",r.sem_pin,""],["permissões",r.permissoes,""],["segredos",r.segredos,""],
   ["sem timeout",r.timeouts,""],["sem cache",r.cache,""],["triggers",r.triggers,""]]
  .map(([n,v,c])=>`<div class="registro ${c}"><b>${v}</b><span>${n}</span></div>`).join("");
 $("rede").innerHTML=rel.workflows.map(w=>{
  const vaz=rel.achados.filter(a=>a.arquivo===w.arquivo);
  const cor=w.pressao>=90?"#3fae8a":w.pressao>=60?"#e3c15c":"#e07856";
  return `<article class="linha-cano"><div class="cabeca">${volante()}
   <span class="etiqueta">${esc(w.arquivo)}</span><strong>${esc(w.nome)}</strong>
   <span class="situacao" style="color:${cor}">${esc(w.situacao)} · ${w.pressao}/100</span>
   <span class="jobs">dispara em: ${esc(w.triggers.join(", ")||"—")} · jobs: ${esc(w.jobs.join(", ")||"—")}</span>
   <figure class="manometro" style="margin:0 0 0 auto">${manometro(w.pressao,w.arquivo,96)}</figure></div>
   <div class="cano"><i style="width:${w.pressao}%"></i>
   <span class="flange" style="left:22%"></span><span class="flange" style="left:52%"></span>
   <span class="flange" style="left:82%"></span></div>
   ${vaz.length?`<ul class="vazamentos">${vaz.map(a=>`<li>
     <span class="gota ${esc(a.severidade)}"></span><span class="poca"></span>
     <span class="codigo">${esc(a.codigo)}</span>
     <span class="local">${a.linha?"linha "+a.linha:""}${a.job?" · job "+esc(a.job):""}</span><br>
     ${esc(a.mensagem)}</li>`).join("")}</ul>`
    :"<p>Sem vazamentos: tubo estanque. 🔧</p>"}
  </article>`;}).join("");
}
async function pedir(url,opcoes){
 const resp=await fetch(url,opcoes);const dados=await resp.json();
 if(!resp.ok)throw new Error(dados.erro||("HTTP "+resp.status));return dados;}
async function demo(){$("recado").textContent="";render(await pedir("/api/demo"));}
$("btn-demo").onclick=()=>demo().catch(e=>$("recado").textContent=e.message);
$("btn-pasta").onclick=async()=>{try{$("recado").textContent="";
 render(await pedir("/api/scan",{method:"POST",headers:{"Content-Type":"application/json"},
 body:JSON.stringify({pasta:$("pasta").value})}));}
 catch(e){$("recado").textContent=e.message;}};
$("btn-colar").onclick=async()=>{try{$("recado").textContent="";
 render(await pedir("/api/analisar",{method:"POST",headers:{"Content-Type":"application/json"},
 body:JSON.stringify({arquivos:[{nome:$("nome").value||"ci.yml",conteudo:$("yaml").value}]})}));}
 catch(e){$("recado").textContent=e.message;}};
demo().catch(e=>$("recado").textContent=e.message);
</script></body></html>
"""

# --------------------------------------------------------------------------
# Servidor local (somente 127.0.0.1)
# --------------------------------------------------------------------------

class Manipulador(BaseHTTPRequestHandler):
    server_version = "ARA436/" + VERSAO

    def log_message(self, *args):  # silêncio: nada de log com caminho local
        pass

    def _responder(self, status, corpo: bytes, tipo: str):
        self.send_response(status)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(corpo)

    def _json(self, status, dados):
        self._responder(status, json.dumps(dados, ensure_ascii=False).encode(),
                        "application/json; charset=utf-8")

    def _erro(self, status, mensagem):
        self._json(status, {"erro": mensagem})

    def do_GET(self):
        rota = urlparse(self.path).path
        if rota == "/":
            self._responder(200, PAGINA.encode(), "text/html; charset=utf-8")
        elif rota == "/api/saude":
            self._json(200, {"ok": True, "versao": VERSAO, "nome": NOME,
                             "slogan": SLOGAN, "host": HOST, "porta": PORTA})
        elif rota == "/api/demo":
            self._json(200, relatorio_demo())
        elif rota == "/api/grafico.svg":
            self._responder(200, grafico_svg().encode(),
                            "image/svg+xml; charset=utf-8")
        elif rota in ("/api/scan", "/api/analisar"):
            self._erro(405, "use POST nesta rota")
        else:
            self._erro(404, "rota não encontrada")

    def do_POST(self):
        rota = urlparse(self.path).path
        if rota not in ("/api/scan", "/api/analisar"):
            if rota in ("/", "/api/saude", "/api/demo", "/api/grafico.svg"):
                self._erro(405, "use GET nesta rota")
            else:
                self._erro(404, "rota não encontrada")
            return
        try:
            tamanho = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            tamanho = 0
        if tamanho <= 0 or tamanho > LIMITE_CORPO:
            self._erro(400, "corpo JSON ausente ou grande demais")
            return
        try:
            dados = json.loads(self.rfile.read(tamanho).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._erro(400, "JSON inválido")
            return
        try:
            if rota == "/api/scan":
                pasta = dados.get("pasta") if isinstance(dados, dict) else None
                if not isinstance(pasta, str) or not pasta.strip():
                    self._erro(400, "informe {\"pasta\": \"/caminho/local\"}")
                    return
                rel = analisar(ler_pasta(pasta))
            else:
                arquivos = dados.get("arquivos") if isinstance(dados, dict) else None
                if (not isinstance(arquivos, list) or not arquivos
                        or len(arquivos) > LIMITE_ARQUIVOS):
                    self._erro(400, "informe {\"arquivos\": [{\"nome\": ..., "
                                    "\"conteudo\": ...}]} (1 a 200)")
                    return
                pares = []
                for item in arquivos:
                    if (not isinstance(item, dict)
                            or not isinstance(item.get("nome"), str)
                            or not isinstance(item.get("conteudo"), str)):
                        self._erro(400, "cada arquivo precisa de nome e conteudo")
                        return
                    if len(item["conteudo"].encode()) > LIMITE_ARQUIVO:
                        self._erro(400, "arquivo grande demais (>2 MB)")
                        return
                    pares.append((Path(item["nome"]).name or "workflow.yml",
                                  item["conteudo"]))
                rel = analisar(pares)
        except ValueError as exc:
            self._erro(400, str(exc))
            return
        self._json(200, rel)

    def _metodo_errado(self):
        self._erro(405, "método não permitido")

    do_PUT = do_DELETE = do_PATCH = _metodo_errado


def serve() -> int:
    servidor = ThreadingHTTPServer((HOST, PORTA), Manipulador)
    print(f"{NOME} — {SLOGAN}")
    print(f"Casa de máquinas em http://{HOST}:{PORTA} (Ctrl+C para fechar a válvula)")
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nVálvula fechada.")
    finally:
        servidor.server_close()
    return 0

# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

AJUDA = f"""{NOME} — {SLOGAN}
Auditor local de CI do GitHub Actions: lê só o YAML na sua máquina,
nunca chama a API e nunca executa comandos.

Uso:
  ara436 demo                  inspeciona os workflows de exemplo
  ara436 scan [pasta]          inspeciona uma pasta (padrão: exemplo/workflows;
                               aceita arquivo, pasta ou raiz do repo)
  ara436 scan pasta --json     relatório em JSON
  ara436 serve                 casa de máquinas em http://{HOST}:{PORTA}
  ara436 grafico               SVG determinístico da demo (stdout)
  ara436 help                  esta ajuda
  ara436 --version             versão

Saída do scan: 0 sem erros, 1 com erros, 2 uso errado ou pasta inválida.
"""


def _imprimir(rel: dict) -> None:
    r = rel["resumo"]
    print(f"{NOME} — {SLOGAN}")
    print(f"Pressão geral {rel['pressao']}/100 (conceito {rel['conceito']}) · "
          f"{r['workflows']} workflows · {r['jobs']} jobs · "
          f"{r['erros']} erros · {r['avisos']} avisos · "
          f"{r['observacoes']} observações")
    for w in rel["workflows"]:
        cheio = round(w["pressao"] / 5)
        cano = "═" * cheio + "·" * (20 - cheio)
        print(f"\n[{w['arquivo']}] {w['nome']} — {w['situacao']} "
              f"{w['pressao']}/100")
        print(f"  ╟{cano}╢ dispara em: {', '.join(w['triggers']) or '—'}"
              f" · jobs: {', '.join(w['jobs']) or '—'}")
        vaz = [a for a in rel["achados"] if a["arquivo"] == w["arquivo"]]
        if not vaz:
            print("  sem vazamentos: tubo estanque")
        for a in vaz:
            local = f"linha {a['linha']}" if a["linha"] else "geral"
            if a["job"]:
                local += f", job {a['job']}"
            print(f"  💧 {a['severidade'].upper():10} {a['codigo']} "
                  f"({local}): {a['mensagem']}")


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("help", "--help", "-h"):
        print(AJUDA)
        return 0
    comando, resto = args[0], args[1:]
    if comando in ("--version", "version"):
        print(f"ara436 {VERSAO}")
        return 0
    if comando == "demo":
        rel = relatorio_demo()
        if "--json" in resto:
            print(json.dumps(rel, ensure_ascii=False, indent=2))
        else:
            _imprimir(rel)
        return 0
    if comando == "scan":
        quer_json = "--json" in resto
        caminhos = [a for a in resto if a != "--json"]
        if len(caminhos) > 1:
            print("uso: ara436 scan [pasta] [--json]", file=sys.stderr)
            return 2
        padrao = Path(__file__).resolve().parent.parent / "exemplo" / "workflows"
        try:
            rel = analisar(ler_pasta(caminhos[0] if caminhos else str(padrao)))
        except ValueError as exc:
            print(f"erro: {exc}", file=sys.stderr)
            return 2
        if quer_json:
            print(json.dumps(rel, ensure_ascii=False, indent=2))
        else:
            _imprimir(rel)
        return 1 if rel["resumo"]["erros"] else 0
    if comando == "serve":
        return serve()
    if comando == "grafico":
        sys.stdout.write(grafico_svg())
        return 0
    print(f"comando desconhecido: {comando}\n\n{AJUDA}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
