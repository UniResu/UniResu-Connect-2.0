"""Cliente HTTP do SIGAA (retry/backoff/throttle) e coleta com falha parcial — sem rede."""

import pytest
import requests

from conftest import ler_fixture
from services.sigaa import scraper
from services.sigaa.config import SigaaConfig
from services.sigaa.scraper import SigaaClient, SigaaErro


class Resposta:
    def __init__(self, texto="", status=200):
        self.text = texto
        self.status_code = status
        self.encoding = "ISO-8859-1"

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class SessaoFalsa:
    """Devolve respostas (ou levanta exceções) na ordem configurada."""

    def __init__(self, respostas):
        self.respostas = list(respostas)
        self.headers = {}
        self.chamadas = []

    def request(self, method, url, timeout=None, **kwargs):
        self.chamadas.append((method, url, timeout))
        r = self.respostas.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class Relogio:
    def __init__(self):
        self.agora = 0.0
        self.pausas = []

    def sleep(self, s):
        self.pausas.append(s)
        self.agora += s

    def clock(self):
        return self.agora


def _cliente(respostas, **cfg):
    relogio = Relogio()
    cfg = SigaaConfig(**{"pausa_segundos": 1.5, "max_tentativas": 3, "backoff_base_segundos": 2.0, **cfg})
    sessao = SessaoFalsa(respostas)
    return SigaaClient(cfg, session=sessao, sleep=relogio.sleep, clock=relogio.clock), sessao, relogio


class TestSigaaClient:
    def test_retry_com_backoff_exponencial_ate_sucesso(self):
        cliente, sessao, relogio = _cliente([
            requests.ConnectionError("caiu"),
            Resposta(status=503),
            Resposta("ok"),
        ])
        assert cliente.get("https://sigaa/x") == "ok"
        assert len(sessao.chamadas) == 3
        # backoff 2s e 4s; o throttle não soma porque o backoff já cobre a pausa
        assert relogio.pausas == [2.0, 4.0]

    def test_esgota_tentativas_e_levanta_sigaa_erro(self):
        cliente, sessao, _ = _cliente([requests.Timeout("t")] * 3)
        with pytest.raises(SigaaErro):
            cliente.get("https://sigaa/x")
        assert len(sessao.chamadas) == 3

    def test_usa_timeout_configurado(self):
        cliente, sessao, _ = _cliente([Resposta("ok")], timeout_segundos=42)
        cliente.get("https://sigaa/x")
        assert sessao.chamadas[0][2] == 42

    def test_pausa_minima_entre_requisicoes(self):
        cliente, _, relogio = _cliente([Resposta("a"), Resposta("b"), Resposta("c")])
        cliente.get("https://sigaa/1")
        relogio.agora += 0.4  # processamento entre chamadas
        cliente.get("https://sigaa/2")
        cliente.get("https://sigaa/3")
        assert relogio.pausas == [pytest.approx(1.1), pytest.approx(1.5)]

    def test_config_nunca_permite_pausa_menor_que_1s(self, monkeypatch):
        monkeypatch.setenv("SIGAA_PAUSA_SEGUNDOS", "0.2")
        assert SigaaConfig.from_env().pausa_segundos == 1.0


class ClienteRoteado:
    """Cliente falso que responde por URL, sem throttle (para testar a coleta)."""

    def __init__(self, cfg, rotas):
        self.cfg = cfg
        self.rotas = rotas
        self.total_requisicoes = 0

    def _resp(self, url):
        self.total_requisicoes += 1
        r = self.rotas[url]
        if isinstance(r, Exception):
            raise r
        return r

    def get(self, url):
        return self._resp(url)

    def post(self, url, data):
        return self._resp(url + "#post")


def _link(id_):
    return f"https://sigaa.unir.br/sigaa/link/public/extensao/visualizacaoAcaoExtensao/{id_}"


