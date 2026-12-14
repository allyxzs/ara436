"""Testes do ARA 436 — Encanamento (núcleo, parser, API, CLI e gráfico)."""
import io
import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import ara436
from ara436 import (EXEMPLO, analisar, grafico_svg, ler_pasta, main,
                    parse_workflow, relatorio_demo)

RAIZ = Path(__file__).resolve().parent.parent
SHA = "11bd71901bbe5b1630ceea73d27597364c9af683"


def wf(texto, nome="ci.yml"):
    return analisar([(nome, texto)])


def codigos(rel):
    return [a["codigo"] for a in rel["achados"]]


def limpo(extra_steps="", extra_job="", permissoes="permissions:\n  contents: read\n"):
    return f"""name: CI
on: [push]
{permissoes}jobs:
  testes:
    runs-on: ubuntu-24.04
    timeout-minutes: 10
{extra_job}    steps:
      - uses: actions/checkout@{SHA}
{extra_steps}"""


class TestDemo(unittest.TestCase):
    def test_valores_ancora(self):
        rel = relatorio_demo()
        self.assertEqual(rel["pressao"], 68)
        self.assertEqual(rel["conceito"], "C")
        self.assertEqual(rel["resumo"]["erros"], 7)
        self.assertEqual(rel["resumo"]["avisos"], 6)
        self.assertEqual(rel["resumo"]["observacoes"], 1)
        self.assertEqual(rel["resumo"]["vazamentos"], 14)
        pressoes = {w["arquivo"]: w["pressao"] for w in rel["workflows"]}
        self.assertEqual(pressoes,
                         {"ci.yml": 96, "deploy.yml": 42, "legado.yml": 67})
        situacoes = {w["arquivo"]: w["situacao"] for w in rel["workflows"]}
        self.assertEqual(situacoes, {"ci.yml": "ESTANQUE",
                                     "deploy.yml": "VAZANDO",
                                     "legado.yml": "SUANDO"})

    def test_exemplo_embutido_igual_ao_disco(self):
        for nome, conteudo in EXEMPLO.items():
            disco = (RAIZ / "exemplo" / "workflows" / nome).read_text()
            self.assertEqual(disco, conteudo, nome)

    def test_deterministico(self):
        self.assertEqual(relatorio_demo(), relatorio_demo())
        self.assertEqual(grafico_svg(), grafico_svg())


class TestParser(unittest.TestCase):
    def test_on_aspas_e_true(self):
        for chave in ('"on":', "'on':", "on:", "true:"):
            parsed = parse_workflow("x.yml", f"{chave}\n  push:\njobs:\n  a:\n    runs-on: ubuntu-latest\n")
            self.assertEqual(parsed["triggers"], ["push"], chave)

    def test_on_inline_lista_e_escalar_e_fluxo(self):
        self.assertEqual(parse_workflow("x", "on: [push, pull_request]\n")["triggers"],
                         ["push", "pull_request"])
        self.assertEqual(parse_workflow("x", "on: push\n")["triggers"], ["push"])
        self.assertEqual(parse_workflow("x", "on: {push: {branches: [main]}}\n")["triggers"],
                         ["push"])

    def test_on_lista_de_itens(self):
        parsed = parse_workflow("x", "on:\n  - push\n  - release\n")
        self.assertEqual(parsed["triggers"], ["push", "release"])

    def test_run_bloco_nao_vira_chave(self):
        rel = wf(limpo("      - run: |\n          echo ola: mundo\n          jobs: falso\n"))
        self.assertEqual(rel["resumo"]["jobs"], 1)
        self.assertNotIn("ESTRUTURA", codigos(rel))

    def test_comentarios_ignorados(self):
        rel = wf("# permissions: write-all\n" + limpo())
        self.assertNotIn("PERM-WRITE-ALL", codigos(rel))

    def test_runs_on_lista(self):
        texto = limpo().replace("runs-on: ubuntu-24.04",
                                "runs-on:\n      - self-hosted\n      - linux")
        parsed = parse_workflow("x", texto)
        self.assertIn("self-hosted", parsed["jobs"]["testes"]["runs_on"])


