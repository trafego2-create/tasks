FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends cron \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Cron (America/Sao_Paulo = UTC-3, logo 09:30 BRT = 12:30 UTC):
#   - visão geral de todos os setores, no espaço do time: segunda e sexta, 09:30
#   - aviso de cada head, na mensagem direta dele: de segunda a sexta, 09:00
# O aviso por head vem primeiro, 09:00, pra o head já estar ciente quando a
# mensagem geral cair no espaço do time às 09:30. Horário pedido pelo Mateus
# em 14/12/2026. A meia hora de diferença também evita as duas rodadas
# baterem no ClickUp juntas.
# Sábado e domingo ficam de fora de propósito: é tarefa de trabalho.
# /etc/cron.d/ exige o campo "usuário" na linha
# O cron roda com PATH mínimo (/usr/bin:/bin) e não acha o python (em /usr/local/bin),
# então o caminho absoluto é resolvido no build.
RUN PY="$(command -v python)" \
    && echo "30 12 * * 1,5 root cd /app && $PY tarefas_atrasadas.py >> /var/log/painel.log 2>&1" > /etc/cron.d/painel-tarefas \
    && echo "00 12 * * 1-5 root cd /app && $PY tarefas_por_head.py >> /var/log/painel.log 2>&1" >> /etc/cron.d/painel-tarefas \
    && chmod 0644 /etc/cron.d/painel-tarefas \
    && cat /etc/cron.d/painel-tarefas

# Exporta as variáveis de ambiente do container para o cron conseguir lê-las
CMD ["bash", "-c", "printenv > /etc/environment && cron -f"]
