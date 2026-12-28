"""Match PostgreSQL errors by driver metadata, never by localized messages."""


def is_unique_violation(error: BaseException, constraint: str) -> bool:
    """SQLAlchemy wraps asyncpg's exception in its DBAPI adapter."""
    original = getattr(error, "orig", error)
    cause = original.__cause__ or original
    return (
        getattr(cause, "sqlstate", None) == "23505"
        and getattr(cause, "constraint_name", None) == constraint
    )
