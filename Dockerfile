# Novare's container image. docs/docker-compose.md says how to run it.
FROM ghcr.io/astral-sh/uv:0.11.23@sha256:d0a0a753ab981624b49c97abc98821c1c09f4ca69d1ef5cee69c501be3d88479 AS uv

FROM python:3.13-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS base

FROM base AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /src
# The versions in uv.lock, on the image's own Python
ENV UV_PROJECT_ENVIRONMENT=/opt/novare UV_PYTHON=/usr/local/bin/python3 UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1
# The dependencies get a layer of their own, so a source change doesn't install them again
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY README.md LICENSE ./
COPY src src
RUN uv sync --locked --no-dev --no-editable

FROM base
# Links the published image to this repo
LABEL org.opencontainers.image.source=https://github.com/hwwilliams/novare \
    org.opencontainers.image.licenses=GPL-3.0-or-later
RUN apt-get update \
    && apt-get install --yes --no-install-recommends git openssh-client tzdata \
    && rm -rf /var/lib/apt/lists/*
# SSH finds the account's keys through its home, and Git and Ansible need the account to exist
RUN groupadd --gid 1000 novare \
    && useradd --uid 1000 --gid 1000 --home-dir /var/lib/novare --shell /bin/sh novare \
    && install -d -o novare -g novare -m 0700 /var/lib/novare /var/lib/novare/data /var/lib/novare/.ssh
COPY --from=build /opt/novare /opt/novare
ENV PATH=/opt/novare/bin:$PATH \
    LANG=C.UTF-8 \
    NOVARE_SETTINGS=/etc/novare/novare.toml
USER 1000:1000
WORKDIR /var/lib/novare
ENTRYPOINT ["novare"]
CMD ["serve"]
