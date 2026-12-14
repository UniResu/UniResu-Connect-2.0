"""
Coleta de projetos das consultas públicas do SIGAA (UNIR e as demais
instituições de `services.sigaa.instituicoes`; muda só o endereço base).

Fluxo JSF (baseado no script de referência scraper_sigaa_unir.py):
  1. GET na página de consulta → captura o form e o javax.faces.ViewState;
  2. POST com todos os campos + filtros + name=value do botão "Buscar";
  3. parse da tabela de resultados;
  4. para cada item, busca a página de detalhe (coordenador, e-mail, período).

Boas maneiras com o servidor da UNIR: pausa mínima entre QUALQUER
requisição (SIGAA_PAUSA_SEGUNDOS, nunca < 1s), timeout, e retry com backoff
exponencial. Falha no detalhe de um item não aborta a coleta: o item é
mantido com os dados da listagem e o erro é registrado.
"""

import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Collection, Optional

from bs4 import BeautifulSoup

from services.financiamento import classificar_financiador
from services.http_client import ClienteHttp, ErroColeta
from services.sigaa import parser
from services.sigaa.config import SigaaConfig
from services.sigaa.instituicoes import INSTITUICOES_SIGAA

logger = logging.getLogger(__name__)

CAMINHOS_CONSULTA = {
    "pesquisa": "/sigaa/public/pesquisa/consulta_projetos.jsf?aba=p-pesquisa",
    "extensao": "/sigaa/public/extensao/consulta_extensao.jsf?acao=2&aba=p-extensao",
}


def urls_consulta(base_url: str) -> dict[str, str]:
    """Páginas públicas de consulta de um SIGAA, por módulo."""
    base = base_url.rstrip("/")
    return {modulo: base + caminho for modulo, caminho in CAMINHOS_CONSULTA.items()}


# Endereços da UNIR (padrão histórico; os demais vêm de SigaaClient.urls).
URLS = urls_consulta(parser.BASE_URL)


def _base_url(client) -> str:
    """Endereço base do SIGAA do cliente (clientes de teste podem não ter cfg)."""
    cfg = getattr(client, "cfg", None)
    return (getattr(cfg, "base_url", None) or parser.BASE_URL).rstrip("/")


def _urls(client) -> dict[str, str]:
    return urls_consulta(_base_url(client))


def _nome(client) -> str:
    cfg = getattr(client, "cfg", None)
    return getattr(client, "nome", None) or f"SIGAA/{getattr(cfg, 'instituicao', 'UNIR')}"


def _limitar(client, itens: list[dict]) -> list[dict]:
    """Aplica o teto SIGAA_MAX_ITENS (0 = sem teto), para testes e dry-run."""
    teto = int(getattr(getattr(client, "cfg", None), "max_itens", 0) or 0)
    if teto and len(itens) > teto:
        logger.info("%s: só os %d primeiros de %d itens serão abertos (SIGAA_MAX_ITENS)",
                    _nome(client), teto, len(itens))
        return itens[:teto]
    return itens


class SigaaErro(ErroColeta):
    """Falha de rede/HTTP após esgotar as tentativas, ou página inesperada."""


@dataclass
class ResultadoColeta:
    modulo: str
    itens: list[dict] = field(default_factory=list)
    erros: list[dict] = field(default_factory=list)


class SigaaClient(ClienteHttp):
    """Sessão HTTP com throttle, timeout e retry com backoff (ver services/http_client.py)."""

    erro = SigaaErro
    # O SIGAA responde em ISO-8859-1 (declarado no Content-Type).
    encoding_padrao = "iso-8859-1"
    nome = "SIGAA"

    def __init__(self, cfg: SigaaConfig, **kwargs):
        super().__init__(cfg, **kwargs)
        self.nome = f"SIGAA/{getattr(cfg, 'instituicao', 'UNIR')}"

    @property
    def base_url(self) -> str:
        return _base_url(self)

    @property
    def urls(self) -> dict[str, str]:
        return _urls(self)


