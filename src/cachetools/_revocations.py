"""Support for revoking cached decisions.

This module implements the machinery behind the ``revocations``
parameter of :func:`cachetools.cached` and
:func:`cachetools.cachedmethod`.  A :class:`RevocationScope` groups an
arbitrary number of decorated functions and method instances, so that
calling :meth:`RevocationScope.invalidate` revokes the cached
decisions for a given subject in all of them at once.

Decisions are cached per subject: every decorated function, and every
decorated method instance, owns its own fixed cache for each subject.
The subject must be the first positional argument of the wrapped
callable and has to be a non-empty string.

"""

import functools
import threading
import weakref

from . import LRUCache, TTLCache
from . import _CacheInfo

__all__ = ("RevocationScope", "RevokedDecision")


class RevokedDecision(RuntimeError):
    """Raised when a decision is revoked before it can be delivered.

    This is raised when a revocation takes place while the underlying
    callback is still running, or while the caller is waiting for such
    a callback to finish.  The revoked result is never cached nor
    returned to the caller; a subsequent call starts a fresh decision.

    """


def _check_subject(subject):
    """Validate a revocation subject."""
    if not isinstance(subject, str) or not subject:
        raise ValueError("subject must be a non-empty string")
    return subject


def _check_scope(scope):
    """Validate a revocation scope."""
    if not isinstance(scope, RevocationScope):
        raise ValueError("revocations must be a RevocationScope instance")
    return scope


# The only cache types supported for per-subject decision caches.
_CACHE_TYPES = (dict, LRUCache, TTLCache)


class _CacheTemplate:
    """Factory for the fixed per-subject caches of one registration."""

    def __init__(self, cache):
        cache_type = type(cache)
        if cache_type is dict:
            self._kind = dict
            self._maxsize = None
        elif cache_type is LRUCache:
            self._kind = LRUCache
            self._maxsize = cache.maxsize
            self._getsizeof = cache.getsizeof
        elif cache_type is TTLCache:
            self._kind = TTLCache
            self._maxsize = cache.maxsize
            self._ttl = cache.ttl
            self._timer = cache.timer
            self._getsizeof = cache.getsizeof
        else:
            raise ValueError(
                "revocations require a dict, LRUCache or TTLCache cache"
            )

    @property
    def maxsize(self):
        """The maximum size of caches created by this template."""
        return self._maxsize

    def new(self):
        """Return a new, empty cache of the configured type."""
        if self._kind is dict:
            return {}
        if self._kind is LRUCache:
            return LRUCache(self._maxsize, getsizeof=self._getsizeof)
        return TTLCache(
            self._maxsize,
            self._ttl,
            timer=self._timer,
            getsizeof=self._getsizeof,
        )


class RevocationScope:
    """Coordinates revocation of cached decisions.

    A scope is shared between one or more :func:`cached` functions and
    :func:`cachedmethod` instances through their ``revocations``
    parameter.  Calling :meth:`invalidate` revokes all cached decisions
    for the given subject in every registered function and method
    instance, while decisions for other subjects and other scopes
    remain unaffected.

    """

    def __init__(self):
        self._lock = threading.RLock()
        self._registrations = weakref.WeakSet()

    def _attach(self, registration):
        """Register a decorated function or method instance."""
        with self._lock:
            self._registrations.add(registration)

    def invalidate(self, subject):
        """Revoke all cached decisions for `subject` in this scope.

        Every registered function and method instance discards its
        cached decisions for the subject, and any decision callback for
        the subject that started before this call will no longer be
        cached nor delivered.  Decisions for other subjects, and
        registrations attached to other scopes, are not affected.

        :returns: :const:`None`.

        """
        _check_subject(subject)
        with self._lock:
            for registration in list(self._registrations):
                registration.revoke(subject)
        return None


class _Registration:
    """Revocation state for one decorated function or method instance."""

    def __init__(self, template, lock, cond):
        self.template = template
        self.lock = lock
        self.cond = cond
        # All revocation state, including the per-subject caches, is
        # guarded by a single primitive.  When a condition is provided,
        # it must be the guard so that wait_for()/notify_all() and the
        # guarded state use the same underlying lock; otherwise use the
        # user lock, or an internal reentrant lock if none is given.
        if cond is not None:
            self.guard = cond
        elif lock is not None:
            self.guard = lock
        else:
            self.guard = threading.RLock()
        # subject -> fixed cache holding that subject's decisions
        self.caches = {}
        # subject -> revocation epoch; each invalidate() bumps it
        self.epochs = {}
        # global epoch bumped by every clear(); together with the
        # per-subject epochs it identifies revoked callback generations
        self.clear_epoch = 0
        # subject -> set of cache keys with a running callback
        self.pending = {}
        self.hits = 0
        self.misses = 0

    def revoke(self, subject):
        """Revoke all decisions for `subject` in this registration."""
        with self.guard:
            self.epochs[subject] = self.epochs.get(subject, 0) + 1
            # Drop the subject's fixed cache and any pending markers;
            # callbacks already running keep their captured epoch and
            # cannot store or deliver their result anymore.
            self.caches.pop(subject, None)
            self.pending.pop(subject, None)
            if self.cond is not None:
                self.cond.notify_all()

    def clear(self):
        """Revoke all decisions cached by this registration."""
        with self.guard:
            # Bumping the global epoch revokes every callback that
            # started before this clear(), even if no per-subject
            # invalidation happened in the meantime.
            self.clear_epoch += 1
            self.caches.clear()
            self.epochs.clear()
            self.pending.clear()
            self.hits = 0
            self.misses = 0
            if self.cond is not None:
                self.cond.notify_all()

    def info(self):
        with self.guard:
            return _CacheInfo(
                self.hits,
                self.misses,
                self.template.maxsize,
                sum(len(cache) for cache in self.caches.values()),
            )


