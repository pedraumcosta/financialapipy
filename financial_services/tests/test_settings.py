import runpy

import pytest
from django.core.exceptions import ImproperlyConfigured

from financial_services import settings

ENVIRONMENT_VARIABLES = ('DEBUG', 'SECRET_KEY', 'ALLOWED_HOSTS')


def load_settings(monkeypatch, **environment):
    """Run settings.py against the given environment and return its globals."""
    for name in ENVIRONMENT_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    return runpy.run_path(settings.__file__)


def test_refuses_to_start_without_a_secret_key(monkeypatch):
    with pytest.raises(ImproperlyConfigured, match='SECRET_KEY is not set'):
        load_settings(monkeypatch)


def test_debug_falls_back_to_a_key_that_check_deploy_flags(monkeypatch):
    loaded = load_settings(monkeypatch, DEBUG='1')

    assert loaded['DEBUG'] is True
    assert loaded['SECRET_KEY'].startswith('django-insecure-')


def test_reads_the_secret_key_and_hosts_from_the_environment(monkeypatch):
    loaded = load_settings(
        monkeypatch,
        SECRET_KEY='from-the-environment',
        ALLOWED_HOSTS='api.example.com, example.com',
    )

    assert loaded['DEBUG'] is False
    assert loaded['SECRET_KEY'] == 'from-the-environment'
    assert loaded['ALLOWED_HOSTS'] == ['api.example.com', 'example.com']


def test_debug_stays_off_for_values_that_are_not_clearly_true(monkeypatch):
    loaded = load_settings(monkeypatch, DEBUG='false', SECRET_KEY='from-the-environment')

    assert loaded['DEBUG'] is False
