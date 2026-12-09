import os

# Before anything imports prometheus_client: with several processes it keeps
# each one's metrics in files under this directory, and fails on import if
# the directory is not there. A container that mounts an empty /tmp, as the
# Kubernetes manifests do, starts without it.
if os.environ.get('PROMETHEUS_MULTIPROC_DIR'):
    os.makedirs(os.environ['PROMETHEUS_MULTIPROC_DIR'], exist_ok=True)

# Loaded with Django so that @shared_task binds to this app.
from .celery import app as celery_app  # noqa: E402

__all__ = ('celery_app',)
