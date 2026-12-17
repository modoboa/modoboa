# Production image, published on ghcr.io/modoboa/modoboa by the CI.
#
# It installs the wheel and the constraints file the CI tested, taken from the
# "dist" build context:
#   docker build -f docker/prod/Dockerfile --build-context dist=dist -t modoboa .
#
# See docker/prod/entrypoint.sh for the available roles and
# docker/prod/settings.py for the environment variables.

FROM python:3.14-slim AS build

RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev librrd-dev
COPY --from=dist *.whl constraints.txt /dist/
RUN python -m venv /opt/modoboa \
    && /opt/modoboa/bin/pip install --no-cache-dir -c /dist/constraints.txt \
        "$(echo /dist/*.whl)[postgresql]" gunicorn==27.0.1

FROM python:3.14-slim

LABEL org.opencontainers.image.source="https://github.com/modoboa/modoboa"

ENV PATH="/opt/modoboa/bin:$PATH" PYTHONUNBUFFERED=1

# The rrdtool and openssl binaries are called by Modoboa
RUN apt-get update \
    && apt-get install -y --no-install-recommends libmagic1 openssl rrdtool \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 1000 --home-dir /srv/modoboa --shell /usr/sbin/nologin modoboa
COPY --from=build /opt/modoboa /opt/modoboa

WORKDIR /srv/modoboa
RUN django-admin startproject instance .
COPY docker/prod/entrypoint.sh docker/prod/init.py docker/prod/render.py ./
COPY docker/prod/settings.py instance/settings.py
# Throwaway values: collectstatic needs the settings, not the services
RUN python render.py settings.py instance/base.py \
    && python render.py urls.py instance/urls.py \
    && MODOBOA_HOSTNAME=build SECRET_KEY=build OIDC_RSA_PRIVATE_KEY=build \
        DOVEADM_API_KEY=build DATABASE_URL=sqlite://:memory: \
        python manage.py collectstatic --noinput \
    && install -d -o modoboa -g modoboa frontend media public webmail_attachments \
        /var/lib/dkim /var/lib/modoboa /var/lib/modoboa/pdf_credentials

USER modoboa
EXPOSE 8000 9999
ENTRYPOINT ["/srv/modoboa/entrypoint.sh"]
CMD ["api"]