class TestColetaExtensao:
    def _rotas(self, falha_em=None):
        listagem = ler_fixture("sigaa_extensao_listagem.html")
        detalhe = ler_fixture("sigaa_extensao_detalhe.html")
        rotas = {
            scraper.URLS["extensao"]: listagem,
            scraper.URLS["extensao"] + "#post": listagem,
        }
        for id_ in ("4527", "4534", "4712", "4019"):  # PROJETO x3 + PROGRAMA
            rotas[_link(id_)] = detalhe
        if falha_em:
            rotas[_link(falha_em)] = SigaaErro("Falha após 3 tentativas: timeout")
        return rotas

    def test_filtra_tipos_configurados(self):
        cfg = SigaaConfig(extensao_tipos=["PROJETO", "PROGRAMA"])
        res = scraper.coletar_extensao(ClienteRoteado(cfg, self._rotas()), "2026")
        assert len(res.itens) == 4
        assert {i["categoria"] for i in res.itens} == {"PROJETO", "PROGRAMA"}
        assert res.erros == []
        assert all(i["email"] == "coordenador@unir.br" and i["detalhe_ok"] for i in res.itens)

    def test_falha_em_um_detalhe_nao_aborta_e_mantem_item_da_listagem(self):
        cfg = SigaaConfig(extensao_tipos=["PROJETO", "PROGRAMA"])
        res = scraper.coletar_extensao(ClienteRoteado(cfg, self._rotas(falha_em="4534")), "2026")

        assert len(res.itens) == 4
        falho = next(i for i in res.itens if i["sigaa_id"] == "4534")
        assert falho["detalhe_ok"] is False
        assert falho["email"] is None and falho["coordenador"] is None
        assert falho["titulo"] == "MEDPOP - Informação instantânea sobre saúde"
        assert falho["unidade"] == "DNS"  # sigla da listagem
        assert res.erros == [{
            "modulo": "extensao", "sigaa_id": "4534",
            "titulo": "MEDPOP - Informação instantânea sobre saúde",
            "erro": "Falha após 3 tentativas: timeout",
        }]


    def test_modo_incremental_pula_detalhes_lidos_e_respeita_a_cota(self):
        cfg = SigaaConfig(extensao_tipos=["PROJETO", "PROGRAMA"], max_detalhes=2)
        cliente = ClienteRoteado(cfg, self._rotas())
        res = scraper.coletar_extensao(cliente, "2026", pular_detalhe={"4527"})

        abertos = {i["sigaa_id"] for i in res.itens if i["detalhe_ok"]}
        so_listagem = {i["sigaa_id"] for i in res.itens if i.get("so_listagem")}
        assert len(res.itens) == 4
        assert "4527" in so_listagem and "4527" not in abertos
        assert len(abertos) == 2 and len(so_listagem) == 2
        assert cliente.total_requisicoes == 2 + 2  # formulário e busca, mais os dois detalhes da cota


    def test_falhas_seguidas_param_de_abrir_detalhes(self, monkeypatch):
        monkeypatch.setattr(scraper, "MAX_FALHAS_SEGUIDAS", 2)
        rotas = self._rotas()
        for id_ in ("4527", "4534", "4712", "4019"):
            rotas[_link(id_)] = SigaaErro("Falha após 3 tentativas: timeout")
        cliente = ClienteRoteado(SigaaConfig(extensao_tipos=["PROJETO", "PROGRAMA"]), rotas)
        res = scraper.coletar_extensao(cliente, "2026")

        assert len(res.erros) == 2
        assert sum(1 for i in res.itens if i.get("so_listagem")) == 2


class TestColetaPesquisa:
    def test_coleta_listagem_e_detalhes(self):
        listagem = ler_fixture("sigaa_pesquisa_listagem.html")
        detalhe = ler_fixture("sigaa_pesquisa_detalhe.html")
        respostas = iter([listagem, detalhe, detalhe, detalhe])

        class Cliente(ClienteRoteado):
            def get(self, url):
                return listagem

            def post(self, url, data):
                return next(respostas)

        res = scraper.coletar_pesquisa(Cliente(SigaaConfig(financiadores=False), {}), "2026")
        assert len(res.itens) == 3
        assert all(i["email"] == "coordenador@unir.br" for i in res.itens)
        assert res.itens[0]["codigo"] == "PVC2148-2026"
        assert res.erros == []


    def test_portal_sem_campo_ano_busca_uma_vez_e_separa_pelo_ano(self):
        # UnB: com o Ano marcado a busca volta para a página inicial.
        listagem = ler_fixture("sigaa_pesquisa_listagem.html")
        detalhe = ler_fixture("sigaa_pesquisa_detalhe.html")
        buscas = []

        class Cliente(ClienteRoteado):
            def get(self, url):
                return listagem

            def post(self, url, data):
                if "formConsulta:buscar" in data:
                    buscas.append(dict(data))
                    return listagem
                return detalhe

        cliente = Cliente(SigaaConfig(financiadores=False, pesquisa_sem_ano=True), {})
        res = scraper.coletar_pesquisa(cliente, "2026")
        antigos = scraper.coletar_pesquisa(cliente, "2025")

        assert len(res.itens) == 3 and antigos.itens == []
        assert len(buscas) == 1 and "2026" not in buscas[0].values()


