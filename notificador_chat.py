"""
Envio de mensagem para o Google Chat (e, durante a convivência, também para o Slack).

Este módulo é o ponto único de envio das automações que antes postavam no Slack.
A ideia é que ele seja COPIADO (não importado de um serviço central) em cada repo
que precisa avisar alguma coisa — painel de tarefas, Diária, Brabo Analytics,
SendFlow. Um relay central seria um ponto único de falha justamente nos alertas.

Variáveis de ambiente:
    GCHAT_WEBHOOK_URL     webhook de entrada do espaço do Google Chat
                          (https://chat.googleapis.com/v1/spaces/.../messages?key=...&token=...)
    SLACK_WEBHOOK_URL     opcional, convivência: incoming webhook do Slack
    SLACK_BOT_TOKEN       opcional, convivência: bot token (xoxb-...)
    SLACK_CHANNEL         opcional, convivência: canal do bot token
    NOTIFICADOR_DESTINOS  opcional: "chat", "slack" ou "chat,slack".
                          Sem isso, manda para todos os destinos configurados.
    GCHAT_LIMITE_CARACTERES  opcional: corta a mensagem em pedaços com no máximo
                          esse tanto de caracteres, só por legibilidade.

Limite do Google Chat: 32.000 BYTES por mensagem, contando o corpo inteiro
(os "4.096 caracteres" que circulam na internet são de 2021 e não valem mais).
Acima disso a API manda dividir em várias mensagens — é o que este módulo faz.
"""
from __future__ import annotations

import os
import re
import time

import requests

LIMITE_BYTES = 30_000           # margem sobre os 32.000 oficiais
TENTATIVAS = 3
ESPERA_BASE_S = 2
PREFIXO_CITACAO = "⤷ "          # o Chat não tem citação; o ">" do Slack viraria texto cru


class ErroDeEnvio(RuntimeError):
    """Nenhum destino aceitou a mensagem."""


def _destinos_pedidos() -> set[str] | None:
    bruto = (os.environ.get("NOTIFICADOR_DESTINOS") or "").strip().lower()
    if not bruto:
        return None
    return {p.strip() for p in bruto.split(",") if p.strip()}


def destinos_configurados(apenas: list[str] | None = None) -> list[str]:
    """Para onde este processo consegue mandar, considerando env e NOTIFICADOR_DESTINOS.

    `apenas` restringe ainda mais a lista — serve para quem tem renderização
    própria por destino (a Diária, que monta blocks para o Slack e texto para o
    Chat) e por isso chama o envio uma vez para cada um.
    """
    pedidos = _destinos_pedidos()
    destinos = []
    if os.environ.get("GCHAT_WEBHOOK_URL"):
        destinos.append("chat")
    if os.environ.get("SLACK_WEBHOOK_URL") or (
        os.environ.get("SLACK_BOT_TOKEN") and os.environ.get("SLACK_CHANNEL")
    ):
        destinos.append("slack")
    if pedidos is not None:
        destinos = [d for d in destinos if d in pedidos]
    if apenas is not None:
        destinos = [d for d in destinos if d in apenas]
    return destinos


def de_mrkdwn_slack(texto: str) -> str:
    """Converte o mrkdwn do Slack para o markup do Google Chat.

    O que já é igual nos dois: *negrito*, _itálico_, ~tachado~, `código` e o
    link <url|texto>. O que muda:
      - o Slack exige escapar & < > ; o Chat não decodifica &amp; &lt; &gt;
        (apareceria "&amp;" na tela), então desfazemos o escape;
      - o Slack tem citação com ">" no começo da linha; o Chat não tem.
    """
    linhas = []
    for linha in (texto or "").splitlines():
        if linha.startswith(">"):
            linha = PREFIXO_CITACAO + linha[1:].lstrip()
        linhas.append(linha)
    saida = "\n".join(linhas)
    return saida.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def para_markdown_app(texto: str) -> str:
    """Converte o markup do webhook do Chat para o MARKDOWN do app de Chat.

    São linguagens diferentes, e isso não está escrito em lugar nenhum óbvio:
    o webhook usa o markup antigo do Chat (*negrito*) e os apps de Chat novos
    usam Markdown padrão (**negrito**). Testado na prática em 11/12/2026.

    O que muda:
      - negrito vira dois asteriscos;
      - bolinha "• " vira item de lista markdown "- ". Sem isso o Chat trata a
        quebra de linha simples como continuação do parágrafo e a lista inteira
        sai grudada numa linha só;
      - entra uma linha em branco antes da lista, senão ela gruda na linha
        anterior pelo mesmo motivo.
    """
    # Negrito: *x* -> **x**, sem mexer no que já tem dois asteriscos.
    texto = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"**\1**", texto or "")

    saida: list[str] = []
    for linha in texto.splitlines():
        eh_item = linha.startswith("• ")
        if eh_item:
            linha = "- " + linha[2:]
            # Lista precisa de linha em branco antes, mas só na primeira da série.
            if saida and saida[-1].strip() and not saida[-1].startswith("- "):
                saida.append("")
        saida.append(linha)
    return "\n".join(saida)


