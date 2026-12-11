"""
Mensagem direta pelo app de Chat "Painel de Tarefas".

POR QUE ESTE ARQUIVO EXISTE, SE JA TEM O notificador_chat.py
O notificador_chat manda para ESPAÇOS, por webhook de entrada. Webhook não manda
mensagem direta: ele é preso a um espaço e todo mundo que está lá vê. Para cair
no privado de uma pessoa é preciso um app de Chat com conta de serviço, que é o
que este módulo faz. Os dois convivem: a mensagem geral do time continua indo
por webhook, o aviso por head vai por DM.

A RECEITA (achada na tentativa e erro em 11/12/2026, não está óbvia na doc)
São DUAS autenticações diferentes com a MESMA chave:
  1. Abrir a conversa: autentica COMO A PESSOA (delegação em todo o domínio,
     escopo chat.spaces.create) e chama spaces:setup com
     {"space": {"spaceType": "DIRECT_MESSAGE", "singleUserBotDm": true}}.
     Sem o singleUserBotDm o Google responde 400 achando que você quer uma DM
     entre duas pessoas. Só com a chave do app responde 403: o método não aceita
     conta de serviço, tem que ser usuário.
  2. Mandar a mensagem: autentica COMO O APP (a mesma chave, sem impersonar,
     escopo chat.bot) e chama spaces/{id}/messages.
O passo 1 é idempotente: chamado de novo devolve a mesma conversa, então pode
rodar todo dia sem criar nada duplicado.

PRÉ-REQUISITOS fora do código (se alguém reclamar que não recebe, é um destes):
  - a pessoa tem que estar na Visibilidade do app no console do Google Cloud
    (projeto brabo-chat-bot > Google Chat API > Configuração);
  - a conta de serviço tem que estar na Delegação em todo o domínio no Admin,
    com o escopo chat.spaces.create.

Variáveis de ambiente (uma das duas):
    GCHAT_SERVICE_ACCOUNT_B64    chave JSON da conta de serviço em base64.
                                 É o formato usado no EasyPanel, porque o JSON
                                 cru tem quebra de linha e quebraria o editor.
    GCHAT_SERVICE_ACCOUNT_FILE   caminho do JSON. Serve para rodar na máquina.
"""
from __future__ import annotations

import base64
import binascii
import json
import os

import google.auth.transport.requests
from google.auth.exceptions import GoogleAuthError
from google.oauth2 import service_account

from notificador_chat import ErroDeEnvio

API = "https://chat.googleapis.com/v1"
ESCOPO_ABRIR = "https://www.googleapis.com/auth/chat.spaces.create"
ESCOPO_APP = "https://www.googleapis.com/auth/chat.bot"


def _dados_da_chave() -> dict | None:
    """Lê a chave da conta de serviço. Devolve None se não houver nenhuma."""
    bruto = (os.environ.get("GCHAT_SERVICE_ACCOUNT_B64") or "").strip()
    if bruto:
        try:
            return json.loads(base64.b64decode(bruto))
        except (binascii.Error, ValueError, UnicodeDecodeError) as e:
            raise ErroDeEnvio(f"GCHAT_SERVICE_ACCOUNT_B64 não decodifica: {e}") from e
    caminho = (os.environ.get("GCHAT_SERVICE_ACCOUNT_FILE") or "").strip()
    if caminho:
        if not os.path.exists(caminho):
            raise ErroDeEnvio(f"GCHAT_SERVICE_ACCOUNT_FILE aponta para um arquivo que não existe: {caminho}")
        with open(caminho, encoding="utf-8") as f:
            return json.load(f)
    return None


def configurado() -> bool:
    return bool((os.environ.get("GCHAT_SERVICE_ACCOUNT_B64") or "").strip()
                or (os.environ.get("GCHAT_SERVICE_ACCOUNT_FILE") or "").strip())


def _sessao(escopos: list[str], como: str = ""):
    dados = _dados_da_chave()
    if not dados:
        raise ErroDeEnvio(
            "Nenhuma chave de conta de serviço configurada. "
            "Defina GCHAT_SERVICE_ACCOUNT_B64 (EasyPanel) ou GCHAT_SERVICE_ACCOUNT_FILE (local)."
        )
    try:
        cred = service_account.Credentials.from_service_account_info(dados, scopes=escopos)
        if como:
            cred = cred.with_subject(como)
        return google.auth.transport.requests.AuthorizedSession(cred)
    except (GoogleAuthError, ValueError) as e:
        raise ErroDeEnvio(f"Chave da conta de serviço inválida: {e}") from e


def _erro_da_resposta(r) -> str:
    try:
        return json.loads(r.text).get("error", {}).get("message", r.text[:300])
    except ValueError:
        return r.text[:300]


def abrir_dm(email: str) -> str:
    """Garante que a conversa entre o app e a pessoa existe. Devolve o id dela."""
    s = _sessao([ESCOPO_ABRIR], como=email)
    r = s.post(f"{API}/spaces:setup",
               json={"space": {"spaceType": "DIRECT_MESSAGE", "singleUserBotDm": True}},
               timeout=30)
    if r.status_code != 200:
        msg = _erro_da_resposta(r)
        if r.status_code in (401, 403):
            # Quase sempre é um dos dois pré-requisitos de fora do código.
            msg += (" | confira se a pessoa está na Visibilidade do app e se a conta "
                    "de serviço tem o escopo chat.spaces.create na delegação do Admin")
        raise ErroDeEnvio(f"não consegui abrir a conversa com {email}: HTTP {r.status_code}: {msg}")
    return r.json()["name"]


def enviar_dm(email: str, texto: str) -> str:
    """Abre (ou reaproveita) a conversa com a pessoa e manda o texto nela."""
    espaco = abrir_dm(email)
    s = _sessao([ESCOPO_APP])
    r = s.post(f"{API}/{espaco}/messages", json={"text": texto}, timeout=30)
    if r.status_code != 200:
        raise ErroDeEnvio(f"não consegui mandar para {email} ({espaco}): "
                          f"HTTP {r.status_code}: {_erro_da_resposta(r)}")
    return r.json()["name"]
