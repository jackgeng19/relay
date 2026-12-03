FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
COPY evals ./evals
RUN pip install --no-cache-dir ".[otlp]"
ENV RELAY_DB=/data/relay.db
VOLUME ["/data"]
EXPOSE 8000
CMD ["relay", "serve", "--db", "/data/relay.db", "--host", "0.0.0.0", "--port", "8000", \
     "--audit", "/data/audit.jsonl", "--traces", "/data/traces.jsonl"]