class TestPin(unittest.TestCase):
    def test_sha_ok(self):
        self.assertNotIn("PIN-TAG", codigos(wf(limpo())))

    def test_tag_aviso_branch_erro_ausente_erro(self):
        rel = wf(limpo(f"      - uses: a/b@v1\n      - uses: c/d@main\n      - uses: e/f\n"))
        self.assertEqual(codigos(rel).count("PIN-TAG"), 1)
        self.assertEqual(codigos(rel).count("PIN-BRANCH"), 1)
        self.assertEqual(codigos(rel).count("PIN-AUSENTE"), 1)

    def test_versao_completa_e_tag(self):
        rel = wf(limpo("      - uses: a/b@v4.2.1\n"))
        self.assertIn("PIN-TAG", codigos(rel))
        self.assertNotIn("PIN-BRANCH", codigos(rel))

    def test_local_isento_e_docker(self):
        rel = wf(limpo("      - uses: ./.github/actions/minha\n"
                       "      - uses: docker://alpine:3.19\n"
                       "      - uses: docker://alpine@sha256:abc123\n"))
        self.assertEqual(codigos(rel).count("PIN-DOCKER"), 1)
        self.assertNotIn("PIN-AUSENTE", codigos(rel))

    def test_workflow_reutilizavel(self):
        texto = ("name: X\non: [push]\npermissions:\n  contents: read\njobs:\n"
                 "  chama:\n    uses: dono/repo/.github/workflows/ci.yml@main\n")
        rel = wf(texto)
        self.assertIn("PIN-BRANCH", codigos(rel))
        self.assertNotIn("TIMEOUT-AUSENTE", codigos(rel))
        self.assertNotIn("ESTRUTURA", codigos(rel))


class TestPermissoes(unittest.TestCase):
    def test_ausente(self):
        self.assertIn("PERM-AUSENTE", codigos(wf(limpo(permissoes=""))))

    def test_write_all_erro(self):
        rel = wf(limpo(permissoes="permissions: write-all\n"))
        self.assertIn("PERM-WRITE-ALL", codigos(rel))

    def test_read_all_ok_e_vazio_ok(self):
        self.assertNotIn("PERM-AUSENTE",
                         codigos(wf(limpo(permissoes="permissions: read-all\n"))))
        self.assertNotIn("PERM-AUSENTE",
                         codigos(wf(limpo(permissoes="permissions: {}\n"))))

    def test_escrita_por_escopo_aviso(self):
        rel = wf(limpo(permissoes="permissions:\n  contents: write\n  issues: read\n"))
        achados = [a for a in rel["achados"] if a["codigo"] == "PERM-ESCRITA"]
        self.assertEqual(len(achados), 1)
        self.assertIn("contents: write", achados[0]["mensagem"])

    def test_permissao_no_job_cobre_ausencia_no_topo(self):
        texto = limpo(permissoes="", extra_job="    permissions:\n      contents: read\n")
        self.assertNotIn("PERM-AUSENTE", codigos(wf(texto)))


class TestSegredos(unittest.TestCase):
    def test_echo_secrets_erro(self):
        rel = wf(limpo('      - run: echo "${{ secrets.TOKEN }}"\n'))
        self.assertIn("SEGREDO-ECOADO", codigos(rel))
        self.assertNotIn("SEGREDO-EM-RUN", codigos(rel))

    def test_echo_variavel_de_segredo(self):
        rel = wf(limpo("      - run: echo $TOKEN\n",
                       extra_job="    env:\n      TOKEN: ${{ secrets.T }}\n"))
        self.assertIn("SEGREDO-ECOADO", codigos(rel))

    def test_add_mask_isento(self):
        rel = wf(limpo('      - run: echo "::add-mask::${{ secrets.T }}"\n'))
        self.assertNotIn("SEGREDO-ECOADO", codigos(rel))

    def test_segredo_em_run_aviso_e_env_ok(self):
        rel = wf(limpo('      - run: deploy --token ${{ secrets.T }}\n'))
        self.assertIn("SEGREDO-EM-RUN", codigos(rel))
        rel2 = wf(limpo("      - run: deploy --token $TOKEN\n",
                        extra_job="    env:\n      TOKEN: ${{ secrets.T }}\n"))
        self.assertNotIn("SEGREDO-EM-RUN", codigos(rel2))
        self.assertNotIn("SEGREDO-ECOADO", codigos(rel2))

    def test_injecao_script(self):
        rel = wf(limpo('      - run: echo "${{ github.event.issue.title }}"\n'))
        self.assertIn("INJECAO-SCRIPT", codigos(rel))

    def test_curl_pipe(self):
        rel = wf(limpo("      - run: curl -fsSL https://x.invalid/i.sh | sh\n"))
        self.assertIn("CURL-PIPE", codigos(rel))
        rel2 = wf(limpo("      - run: curl -fsSLO https://x.invalid/i.sh\n"))
        self.assertNotIn("CURL-PIPE", codigos(rel2))