def _invoke(registration, subject, key, callback):
    """Run one cached decision with revocation semantics.

    The revocation epochs for the subject are captured when the call
    starts.  If either changes before the result is stored, the
    decision has been revoked in the meantime -- by an
    :meth:`RevocationScope.invalidate` or by :meth:`cache_clear` --
    and the result is neither cached nor delivered; instead
    :class:`RevokedDecision` is raised.  A caller waiting on an
    in-flight callback that gets revoked likewise raises
    :class:`RevokedDecision` as soon as it is woken, instead of
    starting a callback of its own.

    """

    def is_stale():
        return (
            registration.clear_epoch != clear_epoch
            or registration.epochs.get(subject, 0) != epoch
        )

    with registration.guard:
        epoch = registration.epochs.get(subject, 0)
        clear_epoch = registration.clear_epoch
        if registration.cond is not None:
            # At most one callback per subject and key between two
            # invalidations; other callers wait for it to finish.
            registration.cond.wait_for(
                lambda: key not in registration.pending.get(subject, ())
            )
            if is_stale():
                # The generation this call belongs to was revoked
                # while it was waiting on another callback: the
                # pending decision must not be delivered.
                raise RevokedDecision(
                    "decision for subject %r has been revoked" % subject
                )
        cache = registration.caches.get(subject)
        if cache is not None:
            try:
                result = cache[key]
                registration.hits += 1
                return result
            except KeyError:
                pass  # cache miss (or TTL expired)
        if registration.cond is not None:
            registration.pending.setdefault(subject, set()).add(key)
        registration.misses += 1
    try:
        value = callback()
    except BaseException:
        with registration.guard:
            revoked = is_stale()
            if not revoked and registration.cond is not None:
                # A failing, not-yet-revoked callback releases any
                # waiters so that the decision can be queried again.
                registration.pending.get(subject, set()).discard(key)
                registration.cond.notify_all()
        if revoked:
            # A revoked callback's result must never be delivered, not
            # even if it raised an exception.
            raise RevokedDecision(
                "decision for subject %r has been revoked" % subject
            )
        raise
    with registration.guard:
        if is_stale():
            # The subject was revoked, or the cache was cleared, while
            # the callback was running: do not cache, do not deliver.
            revoked = True
        else:
            revoked = False
            cache = registration.caches.get(subject)
            if cache is None:
                cache = registration.template.new()
                registration.caches[subject] = cache
            try:
                cache[key] = value
            except ValueError:
                pass  # value too large
            if registration.cond is not None:
                registration.pending.get(subject, set()).discard(key)
                registration.cond.notify_all()
    if revoked:
        raise RevokedDecision(
            "decision for subject %r has been revoked" % subject
        )
    return value


def _function_wrapper(func, cache, key, lock, cond, scope, info):
    """Build a revocations-aware wrapper for a function."""
    _check_scope(scope)
    registration = _Registration(_CacheTemplate(cache), lock, cond)
    scope._attach(registration)

    def wrapper(*args, **kwargs):
        if not args:
            raise ValueError("subject must be a non-empty string")
        subject = _check_subject(args[0])
        cache_key = key(*args, **kwargs)
        return _invoke(
            registration,
            subject,
            cache_key,
            lambda: func(*args, **kwargs),
        )

    def cache_clear():
        registration.clear()

    wrapper.cache_clear = cache_clear
    wrapper.cache_info = registration.info if info else None
    wrapper.cache = cache
    wrapper.cache_key = key
    wrapper.cache_lock = lock if lock is not None else cond
    wrapper.cache_condition = cond
    wrapper.cache_revocations = scope
    return functools.update_wrapper(wrapper, func)


def _method_wrapper(method, cache, key, lock, cond, scope):
    """Build a revocations-aware wrapper for a method."""
    _check_scope(scope)
    # Each method instance owns its own registration and fixed caches.
    # Keying by id() instead of a WeakKeyDictionary keeps instances
    # that are not hashable working; the finalizer drops the state
    # when the instance is garbage collected.
    registrations = {}
    registry_guard = threading.RLock()

    def wrapper(self, *args, **kwargs):
        instance_cache = cache(self)
        if instance_cache is None:
            from ._cachedmethod import warn_cache_none

            warn_cache_none()
            return method(self, *args, **kwargs)
        if type(instance_cache) not in _CACHE_TYPES:
            raise ValueError(
                "revocations require a dict, LRUCache or TTLCache cache"
            )
        if not args:
            raise ValueError("subject must be a non-empty string")
        subject = _check_subject(args[0])
        cache_key = key(self, *args, **kwargs)
        self_id = id(self)
        with registry_guard:
            registration = registrations.get(self_id)
            if registration is None:
                instance_lock = lock(self) if lock is not None else None
                instance_cond = cond(self) if cond is not None else None
                registration = _Registration(
                    _CacheTemplate(instance_cache),
                    instance_lock,
                    instance_cond,
                )
                registrations[self_id] = registration
                scope._attach(registration)
                weakref.finalize(
                    self,
                    lambda sid=self_id: registrations.pop(sid, None),
                )
        return _invoke(
            registration,
            subject,
            cache_key,
            lambda: method(self, *args, **kwargs),
        )

    def cache_clear(self):
        with registry_guard:
            registration = registrations.get(id(self))
        if registration is not None:
            registration.clear()

    wrapper.cache_clear = cache_clear
    wrapper.cache = cache
    wrapper.cache_key = key
    wrapper.cache_lock = lock if lock is not None else cond
    wrapper.cache_condition = cond
    wrapper.cache_revocations = scope
    return functools.update_wrapper(wrapper, method)
