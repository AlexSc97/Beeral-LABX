"""Helpers compartidos de validacion JSON Schema (solo stdlib, sin dependencias extra)."""
from __future__ import annotations

from datetime import datetime
from urllib.parse import urlparse

from jsonschema import FormatChecker


def make_format_checker() -> FormatChecker:
    """FormatChecker con 'date-time' y 'uri' realmente comprobados.

    jsonschema NO valida esos formatos sin paquetes extra (rfc3339-validator, rfc3986-validator):
    un 'date-time' como 2026-13-45T25:61:61Z pasaria. Se registran comprobaciones stdlib para no
    anadir dependencias fuera de las autorizadas.
    """
    fc = FormatChecker()

    @fc.checks("date-time", raises=ValueError)
    def _date_time(value):  # noqa: ANN001
        if not isinstance(value, str):
            return True  # otros tipos los rechaza 'type'
        datetime.strptime(value.replace("Z", "+0000"), "%Y-%m-%dT%H:%M:%S%z" if "." not in value
                          else "%Y-%m-%dT%H:%M:%S.%f%z")
        return True

    @fc.checks("uri", raises=ValueError)
    def _uri(value):  # noqa: ANN001
        if not isinstance(value, str):
            return True
        u = urlparse(value)
        if not u.scheme or not u.netloc or any(ch.isspace() for ch in value):
            raise ValueError(f"URI invalida: {value!r}")
        return True

    return fc