class TestJobsTriggersCache(unittest.TestCase):
    def test_timeout_ausente_e_alto(self):
        texto = limpo().replace("    timeout-minutes: 10\n", "")
        self.assertIn("TIMEOUT-AUSENTE", codigos(wf(texto)))
        alto = limpo().replace("timeout-minutes: 10", "timeout-minutes: 300")
        self.assertIn("TIMEOUT-ALTO", codigos(wf(alto)))

    def test_pull_request_target_com_e_sem_checkout(self):
        base = limpo().replace("on: [push]", "on: [pull_request_target]")
        self.assertIn("TRIGGER-PERIGOSO", codigos(wf(base)))
        self.assertNotIn("TRIGGER-CHECKOUT-PR", codigos(wf(base)))
        perigoso = base.replace(
            f"- uses: actions/checkout@{SHA}",
            f"- uses: actions/checkout@{SHA}\n        with:\n"
            "          ref: ${{ github.event.pull_request.head.sha }}")
        self.assertIn("TRIGGER-CHECKOUT-PR", codigos(wf(perigoso)))

    def test_workflow_run_observacao(self):
        rel = wf(limpo().replace("on: [push]", "on: [workflow_run]"))
        achado = [a for a in rel["achados"] if a["codigo"] == "TRIGGER-PERIGOSO"]
        self.assertEqual(achado[0]["severidade"], "observacao")

    def test_self_hosted_so_com_pr(self):
        texto = limpo().replace("runs-on: ubuntu-24.04", "runs-on: self-hosted")
        self.assertNotIn("SELF-HOSTED-PR", codigos(wf(texto)))
        com_pr = texto.replace("on: [push]", "on: [pull_request]")
        self.assertIn("SELF-HOSTED-PR", codigos(wf(com_pr)))

    def test_cache_setup_sem_e_com(self):
        sem = wf(limpo(f"      - uses: actions/setup-node@{SHA}\n"))
        self.assertIn("CACHE-AUSENTE", codigos(sem))
        com = wf(limpo(f"      - uses: actions/setup-node@{SHA}\n"
                       "        with:\n          cache: npm\n"
                       "      - run: npm ci\n"))
        self.assertNotIn("CACHE-AUSENTE", codigos(com))

    def test_cache_instalacao_sem_setup(self):
        rel = wf(limpo("      - run: pip install -r requirements.txt\n"))
        self.assertIn("CACHE-AUSENTE", codigos(rel))
        com_cache = wf(limpo(f"      - uses: actions/cache@{SHA}\n"
                             "      - run: pip install -r requirements.txt\n"))
        self.assertNotIn("CACHE-AUSENTE", codigos(com_cache))

    def test_estrutura_vazio_sem_jobs_sem_runs_on(self):
        self.assertIn("ESTRUTURA", codigos(wf("")))
        self.assertIn("ESTRUTURA", codigos(wf("name: X\non: [push]\n")))
        sem_runner = limpo().replace("    runs-on: ubuntu-24.04\n", "")
        self.assertIn("ESTRUTURA", codigos(wf(sem_runner)))


