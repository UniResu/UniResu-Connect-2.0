"""
Job semanal: sincroniza projetos de pesquisa e extensão de uma instituição
que usa o SIGAA (UNIR por padrão; as demais em services/sigaa/instituicoes.py).

Uso (a partir de backend/):
    python -m jobs.sync_sigaa
    SIGAA_INSTITUICAO=UFRN python -m jobs.sync_sigaa
    SIGAA_INSTITUICAO=UFRN python -m jobs.sync_sigaa --dry-run   # coleta e imprime, sem gravar

Agendado via GitHub Actions (.github/workflows/sync-sigaa.yml).

Regras de segurança:
- Um módulo (pesquisa/extensão) que retorna 0 itens, ou cuja busca falha,
  é tratado como FALHA: nada daquele módulo é desativado, um alerta é
  enviado e o processo sai com código 1 (o Actions marca a run como falha).
- Falha no detalhe de um item não aborta nada — o item é salvo com os
  dados da listagem e o erro vai para o log da run.
- Cada execução é registrada em `sigaa_sync_runs`.
"""

import asyncio
import json
import os
import logging
import sys
from collections import Counter
from datetime import datetime, timezone
from functools import partial
from typing import Awaitable, Callable, Optional

from dotenv import load_dotenv

from services.fontes import fonte_sigaa
from services.sigaa import repositorio
from services.sigaa.config import SigaaConfig
from services.sigaa.instituicoes import SEM_ALERTA
from services.sigaa.scraper import COLETORES, SigaaClient

logger = logging.getLogger("jobs.sync_sigaa")

MAX_ERROS_REGISTRADOS = 200


def resumo_financiamento(registros: list[dict]) -> dict:
    """Quantos registros têm bolsa e quem financia (para o dry-run e o log)."""
    com_bolsa = [r for r in registros if (r.get("bolsas_alunos") or 0) > 0]
    etiquetas = Counter(e for r in registros for e in (r.get("financiadores") or []))
    return {
        "registros": len(registros),
        "com_campo_financiadores": sum(1 for r in registros if r.get("financiadores") is not None),
        "com_bolsa": len(com_bolsa),
        "bolsas": sum(r["bolsas_alunos"] for r in com_bolsa),
        "fontes": Counter(r.get("fonte_financiamento") for r in registros if "fonte_financiamento" in r).most_common(15),
        "etiquetas": etiquetas.most_common(),
    }


