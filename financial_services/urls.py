"""
URL configuration for financial_services project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
"""

from django.contrib import admin
from django.urls import include, path

from accounts.observability import metrics
from financial_services.health import healthz

urlpatterns = [
    path('healthz', healthz),
    path('metrics', metrics),
    path('', include('accounts.urls')),
    path('api-auth/', include('rest_framework.urls', namespace='rest_framework')),
    path('admin/', admin.site.urls),
]
