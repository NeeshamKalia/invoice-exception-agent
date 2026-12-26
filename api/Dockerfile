FROM python:3.11-slim
COPY --from=ghcr.io/astral-sh/uv:0.12.0 /uv /bin/uv
WORKDIR /srv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PATH="/srv/.venv/bin:$PATH" PYTHONUNBUFFERED=1
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra aws --no-install-project
COPY app app
COPY data data
COPY evals evals
# The search model ships in the image, so containers start without a download.
RUN python -c "from app.retrieval import _embedder; list(_embedder().embed(['warm']))" \
 && useradd --system --uid 10001 app && mkdir -p .files && chown app .files
USER app
EXPOSE 8100
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8100", "--proxy-headers"]