# ─────────────────────────────────────────────
#  Busca (listagem)
# ─────────────────────────────────────────────

# Variações de "em execução" nos formulários de pesquisa dos SIGAAs.
SITUACOES_EM_EXECUCAO = ("EM EXECUÇÃO", "EM ANDAMENTO", "EM EXECUCAO")

# Select usado para dividir uma busca que o portal recusa por excesso de
# resultados, por módulo, em ordem de tentativa.
DIVISOES = {"pesquisa": ["centro", "unidade"], "extensao": ["TipoAcao", "unidade"]}


def montar_payload_busca(html_form: str, modulo: str, ano: Optional[str], situacao: Optional[str],
                         extra: Optional[tuple[str, str]] = None,
                         fixo: Optional[tuple[str, str]] = None) -> dict:
    """Monta o POST da busca a partir do HTML da página de consulta.

    `extra` = (trecho do name do select, valor) restringe a busca por mais um
    campo (centro, unidade, tipo de ação), usado quando o portal limita o
    número de resultados. `fixo`, no mesmo formato, é um filtro que vale para
    a busca inteira, divisões incluídas (a agência financiadora, por
    exemplo). Se a opção de situação pedida não existe no
    formulário (cada SIGAA tem seu vocabulário), a busca segue sem esse
    filtro e o chamador filtra pela situação da listagem.
    """
    form = parser.achar_form(BeautifulSoup(html_form, "html.parser"))
    dados = parser.payload_base(form)
    if modulo == "pesquisa" and situacao:
        opcao = parser.opcao_disponivel(form, [situacao, *SITUACOES_EM_EXECUCAO])
        if opcao:
            parser.aplicar_filtro_select(form, dados, opcao)
        else:
            logger.warning("Situação '%s' não existe no formulário (opções: %s); buscando sem esse filtro.",
                           situacao, ", ".join(parser.opcoes_de_situacao(form)) or "nenhuma")
    if ano is None:
        # Sem o campo Ano (nem o valor que o portal deixa preenchido).
        for chave in [k for k in dados if k.split(":")[-1].lower() in ("ano", "checkano")]:
            del dados[chave]
    elif not parser.aplicar_filtro_texto(form, dados, ["ANO"], ano):
        raise SigaaErro("Campo Ano não encontrado no formulário.")
    for filtro in (fixo, extra):
        if filtro and not parser.aplicar_select_por_nome(form, dados, filtro[0], filtro[1]):
            raise SigaaErro(f"Select '{filtro[0]}' não encontrado no formulário.")
    parser.aplicar_botao_buscar(form, dados)
    return dados


def situacao_filtrada(html_form: str, situacao: Optional[str]) -> bool:
    """O formulário tem a opção de situação pedida (ou uma equivalente)?"""
    if not situacao:
        return False
    form = parser.achar_form(BeautifulSoup(html_form, "html.parser"))
    return parser.opcao_disponivel(form, [situacao, *SITUACOES_EM_EXECUCAO]) is not None


@dataclass
class PaginaListagem:
    """Uma página de resultados e como ela foi obtida (para refazer o POST)."""
    html: str
    extra: Optional[tuple[str, str]] = None
    situacao_filtrada: bool = True


def _buscar(client: SigaaClient, modulo: str, ano: str, extra: Optional[tuple[str, str]] = None,
            fixo: Optional[tuple[str, str]] = None) -> PaginaListagem:
    url = _urls(client)[modulo]
    situacao = client.cfg.pesquisa_situacao if modulo == "pesquisa" else None
    for tentativa in range(2):
        html_form = client.get(url)
        dados = montar_payload_busca(html_form, modulo, ano, situacao, extra, fixo)
        html = client.post(url, dados)
        # Alguns portais (UnB) respondem a primeira busca da sessão com a
        # página inicial do portal público; a segunda, na mesma sessão, lista.
        if tentativa == 0 and parser.pagina_inicial_publica(html):
            logger.info("%s %s %s: a busca voltou para a página inicial; repetindo na mesma sessão",
                        _nome(client), modulo, ano)
            continue
        break
    return PaginaListagem(html, extra, situacao_filtrada(html_form, situacao))


