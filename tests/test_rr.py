import random
import unittest

from cachetools import RRCache

from . import CacheTestMixin


class RRCacheTest(unittest.TestCase, CacheTestMixin):
    Cache = RRCache

    def test_rr(self):
        cache = RRCache(maxsize=2, choice=min)
        self.assertEqual(min, cache.choice)

        cache[1] = 1
        cache[2] = 2
        cache[3] = 3

        self.assertEqual(2, len(cache))
        self.assertEqual(2, cache[2])
        self.assertEqual(3, cache[3])
        self.assertNotIn(1, cache)

        cache[0] = 0
        self.assertEqual(2, len(cache))
        self.assertEqual(0, cache[0])
        self.assertEqual(3, cache[3])
        self.assertNotIn(2, cache)

        cache[4] = 4
        self.assertEqual(2, len(cache))
        self.assertEqual(3, cache[3])
        self.assertEqual(4, cache[4])
        self.assertNotIn(0, cache)

    def test_rr_getsizeof(self):
        cache = RRCache(maxsize=3, choice=min, getsizeof=lambda x: x)

        cache[1] = 1
        cache[2] = 2

        self.assertEqual(len(cache), 2)
        self.assertEqual(cache[1], 1)
        self.assertEqual(cache[2], 2)

        cache[3] = 3

        self.assertEqual(len(cache), 1)
        self.assertEqual(cache[3], 3)
        self.assertNotIn(1, cache)
        self.assertNotIn(2, cache)

        with self.assertRaises(ValueError):
            cache[4] = 4
        self.assertEqual(len(cache), 1)
        self.assertEqual(cache[3], 3)

    def test_rr_update_existing(self):
        cache = RRCache(maxsize=2, choice=min)

        cache[1] = 1
        cache[2] = 2
        cache[1] = "updated"
        cache[3] = 3

        self.assertIn(2, cache)
        self.assertIn(3, cache)
        self.assertNotIn(1, cache)

    def test_rr_bad_choice(self):
        def bad_choice(seq):
            raise ValueError("test error")

        cache = RRCache(maxsize=2, choice=bad_choice)
        cache[1] = 1
        cache[2] = 2
        with self.assertRaises(ValueError):
            cache[3] = 3

    def test_rr_default_choice(self):
        cache = RRCache(maxsize=2)
        self.assertIs(cache.choice, random.choice)

    def test_rr_choice_candidates(self):
        # on each round, choice is called once with the pre-write keys
        # not already selected by this write
        seen = []

        def choice(keys):
            keys = list(keys)
            seen.append(keys)
            return keys[0]

        cache = RRCache(maxsize=4, choice=choice, getsizeof=lambda x: x)
        cache.update({"a": 1, "b": 1, "c": 1, "d": 1})
        cache["e"] = 3

        self.assertEqual(
            seen, [["a", "b", "c", "d"], ["b", "c", "d"], ["c", "d"]]
        )
        self.assertEqual(dict(cache), {"d": 1, "e": 3})
        self.assertEqual(cache.currsize, 4)

    def test_rr_choice_observes_prewrite_state(self):
        # while choice is running, the cache still looks as it did
        # before the write
        observed = []

        def choice(keys):
            observed.append(
                (len(cache), cache.currsize, list(cache))
                + (cache["a"], cache["b"])
            )
            return keys[0]

        cache = RRCache(maxsize=2, choice=choice, getsizeof=lambda x: x)
        cache["a"] = 1
        cache["b"] = 1
        cache["c"] = 2  # evicts both "a" and "b"

        self.assertEqual(observed, [(2, 2, ["a", "b"], 1, 1)] * 2)
        self.assertEqual(dict(cache), {"c": 2})
        self.assertEqual(cache.currsize, 2)

    def test_rr_choice_error_leaves_cache_unchanged(self):
        error = ValueError("cannot choose")
        calls = []

        def choice(keys):
            calls.append(list(keys))
            if len(calls) == 2:
                raise error
            return keys[0]

        cache = RRCache(maxsize=2, choice=choice, getsizeof=lambda x: x)
        cache["a"] = 1
        cache["b"] = 1
        with self.assertRaises(ValueError) as cm:
            cache["c"] = 2  # needs two evictions, fails on the second

        # the very exception raised by choice is propagated, and even
        # the first round's selection has not been applied
        self.assertIs(cm.exception, error)
        self.assertEqual(dict(cache), {"a": 1, "b": 1})
        self.assertEqual(len(cache), 2)
        self.assertEqual(cache.currsize, 2)

        # the preserved keys are still offered to popitem() ...
        self.assertEqual(cache.popitem(), ("a", 1))
        self.assertEqual(calls[-1], ["a", "b"])

        # ... and to subsequent writes
        cache["c"] = 2
        self.assertEqual(calls[-1], ["b"])
        self.assertEqual(dict(cache), {"c": 2})
        self.assertEqual(cache.currsize, 2)

    def test_rr_replace_choice_error_keeps_old_value(self):
        error = ValueError("cannot choose")

        def choice(keys):
            raise error

        cache = RRCache(maxsize=3, choice=choice, getsizeof=lambda x: x)
        cache["a"] = 1
        cache["b"] = 1
        with self.assertRaises(ValueError) as cm:
            cache["a"] = 3  # replacing with a larger value needs room

        self.assertIs(cm.exception, error)
        self.assertEqual(dict(cache), {"a": 1, "b": 1})
        self.assertEqual(cache.currsize, 2)

    def test_rr_replace_with_eviction(self):
        cache = RRCache(maxsize=3, choice=min, getsizeof=lambda x: x)
        cache["a"] = 1
        cache["b"] = 1
        cache["a"] = 2  # replacing "a" requires evicting one item

        self.assertEqual(dict(cache), {"a": 2, "b": 1})
        self.assertEqual(cache.currsize, 3)

    def test_rr_value_too_large_does_not_call_choice(self):
        def choice(keys):
            raise AssertionError("choice must not be called")

        cache = RRCache(maxsize=2, choice=choice, getsizeof=lambda x: x)
        cache["a"] = 1
        with self.assertRaises(ValueError):
            cache["b"] = 3

        self.assertEqual(dict(cache), {"a": 1})
        self.assertEqual(cache.currsize, 1)
