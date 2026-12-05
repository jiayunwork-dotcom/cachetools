"""Example: revoking cached authorization decisions.

Run with:

    python examples/revocations.py

This shows how a single ``RevocationScope`` can retire stale
authorization decisions cached by both a module-level ``cached``
function and per-instance ``cachedmethod`` methods once the
underlying permissions change.

"""

from cachetools import (
    LRUCache,
    TTLCache,
    RevocationScope,
    RevokedDecision,
    cached,
    cachedmethod,
)


# One scope is shared by every cache that stores decisions which may
# have to be retired together.
scope = RevocationScope()


@cached(LRUCache(maxsize=128), revocations=scope)
def is_allowed(subject, action):
    """Module-level policy function with revocable decisions."""
    print(f"[function] evaluating {subject!r} / {action!r}")
    return action == "read"


class PolicyService:
    """Per-instance policy methods with revocable decisions."""

    def __init__(self, name):
        self.name = name
        # A TTLCache keeps its normal expiry behavior for decisions
        # that have not been explicitly revoked.
        self.cache = TTLCache(maxsize=128, ttl=300)

    @cachedmethod(lambda self: self.cache, revocations=scope)
    def is_allowed(self, subject, action):
        print(
            f"[method {self.name}] evaluating {subject!r} / {action!r}"
        )
        return action in ("read", "write")


def main():
    service = PolicyService("primary")

    # First calls evaluate; subsequent identical calls are served from
    # the per-subject caches and print nothing.
    assert is_allowed("alice", "read")
    is_allowed("alice", "read")
    assert service.is_allowed("alice", "read")
    service.is_allowed("alice", "read")

    # Different subjects never share decisions.
    assert not is_allowed("bob", "write")

    # Permissions for "alice" change: retire every decision about her
    # in the function cache and every method instance's cache at once.
    print('invalidating decisions for "alice"')
    assert scope.invalidate("alice") is None

    # These calls must evaluate again.
    assert is_allowed("alice", "read")
    assert service.is_allowed("alice", "read")

    # "bob" was not invalidated, so this is still served from cache.
    assert not is_allowed("bob", "write")

    # cache_clear() revokes all decisions of one function or method
    # instance, regardless of subject.
    is_allowed.cache_clear()
    PolicyService.is_allowed.cache_clear(service)

    # If a slow callback is still running when its subject is revoked,
    # its result is neither cached nor delivered: the awaiting caller
    # receives RevokedDecision and can retry to get a fresh decision.
    # The helper below shows the recommended call pattern.
    def checked(subject, action):
        try:
            return is_allowed(subject, action)
        except RevokedDecision:
            # the rule changed while the old decision was in flight
            return is_allowed(subject, action)

    assert checked("dave", "read")

    print("ok")


if __name__ == "__main__":
    main()
