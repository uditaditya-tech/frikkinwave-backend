# One file for every Python service:
#   docker build --build-arg SERVICE=auth .
# Run `make generate` first. `make images` does.

FROM python:3.13.18-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS build
COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /build
ARG SERVICE

# Packages change rarely and our code often, so they are separate layers.
COPY pyproject.toml uv.lock ./
COPY libs/contracts/pyproject.toml libs/contracts/
COPY libs/service/pyproject.toml libs/service/
COPY services services-all
RUN mkdir services && for file in services-all/*/pyproject.toml; do \
        name=$(basename "$(dirname "$file")"); \
        mkdir "services/$name" && cp "$file" "services/$name/"; \
    done && rm -r services-all
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-workspace \
        --package "$(sed -n 's/^name = "\(.*\)"/\1/p' "services/$SERVICE/pyproject.toml")"

COPY libs libs
COPY services/$SERVICE services/$SERVICE
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable \
        --package "$(sed -n 's/^name = "\(.*\)"/\1/p' "services/$SERVICE/pyproject.toml")"
# exec, so that the program itself receives SIGTERM.
RUN printf '#!/bin/sh\nexec python -m %s "$@"\n' "$(ls "services/$SERVICE/src")" \
        > .venv/bin/service && chmod +x .venv/bin/service

FROM python:3.13.18-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f
# Nothing is installed while running, so a break-in finds no installer.
RUN pip uninstall --yes --root-user-action=ignore pip && useradd --uid 10001 --no-create-home app
COPY --from=build /build/.venv /build/.venv
ENV PATH=/build/.venv/bin:$PATH PYTHONUNBUFFERED=1
USER 10001
ENTRYPOINT ["service"]
