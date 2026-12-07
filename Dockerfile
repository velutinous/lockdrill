# Lockdrill CLI image. Two ways to use it:
#  1. against a disposable PostgreSQL service (see compose.yaml):  --dsn-env LOCKDRILL_DSN
#  2. starting its own PostgreSQL containers: mount the Docker socket (-v /var/run/docker.sock:/var/run/docker.sock)
FROM python:3.13-slim

ARG PG_CLIENT=17
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gnupg docker.io \
 && install -d /usr/share/postgresql-common/pgdg \
 && curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
 && . /etc/os-release \
 && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt ${VERSION_CODENAME}-pgdg main" > /etc/apt/sources.list.d/pgdg.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends postgresql-client-${PG_CLIENT} \
 && apt-get purge -y curl gnupg && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

WORKDIR /src
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY src ./src
RUN pip install --no-cache-dir . && rm -rf /src

RUN useradd --create-home lockdrill
USER lockdrill
WORKDIR /work
COPY --chown=lockdrill examples /work/examples
ENTRYPOINT ["lockdrill"]
CMD ["--help"]