def _opcoes_divisao(client: SigaaClient, modulo: str, nome_select: str, apenas: Optional[set[str]] = None) -> list[tuple[str, str]]:
    form = parser.achar_form(BeautifulSoup(client.get(_urls(client)[modulo]), "html.parser"))
    opcoes = parser.opcoes_select(form, nome_select)
    if apenas is not None:
        opcoes = [(v, t) for v, t in opcoes if parser.normalizar(t) in apenas]
    return opcoes


def buscar_paginas(client: SigaaClient, modulo: str, ano: str,
                   fixo: Optional[tuple[str, str]] = None) -> list[PaginaListagem]:
    """Todas as páginas de resultado de um módulo/ano. Quando o portal recusa a
    busca por excesso de resultados, divide por centro/unidade (pesquisa) ou
    por tipo de ação e depois unidade (extensão) e junta tudo. `fixo` filtra
    a busca inteira por mais um select (ver `montar_payload_busca`)."""
    primeira = _buscar(client, modulo, ano, fixo=fixo)
    if not parser.resultados_excessivos(primeira.html):
        return [primeira]
    paginas: list[PaginaListagem] = []
    divisoes = DIVISOES[modulo]
    apenas = {parser.normalizar(t) for t in client.cfg.extensao_tipos} if modulo == "extensao" else None
    primeiro_nivel = _opcoes_divisao(client, modulo, divisoes[0], apenas)
    logger.info("%s %s %s: portal limita resultados; dividindo por %s (%d opções)",
                _nome(client), modulo, ano, divisoes[0], len(primeiro_nivel))
    for valor, texto in primeiro_nivel:
        pagina = _buscar(client, modulo, ano, (divisoes[0], valor), fixo)
        if not parser.resultados_excessivos(pagina.html):
            paginas.append(pagina)
            continue
        if len(divisoes) < 2:
            logger.warning("%s %s %s: ainda excessivo em %s=%s; sem outro nível de divisão", _nome(client), modulo, ano, divisoes[0], texto)
            continue
        segundo_nivel = _opcoes_divisao(client, modulo, divisoes[1])
        logger.info("%s %s %s: %s=%s ainda excessivo; dividindo por %s (%d opções)",
                    _nome(client), modulo, ano, divisoes[0], texto, divisoes[1], len(segundo_nivel))
        for valor2, texto2 in segundo_nivel:
            # Dois filtros ao mesmo tempo: o do primeiro nível fica no payload
            # base e o do segundo entra como extra.
            url = _urls(client)[modulo]
            html_form = client.get(url)
            situacao = client.cfg.pesquisa_situacao if modulo == "pesquisa" else None
            dados = montar_payload_busca(html_form, modulo, ano, situacao, (divisoes[0], valor), fixo)
            form = parser.achar_form(BeautifulSoup(html_form, "html.parser"))
            parser.aplicar_select_por_nome(form, dados, divisoes[1], valor2)
            html = client.post(url, dados)
            if parser.resultados_excessivos(html):
                logger.warning("%s %s %s: ainda excessivo em %s=%s / %s=%s", _nome(client), modulo, ano,
                               divisoes[0], texto, divisoes[1], texto2)
                continue
            paginas.append(PaginaListagem(html, (divisoes[1], valor2), situacao_filtrada(html_form, situacao)))
    return paginas


