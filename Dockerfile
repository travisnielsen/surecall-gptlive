FROM node:24-slim AS operator-build
WORKDIR /app/src/web
COPY src/web/package.json src/web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY src/web/operator.js src/web/phone.mjs ./
RUN npm run build

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN pip install --no-cache-dir uv && uv sync --locked --no-dev --no-install-project
COPY src ./src
COPY --from=operator-build /app/src/web/dist/operator.js ./src/web/dist/operator.js
ENV PYTHONPATH=/app/src PATH="/app/.venv/bin:$PATH"
RUN useradd --system --uid 10001 app
USER 10001
EXPOSE 8000
CMD ["uvicorn", "surecall_backend.api.app:app_from_environment", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
