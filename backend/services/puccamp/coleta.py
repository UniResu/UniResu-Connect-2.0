"""
Projetos de extensão da PUC-Campinas, a partir da página pública
"Programas institucionais de Extensão (PIE)" do portal da universidade.

Desde novembro de 2026 a página lista cada projeto num cartão
(<article class="pie-card">) com o PIE, a situação, a faculdade, o título,
um resumo curto, o responsável e o link "Ver projeto". A página do projeto
traz o resumo inteiro, o público, a faculdade, a vigência ("01/08/2026 a
31/01/2029") e a escola. A página não publica e-mail.
"""

import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from typing import Optional

from bs4 import BeautifulSoup

from services.http_client import ClienteHttp, ErroColeta
from services.sigaa.parser import SITUACAO_EM_EXECUCAO, normalizar

# O endereço antigo (/projetos-de-extensao/) redireciona para esta página.
URL_EXTENSAO = "https://www.puc-campinas.edu.br/programas-institucionais-de-extensao-pie/"

_RE_VIGENCIA = re.compile(r"(\d{2}/\d{2}/\d{4})\s*a\s*(\d{2}/\d{2}/\d{4})")


logger = logging.getLogger("services.puccamp")


class PucCampErro(ErroColeta):
    pass


@dataclass
class PucCampConfig:
    url_extensao: str = URL_EXTENSAO
    pausa_segundos: float = 2.0
    timeout_segundos: float = 60.0
    max_tentativas: int = 3


class PucCampClient(ClienteHttp):
    erro = PucCampErro
    nome = "PUC-Campinas"


def _texto(tag) -> Optional[str]:
    if tag is None:
        return None
    return " ".join(tag.get_text(" ").split()) or None


def _iso(data_br: str) -> Optional[str]:
    try:
        dia, mes, ano = data_br.split("/")
        return date(int(ano), int(mes), int(dia)).isoformat()
    except (ValueError, AttributeError):
        return None


