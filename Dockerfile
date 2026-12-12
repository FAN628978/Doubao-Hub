FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir uv==0.10.12
WORKDIR /srv/hub
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra s3 --no-install-project
COPY *.py *.md index.html LICENSE ./
COPY static ./static
COPY migrations ./migrations
COPY agent ./agent
RUN useradd --create-home --uid 10001 hub && mkdir /data && chown hub:hub /data
USER hub
ENV HUB_DATA=/data HUB_HOST=0.0.0.0 PATH="/srv/hub/.venv/bin:${PATH}"
EXPOSE 8771
CMD ["uvicorn","hub:app","--host","0.0.0.0","--port","8771","--no-proxy-headers","--no-access-log"]
