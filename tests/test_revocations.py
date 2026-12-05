import threading
import time
import unittest

from cachetools import (
    LRUCache,
    FIFOCache,
    TTLCache,
    RevocationScope,
    RevokedDecision,
    cached,
    cachedmethod,
)
from cachetools import keys


class CachedFunction:
    def __init__(self, cache, scope, **kwargs):
        self.calls = []
        scope_ = scope

        @cached(cache, revocations=scope_, **kwargs)
        def decide(subject, action="read"):
            self.calls.append((subject, action))
            return len(self.calls)

        self.decide = decide


def make_client_class(scope, **kwargs):
    class CachedClient:
        def __init__(self, cache):
            self.cache = cache
            self.count = 0

        @cachedmethod(lambda self: self.cache, revocations=scope, **kwargs)
        def allowed(self, subject, action="read"):
            self.count += 1
            return self.count

    return CachedClient


class RevocationValidationTest(unittest.TestCase):
    def test_scope_type(self):
        with self.assertRaises(ValueError):
            cached({}, revocations=object())

        with self.assertRaises(ValueError):
            cachedmethod(lambda self: self.cache, revocations=object())

    def test_function_cache_type(self):
        with self.assertRaises(ValueError):
            cached(FIFOCache(5), revocations=RevocationScope())

    def test_method_cache_type(self):
        scope = RevocationScope()

        class Client:
            def __init__(self):
                self.cache = FIFOCache(5)

            @cachedmethod(lambda self: self.cache, revocations=scope)
            def allowed(self, subject):
                return True

        with self.assertRaises(ValueError):
            Client().allowed("alice")

    def test_subject_type_function(self):
        decide = CachedFunction({}, RevocationScope()).decide
        for subject in ("", 1, None, b"alice", True):
            with self.assertRaises(ValueError):
                decide(subject)
        with self.assertRaises(ValueError):
            decide()

    def test_subject_type_method(self):
        client = make_client_class(RevocationScope())({})
        for subject in ("", 1, None, b"alice", True):
            with self.assertRaises(ValueError):
                client.allowed(subject)

    def test_invalidate_subject_type(self):
        scope = RevocationScope()
        for subject in ("", 1, None):
            with self.assertRaises(ValueError):
                scope.invalidate(subject)