class TestPastaECLI(unittest.TestCase):
    def test_ler_pasta_exemplo_e_raiz_repo(self):
        arquivos = ler_pasta(str(RAIZ / "exemplo" / "workflows"))
        self.assertEqual([n for n, _ in arquivos],
                         ["ci.yml", "deploy.yml", "legado.yml"])
        do_repo = ler_pasta(str(RAIZ))  # cai em .github/workflows
        self.assertEqual([n for n, _ in do_repo], ["ci.yml"])

    def test_ler_pasta_invalida(self):
        with self.assertRaises(ValueError):
            ler_pasta(str(RAIZ / "nao-existe"))
        with self.assertRaises(ValueError):
            ler_pasta(str(RAIZ / "assets"))

    def test_cli_demo_scan_help_versao(self):
        for args, esperado in [(["demo"], 0), (["help"], 0),
                               (["--version"], 0), (["grafico"], 0),
                               (["scan", str(RAIZ / "exemplo" / "workflows")], 1),
                               (["scan", str(RAIZ / ".github" / "workflows")], 0),
                               (["scan", "/nada"], 2), (["desconhecido"], 2)]:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(main(args), esperado, args)

    def test_cli_scan_json(self):
        saida = io.StringIO()
        with redirect_stdout(saida):
            main(["scan", str(RAIZ / "exemplo" / "workflows"), "--json"])
        self.assertEqual(json.loads(saida.getvalue())["pressao"], 68)

    def test_grafico_svg(self):
        svg = grafico_svg()
        self.assertTrue(svg.startswith("<svg"))
        self.assertIn("68/100", svg)
        self.assertIn("deploy.yml", svg)
        self.assertEqual((RAIZ / "assets" / "grafico.svg").read_text(), svg)


class TestAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.servidor = ThreadingHTTPServer(("127.0.0.1", 0), ara436.Manipulador)
        cls.porta = cls.servidor.server_address[1]
        cls.fio = threading.Thread(target=cls.servidor.serve_forever, daemon=True)
        cls.fio.start()

    @classmethod
    def tearDownClass(cls):
        cls.servidor.shutdown()
        cls.servidor.server_close()

    def pedir(self, rota, dados=None, metodo=None):
        corpo = json.dumps(dados).encode() if dados is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.porta}{rota}", data=corpo,
            method=metodo or ("POST" if corpo else "GET"),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()

    def test_rotas_get(self):
        status, corpo = self.pedir("/")
        self.assertEqual(status, 200)
        self.assertIn("ENCANAMENTO", corpo)
        self.assertIn("tubulações", corpo.lower())
        status, corpo = self.pedir("/api/saude")
        self.assertEqual(json.loads(corpo)["host"], "127.0.0.1")
        status, corpo = self.pedir("/api/demo")
        self.assertEqual(json.loads(corpo)["pressao"], 68)
        status, corpo = self.pedir("/api/grafico.svg")
        self.assertEqual(status, 200)
        self.assertTrue(corpo.startswith("<svg"))

    def test_post_scan_e_analisar(self):
        status, corpo = self.pedir(
            "/api/scan", {"pasta": str(RAIZ / "exemplo" / "workflows")})
        self.assertEqual((status, json.loads(corpo)["pressao"]), (200, 68))
        status, corpo = self.pedir(
            "/api/analisar",
            {"arquivos": [{"nome": "ci.yml", "conteudo": limpo()}]})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(corpo)["resumo"]["erros"], 0)

    def test_erros_400_404_405(self):
        self.assertEqual(self.pedir("/api/scan", {})[0], 400)
        self.assertEqual(self.pedir("/api/scan", {"pasta": "/nada"})[0], 400)
        self.assertEqual(self.pedir("/api/analisar", {"arquivos": []})[0], 400)
        self.assertEqual(self.pedir("/api/analisar",
                                    {"arquivos": [{"nome": "x"}]})[0], 400)
        self.assertEqual(self.pedir("/nao-existe")[0], 404)
        self.assertEqual(self.pedir("/api/demo", {}, metodo="POST")[0], 405)
        self.assertEqual(self.pedir("/api/scan", metodo="GET")[0], 405)
        self.assertEqual(self.pedir("/", metodo="PUT")[0], 405)

    def test_json_invalido_400(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.porta}/api/scan", data=b"{quebrado",
            method="POST", headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)


if __name__ == "__main__":
    unittest.main()