async def executar_sync(
    db,
    cfg: SigaaConfig,
    coletores: Optional[dict] = None,
    client: Optional[SigaaClient] = None,
    alertar: Optional[Callable[[dict], Awaitable[None]]] = None,
    dry_run: bool = False,
) -> dict:
    coletores = coletores or COLETORES
    client = client or SigaaClient(cfg)
    fonte = fonte_sigaa(cfg.instituicao)
    inicio = datetime.now(timezone.utc)
    if not dry_run:
        await repositorio.garantir_modulo(db)
    run = {
        "fonte": "sigaa",
        "instituicao": fonte.instituicao,
        "iniciada_em": inicio,
        "status": "executando",
        "dry_run": dry_run,
        "config": {"anos": cfg.anos, "modulos": cfg.modulos, "pesquisa_situacao": cfg.pesquisa_situacao,
                   "extensao_tipos": cfg.extensao_tipos, "base_url": cfg.base_url},
    }
    run_id = None if dry_run else (await db.sigaa_sync_runs.insert_one(dict(run))).inserted_id
    amostras: dict[str, list] = {}

    modulos: dict = {}
    erros: list[dict] = []
    falhou = False

    for modulo in cfg.modulos:
        stats = {"coletados": 0, "novos": 0, "atualizados": 0, "desativados": 0,
                 "erros_detalhe": 0, "status": "sucesso"}
        registros: list[dict] = []
        anos_ok: list[str] = []
        coletor = coletores[modulo]
        if cfg.max_detalhes and not dry_run:
            # Portal lento: só os detalhes que faltam, até a cota da execução.
            coletor = partial(coletor, pular_detalhe=await repositorio.ids_com_detalhe(db, modulo, fonte=fonte))
        chaves: list[str] = []
        # Do ano corrente para trás, gravando ao fim de cada ano: se a execução
        # estourar o tempo, o que já foi lido (o ano corrente primeiro) fica salvo.
        for ano in sorted(cfg.anos, reverse=True):
            try:
                res = await asyncio.to_thread(coletor, client, ano)
            except Exception as e:  # falha na busca/listagem do módulo
                logger.error("%s %s %s: busca falhou: %s", fonte.rotulo, modulo, ano, e)
                erros.append({"modulo": modulo, "ano": ano, "erro": f"busca falhou: {e}"})
                continue
            registros.extend(res.itens)
            erros.extend(res.erros)
            stats["erros_detalhe"] += len(res.erros)
            if res.itens:
                anos_ok.append(ano)
                if not dry_run:
                    up = await repositorio.upsert_projetos(db, res.itens, fonte=fonte)
                    stats["novos"] += up.novos
                    stats["atualizados"] += up.atualizados
                    chaves.extend(up.chaves)

        stats["coletados"] = len(registros)
        amostras[modulo] = registros[:3]
        if dry_run:
            print(f"\n=== Financiamento ({fonte.instituicao}, {modulo}) ===")
            print(json.dumps(resumo_financiamento(registros), ensure_ascii=False, indent=2, default=str))
        if registros and not dry_run and anos_ok:
            stats["desativados"] = await repositorio.desativar_ausentes(db, modulo, anos_ok, chaves, fonte=fonte)
        sem_resultado = sorted(set(cfg.anos) - set(anos_ok))
        if max(cfg.anos) in sem_resultado:
            # 0 resultados (ou busca falhou) no ano mais recente: não
            # desativamos nada desse ano e tratamos como falha para alertar.
            # Num ano anterior, 0 projetos ainda em execução pode ser normal:
            # o ano só fica fora da desativação.
            stats["status"] = "falha"
            falhou = True
            erros.append({"modulo": modulo, "erro": "coleta retornou 0 resultados",
                          "anos_sem_resultado": sem_resultado})
        elif sem_resultado:
            logger.info("%s %s: sem projetos em %s", fonte.rotulo, modulo, ", ".join(sem_resultado))
        modulos[modulo] = stats

    if falhou:
        status = "falha"
    elif erros:
        status = "sucesso_com_erros"
    else:
        status = "sucesso"

    fim = datetime.now(timezone.utc)
    atualizacao = {
        "status": status,
        "finalizada_em": fim,
        "duracao_segundos": round((fim - inicio).total_seconds(), 1),
        "requisicoes": client.total_requisicoes,
        "modulos": modulos,
        "total_erros": len(erros),
        "erros": erros[:MAX_ERROS_REGISTRADOS],
    }
    if run_id is not None:
        await db.sigaa_sync_runs.update_one({"_id": run_id}, {"$set": atualizacao})
    run.update(atualizacao, _id=run_id)

    logger.info("Sync %s finalizado: status=%s duração=%ss requisições=%d",
                fonte.rotulo, status, atualizacao["duracao_segundos"], client.total_requisicoes)
    for modulo, s in modulos.items():
        logger.info("  %-9s coletados=%d novos=%d atualizados=%d desativados=%d erros_detalhe=%d [%s]",
                    modulo, s["coletados"], s["novos"], s["atualizados"], s["desativados"],
                    s["erros_detalhe"], s["status"])

    if dry_run:
        for modulo, amostra in amostras.items():
            print(f"\n=== Amostra ({fonte.instituicao}, {modulo}) ===")
            print(json.dumps(amostra, ensure_ascii=False, indent=2, default=str))
        if erros:
            print("\n=== Erros (primeiros 10) ===")
            print(json.dumps(erros[:10], ensure_ascii=False, indent=2, default=str))
    elif status == "falha" and alertar:
        if cfg.instituicao in SEM_ALERTA:
            logger.warning("SIGAA/%s: falha sem alerta (portal em SEM_ALERTA).", cfg.instituicao)
        else:
            await alertar(run)
    return run


async def alertar_por_email(run: dict) -> None:
    """Avisa a equipe (EMAIL_SUPORTE ou SIGAA_ALERTA_EMAIL) sobre a falha."""
    from services.email import EMAIL_SUPORTE, enviar_email

    destino = os.getenv("SIGAA_ALERTA_EMAIL") or EMAIL_SUPORTE
    sigla = run.get("instituicao") or "UNIR"
    linhas = [f"- {m}: {s['status']} (coletados={s['coletados']})" for m, s in run["modulos"].items()]
    detalhes = "\n".join(f"- {e}" for e in run["erros"][:20])
    await enviar_email({
        "to": [destino],
        "subject": f"[UniResu] Falha no sync semanal do SIGAA/{sigla}",
        "text": (
            f"O sync semanal de projetos do SIGAA/{sigla} falhou. Nenhum projeto foi desativado "
            "nos módulos com falha.\n\n"
            f"Run: {run['_id']}\nIniciada em: {run['iniciada_em']:%d/%m/%Y %H:%M} UTC\n\n"
            "Módulos:\n" + "\n".join(linhas) + "\n\nErros (primeiros 20):\n" + detalhes
        ),
    })


async def main(argv: Optional[list[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if "--dry-run" in argv:
        run = await executar_sync(None, SigaaConfig.from_env(), dry_run=True)
        return 1 if run["status"] == "falha" else 0

    from database.connection import Database

    await Database.connect()
    try:
        cfg = SigaaConfig.from_env()
        run = await executar_sync(Database.get_db(), cfg, alertar=alertar_por_email)
    finally:
        await Database.disconnect()
    return 1 if run["status"] == "falha" and cfg.instituicao not in SEM_ALERTA else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