class ClienteSessaoInvalidada:
    """Portal que invalida a sessão depois de mostrar um detalhe (UFPA): o
    postback seguinte e até uma busca nova na mesma sessão voltam para a
    página inicial, até o cliente começar uma sessão nova."""

    HOME = "<html><body>Entrar no sistema Acadêmico Biblioteca</body></html>"

    def __init__(self):
        self.cfg = SigaaConfig(modulos=["pesquisa"])
        self.listagem = ler_fixture("sigaa_pesquisa_listagem.html")
        self.detalhe = ler_fixture("sigaa_pesquisa_detalhe.html")
        self.detalhes_na_sessao = 0
        self.buscas_por_titulo = []
        self.total_requisicoes = 0
        sessao = self

        class Cookies:
            def clear(self):
                sessao.detalhes_na_sessao = 0

        class Sessao:
            cookies = Cookies()

        self.session = Sessao()

    def get(self, url):
        self.total_requisicoes += 1
        return self.listagem

    def post(self, url, data):
        self.total_requisicoes += 1
        if self.detalhes_na_sessao:
            return self.HOME
        if "id" in data:
            self.detalhes_na_sessao += 1
            return self.detalhe
        if data.get("formConsulta:checkTitulo"):
            self.buscas_por_titulo.append(data["formConsulta:titulo"])
        return self.listagem


def test_sessao_invalidada_apos_detalhe_abre_os_seguintes_em_sessao_nova():
    cliente = ClienteSessaoInvalidada()
    res = scraper.coletar_pesquisa(cliente, "2026")

    assert res.erros == []
    assert len(res.itens) == 3 and all(i["detalhe_ok"] for i in res.itens)
    # O primeiro abre pela listagem; o segundo falha nela e abre na sessão
    # nova; o terceiro já vai direto pela sessão nova.
    assert cliente.buscas_por_titulo == [res.itens[1]["titulo"], res.itens[2]["titulo"]]
    assert cliente.sessao_nova_por_detalhe is True


# ── Portais que limitam resultados e vocabulários de situação diferentes ───

FORM_PESQUISA_LIMITADO = """
<html><body><form id="formConsulta" action="/sigaa/public/pesquisa/consulta_projetos.jsf">
<input type="hidden" name="javax.faces.ViewState" value="vs1"/>
<table class="formulario">
<tr><td><input type="checkbox" name="formConsulta:chkSituacao"/></td><td>Situação do Projeto:</td>
<td><select name="formConsulta:situacaoProjeto"><option value="0">-- SELECIONE --</option>
<option value="2">Em Andamento</option><option value="5">Finalizado</option></select></td></tr>
<tr><td><input type="checkbox" name="formConsulta:chkAno"/></td><td>Ano:</td>
<td><input type="text" name="formConsulta:ano" value=""/></td></tr>
<tr><td><input type="checkbox" name="formConsulta:chkCentro"/></td><td>Centro:</td>
<td><select name="formConsulta:centro"><option value="0">-- SELECIONE UM CENTRO --</option>
<option value="15">CENTRO DE CIÊNCIAS DA SAÚDE</option><option value="17">CENTRO DE BIOCIÊNCIAS</option></select></td></tr>
</table>
<input type="submit" name="formConsulta:buscar" value="Buscar"/>
</form></body></html>
"""

EXCESSIVO = "<html><body>A consulta retornou 599 resultados. Por favor, restrinja mais a busca.</body></html>"


