FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    KIRANA_DB_PATH=/tmp/kirana.db KIRANA_DRAFTS_DIR=/tmp/kirana-drafts
WORKDIR /app
COPY requirements-cloud.txt ./
RUN python -m pip install --no-cache-dir -r requirements-cloud.txt
COPY pyproject.toml README.md ./
COPY src ./src
RUN python -m pip install --no-cache-dir --constraint requirements-cloud.txt '.[cloud,ui]' \
    && python -m pip check \
    && rm -rf /app/src
USER 10001:10001
EXPOSE 8080
CMD ["sh", "-c", "exec python -m uvicorn kirana.web:create_app --factory --host 0.0.0.0 --port ${PORT:-8080} --workers 1 --no-access-log"]
