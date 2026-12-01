FROM python:3.13-slim-bookworm
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
WORKDIR /app
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/pip pip install -r requirements.txt
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && PLAYWRIGHT_DOWNLOAD_CONNECTION_TIMEOUT=120000 python -m playwright install --with-deps --no-shell chromium \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 pwuser
COPY x5.py worker.py planning.py receipts.py operations.py telegram_bot.py rules.json ./
COPY phone_login.py phone_login.html login_controls.py grafana_entry.html ./
USER pwuser
ENTRYPOINT ["python", "/app/worker.py"]
CMD ["--schedule"]