def _busca_do_item(client, modulo: str, ano: str, extra: Optional[tuple[str, str]], item: dict) -> tuple[str, dict]:
    """Sessão nova com uma busca só pelo título do item: devolve a listagem
    (pequena) e o item como aparece nela, com o link do detalhe válido nessa
    sessão. Usada quando o portal invalida a sessão depois de mostrar um
    detalhe (UFPA): a listagem antiga deixa de servir e até uma busca nova na
    mesma sessão volta para a página inicial."""
    sessao = getattr(client, "session", None)
    if sessao is not None:
        sessao.cookies.clear()
    url = _urls(client)[modulo]
    html_form = client.get(url)
    situacao = client.cfg.pesquisa_situacao if modulo == "pesquisa" else None
    if modulo == "pesquisa" and getattr(client.cfg, "pesquisa_sem_ano", False):
        ano = None
    dados = montar_payload_busca(html_form, modulo, ano, situacao, extra)
    form = parser.achar_form(BeautifulSoup(html_form, "html.parser"))
    if not parser.aplicar_filtro_texto(form, dados, ["TITULO"], item.get("titulo") or ""):
        raise SigaaErro("Campo Título não encontrado no formulário.")
    html = client.post(url, dados)
    if modulo == "pesquisa":
        itens = parser.parse_listagem_pesquisa(html)
    else:
        itens = parser.parse_listagem_extensao(html, _base_url(client))
    achado = next((i for i in itens if i.get("sigaa_id") == item.get("sigaa_id")), None)
    if achado is None:
        raise SigaaErro("Item não encontrado na busca pelo título.")
    return html, achado


def _detalhe_por_postback(client: SigaaClient, modulo: str, pagina: PaginaListagem, item: dict, ano: str,
                          parse, diagnosticar: bool = False) -> dict:
    """Detalhe aberto por postback do form da listagem (a página de detalhe
    não tem URL própria). Se a resposta não é o detalhe (ViewState expirado,
    ou sessão que o portal invalida depois de mostrar um detalhe), tenta de
    novo numa sessão nova, com uma busca só por aquele item. Quando é a
    sessão nova que funciona, os itens seguintes já vão direto por ela.
    Com `diagnosticar`, a página que o parser não reconheceu vai para o log,
    para adaptar o parser a essa versão do SIGAA."""
    resposta = ""
    direto = getattr(client, "sessao_nova_por_detalhe", False)
    for tentativa in range(1 if direto else 0, 2):
        try:
            html, alvo = pagina.html, item
            if tentativa == 1:
                html, alvo = _busca_do_item(client, modulo, ano, pagina.extra, item)
            # O form que o link submete: o da listagem ("form" na extensão), não o da busca.
            form = parser.achar_form(BeautifulSoup(html, "html.parser"), alvo.get("detalhe_form") or "formConsulta")
            dados = parser.payload_base(form)
            dados.update(alvo.get("detalhe_params") or {})
            resposta = client.post(_urls(client)[modulo], dados)
            detalhe = parse(resposta)
            if tentativa == 1 and not direto:
                logger.info("%s %s: o portal invalida a sessão depois de cada detalhe; "
                            "os próximos abrem numa sessão nova", _nome(client), modulo)
                client.sessao_nova_por_detalhe = True
            return detalhe
        except (ErroColeta, ValueError):
            if tentativa == 1:
                if diagnosticar and resposta:
                    logger.warning("%s %s: detalhe por postback não reconhecido.\n%s", _nome(client), modulo,
                                   parser.diagnostico_pagina(resposta))
                raise
    raise SigaaErro("detalhe indisponível")


# Falhas seguidas no detalhe a partir das quais o portal é dado como fora do
# ar nesta execução: o resto entra só com a listagem, sem martelar o servidor.
MAX_FALHAS_SEGUIDAS = 5