class RevocationFunctionTest(unittest.TestCase):
    def test_decorator_attributes(self):
        scope = RevocationScope()
        helper = CachedFunction(LRUCache(maxsize=5), scope)
        wrapper = helper.decide
        self.assertIsInstance(wrapper.cache, LRUCache)
        self.assertIs(wrapper.cache_key, keys.hashkey)
        self.assertIsNone(wrapper.cache_lock)
        self.assertIsNone(wrapper.cache_condition)
        self.assertIs(wrapper.cache_revocations, scope)
        self.assertIsNone(wrapper.cache_info)

    def test_decorator_attributes_lock_condition(self):
        lock = threading.RLock()
        cond = threading.Condition()
        helper = CachedFunction(
            LRUCache(maxsize=5),
            RevocationScope(),
            lock=lock,
            condition=cond,
            info=True,
        )
        wrapper = helper.decide
        self.assertIs(wrapper.cache_lock, lock)
        self.assertIs(wrapper.cache_condition, cond)
        self.assertEqual(wrapper.cache_info(), (0, 0, 5, 0))

    def test_cache_per_subject_and_key(self):
        helper = CachedFunction(LRUCache(maxsize=5), RevocationScope())
        decide = helper.decide
        self.assertEqual(decide("alice"), 1)
        self.assertEqual(decide("alice"), 1)
        self.assertEqual(decide("alice", "write"), 2)
        self.assertEqual(decide("bob"), 3)
        self.assertEqual(decide("bob"), 3)
        self.assertEqual(
            helper.calls,
            [("alice", "read"), ("alice", "write"), ("bob", "read")],
        )

    def test_subject_isolation(self):
        scope = RevocationScope()
        helper = CachedFunction({}, scope)
        decide = helper.decide
        decide("alice")
        decide("bob")
        scope.invalidate("alice")
        self.assertEqual(decide("alice"), 3)
        self.assertEqual(decide("bob"), 2)

    def test_invalidate_returns_none(self):
        scope = RevocationScope()
        self.assertIsNone(scope.invalidate("alice"))
        # invalidating a subject without any decisions is fine
        self.assertIsNone(scope.invalidate("nobody"))

    def test_scope_isolation(self):
        scope1 = RevocationScope()
        scope2 = RevocationScope()
        first = CachedFunction(LRUCache(maxsize=5), scope1)
        second = CachedFunction(LRUCache(maxsize=5), scope2)
        first.decide("alice")
        second.decide("alice")
        scope1.invalidate("alice")
        self.assertEqual(second.decide("alice"), 1)
        self.assertEqual(len(second.calls), 1)

    def test_shared_scope_revokes_multiple_functions(self):
        scope = RevocationScope()
        first = CachedFunction(LRUCache(maxsize=5), scope)
        second = CachedFunction(LRUCache(maxsize=5), scope)
        first.decide("alice")  # first.calls #1
        second.decide("alice")  # second.calls #1
        scope.invalidate("alice")
        self.assertEqual(first.decide("alice"), 2)  # first.calls #2
        self.assertEqual(second.decide("alice"), 2)  # second.calls #2
        # other subjects stay cached in both functions
        first.decide("bob")  # first.calls #3
        second.decide("bob")  # second.calls #3
        scope.invalidate("alice")
        first.decide("bob")
        second.decide("bob")
        self.assertEqual(len(first.calls), 3)
        self.assertEqual(len(second.calls), 3)

    def test_cache_clear_revokes_all(self):
        helper = CachedFunction(LRUCache(maxsize=5), RevocationScope())
        decide = helper.decide
        decide("alice")
        decide("bob")
        decide.cache_clear()
        decide("alice")
        decide("bob")
        self.assertEqual(len(helper.calls), 4)

    def test_info(self):
        scope = RevocationScope()
        helper = CachedFunction(LRUCache(maxsize=3), scope, info=True)
        decide = helper.decide
        self.assertEqual(decide.cache_info(), (0, 0, 3, 0))
        decide("alice")
        self.assertEqual(decide.cache_info(), (0, 1, 3, 1))
        decide("alice")
        self.assertEqual(decide.cache_info(), (1, 1, 3, 1))
        decide("bob")
        self.assertEqual(decide.cache_info(), (1, 2, 3, 2))
        scope.invalidate("alice")
        self.assertEqual(decide.cache_info(), (1, 2, 3, 1))
        decide.cache_clear()
        self.assertEqual(decide.cache_info(), (0, 0, 3, 0))

    def test_dict_cache(self):
        helper = CachedFunction({}, RevocationScope())
        decide = helper.decide
        self.assertEqual(decide("alice"), 1)
        self.assertEqual(decide("alice"), 1)
        helper.decide.cache_revocations.invalidate("alice")
        self.assertEqual(decide("alice"), 2)

    def test_ttl_cache(self):
        clock = [0.0]
        cache = TTLCache(maxsize=5, ttl=10, timer=lambda: clock[0])
        helper = CachedFunction(cache, RevocationScope())
        decide = helper.decide
        decide("alice")
        clock[0] = 5
        self.assertEqual(decide("alice"), 1)  # still valid
        clock[0] = 11
        self.assertEqual(decide("alice"), 2)  # expired -> fresh decision

    def test_lru_eviction_per_subject(self):
        helper = CachedFunction(LRUCache(maxsize=2), RevocationScope())
        decide = helper.decide
        decide("alice", "a")
        decide("alice", "b")
        decide("alice", "c")  # evicts ("alice", "a") within alice's cache
        self.assertEqual(
            helper.calls,
            [("alice", "a"), ("alice", "b"), ("alice", "c")],
        )
        decide("alice", "b")  # still cached
        decide("alice", "a")  # re-evaluated
        self.assertEqual(len(helper.calls), 4)
        # bob's cache is independent
        decide("bob", "a")
        decide("bob", "b")
        self.assertEqual(decide("bob", "a"), 5)