class ClientePortalLimitado:
    """Recusa a busca geral e só responde quando a busca vem restrita por centro."""

    def __init__(self, listagem_html):
        self.cfg = SigaaConfig(pesquisa_situacao="EM EXECUÇÃO", modulos=["pesquisa"])
        self.listagem_html = listagem_html
        self.posts = []
        self.total_requisicoes = 0

    def get(self, url, **kw):
        self.total_requisicoes += 1
        return FORM_PESQUISA_LIMITADO

    def post(self, url, data):
        self.total_requisicoes += 1
        self.posts.append(dict(data))
        if data.get("formConsulta:centro") in ("15", "17"):
            return self.listagem_html
        return EXCESSIVO


def test_busca_dividida_por_centro_e_situacao_equivalente():
    listagem = ler_fixture("sigaa_pesquisa_listagem.html")
    cliente = ClientePortalLimitado(listagem)
    paginas = scraper.buscar_paginas(cliente, "pesquisa", "2026")
    assert len(paginas) == 2 and [p.extra for p in paginas] == [("centro", "15"), ("centro", "17")]
    # "EM EXECUÇÃO" não existe no form, mas "Em Andamento" sim: o filtro é aplicado
    assert all(p.situacao_filtrada for p in paginas)
    assert cliente.posts[0]["formConsulta:situacaoProjeto"] == "2" and cliente.posts[0]["formConsulta:ano"] == "2026"
    assert cliente.posts[1]["formConsulta:centro"] == "15" and cliente.posts[1]["formConsulta:chkCentro"] == "on"


def test_helpers_de_opcoes_e_situacao():
    from bs4 import BeautifulSoup

    from services.sigaa import parser
    form = parser.achar_form(BeautifulSoup(FORM_PESQUISA_LIMITADO, "html.parser"))
    assert parser.opcoes_select(form, "centro") == [("15", "CENTRO DE CIÊNCIAS DA SAÚDE"), ("17", "CENTRO DE BIOCIÊNCIAS")]
    assert parser.opcoes_select(form, "unidade") == []
    assert parser.opcoes_de_situacao(form) == ["Em Andamento", "Finalizado"]
    assert parser.opcao_disponivel(form, ["EM EXECUÇÃO", "EM ANDAMENTO"]) == "EM ANDAMENTO"
    assert parser.resultados_excessivos(EXCESSIVO) and not parser.resultados_excessivos("<p>ok</p>")
    assert parser.situacao_vigente("EM EXECUÇÃO") and parser.situacao_vigente("Em Andamento")
    assert not parser.situacao_vigente("FINALIZADO") and not parser.situacao_vigente(None)


def test_situacao_equivalente_vira_em_execucao_e_extensao_sem_periodo_conta_como_vigente():
    from datetime import date

    item = {"sigaa_id": "1", "titulo": "P", "situacao": "EM ANDAMENTO", "ano": str(date.today().year)}
    assert scraper._registro("pesquisa", item, None)["situacao"] == "EM EXECUÇÃO"
    assert scraper._registro("pesquisa", {**item, "situacao": "FINALIZADO"}, None)["situacao"] == "FINALIZADO"


def test_erro_4xx_nao_e_repetido():
    from services.http_client import ClienteHttp, ErroDefinitivo

    class Resp:
        status_code = 404
        headers = {}
        content = b""
        text = ""

        def raise_for_status(self):
            raise AssertionError("não deveria chegar aqui")

    class Sessao:
        chamadas = 0
        headers = {}

        def request(self, *a, **kw):
            self.chamadas += 1
            return Resp()

    cfg = SigaaConfig(max_tentativas=3, pausa_segundos=1.0)
    sessao = Sessao()
    cliente = ClienteHttp(cfg, session=sessao, sleep=lambda s: None)
    with pytest.raises(ErroDefinitivo):
        cliente.get("https://x/y")
    assert sessao.chamadas == 1


# ── Financiadores da pesquisa (filtro "Projetos financiados") ──────────────

class ClienteAgencias:
    """Consulta de pesquisa da UNIR em que só o CNPq (valor 3 no select da
    fixture) financia os projetos da listagem."""

    VAZIA = "<html><body>Nenhum projeto encontrado com os critérios informados.</body></html>"

    def __init__(self, falhar=False, ignora_filtro=False):
        self.cfg = SigaaConfig(modulos=["pesquisa"])
        self.listagem = ler_fixture("sigaa_pesquisa_listagem.html")
        self.falhar = falhar
        self.ignora_filtro = ignora_filtro
        self.agencias = []
        self.total_requisicoes = 0

    def get(self, url):
        return self.listagem

    def post(self, url, data):
        if self.falhar:
            raise SigaaErro("portal fora do ar")
        agencia = data.get("formConsulta:agencia") if data.get("formConsulta:checkAgencia") else None
        self.agencias.append(agencia)
        return self.listagem if agencia == "3" or self.ignora_filtro else self.VAZIA