class _CotaDetalhes:
    """Decide, item a item, se o detalhe é aberto nesta execução. Não abre
    quando o detalhe já foi lido antes (modo incremental, `pular_detalhe`),
    quando a cota da execução (max_detalhes) acabou ou quando o portal falhou
    MAX_FALHAS_SEGUIDAS vezes seguidas. Nesses casos o item entra só com a
    listagem e `so_listagem`, e o upsert confirma a presença sem apagar o que
    um detalhe anterior gravou."""

    def __init__(self, client, modulo: str, ano: str, pular_detalhe: Collection[str]):
        self.client, self.modulo, self.ano, self.pular = client, modulo, ano, pular_detalhe
        self.teto = int(getattr(getattr(client, "cfg", None), "max_detalhes", 0) or 0)
        self.abertos = self.sem_detalhe = self.falhas_seguidas = 0

    def abrir(self, item: dict) -> bool:
        if (item.get("sigaa_id") in self.pular or (self.teto and self.abertos >= self.teto)
                or self.falhas_seguidas >= MAX_FALHAS_SEGUIDAS):
            self.sem_detalhe += 1
            return False
        self.abertos += 1
        return True

    def registrar(self, ok: bool) -> None:
        self.falhas_seguidas = 0 if ok else self.falhas_seguidas + 1
        if self.falhas_seguidas == MAX_FALHAS_SEGUIDAS:
            logger.warning("%s %s %s: %d falhas seguidas no detalhe; o resto entra só com a listagem",
                           _nome(self.client), self.modulo, self.ano, MAX_FALHAS_SEGUIDAS)

    def resumo(self) -> None:
        if self.sem_detalhe:
            logger.info("%s %s %s: %d detalhes abertos, %d só com a listagem (já lidos, fora da cota ou portal falhando)",
                        _nome(self.client), self.modulo, self.ano, self.abertos, self.sem_detalhe)

# ─────────────────────────────────────────────
#  Pesquisa
# ─────────────────────────────────────────────

def _paginas_pesquisa(client: SigaaClient, ano: str,
                      fixo: Optional[tuple[str, str]] = None) -> list[PaginaListagem]:
    """Páginas da busca de pesquisa de um ano. No portal que não aceita o
    campo Ano (cfg.pesquisa_sem_ano), a busca vai sem ele, uma vez por
    execução e filtro, e quem chama separa os itens pelo ano da listagem."""
    if not getattr(client.cfg, "pesquisa_sem_ano", False):
        return buscar_paginas(client, "pesquisa", ano, fixo=fixo)
    cache = client.__dict__.setdefault("_pesquisa_sem_ano", {})
    if fixo not in cache:
        cache[fixo] = buscar_paginas(client, "pesquisa", None, fixo=fixo)
    return cache[fixo]


def coletar_pesquisa(client: SigaaClient, ano: str, pular_detalhe: Collection[str] = frozenset()) -> ResultadoColeta:
    res = ResultadoColeta("pesquisa")
    paginas = _paginas_pesquisa(client, ano)
    sem_ano = getattr(client.cfg, "pesquisa_sem_ano", False)
    itens: list[tuple[dict, PaginaListagem]] = []
    vistos: set = set()
    for pagina in paginas:
        for item in parser.parse_listagem_pesquisa(pagina.html):
            chave = item.get("sigaa_id") or (item.get("codigo"), item.get("titulo"))
            if chave in vistos:
                continue
            vistos.add(chave)
            if not pagina.situacao_filtrada and client.cfg.pesquisa_situacao \
                    and not parser.situacao_vigente(item.get("situacao")):
                continue  # o portal não filtrou por situação: filtramos pela listagem
            if sem_ano and item.get("ano") != ano:
                continue  # busca sem o campo Ano: fica só o ano pedido
            itens.append((item, pagina))
    itens = itens[: client.cfg.max_itens] if getattr(client.cfg, "max_itens", 0) else itens
    logger.info("%s pesquisa %s: %d projetos na listagem (%d página(s))", _nome(client), ano, len(itens), len(paginas))
    if not itens and paginas:
        logger.warning("%s pesquisa %s: nenhum item reconhecido.\n%s", _nome(client), ano,
                       parser.diagnostico_pagina(paginas[0].html))

    diagnosticado = False
    cota = _CotaDetalhes(client, "pesquisa", ano, pular_detalhe)
    for item, pagina in itens:
        if not cota.abrir(item):
            res.itens.append({**_registro("pesquisa", item, None), "so_listagem": True})
            continue
        detalhe = None
        try:
            detalhe = _detalhe_por_postback(client, "pesquisa", pagina, item, ano, parser.parse_detalhe_pesquisa,
                                            diagnosticar=not diagnosticado)
        except (ErroColeta, ValueError) as e:
            diagnosticado = True
            res.erros.append(_erro("pesquisa", item, e))
        cota.registrar(detalhe is not None)
        res.itens.append(_registro("pesquisa", item, detalhe))
    cota.resumo()
    if res.itens and getattr(client.cfg, "financiadores", False):
        marcar_financiadores(client, ano, res.itens)
    return res