class RevocationMethodTest(unittest.TestCase):
    def test_basic_caching_and_revocation(self):
        scope = RevocationScope()
        client = make_client_class(scope)(LRUCache(maxsize=5))
        self.assertEqual(client.allowed("alice"), 1)
        self.assertEqual(client.allowed("alice"), 1)
        scope.invalidate("alice")
        self.assertEqual(client.allowed("alice"), 2)

    def test_instances_share_scope_but_not_cache(self):
        scope = RevocationScope()
        Client = make_client_class(scope)
        first = Client(LRUCache(maxsize=5))
        second = Client(LRUCache(maxsize=5))
        self.assertEqual(first.allowed("alice"), 1)
        self.assertEqual(second.allowed("alice"), 1)
        scope.invalidate("alice")
        self.assertEqual(first.allowed("alice"), 2)
        self.assertEqual(second.allowed("alice"), 2)
        # bob untouched in both instances
        self.assertEqual(first.allowed("bob"), 3)
        self.assertEqual(first.allowed("bob"), 3)
        self.assertEqual(second.allowed("bob"), 3)
        self.assertEqual(second.allowed("bob"), 3)

    def test_cache_clear_per_instance(self):
        scope = RevocationScope()
        Client = make_client_class(scope)
        first = Client(LRUCache(maxsize=5))
        second = Client(LRUCache(maxsize=5))
        first.allowed("alice")
        second.allowed("alice")
        Client.allowed.cache_clear(first)
        self.assertEqual(first.allowed("alice"), 2)
        self.assertEqual(second.allowed("alice"), 1)

    def test_classmethod(self):
        scope = RevocationScope()

        class Service:
            class_cache = LRUCache(maxsize=5)
            class_count = 0

            @classmethod
            @cachedmethod(lambda cls: cls.class_cache, revocations=scope)
            def decide(cls, subject):
                cls.class_count += 1
                return cls.class_count

        self.assertEqual(Service.decide("alice"), 1)
        self.assertEqual(Service.decide("alice"), 1)
        scope.invalidate("alice")
        self.assertEqual(Service.decide("alice"), 2)

    def test_dict_cache(self):
        client = make_client_class(RevocationScope())({})
        self.assertEqual(client.allowed("alice"), 1)
        self.assertEqual(client.allowed("alice"), 1)

    def test_ttl_cache(self):
        clock = [0.0]
        client = make_client_class(RevocationScope())(
            TTLCache(maxsize=5, ttl=10, timer=lambda: clock[0])
        )
        client.allowed("alice")
        clock[0] = 11
        self.assertEqual(client.allowed("alice"), 2)

    def test_attributes(self):
        scope = RevocationScope()
        Client = make_client_class(scope)
        client = Client({})
        self.assertIs(Client.allowed.cache(client), client.cache)
        self.assertIs(Client.allowed.cache_key, keys.methodkey)
        self.assertIsNone(Client.allowed.cache_lock)
        self.assertIsNone(Client.allowed.cache_condition)
        self.assertIs(Client.allowed.cache_revocations, scope)

    def test_unhashable_instance(self):
        scope = RevocationScope()

        class Unhashable:
            def __init__(self):
                self.cache = LRUCache(maxsize=5)
                self.count = 0

            @cachedmethod(lambda self: self.cache, revocations=scope)
            def allowed(self, subject):
                self.count += 1
                return self.count

            def __hash__(self):
                raise TypeError("unhashable type")

        client = Unhashable()
        self.assertEqual(client.allowed("alice"), 1)
        self.assertEqual(client.allowed("alice"), 1)
        scope.invalidate("alice")
        self.assertEqual(client.allowed("alice"), 2)
        type(client).allowed.cache_clear(client)
        self.assertEqual(client.allowed("alice"), 3)

    def test_registration_cleaned_up_on_gc(self):
        import gc
        import weakref

        scope = RevocationScope()
        Client = make_client_class(scope)
        client = Client(LRUCache(maxsize=5))
        client.allowed("alice")
        client_ref = weakref.ref(client)
        del client
        gc.collect()
        self.assertIsNone(client_ref())

    def test_lock_and_condition_callables(self):
        scope = RevocationScope()

        class Guarded:
            def __init__(self):
                self.cache = LRUCache(maxsize=5)
                self.lock = threading.RLock()
                self.condition = threading.Condition()

            @cachedmethod(
                lambda self: self.cache,
                lock=lambda self: self.lock,
                condition=lambda self: self.condition,
                revocations=scope,
            )
            def allowed(self, subject):
                return True

        client = Guarded()
        self.assertTrue(client.allowed("alice"))
        self.assertTrue(client.allowed("alice"))
        scope.invalidate("alice")
        self.assertTrue(client.allowed("alice"))

    def test_lru_eviction_per_instance(self):
        scope = RevocationScope()

        class Counter:
            def __init__(self):
                self.cache = LRUCache(maxsize=2)
                self.count = 0

            @cachedmethod(lambda self: self.cache, revocations=scope)
            def allowed(self, subject, action):
                self.count += 1
                return self.count

        client = Counter()
        client.allowed("alice", "a")
        client.allowed("alice", "b")
        client.allowed("alice", "c")  # evicts ("alice", "a")
        client.allowed("alice", "b")  # still cached
        self.assertEqual(client.count, 3)
        client.allowed("alice", "a")  # re-evaluated after eviction
        self.assertEqual(client.count, 4)

    def test_ttl_expiry_per_instance(self):
        clock = [0.0]

        class Timed:
            def __init__(self):
                self.cache = TTLCache(maxsize=5, ttl=10, timer=lambda: clock[0])
                self.count = 0

            @cachedmethod(
                lambda self: self.cache, revocations=RevocationScope()
            )
            def allowed(self, subject):
                self.count += 1
                return self.count

        client = Timed()
        client.allowed("alice")
        clock[0] = 5
        client.allowed("alice")  # still valid
        self.assertEqual(client.count, 1)
        clock[0] = 11
        client.allowed("alice")  # expired
        self.assertEqual(client.count, 2)


