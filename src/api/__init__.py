"""Пакет клиентов API Shafa.ua."""

from src.api.shafa_graphql import (
    ShafaApiError,
    ShafaAuthError,
    ShafaGraphQLClient,
    ShafaGraphQLError,
    ShafaRateLimitError,
    format_graphql_errors,
)

__all__ = [
    "ShafaApiError",
    "ShafaAuthError",
    "ShafaGraphQLClient",
    "ShafaGraphQLError",
    "ShafaRateLimitError",
    "format_graphql_errors",
]
