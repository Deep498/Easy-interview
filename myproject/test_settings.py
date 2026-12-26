"""Offline checks and tests: manage.py test myapp --settings=myproject.test_settings."""
import os
from unittest.mock import patch

# Import the real configuration without loading .env or parsing a production DSN.
with patch('dotenv.load_dotenv'), patch.dict(os.environ, {
    'DATABASE_URL': 'sqlite:///:memory:',
    'SECRET_KEY': 'offline-tests-only',
    'AWS_ACCESS_KEY_ID': 'test-access',
    'AWS_SECRET_ACCESS_KEY': 'test-secret',
    'AWS_ENDPOINT_URL_S3': 'https://objects.invalid',
    'AWS_REGION': 'us-east-1',
    'AWS_STORAGE_BUCKET_NAME': 'test-media',
    'DEBUG': 'True',
    'SECURE_SSL_REDIRECT': 'False',
    'GEMINI_API_KEY': '',
    'BREVO_API_KEY': '',
}):
    from .settings import *  # noqa: F403

DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}
STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
    'staticfiles': STORAGES['staticfiles'],
}
EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
