# Settings for gunicorn, read from the working directory when it starts.
import os

bind = '0.0.0.0:8000'
workers = int(os.environ.get('WEB_CONCURRENCY', '3'))
accesslog = '-'


def child_exit(server, worker):
    # With several worker processes, each keeps its metrics in files under
    # PROMETHEUS_MULTIPROC_DIR. When one exits, its live gauges are dropped
    # so that a dead worker is not counted for ever.
    if os.environ.get('PROMETHEUS_MULTIPROC_DIR'):
        from prometheus_client import multiprocess

        multiprocess.mark_process_dead(worker.pid)