def _instituicao(client) -> tuple[Optional[str], Optional[str]]:
    """(sigla, nome) da instituição coletada, para reconhecer recurso próprio."""
    sigla = getattr(getattr(client, "cfg", None), "instituicao", None)
    inst = INSTITUICOES_SIGAA.get((sigla or "").upper())
    return sigla, inst.nome if inst else None


# Sinais de que o portal ignorou o filtro de agência e devolveu a listagem
# inteira (aconteceu no IFC): uma agência que "financia" quase todos os
# projetos coletados, ou duas agências com exatamente a mesma lista.
COBERTURA_FILTRO_IGNORADO = 0.9
MIN_PROJETOS_COBERTURA = 10
MIN_PROJETOS_LISTA_REPETIDA = 3


def filtro_de_agencia_ignorado(chaves: set, coletados: set, listas_vistas: dict) -> Optional[str]:
    """Motivo para desconfiar do resultado de uma busca por agência, ou None."""
    comuns = len(chaves & coletados)
    if len(coletados) >= MIN_PROJETOS_COBERTURA and comuns >= COBERTURA_FILTRO_IGNORADO * len(coletados):
        return f"uma só agência devolveu {comuns} dos {len(coletados)} projetos coletados"
    lista = frozenset(chaves)
    if len(lista) >= MIN_PROJETOS_LISTA_REPETIDA and lista in listas_vistas:
        return f"a lista de {len(lista)} projetos repete a da agência {listas_vistas[lista]!r}"
    return None


def financiadores_da_pesquisa(client: SigaaClient, ano: str,
                              coletados: Collection[str] = ()) -> Optional[dict[str, list[str]]]:
    """Etiquetas de financiamento dos projetos de pesquisa de um ano, por
    sigaa_id (ou código). A página do projeto não mostra quem financia, mas a
    consulta filtra por "Agência Financiadora": para cada agência que o
    classificador reconhece (CAPES, CNPq, FAPs, a própria instituição), uma
    busca com os mesmos filtros da coleta diz quais projetos ela financia.
    `coletados` são as chaves (sigaa_id ou código) dos projetos da coleta,
    para conferir se o portal respeitou o filtro. Devolve None quando o
    formulário não tem o filtro de agência, e um mapa vazio quando o portal o
    ignora (todo projeto fica sem financiador, e as etiquetas que uma coleta
    anterior tenha gravado são apagadas)."""
    form = parser.achar_form(BeautifulSoup(client.get(_urls(client)["pesquisa"]), "html.parser"))
    opcoes = parser.opcoes_select(form, "agencia")
    if not opcoes:
        logger.info("%s pesquisa %s: consulta sem filtro de agência financiadora", _nome(client), ano)
        return None
    sigla, nome = _instituicao(client)
    alvos = [(valor, texto, etiquetas) for valor, texto in opcoes
             if (etiquetas := classificar_financiador(texto, sigla, nome))]
    logger.info("%s pesquisa %s: %d agências financiadoras, %d reconhecidas", _nome(client), ano,
                len(opcoes), len(alvos))
    coletados = {c for c in coletados if c}
    listas_vistas: dict[frozenset, str] = {}
    por_projeto: dict[str, set[str]] = {}
    for valor, texto, etiquetas in alvos:
        chaves: set[str] = set()
        for pagina in _paginas_pesquisa(client, ano, fixo=("agencia", valor)):
            for item in parser.parse_listagem_pesquisa(pagina.html):
                chave = item.get("sigaa_id") or item.get("codigo")
                if chave:
                    chaves.add(chave)
        motivo = filtro_de_agencia_ignorado(chaves, coletados, listas_vistas)
        if motivo:
            logger.warning("%s pesquisa %s: o portal ignorou o filtro de agência (%s); os projetos ficam sem "
                           "financiador", _nome(client), ano, motivo)
            return {}
        if len(chaves) >= MIN_PROJETOS_LISTA_REPETIDA:
            listas_vistas[frozenset(chaves)] = texto
        for chave in chaves:
            por_projeto.setdefault(chave, set()).update(etiquetas)
        logger.info("%s pesquisa %s: agência %r -> %s: %d projeto(s)", _nome(client), ano, texto,
                    ",".join(etiquetas), len(chaves))
    return {chave: sorted(etiquetas) for chave, etiquetas in por_projeto.items()}


