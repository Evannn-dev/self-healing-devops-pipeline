FROM docker:27-cli

RUN apk add --no-cache python3

WORKDIR /healer
COPY watcher.py ./

ENV PYTHONUNBUFFERED=1
EXPOSE 9101

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD wget -qO- http://127.0.0.1:9101/healthz >/dev/null || exit 1

CMD ["python3", "watcher.py"]
