# NOTE: not yet built or tested; verify before relying on it.
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends libreoffice-writer fonts-dejavu tini \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

RUN useradd --create-home app
USER app
ENV FILECONV_WORK_DIR=/tmp/fileconv

EXPOSE 8000
# tini reaps LibreOffice children. Bind to all interfaces inside the container;
# publish the port on 127.0.0.1 only (-p 127.0.0.1:8000:8000) or set FILECONV_API_KEY.
ENTRYPOINT ["tini", "--"]
CMD ["fileconv", "serve", "--host", "0.0.0.0"]