def dividir(texto: str, limite_bytes: int = LIMITE_BYTES, limite_caracteres: int = 0) -> list[str]:
    """Quebra o texto em mensagens que o Chat aceita, sempre em fim de linha."""
    if limite_caracteres <= 0:
        limite_caracteres = int(os.environ.get("GCHAT_LIMITE_CARACTERES") or 0)
    pedacos: list[str] = []
    atual: list[str] = []

    def _cabe(linhas: list[str], nova: str) -> bool:
        candidato = "\n".join(linhas + [nova])
        if len(candidato.encode("utf-8")) > limite_bytes:
            return False
        if limite_caracteres and len(candidato) > limite_caracteres:
            return False
        return True

    for linha in (texto or "").splitlines() or [""]:
        if atual and not _cabe(atual, linha):
            pedacos.append("\n".join(atual))
            atual = []
        if not _cabe([], linha):
            # linha sozinha estoura o limite: corta no bruto, respeitando bytes
            bruto = linha.encode("utf-8")
            while bruto:
                pedacos.append(bruto[:limite_bytes].decode("utf-8", "ignore"))
                bruto = bruto[limite_bytes:]
            continue
        atual.append(linha)
    if atual:
        pedacos.append("\n".join(atual))
    return pedacos or [""]


def _post_com_retry(url: str, **kwargs) -> requests.Response:
    """POST que insiste em 429 e 5xx — o Chat limita por espaço e por app."""
    ultimo_erro: Exception | None = None
    for tentativa in range(1, TENTATIVAS + 1):
        try:
            r = requests.post(url, timeout=30, **kwargs)
            if r.status_code == 429 or r.status_code >= 500:
                espera = float(r.headers.get("Retry-After") or ESPERA_BASE_S * tentativa)
                if tentativa < TENTATIVAS:
                    time.sleep(espera)
                    continue
            return r
        except requests.RequestException as e:
            ultimo_erro = e
            if tentativa < TENTATIVAS:
                time.sleep(ESPERA_BASE_S * tentativa)
    raise ErroDeEnvio(f"falha de rede ao postar: {ultimo_erro}")


def _enviar_chat(texto: str, thread_key: str = "", webhook: str = "") -> None:
    # `webhook` manda para um espaco especifico em vez do espaco geral do
    # GCHAT_WEBHOOK_URL. Serve para quem tem um destino por setor.
    url = webhook or os.environ["GCHAT_WEBHOOK_URL"]
    if thread_key:
        juncao = "&" if "?" in url else "?"
        url = (f"{url}{juncao}threadKey={requests.utils.quote(thread_key)}"
               "&messageReplyOption=REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD")
    for pedaco in dividir(texto):
        r = _post_com_retry(url, json={"text": pedaco},
                            headers={"Content-Type": "application/json; charset=UTF-8"})
        if r.status_code >= 300:
            raise ErroDeEnvio(f"Google Chat recusou o envio: {r.status_code} {r.text[:300]}")


def _enviar_slack(texto: str) -> None:
    webhook = os.environ.get("SLACK_WEBHOOK_URL")
    if webhook:
        r = _post_com_retry(webhook, json={"text": texto})
        if r.status_code != 200 or r.text != "ok":
            raise ErroDeEnvio(f"Slack recusou o envio: {r.status_code} {r.text[:200]}")
        return
    r = _post_com_retry(
        "https://slack.com/api/chat.postMessage",
        headers={"Authorization": f"Bearer {os.environ['SLACK_BOT_TOKEN']}"},
        json={"channel": os.environ["SLACK_CHANNEL"], "text": texto},
    )
    dados = r.json() if r.content else {}
    if not dados.get("ok"):
        raise ErroDeEnvio(f"Slack recusou o envio: {dados.get('error') or r.status_code}")


def enviar(texto: str, *, thread_key: str = "", converter_mrkdwn: bool = True,
           destinos: list[str] | None = None, webhook: str = "") -> list[str]:
    """Manda a mensagem para todos os destinos configurados.

    Devolve a lista de destinos que aceitaram. Levanta ErroDeEnvio se nenhum
    destino está configurado, ou se algum configurado falhou — durante a
    convivência é importante saber que o Slack parou de receber, não só o Chat.

    `destinos=["chat"]` força um destino só, para quem monta a mensagem de um
    jeito diferente em cada um e chama este envio uma vez por destino.
    """
    if webhook:
        # Envio dirigido: nao passa pela descoberta de destinos, que olha so o
        # GCHAT_WEBHOOK_URL geral, e nunca duplica no Slack.
        _enviar_chat(de_mrkdwn_slack(texto) if converter_mrkdwn else texto, thread_key, webhook)
        return ["chat"]
    destinos = destinos_configurados(apenas=destinos)
    if not destinos:
        raise ErroDeEnvio(
            "Nenhum destino configurado: defina GCHAT_WEBHOOK_URL (Google Chat) "
            "ou SLACK_WEBHOOK_URL / SLACK_BOT_TOKEN+SLACK_CHANNEL."
        )
    enviados, falhas = [], []
    for destino in destinos:
        try:
            if destino == "chat":
                _enviar_chat(de_mrkdwn_slack(texto) if converter_mrkdwn else texto, thread_key)
            else:
                _enviar_slack(texto)
            enviados.append(destino)
        except ErroDeEnvio as e:
            falhas.append(f"{destino}: {e}")
    if falhas:
        raise ErroDeEnvio("; ".join(falhas) + (f" (enviado em: {', '.join(enviados)})" if enviados else ""))
    return enviados
