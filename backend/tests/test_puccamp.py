"""Coleta da extensão da PUC-Campinas (página pública de projetos)."""

from datetime import date

from jobs import sync_puccamp
from services.fontes import PUCCAMP
from services.puccamp.coleta import PucCampConfig, parse_detalhe, parse_lista, registro_extensao

BASE = "https://www.puc-campinas.edu.br/programas-extensao/"


def card(pie, situacao, faculdade, titulo, resumo, responsavel, slug):
    return f"""
<article class="pie-card" data-area_pie="pie-0{pie[-1]}">
  <div class="pie-card__midia"><span class="pie-card__pie">{pie}</span>
    <span class="pie-card__situacao">{situacao}</span></div>
  <div class="pie-card__corpo">
    <ul class="pie-card__tags"><li>{faculdade}</li></ul>
    <h4 class="pie-card__titulo"><a href="{BASE}{slug}/">{titulo}</a></h4>
    <p class="pie-card__resumo">{resumo}</p>
    <div class="pie-card__rodape">
      <p class="pie-card__responsavel"><span>Responsável</span> {responsavel}</p>
      <a class="pie-card__link" href="{BASE}{slug}/">Ver projeto →</a>
    </div>
  </div>
</article>"""


# Recorte fiel à página "Programas institucionais de Extensão (PIE)".
HTML = "<html><body><main>" + "".join([
    card("PIE 01", "Em andamento", "Cinema e Audiovisual",
         "Cartas do Vida Nova: filmes-cartas e produção partilhada do conhecimento",
         "Estimular práticas de criação audiovisual.", "Caio de Salvi Lazaneo", "cartas"),
    card("PIE 02", "Em andamento", "Direito",
         "Cidadania sem fronteiras: letramento jurídico e acolhimento de migrantes e refugiados",
         "Prestar assistência jurídica.", "Carolina Piccolotto Galib", "cidadania"),
    card("PIE 02", "Em andamento", "Ciências Econômicas", "Coleta e divulgação dos preços da cesta básica",
         "Acompanhar preços.", "Pedro de Miranda Costa", "cesta"),
]) + "</main></body></html>"

DETALHE = """
<html><body><h1>Cartas do Vida Nova</h1>
<div class="pie-prog__layout"><div class="pie-prog__conteudo">
  <p>Estimular práticas de criação audiovisual com estudantes da educação básica.</p>
  <p><strong>Público:</strong> Escola E. Profa. Maria Helena, Campinas</p>
  <p><strong>Faculdade:</strong> Cinema e Audiovisual<br/><strong>Vigência:</strong> 01/08/2026 a 31/01/2029</p>
</div>
<aside class="pie-prog__info"><dl>
  <dt>Área (PIE)</dt><dd>PIE 01</dd><dt>Escola</dt><dd>Escola de Linguagem e Comunicação</dd>
  <dt>Situação</dt><dd>Em andamento</dd><dt>Responsável</dt><dd>Caio de Salvi Lazaneo</dd>
</dl></aside></div></body></html>
"""


def test_parse_lista_le_os_cartoes():
    projetos = parse_lista(HTML)
    assert [p["docente"] for p in projetos] == [
        "Caio de Salvi Lazaneo", "Carolina Piccolotto Galib", "Pedro de Miranda Costa"]
    primeiro = projetos[0]
    assert primeiro["programa"] == "PIE 01" and primeiro["faculdade"] == "Cinema e Audiovisual"
    assert primeiro["link"] == BASE + "cartas/"
    assert primeiro["situacao"] == "Em andamento"


def test_parse_detalhe_le_vigencia_publico_e_escola():
    d = parse_detalhe(DETALHE)
    assert d["resumo"].startswith("Estimular práticas") and "Público" not in d["resumo"]
    assert d["publico"] == "Escola E. Profa. Maria Helena, Campinas"
    assert d["faculdade"] == "Cinema e Audiovisual"
    assert d["escola"] == "Escola de Linguagem e Comunicação"
    assert (d["inicio"], d["fim"]) == ("2026-08-01", "2029-01-31")


def test_registro_situacao_pela_vigencia_e_campos():
    proj = {**parse_lista(HTML)[0], **parse_detalhe(DETALHE)}
    reg = registro_extensao(proj, hoje=date(2026, 10, 8))
    assert reg["situacao"] == "EM EXECUÇÃO"
    assert reg["unidade"] == "Faculdade de Cinema e Audiovisual"
    assert reg["descricao"].endswith("Público: Escola E. Profa. Maria Helena, Campinas")
    assert reg["extras"] == {"area_tematica": "PIE 01", "escola": "Escola de Linguagem e Comunicação"}
    assert reg["puccamp_id"] == "cartas-do-vida-nova-filmes-cartas-e-producao-partilhada-do-conhecimento"
    assert reg["link_detalhe"] == BASE + "cartas/"
    assert reg["email"] is None and reg["ano"] == "2026"
    assert registro_extensao(proj, hoje=date(2026, 7, 1))["situacao"] == "NÃO INICIADO"
    assert registro_extensao(proj, hoje=date(2029, 2, 1))["situacao"] == "FINALIZADO"
    assert registro_extensao({**proj, "situacao": "Concluído"}, hoje=date(2026, 10, 8))["situacao"] == "FINALIZADO"


class _Cliente:
    total_requisicoes = 0

    def __init__(self, html):
        self.html = html
        self.cfg = PucCampConfig()

    def get(self, url, **_):
        self.total_requisicoes += 1
        return self.html if url == self.cfg.url_extensao else DETALHE


async def test_sync_grava_com_origem_propria_e_desativa_ausentes(db):
    run = await sync_puccamp.executar_sync(db, PucCampConfig(), client=_Cliente(HTML))
    assert run["status"] == "sucesso" and run["modulos"]["extensao"]["novos"] == 3
    docs = await db.projetos.find({"origem": "puccamp"}).to_list(10)
    assert {d["instituicao"] for d in docs} == {PUCCAMP.instituicao}
    assert all(d["campus"] == "Campinas" and d["chave_puccamp"] for d in docs)

    # Um projeto some da página: é desativado; os demais seguem ativos.
    menor = HTML.replace('class="pie-card__responsavel"><span>Responsável</span> Pedro', 'class="x">Pedro')
    run = await sync_puccamp.executar_sync(db, PucCampConfig(), client=_Cliente(menor))
    assert run["modulos"]["extensao"]["desativados"] == 1
    assert await db.projetos.count_documents({"origem": "puccamp", "ativo": True}) == 2

    # Página sem cartões: falha e nada é desativado.
    run = await sync_puccamp.executar_sync(db, PucCampConfig(), client=_Cliente("<html></html>"))
    assert run["status"] == "falha"
    assert await db.projetos.count_documents({"origem": "puccamp", "ativo": True}) == 2


async def test_busca_publica_mostra_puc_campinas_no_filtro(api, db):
    await sync_puccamp.executar_sync(db, PucCampConfig(), client=_Cliente(HTML))
    r = await api.get("/api/projetos/buscar", params={"instituicao": "PUC-Campinas"})
    assert r.status_code == 200 and len(r.json()) == 3
    assert all(p["link_detalhe"] for p in r.json())
    filtros = (await api.get("/api/projetos/filtros")).json()
    assert "PUC-Campinas" in {i["sigla"] for i in filtros["instituicoes"]}
