"""HTTP interface layer. Depends on the application layer; never on the domain
internals. Routes translate HTTP into service calls and services' results into
DTOs -- no business rules live here."""

from ledgermind.api.app import create_app

__all__ = ["create_app"]