class _Barrier:
    """Simple event-based barrier for driving concurrent callbacks."""

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()

    def wait_in_callback(self):
        self.started.set()
        self.release.wait(5)


def _collect(fn):
    result = []

    def target():
        try:
            result.append(("value", fn()))
        except BaseException as exc:  # noqa: B036
            result.append(("error", type(exc).__name__))

    thread = threading.Thread(target=target)
    thread.start()
    return thread, result


class RevocationConcurrencyTest(unittest.TestCase):
    def test_revoke_while_callback_stuck(self):
        scope = RevocationScope()
        barrier = _Barrier()

        @cached(LRUCache(maxsize=5), revocations=scope)
        def decide(subject, action):
            if subject == "alice":
                barrier.wait_in_callback()
            return "stale"

        thread, result = _collect(lambda: decide("alice", "read"))
        barrier.started.wait(5)
        # revocation and further queries must finish while the old
        # callback is still running
        self.assertIsNone(scope.invalidate("alice"))
        barrier.release.set()

        # a fresh same-key query started after the revocation works
        barrier2 = _Barrier()
        barrier2.release.set()

        @cached(LRUCache(maxsize=5), revocations=scope)
        def decide2(subject, action):
            return "fresh"

        self.assertEqual(decide2("alice", "read"), "fresh")
        # other subjects are unaffected by the revocation
        self.assertEqual(decide("bob", "read"), "stale")
        thread.join(5)
        self.assertEqual(result, [("error", "RevokedDecision")])

    def test_revoked_result_never_cached(self):
        scope = RevocationScope()
        barrier = _Barrier()
        values = iter(("stale", "fresh"))

        @cached(LRUCache(maxsize=5), revocations=scope)
        def decide(subject):
            barrier.wait_in_callback()
            return next(values)

        thread, result = _collect(lambda: decide("alice"))
        barrier.started.wait(5)
        scope.invalidate("alice")
        barrier.release.set()
        thread.join(5)
        self.assertEqual(result, [("error", "RevokedDecision")])
        # nothing was cached for alice
        self.assertEqual(decide("alice"), "fresh")

    def test_revoked_exception_not_delivered(self):
        scope = RevocationScope()
        barrier = _Barrier()

        @cached(LRUCache(maxsize=5), revocations=scope)
        def boom(subject):
            barrier.wait_in_callback()
            raise RuntimeError("stale failure")

        thread, result = _collect(lambda: boom("alice"))
        barrier.started.wait(5)
        scope.invalidate("alice")
        barrier.release.set()
        thread.join(5)
        self.assertEqual(result, [("error", "RevokedDecision")])

    def test_unrevoked_exception_allows_retry(self):
        scope = RevocationScope()
        attempts = []

        @cached(LRUCache(maxsize=5), revocations=scope)
        def flaky(subject):
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("boom")
            return "ok"

        with self.assertRaises(RuntimeError):
            flaky("alice")
        self.assertEqual(flaky("alice"), "ok")
        self.assertEqual(flaky("alice"), "ok")
        self.assertEqual(len(attempts), 2)

    def test_condition_single_callback_between_revocations(self):
        scope = RevocationScope()
        condition = threading.Condition()
        barrier = _Barrier()

        @cached(
            LRUCache(maxsize=5), condition=condition, revocations=scope
        )
        def decide(subject, action):
            if subject == "alice":
                barrier.wait_in_callback()
            return "stale"

        first, first_result = _collect(lambda: decide("alice", "read"))
        barrier.started.wait(5)
        second, second_result = _collect(lambda: decide("alice", "read"))
        time.sleep(0.2)
        self.assertTrue(second.is_alive())
        # a different subject is not blocked
        self.assertEqual(decide("bob", "read"), "stale")
        scope.invalidate("alice")
        first.join(5)
        second.join(5)
        self.assertEqual(first_result, [("error", "RevokedDecision")])
        self.assertEqual(second_result, [("error", "RevokedDecision")])

        # a fresh post-revocation round coalesces waiters again
        barrier2 = _Barrier()

        @cached(
            LRUCache(maxsize=5),
            condition=threading.Condition(),
            revocations=scope,
        )
        def fresh(subject, action):
            barrier2.wait_in_callback()
            return "fresh"

        w1, r1 = _collect(lambda: fresh("alice", "read"))
        barrier2.started.wait(5)
        w2, r2 = _collect(lambda: fresh("alice", "read"))
        time.sleep(0.2)
        self.assertTrue(w2.is_alive())
        barrier2.release.set()
        w1.join(5)
        w2.join(5)
        self.assertEqual(r1, [("value", "fresh")])
        self.assertEqual(r2, [("value", "fresh")])

    def test_condition_lock_used(self):
        scope = RevocationScope()
        condition = threading.Condition()
        barrier = _Barrier()

        @cached(
            LRUCache(maxsize=5),
            lock=threading.RLock(),
            condition=condition,
            revocations=scope,
        )
        def decide(subject):
            barrier.wait_in_callback()
            return "ok"

        thread, result = _collect(lambda: decide("alice"))
        barrier.started.wait(5)
        scope.invalidate("alice")
        barrier.release.set()
        thread.join(5)
        self.assertEqual(result, [("error", "RevokedDecision")])

    def test_method_concurrent_revocation(self):
        scope = RevocationScope()
        barrier = _Barrier()

        class Client:
            def __init__(self):
                self.cache = LRUCache(maxsize=5)

            @cachedmethod(lambda self: self.cache, revocations=scope)
            def allowed(self, subject):
                barrier.wait_in_callback()
                return "stale"

        client = Client()
        thread, result = _collect(lambda: client.allowed("alice"))
        barrier.started.wait(5)
        self.assertIsNone(scope.invalidate("alice"))
        barrier.release.set()
        thread.join(5)
        self.assertEqual(result, [("error", "RevokedDecision")])

    def test_repeated_invalidation(self):
        scope = RevocationScope()
        helper = CachedFunction(LRUCache(maxsize=5), scope)
        decide = helper.decide
        decide("alice")
        for _ in range(5):
            scope.invalidate("alice")
        decide("alice")
        self.assertEqual(len(helper.calls), 2)

    def test_revoked_decision_is_exception(self):
        self.assertTrue(issubclass(RevokedDecision, RuntimeError))

    def test_cache_clear_revokes_in_flight_callback(self):
        scope = RevocationScope()
        barrier = _Barrier()

        @cached(LRUCache(maxsize=5), revocations=scope)
        def decide(subject):
            barrier.wait_in_callback()
            return "stale"

        thread, result = _collect(lambda: decide("alice"))
        barrier.started.wait(5)
        decide.cache_clear()
        barrier.release.set()
        thread.join(5)
        self.assertEqual(result, [("error", "RevokedDecision")])

    def test_stale_callback_cannot_overwrite_new_cache(self):
        scope = RevocationScope()
        barrier = _Barrier()
        values = iter(("old", "new"))

        @cached(LRUCache(maxsize=5), revocations=scope)
        def decide(subject):
            value = next(values)
            if value == "old":
                barrier.wait_in_callback()
            return value

        thread, result = _collect(lambda: decide("alice"))
        barrier.started.wait(5)
        scope.invalidate("alice")
        # a fresh generation computes and caches its result first
        self.assertEqual(decide("alice"), "new")
        barrier.release.set()
        thread.join(5)
        self.assertEqual(result, [("error", "RevokedDecision")])
        # the old callback finishing late must not replace "new"
        self.assertEqual(decide("alice"), "new")

    def test_cache_clear_then_stale_exception_suppressed(self):
        scope = RevocationScope()
        barrier = _Barrier()

        @cached(LRUCache(maxsize=5), revocations=scope)
        def boom(subject):
            barrier.wait_in_callback()
            raise RuntimeError("stale failure")

        thread, result = _collect(lambda: boom("alice"))
        barrier.started.wait(5)
        boom.cache_clear()
        barrier.release.set()
        thread.join(5)
        self.assertEqual(result, [("error", "RevokedDecision")])

    def test_method_cache_clear_revokes_in_flight(self):
        scope = RevocationScope()
        barrier = _Barrier()

        class Client:
            def __init__(self):
                self.cache = LRUCache(maxsize=5)

            @cachedmethod(lambda self: self.cache, revocations=scope)
            def allowed(self, subject):
                barrier.wait_in_callback()
                return "stale"

        client = Client()
        thread, result = _collect(lambda: client.allowed("alice"))
        barrier.started.wait(5)
        Client.allowed.cache_clear(client)
        barrier.release.set()
        thread.join(5)
        self.assertEqual(result, [("error", "RevokedDecision")])


if __name__ == "__main__":
    unittest.main()
