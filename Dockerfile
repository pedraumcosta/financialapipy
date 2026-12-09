FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    # Where each gunicorn worker keeps its metrics, for /metrics to add up.
    PROMETHEUS_MULTIPROC_DIR=/tmp/metrics

WORKDIR /app

# Dependencies first: this layer is rebuilt only when they change. The lock
# file names every package, direct or not, with the hash of each file that
# may be installed for it; pip refuses anything else.
COPY requirements.lock .
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

COPY manage.py gunicorn.conf.py ./
COPY financial_services financial_services
COPY accounts accounts

# The metrics directory has to exist before anything imports the application.
# A numeric id: Kubernetes can only check `runAsNonRoot` against a number.
RUN useradd --system --no-create-home --uid 10001 app && mkdir -p /tmp/metrics && chown app /tmp/metrics

# The static files of the admin and the browsable API, hashed and compressed.
# The key is used for this command only and is not kept in the image.
RUN SECRET_KEY=only-for-collectstatic python manage.py collectstatic --noinput \
    && rm -f /tmp/metrics/*

USER 10001

EXPOSE 8000

# Migrations are not run here: with several replicas they would race. Run
# `python manage.py migrate` once per release, before the new containers start.
# Workers, address and logging are in gunicorn.conf.py.
CMD ["gunicorn", "financial_services.wsgi:application"]