def marcar_financiadores(client: SigaaClient, ano: str, registros: list[dict]) -> None:
    """Grava `financiadores` em cada registro de pesquisa (lista vazia quando
    nenhuma agência reconhecida o financia). Se as buscas por agência falham,
    os registros ficam sem o campo e o banco mantém o que já sabia."""
    coletados = {reg.get("sigaa_id") or reg.get("codigo") for reg in registros}
    try:
        mapa = financiadores_da_pesquisa(client, ano, coletados)
    except (ErroColeta, ValueError) as e:
        logger.warning("%s pesquisa %s: buscas por agência financiadora falharam: %s", _nome(client), ano, e)
        return
    if mapa is None:
        return
    for reg in registros:
        reg["financiadores"] = mapa.get(reg.get("sigaa_id") or "") or mapa.get(reg.get("codigo") or "") or []
    marcados = sum(1 for reg in registros if reg["financiadores"])
    logger.info("%s pesquisa %s: %d de %d projetos com financiador reconhecido", _nome(client), ano,
                marcados, len(registros))


# ─────────────────────────────────────────────
#  Extensão
# ─────────────────────────────────────────────

def coletar_extensao(client: SigaaClient, ano: str, pular_detalhe: Collection[str] = frozenset()) -> ResultadoColeta:
    res = ResultadoColeta("extensao")
    paginas = buscar_paginas(client, "extensao", ano)
    tipos = {parser.normalizar(t) for t in client.cfg.extensao_tipos}
    todos = 0
    itens: list[tuple[dict, PaginaListagem]] = []
    vistos: set = set()
    for pagina in paginas:
        for item in parser.parse_listagem_extensao(pagina.html, _base_url(client)):
            todos += 1
            chave = item.get("sigaa_id") or (item.get("ano"), item.get("titulo"))
            if chave in vistos or parser.normalizar(item.get("categoria")) not in tipos:
                continue
            vistos.add(chave)
            itens.append((item, pagina))
    itens = itens[: client.cfg.max_itens] if getattr(client.cfg, "max_itens", 0) else itens
    logger.info("%s extensão %s: %d ações na listagem, %d nos tipos %s (%d página(s))",
                _nome(client), ano, todos, len(itens), sorted(tipos), len(paginas))
    if not todos and paginas:
        logger.warning("%s extensão %s: nenhum item reconhecido.\n%s", _nome(client), ano,
                       parser.diagnostico_pagina(paginas[0].html))

    link_publico_quebrado = False  # neste SIGAA o link público do detalhe não existe (404)
    diagnosticado = False
    cota = _CotaDetalhes(client, "extensao", ano, pular_detalhe)
    for item, pagina in itens:
        if not cota.abrir(item):
            res.itens.append({**_registro("extensao", item, None), "so_listagem": True})
            continue
        detalhe = None
        try:
            if not item.get("link_detalhe") and not item.get("detalhe_params"):
                raise SigaaErro("Item sem link de detalhe.")
            erro_link = None
            if item.get("link_detalhe") and not link_publico_quebrado:
                try:
                    # Link público estável (GET): não depende de ViewState.
                    detalhe = parser.parse_detalhe_extensao(client.get(item["link_detalhe"]))
                except (ErroColeta, ValueError) as e:
                    if not item.get("detalhe_params"):
                        raise
                    if "HTTP 404" in str(e):
                        link_publico_quebrado = True
                        logger.info("%s extensão: o link público do detalhe não existe; os demais abrem por postback",
                                    _nome(client))
                    erro_link = e
            if detalhe is None:
                try:
                    detalhe = _detalhe_por_postback(client, "extensao", pagina, item, ano, parser.parse_detalhe_extensao,
                                                    diagnosticar=not diagnosticado)
                except (ErroColeta, ValueError) as e:
                    diagnosticado = True
                    # O erro registrado é o do link público, que é o caminho principal.
                    raise erro_link or e
            detalhe["situacao"] = parser.situacao_por_periodo(detalhe["periodo_inicio"], detalhe["periodo_fim"])
            if detalhe["situacao"] is None and item.get("ano") == str(date.today().year):
                # Sem período publicado: a ação foi encontrada na consulta do ano
                # corrente, então conta como em execução até a fonte dizer o contrário.
                detalhe["situacao"] = parser.SITUACAO_EM_EXECUCAO
        except (ErroColeta, ValueError) as e:
            res.erros.append(_erro("extensao", item, e))
        cota.registrar(detalhe is not None)
        res.itens.append(_registro("extensao", item, detalhe))
    cota.resumo()
    return res


