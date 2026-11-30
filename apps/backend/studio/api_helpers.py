from contextlib import contextmanager

from django.db import connection, transaction
from rest_framework.exceptions import ParseError, ValidationError


@contextmanager
def consistent_read():
    """Serve every query of one response from a single PostgreSQL snapshot."""
    nested = connection.in_atomic_block
    with transaction.atomic():
        if not nested:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        yield


def _messages(value):
    if isinstance(value, dict):
        return [message for item in value.values() for message in _messages(item)]
    if isinstance(value, list):
        return [message for item in value for message in _messages(item)]
    return [str(value)]


def field_errors(exc):
    """Normalize parse and validation errors to {field: [message, ...]}."""
    if isinstance(exc, ParseError):
        return ValidationError({"non_field_errors": [str(exc.detail)]})
    detail = exc.detail if isinstance(exc.detail, dict) else {"non_field_errors": exc.detail}
    return ValidationError({str(key): _messages(value) for key, value in detail.items()})


# Every public 400 uses the published FieldErrors shape, including malformed JSON and unknown fields.
class FieldErrorBodies:
    def handle_exception(self, exc):
        if isinstance(exc, (ParseError, ValidationError)):
            exc = field_errors(exc)
        return super().handle_exception(exc)
