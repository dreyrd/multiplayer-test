# ─── Nginx Alpine — imagem mínima para servir o HTML estático ─────────────────
FROM nginx:alpine

LABEL description="Frontend estático do jogo — Nginx"

# Substitui a config padrão do Nginx pela customizada
COPY nginx.conf /etc/nginx/conf.d/default.conf

# Copia o jogo para o diretório servido pelo Nginx
COPY index.html /usr/share/nginx/html/index.html

EXPOSE 80

# Nginx já tem CMD definido na imagem base (daemon off)
