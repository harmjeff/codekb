"""Concurrent threads that need the same uncached space load it once.

``CodeKBService._load_context`` reads and builds a space outside the cache lock. Without a
per-space lock, every thread that reaches it for the same uncached space does the full
read and build, and the cache keeps only one copy. These tests use a stand-in
``load_space`` that sleeps and counts calls, so no AWS access is needed.
"""

import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from src.service.codekb_service import CodeKBService
from src.service.revalidation import RevalidationGate

LOAD_SECONDS = 0.3
THREADS = 8


class _Loader:
    """Stand-in for ``orchestrator.load_space``: sleeps, counts, optionally fails first."""

    def __init__(self, fail_first: bool = False) -> None:
        self.calls: list[str] = []
        self._guard = threading.Lock()
        self._fail_first = fail_first

    def __call__(self, space_id: str) -> SimpleNamespace:
        with self._guard:
            self.calls.append(space_id)
            fail = self._fail_first and len(self.calls) == 1
        time.sleep(LOAD_SECONDS)
        if fail:
            raise RuntimeError("simulated storage failure")
        kb = SimpleNamespace(
            source_directory="/src",
            created_at=None,
            version="1",
            id_scheme="v2",
            get_component_count=lambda: 1,
        )
        return SimpleNamespace(etag=None, checked_at=0.0, knowledge_base=kb, statistics={})


def _service(loader: _Loader, status: dict | None = None) -> CodeKBService:
    """A service with its real methods and no storage clients."""
    CodeKBService._constructing = True
    try:
        service = object.__new__(CodeKBService)
    finally:
        CodeKBService._constructing = False
    service._context_cache = OrderedDict()
    service._context_cache_lock = threading.Lock()
    service._space_load_locks = {}
    service._max_cached_spaces = 50
    service._refresh_check_ttl_s = 4 * 3600.0
    service._revalidation = RevalidationGate()
    service.orchestrator = SimpleNamespace(load_space=loader)
    service._read_kb_etag = lambda space_id: "etag"
    service._read_status = lambda space_id: dict(status) if status else None
    return service


def _run_threads(fn, args: list) -> tuple[list, float]:
    started = time.perf_counter()
    with ThreadPoolExecutor(len(args)) as pool:
        results = list(pool.map(fn, args))
    return results, time.perf_counter() - started


def test_same_space_loads_once_and_callers_share_the_context():
    loader = _Loader()
    service = _service(loader)

    contexts, _ = _run_threads(service._load_context, ["space-a"] * THREADS)

    assert len(loader.calls) == 1
    assert len({id(c) for c in contexts}) == 1


def test_different_spaces_load_in_parallel():
    loader = _Loader()
    service = _service(loader)
    spaces = [f"space-{i}" for i in range(THREADS)]

    _, elapsed = _run_threads(service._load_context, spaces)

    assert sorted(loader.calls) == sorted(spaces)
    # Serialised loads would take THREADS * LOAD_SECONDS.
    assert elapsed < LOAD_SECONDS * THREADS / 2


def test_failed_load_releases_the_lock_and_the_next_caller_retries():
    loader = _Loader(fail_first=True)
    service = _service(loader)

    with pytest.raises(RuntimeError):
        service._load_context("space-a")

    done: list = []
    worker = threading.Thread(target=lambda: done.append(service._load_context("space-a")))
    worker.start()
    worker.join(timeout=LOAD_SECONDS * 10)

    assert not worker.is_alive(), "the lock was left held after a failed load"
    assert len(done) == 1
    assert len(loader.calls) == 2


def test_waiters_behind_a_failed_load_retry_without_deadlock():
    loader = _Loader(fail_first=True)
    service = _service(loader)

    def call(_):
        try:
            return service._load_context("space-a")
        except RuntimeError as exc:
            return exc

    results, elapsed = _run_threads(call, list(range(THREADS)))

    assert sum(isinstance(r, RuntimeError) for r in results) == 1
    assert len(loader.calls) == 2  # the failed load, then one successful load
    assert elapsed < LOAD_SECONDS * 10


def test_lock_registry_does_not_grow():
    loader = _Loader()
    service = _service(loader)
    spaces = [f"space-{i}" for i in range(THREADS)]

    _run_threads(service._load_context, spaces)
    loader_failing = _Loader(fail_first=True)
    failing = _service(loader_failing)
    with pytest.raises(RuntimeError):
        failing._load_context("space-a")

    assert service._space_load_locks == {}
    assert failing._space_load_locks == {}


def test_get_space_with_summarizing_status_loads_once():
    loader = _Loader()
    service = _service(loader, {"status": "SUMMARIZING", "git_url": ""})

    _run_threads(lambda _: service.get_space("space-a"), list(range(THREADS)))

    assert len(loader.calls) == 1


def test_get_analysis_status_without_status_file_loads_once():
    loader = _Loader()
    service = _service(loader, None)

    _run_threads(lambda _: service.get_analysis_status("space-a"), list(range(THREADS)))

    assert len(loader.calls) == 1
