FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies first: this layer is rebuilt only when they change.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY manage.py .
COPY financial_services financial_services
COPY accounts accounts

# The static files of the admin and the browsable API, hashed and compressed.
# The key is used for this command only and is not kept in the image.
RUN SECRET_KEY=only-for-collectstatic python manage.py collectstatic --noinput

RUN useradd --system --no-create-home app
USER app

EXPOSE 8000

# Migrations are not run here: with several replicas they would race. Run
# `python manage.py migrate` once per release, before the new containers start.
CMD ["gunicorn", "financial_services.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "3", "--access-logfile", "-"]
