"""Request/response DTOs. Separate from the domain on purpose: the wire format
can evolve without dragging the domain model with it, and a domain object is
never serialised wholesale into a response by accident."""