def _sem_acento(txt: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", txt) if not unicodedata.combining(c))


def parse_lista(html: str) -> list[dict]:
    """Um dicionário por cartão de projeto da página de listagem."""
    soup = BeautifulSoup(html, "html.parser")
    projetos: list[dict] = []
    vistos: set[str] = set()
    for card in soup.select("article.pie-card"):
        link = card.select_one(".pie-card__titulo a[href]") or card.select_one("a.pie-card__link[href]")
        titulo = _texto(card.select_one(".pie-card__titulo"))
        responsavel = card.select_one(".pie-card__responsavel")
        if responsavel is not None and responsavel.span:
            responsavel.span.decompose()  # o rótulo "Responsável"
        docente = _texto(responsavel)
        if not titulo or not docente or normalizar(titulo) in vistos:
            continue
        vistos.add(normalizar(titulo))
        projetos.append({
            "titulo": titulo,
            "docente": docente,
            "faculdade": _texto(card.select_one(".pie-card__tags li")),
            "resumo": _texto(card.select_one(".pie-card__resumo")),
            "programa": _texto(card.select_one(".pie-card__pie")),
            "situacao": _texto(card.select_one(".pie-card__situacao")),
            "link": link["href"] if link else None,
        })
    return projetos


def parse_detalhe(html: str) -> dict:
    """Resumo inteiro, público, faculdade, vigência e escola da página do projeto."""
    soup = BeautifulSoup(html, "html.parser")
    dados: dict = {}
    conteudo = soup.select_one(".pie-prog__conteudo")
    if conteudo is not None:
        paragrafos = []
        for p in conteudo.find_all("p"):
            rotulos = p.find_all("strong")
            if not rotulos:
                paragrafos.append(_texto(p))
                continue
            for forte in rotulos:
                rotulo = normalizar(forte.get_text()).rstrip(":").strip()
                valor = []
                for irmao in forte.next_siblings:
                    if getattr(irmao, "name", None) in ("strong", "br"):
                        break
                    valor.append(irmao.get_text(" ") if hasattr(irmao, "get_text") else str(irmao))
                dados[rotulo] = " ".join(" ".join(valor).split()) or None
        dados["RESUMO"] = "\n\n".join(t for t in paragrafos if t) or None
    info = soup.select_one(".pie-prog__info dl")
    if info is not None:
        for dt in info.find_all("dt"):
            dados[normalizar(dt.get_text())] = _texto(dt.find_next_sibling("dd"))
    m = _RE_VIGENCIA.search(dados.get("VIGENCIA") or "")
    return {
        "resumo": dados.get("RESUMO"),
        "publico": dados.get("PUBLICO"),
        "faculdade": dados.get("FACULDADE"),
        "escola": dados.get("ESCOLA"),
        "inicio": _iso(m.group(1)) if m else None,
        "fim": _iso(m.group(2)) if m else None,
    }


def listar_extensao(client: PucCampClient) -> list[dict]:
    """Cartões da listagem, completados com a página de cada projeto (se ela
    falhar, o projeto fica com o que o cartão mostra)."""
    projetos = parse_lista(client.get(client.cfg.url_extensao))
    for proj in projetos:
        if not proj.get("link"):
            continue
        try:
            detalhe = parse_detalhe(client.get(proj["link"]))
        except ErroColeta as e:
            logger.warning("PUC-Campinas: detalhe de %s falhou: %s", proj["link"], e)
            continue
        proj.update({k: v for k, v in detalhe.items() if v})
    return projetos


def _situacao(proj: dict, hoje: date) -> str:
    inicio, fim = proj.get("inicio"), proj.get("fim")
    if normalizar(proj.get("situacao")) in ("CONCLUIDO", "ENCERRADO", "FINALIZADO"):
        return "FINALIZADO"
    if inicio and hoje.isoformat() < inicio:
        return "NÃO INICIADO"
    if fim and hoje.isoformat() > fim:
        return "FINALIZADO"
    return SITUACAO_EM_EXECUCAO


def _frase(txt: Optional[str]) -> Optional[str]:
    """Primeira letra maiúscula (os resumos da página começam em minúscula)."""
    if not txt:
        return None
    return txt[:1].upper() + txt[1:]


def identificador(titulo: str) -> str:
    """Id estável do projeto na fonte (a página não publica código)."""
    base = re.sub(r"[^a-z0-9]+", "-", _sem_acento(titulo).lower()).strip("-")
    return base[:120]


def registro_extensao(proj: dict, hoje: Optional[date] = None, url: str = URL_EXTENSAO) -> dict:
    """Projeto da página -> registro no formato de repositorio.upsert_projetos."""
    hoje = hoje or date.today()
    faculdade = proj.get("faculdade")
    unidade = None
    if faculdade:
        unidade = faculdade if faculdade.lower().startswith("faculdade") else f"Faculdade de {faculdade}"
    descricao = _frase(proj.get("resumo"))
    if proj.get("publico"):
        descricao = (descricao + "\n\n" if descricao else "") + f"Público: {proj['publico']}"
    extras = {
        "area_tematica": proj.get("programa"),
        "escola": proj.get("escola"),
    }
    return {
        "modulo": "extensao",
        "puccamp_id": identificador(proj["titulo"]),
        "codigo": None,
        "titulo": proj["titulo"],
        "coordenador": proj.get("docente"),
        "email": None,  # a página não publica e-mail
        "unidade": unidade,
        "situacao": _situacao(proj, hoje),
        "ano": (proj.get("inicio") or "")[:4] or None,
        "categoria": "Projeto de Atividade de Extensão Institucional",
        "link_detalhe": proj.get("link") or url,
        "descricao": descricao,
        "periodo_inicio": proj.get("inicio"),
        "periodo_fim": proj.get("fim"),
        "extras": {k: v for k, v in extras.items() if v},
        "detalhe_ok": True,
    }
