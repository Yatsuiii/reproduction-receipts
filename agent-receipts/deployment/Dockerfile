FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 AR_HOME=/data
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY agent_receipts/ ./agent_receipts/
RUN pip install --no-cache-dir ".[selfhost]" && groupadd --gid 10001 receipt && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin receipt && mkdir /data && chown receipt:receipt /data
USER 10001:10001
EXPOSE 8765
ENTRYPOINT ["python", "-m", "agent_receipts.selfhost"]
CMD ["serve", "--host", "0.0.0.0"]