def test_financiadores_da_pesquisa_busca_so_as_agencias_reconhecidas():
    cliente = ClienteAgencias()
    mapa = scraper.financiadores_da_pesquisa(cliente, "2026")

    # Das 11 agências da fixture, só CAPES (4) e CNPQ (3) entram nas categorias.
    assert sorted(cliente.agencias) == ["3", "4"]
    assert mapa == {"8120935": ["cnpq"], "8167592": ["cnpq"], "6451015": ["cnpq"]}


def test_marcar_financiadores_grava_lista_vazia_para_quem_nao_aparece():
    registros = [{"sigaa_id": "8120935", "codigo": "PVC2148-2026"}, {"sigaa_id": "999", "codigo": "X-2026"}]
    scraper.marcar_financiadores(ClienteAgencias(), "2026", registros)
    assert registros[0]["financiadores"] == ["cnpq"]
    assert registros[1]["financiadores"] == []


def test_marcar_financiadores_sem_resposta_nao_mexe_nos_registros():
    registros = [{"sigaa_id": "8120935"}]
    scraper.marcar_financiadores(ClienteAgencias(falhar=True), "2026", registros)
    assert "financiadores" not in registros[0]


def test_registro_de_extensao_leva_bolsas_e_fonte():
    item = {"sigaa_id": "1", "titulo": "Ação", "ano": "2026"}
    detalhe = {"coordenador": "C", "bolsas_concedidas": 2, "fonte_financiamento": "FINANCIAMENTO INTERNO",
               "periodo_inicio": None, "periodo_fim": None}
    reg = scraper._registro("extensao", item, detalhe)
    assert reg["bolsas_alunos"] == 2
    assert reg["fonte_financiamento"] == "FINANCIAMENTO INTERNO"
    assert reg["financiadores"] == ["instituicao"]
    # Sem detalhe, nada de financiamento: o banco mantém o que já sabia.
    assert "bolsas_alunos" not in scraper._registro("extensao", item, None)


def test_portal_que_ignora_o_filtro_de_agencia_deixa_todos_sem_financiador():
    # IFC: cada busca por agência devolvia a listagem inteira, e todo projeto
    # saía com CAPES, CNPq e FAP ao mesmo tempo.
    registros = [{"sigaa_id": "8120935"}, {"sigaa_id": "8167592"}, {"sigaa_id": "6451015"}]
    cliente = ClienteAgencias(ignora_filtro=True)
    scraper.marcar_financiadores(cliente, "2026", registros)

    assert [r["financiadores"] for r in registros] == [[], [], []]
    # Parou na segunda agência, quando a lista se repetiu.
    assert len(cliente.agencias) == 2


def test_filtro_de_agencia_ignorado_pela_cobertura():
    coletados = {str(i) for i in range(20)}
    assert scraper.filtro_de_agencia_ignorado(coletados - {"0"}, coletados, {})
    assert scraper.filtro_de_agencia_ignorado({"1", "2", "3"}, coletados, {}) is None
    # Com poucos projetos coletados, uma agência pode mesmo financiar todos.
    assert scraper.filtro_de_agencia_ignorado({"1", "2"}, {"1", "2"}, {}) is None


def test_select_sem_checkbox_na_linha_liga_o_checkbox_pelo_nome():
    from bs4 import BeautifulSoup
    from services.sigaa import parser

    html = """<form id="formConsulta"><table>
      <tr><td><input type="checkbox" name="formConsulta:checkAgencia"/></td><td>Agência Financiadora</td></tr>
      <tr><td><select name="formConsulta:agencia"><option value="3">CNPQ</option></select></td></tr>
    </table><input type="hidden" name="javax.faces.ViewState" value="x"/></form>"""
    form = parser.achar_form(BeautifulSoup(html, "html.parser"))
    dados = {}
    assert parser.aplicar_select_por_nome(form, dados, "agencia", "3")
    assert dados == {"formConsulta:agencia": "3", "formConsulta:checkAgencia": "on"}
