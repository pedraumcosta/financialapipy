from django.db import DatabaseError, connection
from django.http import JsonResponse


def healthz(request):
    """
    For a load balancer or a container runtime: 200 when this process can
    reach its database, 503 when it cannot. No authentication, and nothing
    in the answer beyond that fact.
    """
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
    except DatabaseError:
        return JsonResponse({'status': 'database unavailable'}, status=503)
    return JsonResponse({'status': 'ok'})
