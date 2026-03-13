# ─── Estágio único: imagem slim do Python 3.12 ───────────────────────────────
FROM python:3.12-slim

# Metadados
LABEL maintainer="Square Battle Arena"
LABEL description="Servidor autoritativo do jogo — FastAPI + Uvicorn"

# Variáveis de ambiente: evita .pyc e mantém logs em tempo real no terminal
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# ── Dependências (camada separada para aproveitar cache do Docker) ────────────
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# ── Código da aplicação ───────────────────────────────────────────────────────
COPY server.py .

# Porta exposta pelo servidor
EXPOSE 8000

# Comando de inicialização: uvicorn sem --reload em produção
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000", "--log-level", "info"]