# ─────────────────────────────────────────────
#  Normalização
# ─────────────────────────────────────────────

def _registro(modulo: str, item: dict, detalhe: Optional[dict]) -> dict:
    """Registro final: dados da listagem, enriquecidos pelo detalhe se houver."""
    d = detalhe or {}
    situacao = d.get("situacao") or item.get("situacao")
    if parser.situacao_vigente(situacao):
        # Vocabulários diferentes (EM ANDAMENTO, RENOVADO) viram o valor que a plataforma exibe.
        situacao = parser.SITUACAO_EM_EXECUCAO
    registro = {
        "modulo": modulo,
        "sigaa_id": item.get("sigaa_id"),
        "codigo": item.get("codigo"),
        "titulo": item.get("titulo"),
        "coordenador": d.get("coordenador") or item.get("coordenador"),
        "email": d.get("email"),
        "unidade": d.get("unidade") or item.get("unidade"),
        "situacao": situacao,
        "ano": item.get("ano"),
        "categoria": item.get("categoria"),
        "link_detalhe": item.get("link_detalhe"),
        "descricao": d.get("descricao"),
        "periodo_inicio": d.get("periodo_inicio"),
        "periodo_fim": d.get("periodo_fim"),
        "detalhe_ok": detalhe is not None,
        # Extensão: quem assina como responsável pela ação (pode ser discente) e a equipe.
        "extras": {k: d[k] for k in ("responsavel_acao", "equipe") if d.get(k)},
    }
    if detalhe is not None and modulo == "extensao":
        # Número de bolsas e fonte do financiamento, como a ação publica. A
        # fonte é um valor fixo do SIGAA (FINANCIAMENTO INTERNO, EXTERNO ou
        # AÇÃO AUTO-FINANCIADA), então dispensa a sigla da instituição.
        registro["bolsas_alunos"] = d.get("bolsas_concedidas")
        registro["fonte_financiamento"] = d.get("fonte_financiamento")
        registro["financiadores"] = classificar_financiador(d.get("fonte_financiamento"))
    return registro


def _erro(modulo: str, item: dict, e: Exception) -> dict:
    logger.warning("SIGAA %s: falha no detalhe de '%s' (id=%s): %s",
                   modulo, item.get("titulo"), item.get("sigaa_id"), e)
    erro = {"modulo": modulo, "sigaa_id": item.get("sigaa_id"), "titulo": item.get("titulo"), "erro": str(e)}
    if item.get("onclick") and not item.get("sigaa_id"):
        # Sem id reconhecido: guarda o onclick cru para adaptar o parser.
        erro["onclick"] = item["onclick"]
    return erro


COLETORES = {"pesquisa": coletar_pesquisa, "extensao": coletar_extensao}
