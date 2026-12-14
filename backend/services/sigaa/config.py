"""
Configuração do sync com o SIGAA (UNIR por padrão; qualquer instituição de
`services.sigaa.instituicoes` via SIGAA_INSTITUICAO), lida de variáveis de ambiente.

Todas as variáveis têm default seguro, então o job roda sem nenhuma
configuração extra além de MONGO_URI.
"""

import os
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

from services.sigaa.instituicoes import instituicao_sigaa


def _lista(valor: str) -> list[str]:
    return [v.strip() for v in valor.split(",") if v.strip()]


ANOS_COLETADOS = 3


def anos_recentes(hoje: Optional[date] = None) -> list[str]:
    """Os ANOS_COLETADOS anos até o corrente, do mais antigo ao mais novo."""
    ano = (hoje or date.today()).year
    return [str(a) for a in range(ano - ANOS_COLETADOS + 1, ano + 1)]


@dataclass
class SigaaConfig:
    # Instituição coletada (sigla) e endereço base do seu SIGAA.
    instituicao: str = "UNIR"
    base_url: str = "https://sigaa.unir.br"
    # Anos consultados. Default: o corrente e os dois anteriores, porque
    # projeto de 2024 ou 2025 ainda em execução também está aberto a alunos
    # (a pesquisa já vem filtrada por situação; na extensão, a listagem
    # pública só mostra o que está em execução).
    anos: list[str] = field(default_factory=lambda: anos_recentes())
    # Filtro de situação da consulta de pesquisa (vazio = sem filtro).
    pesquisa_situacao: str = "EM EXECUÇÃO"
    # Tipos de ação de extensão importados (o resto — eventos, cursos — é ignorado).
    extensao_tipos: list[str] = field(default_factory=lambda: ["PROJETO", "PROGRAMA"])
    # Módulos coletados.
    modulos: list[str] = field(default_factory=lambda: ["pesquisa", "extensao"])
    # Teto de itens por módulo cujo detalhe é aberto (0 = todos; útil no dry-run).
    max_itens: int = 0
    # Teto de detalhes abertos por módulo numa execução (0 = todos). Com teto,
    # a coleta é incremental: detalhes já lidos não são reabertos.
    max_detalhes: int = 0
    # Busca de pesquisa sem o campo Ano (ver InstituicaoSigaa.pesquisa_sem_ano).
    pesquisa_sem_ano: bool = False
    # Pesquisa: uma busca extra por agência financiadora reconhecida (CAPES,
    # CNPq, FAPs, a própria instituição) para o filtro "Projetos financiados".
    financiadores: bool = True
    # Pausa mínima entre requisições (nunca menos que 1s).
    pausa_segundos: float = 1.5
    timeout_segundos: float = 60.0
    max_tentativas: int = 3
    backoff_base_segundos: float = 2.0

    @classmethod
    def para(cls, sigla: str, **kwargs) -> "SigaaConfig":
        """Configuração apontando para o SIGAA de uma instituição conhecida."""
        inst = instituicao_sigaa(sigla)
        kwargs.setdefault("modulos", list(inst.modulos))
        kwargs.setdefault("timeout_segundos", inst.timeout_segundos)
        kwargs.setdefault("max_detalhes", inst.max_detalhes)
        kwargs.setdefault("pesquisa_sem_ano", inst.pesquisa_sem_ano)
        return cls(instituicao=inst.sigla, base_url=inst.base_url, **kwargs)

    @classmethod
    def from_env(cls) -> "SigaaConfig":
        cfg = cls.para(os.getenv("SIGAA_INSTITUICAO") or "UNIR")
        if os.getenv("SIGAA_BASE_URL"):
            cfg.base_url = os.environ["SIGAA_BASE_URL"].strip().rstrip("/")
        if os.getenv("SIGAA_ANOS"):
            cfg.anos = _lista(os.environ["SIGAA_ANOS"])
        if "SIGAA_PESQUISA_SITUACAO" in os.environ:
            cfg.pesquisa_situacao = os.environ["SIGAA_PESQUISA_SITUACAO"].strip()
        if os.getenv("SIGAA_EXTENSAO_TIPOS"):
            cfg.extensao_tipos = [t.upper() for t in _lista(os.environ["SIGAA_EXTENSAO_TIPOS"])]
        if os.getenv("SIGAA_MODULOS"):
            cfg.modulos = [m.lower() for m in _lista(os.environ["SIGAA_MODULOS"])]
        cfg.max_itens = max(0, int(os.getenv("SIGAA_MAX_ITENS") or 0))
        if os.getenv("SIGAA_FINANCIADORES"):
            cfg.financiadores = os.environ["SIGAA_FINANCIADORES"].strip().lower() not in ("0", "false", "nao", "não")
        if os.getenv("SIGAA_MAX_DETALHES"):
            cfg.max_detalhes = max(0, int(os.environ["SIGAA_MAX_DETALHES"]))
        cfg.pausa_segundos = max(1.0, float(os.getenv("SIGAA_PAUSA_SEGUNDOS", cfg.pausa_segundos)))
        cfg.timeout_segundos = float(os.getenv("SIGAA_TIMEOUT_SEGUNDOS", cfg.timeout_segundos))
        cfg.max_tentativas = max(1, int(os.getenv("SIGAA_MAX_TENTATIVAS", cfg.max_tentativas)))
        return cfg
