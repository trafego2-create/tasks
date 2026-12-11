"""
Aviso diário por head: tarefas em atraso do setor dele, pessoa por pessoa.

Complementa tarefas_atrasadas.py, que manda a visão geral de todos os setores
no espaço do time às segundas e sextas. Aqui é o contrário: todo dia, uma
mensagem por head, só com o que é do setor dele.

UM HEAD PODE RESPONDER POR MAIS DE UM SETOR
A Joyce acompanha RH e Administrativo de uma vez, então recebe uma mensagem só,
com os dois separados por dentro. Quem tem um setor só recebe o formato enxuto.
Ver HEADS logo abaixo.

POR QUE UM ESPAÇO POR SETOR E NÃO UMA MENSAGEM DIRETA
O webhook de entrada do Google Chat é preso a um espaço só e não manda mensagem
direta, e isso é limite do webhook, não configuração. Mandar DM de verdade exige
um app de Chat (projeto no Google Cloud + conta de serviço + liberação do admin
do Workspace), e mesmo assim o app só escreve numa DM que já exista entre ele e
a pessoa. Com um espaço por head, com ele dentro, o efeito prático é o mesmo:
chega igual no celular e não depende de administrador. Se o app de Chat existir,
só o envio muda; o cálculo aqui continua igual.

Uso:
    python tarefas_por_head.py --dry-run           # imprime tudo, não envia nada
    python tarefas_por_head.py                     # envia para todos os heads configurados
    python tarefas_por_head.py --head Produto      # envia só um head
    python tarefas_por_head.py --pular-vazios      # não avisa head sem atraso

Variáveis de ambiente (além das que tarefas_atrasadas.py já usa):
    GCHAT_SERVICE_ACCOUNT_B64   chave da conta de serviço do app de Chat, em
        base64. É o que faz a mensagem direta funcionar. Ver chat_app.py.
    GCHAT_DESTINOS_HEADS   OPCIONAL. Só para sobrescrever o padrão, porque nome,
        e-mail e setores de cada head já estão na constante HEADS aqui embaixo.
        Serve para mandar num espaço em vez de DM (plano B se a conta de serviço
        cair) ou para cadastrar um destino que não está em HEADS:
            {"Produto": "https://chat.googleapis.com/v1/spaces/..."}
            {"Novo Setor": {"nome": "Fulano", "setores": ["CX"], "email": "fulano@..."}}
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict

import chat_app
import notificador_chat
from tarefas_atrasadas import (
    SETORES,
    _concluida,
    _setor_do_responsavel,
    buscar_setores_por_email,
    buscar_tarefas_atrasadas,
)

EMOJI_DE = dict(SETORES)
ORDEM_SETOR = {nome: i for i, (nome, _) in enumerate(SETORES)}

# Quem responde por cada setor, definido pelo Mateus em 11/12/2026. A chave é o
# nome do destino (é o que aparece no cabeçalho quando o head tem mais de um
# setor) e "setores" são os setores que entram na conta dele.
# Só o webhook fica em variável de ambiente; isto aqui não é segredo e deixa o
# GCHAT_DESTINOS_HEADS curto, sem risco de errar o nome de um setor na mão.
HEADS: dict[str, dict] = {
    "Produto": {"nome": "Lucas", "email": "produto4@aprovasim.com", "setores": ["Produto"]},
    "Marketing": {"nome": "Júlia", "email": "growth1@aprovasim.com", "setores": ["Marketing"]},
    "CX": {"nome": "Talita", "email": "cx@aprovasim.com", "setores": ["CX"]},
    "Operacional": {"nome": "Vinícius", "email": "growth2@aprovasim.com", "setores": ["Operacional"]},
    "Produção de Conteúdo": {"nome": "Tatiana", "email": "pdc5@aprovasim.com",
                             "setores": ["Produção de Conteúdo"]},
    "Comercial": {"nome": "Rafael", "email": "comercial_brabo@aprovasim.com", "setores": ["Comercial"]},
    # A Joyce responde por RH e pelas tarefas da Mayane (Administrativo), então
    # recebe os dois numa mensagem só. Confirmado pelo Mateus em 11/12/2026,
    # depois de duas voltas: primeiro esse pacote era do Thales com
    # Administrativo + Financeiro + RH, aí saiu o Administrativo, aí saiu o Thales.
    "RH e Administrativo": {"nome": "Joyce", "email": "rh1@aprovasim.com",
                            "setores": ["RH", "Administrativo"]},
}

# Setor que o Mateus decidiu deixar sem aviso diário. Fica aqui, e não só de fora
# do HEADS, pra separar "decidiram que não tem" de "esqueceram de apontar": o
# script só reclama de setor que não está em nenhum dos dois lugares.
# O atraso desses setores continua aparecendo na mensagem geral de segunda e sexta.
SEM_HEAD: dict[str, str] = {
    "Financeiro": "decisão do Mateus em 11/12/2026: não vai ter head",
}


def destinos_dos_heads() -> dict[str, dict]:
    """Monta o destino de cada head: mensagem direta por padrão, webhook se pedirem.

    O padrão é DM pelo app de Chat, usando o e-mail que já está em HEADS, e por
    isso não precisa de variável de ambiente nenhuma pra funcionar. O
    GCHAT_DESTINOS_HEADS é opcional e serve só pra sobrescrever: apontar um
    webhook de espaço pra alguém (plano B se a conta de serviço cair) ou
    cadastrar um destino que não está em HEADS.
    """
    bruto = (os.environ.get("GCHAT_DESTINOS_HEADS") or "").strip()
    try:
        extra = json.loads(bruto) if bruto else {}
    except json.JSONDecodeError as e:
        sys.exit(f"GCHAT_DESTINOS_HEADS não é um JSON válido: {e}")
    if not isinstance(extra, dict):
        sys.exit("GCHAT_DESTINOS_HEADS precisa ser um objeto JSON.")

    destinos: dict[str, dict] = {}
    for rotulo in list(HEADS) + [r for r in extra if r not in HEADS]:
        padrao = HEADS.get(rotulo, {})
        cfg = extra.get(rotulo, {})
        if isinstance(cfg, str):  # atalho {"Produto": "https://..."}
            cfg = {"webhook": cfg}
        if not isinstance(cfg, dict):
            sys.exit(f"Destino {rotulo!r} tem que ser um link ou um objeto JSON.")

        setores = cfg.get("setores") or padrao.get("setores") or []
        if isinstance(setores, str):
            setores = [setores]
        if not setores:
            sys.exit(f"Destino {rotulo!r} não está em HEADS, então precisa dizer \"setores\".")
        # Setor escrito diferente do formulário nunca casaria com a contagem e o
        # head ficaria recebendo zero para sempre, sem ninguém perceber.
        for setor in setores:
            if setor not in EMOJI_DE:
                sys.exit(
                    f"Destino {rotulo!r}: setor {setor!r} não existe. Os válidos são: "
                    + ", ".join(nome for nome, _ in SETORES)
                )

        webhook = (cfg.get("webhook") or "").strip()
        email = (cfg.get("email") or padrao.get("email") or "").strip()
        if not webhook and not email:
            sys.exit(f"Destino {rotulo!r} está sem e-mail e sem webhook, não tem para onde mandar.")
        destinos[rotulo] = {
            "nome": (cfg.get("nome") or padrao.get("nome") or "").strip(),
            "setores": sorted(set(setores), key=lambda x: ORDEM_SETOR[x]),
            "webhook": webhook,
            "email": "" if webhook else email,  # webhook ganha de DM
        }

    # Setor em dois destinos quer dizer dois heads cobrando a mesma pessoa pela
    # mesma tarefa. Quase sempre é erro de digitação, então para aqui.
    dono: dict[str, str] = {}
    for rotulo, cfg in destinos.items():
        for setor in cfg["setores"]:
            if setor in dono:
                sys.exit(f"Setor {setor!r} está em dois destinos: {dono[setor]!r} e {rotulo!r}.")
            dono[setor] = rotulo

    por_dm = [r for r, c in destinos.items() if c["email"]]
    if por_dm and not chat_app.configurado():
        sys.exit(
            "Estes heads recebem por mensagem direta e não há chave da conta de serviço: "
            + ", ".join(sorted(por_dm))
            + ".\nDefina GCHAT_SERVICE_ACCOUNT_B64 (EasyPanel) ou GCHAT_SERVICE_ACCOUNT_FILE (local)."
        )
    return destinos


def contar_por_pessoa(tarefas: list[dict], setor_por_email: dict[str, list[tuple[str, str]]]):
    """Conta as tarefas em atraso por setor e, dentro dele, por pessoa.

    Devolve (por_setor_pessoa, ids_por_setor, sem_setor). ids_por_setor guarda o
    id das tarefas de cada setor, e não só a quantidade, porque head que cuida de
    vários setores precisa de um total sem contar duas vezes a tarefa que tem
    responsáveis em dois desses setores.

    A soma das pessoas NÃO fecha com o total do setor: uma tarefa com dois
    responsáveis do mesmo setor conta uma vez para o setor e uma vez para cada um
    deles. É de propósito, porque "quantas tarefas o setor tem" e "quanto cada
    pessoa está carregando" são duas perguntas com respostas diferentes.
    """
    por_setor_pessoa: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    ids_por_setor: dict[str, set[str]] = defaultdict(set)
    sem_setor: dict[str, int] = defaultdict(int)

    for i, t in enumerate(tarefas):
        if _concluida(t) or not t.get("assignees"):
            continue
        tid = t.get("id") or f"sem-id-{i}"
        for a in t["assignees"]:
            email = (a.get("email") or "").strip().lower()
            username = a.get("username") or ""
            setor = _setor_do_responsavel(username, setor_por_email.get(email, []))
            if setor:
                por_setor_pessoa[setor][username or email or "sem nome"] += 1
                ids_por_setor[setor].add(tid)
            else:
                sem_setor[f"{username} <{email}>"] += 1  # e-mail ausente ou ambíguo

    return por_setor_pessoa, ids_por_setor, sem_setor


def _plural(n: int) -> str:
    return "tarefa" if n == 1 else "tarefas"


def _bloco_pessoas(por_pessoa: dict[str, int]) -> list[str]:
    return [
        f"• {pessoa}: {n} {_plural(n)}"
        for pessoa, n in sorted(por_pessoa.items(), key=lambda x: (-x[1], x[0].lower()))
    ]


FECHAMENTO = (
    "Se alguma já foi concluída, é só atualizar o status no ClickUp. Se ainda está "
    "em andamento, vale ajustar o prazo para a data real."
)


def montar_mensagem(
    rotulo: str,
    nome_head: str,
    setores: list[str],
    por_setor_pessoa: dict[str, dict[str, int]],
    total_por_setor: dict[str, int],
    total_geral: int,
) -> str:
    saudacao = f"Bom dia, {nome_head}! ☀️" if nome_head else "Bom dia! ☀️"

    # Head de um setor só: mensagem enxuta, sem repetir o nome do setor duas vezes.
    if len(setores) == 1:
        setor = setores[0]
        emoji = EMOJI_DE.get(setor, "📌")
        if not total_geral:
            return "\n".join([saudacao, "", f"{emoji} *{setor}* está sem nenhuma tarefa em atraso hoje. 👏"])
        return "\n".join(
            [
                saudacao,
                "",
                f"{emoji} *{setor}*: {total_geral} {_plural(total_geral)} em atraso hoje.",
                "",
                "Por pessoa:",
                *_bloco_pessoas(por_setor_pessoa.get(setor, {})),
                "",
                FECHAMENTO,
            ]
        )

    if not total_geral:
        return "\n".join(
            [saudacao, "", "Nenhuma tarefa em atraso hoje nos setores que você acompanha. 👏"]
        )

    # Setor com atraso primeiro, do maior para o menor, e os zerados no fim: o que
    # precisa de ação fica em cima, mas o head continua vendo a lista completa.
    com_atraso = [s for s in setores if total_por_setor.get(s, 0)]
    com_atraso.sort(key=lambda s: (-total_por_setor[s], ORDEM_SETOR[s]))
    zerados = [s for s in setores if not total_por_setor.get(s, 0)]

    linhas = [
        saudacao,
        "",
        f"📌 {total_geral} {_plural(total_geral)} em atraso hoje nos setores que você acompanha.",
    ]
    for setor in com_atraso:
        n = total_por_setor[setor]
        linhas += [
            "",
            f"{EMOJI_DE.get(setor, '📌')} *{setor}*: {n} {_plural(n)}",
            *_bloco_pessoas(por_setor_pessoa.get(setor, {})),
        ]
    for setor in zerados:
        linhas += ["", f"{EMOJI_DE.get(setor, '📌')} *{setor}*: sem atraso 👏"]
    linhas += ["", FECHAMENTO]
    return "\n".join(linhas)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="não envia, só imprime")
    # --setor continua aceito porque é o nome antigo da opção.
    parser.add_argument("--head", "--setor", dest="head", help="envia só este head")
    parser.add_argument("--pular-vazios", action="store_true", help="não avisa head sem atraso")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")  # console do Windows não imprime emoji em cp1252

    destinos = destinos_dos_heads()
    if args.head and args.head not in destinos:
        sys.exit(
            f"Destino {args.head!r} não está em GCHAT_DESTINOS_HEADS. "
            "Configurados: " + ", ".join(sorted(destinos))
        )

    setor_por_email = buscar_setores_por_email()
    tarefas = buscar_tarefas_atrasadas()
    por_setor_pessoa, ids_por_setor, sem_setor = contar_por_pessoa(tarefas, setor_por_email)
    total_por_setor = {s: len(ids) for s, ids in ids_por_setor.items()}

    print(f"{len(tarefas)} tarefas vencidas retornadas pelo ClickUp; {len(setor_por_email)} e-mails mapeados.")
    descobertos = {s for s, cfg in destinos.items() for s in cfg["setores"]}
    for setor, motivo in SEM_HEAD.items():
        if setor not in descobertos:
            print(f"{setor}: sem aviso diário ({motivo}).")
    orfaos = [s for s, _ in SETORES if s not in descobertos and s not in SEM_HEAD]
    if orfaos:
        print("Setores sem head e sem decisão (ninguém recebe o aviso deles): " + ", ".join(orfaos))
    if sem_setor:
        print("Responsáveis sem setor (e-mail do ClickUp não está em emails_brabo):")
        for pessoa, n in sorted(sem_setor.items(), key=lambda x: -x[1]):
            print(f"  {n:>3}  {pessoa}")

    alvos = [args.head] if args.head else sorted(destinos)
    falhas = []
    for rotulo in alvos:
        cfg = destinos[rotulo]
        setores = cfg["setores"]
        # União dos ids: tarefa que cai em dois setores do mesmo head conta uma vez.
        total_geral = len(set().union(*(ids_por_setor.get(s, set()) for s in setores))) if setores else 0
        if not total_geral and args.pular_vazios:
            print(f"\n--- {rotulo}: sem atraso, pulado ---")
            continue
        mensagem = montar_mensagem(
            rotulo, cfg["nome"], setores, por_setor_pessoa, total_por_setor, total_geral
        )
        print(f"\n--- {rotulo} ({', '.join(setores)}) ---\n{mensagem}")
        if args.dry_run:
            continue
        try:
            # Uma falha num head não pode impedir os outros de receber.
            if cfg["webhook"]:
                notificador_chat.enviar(mensagem, webhook=cfg["webhook"])
                print(f"[enviado: {rotulo} -> espaço]")
            else:
                # A mensagem é montada no markup do webhook; a DM fala MARKDOWN.
                chat_app.enviar_dm(cfg["email"], notificador_chat.para_markdown_app(mensagem))
                print(f"[enviado: {rotulo} -> DM de {cfg['email']}]")
        except notificador_chat.ErroDeEnvio as e:
            falhas.append(f"{rotulo}: {e}")
            print(f"[FALHOU: {rotulo}: {e}]")

    if falhas:
        sys.exit("Heads que não receberam -> " + "; ".join(falhas))


if __name__ == "__main__":
    main()
