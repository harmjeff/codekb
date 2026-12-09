"""A cached space context is re-checked against storage every interval.

``CodeKBService._load_context`` used to trust a cached context for hours, issue one HEAD
per concurrent caller once the interval passed, retry a failed HEAD on every call, and
read the ETag after loading. These tests drive the real ``_load_context`` with stubbed
storage; the interval is moved by rewinding ``checked_at`` instead of waiting.
"""

import logging
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from src.service import revalidation
from src.service.codekb_service import CodeKBService
from src.service.revalidation import RevalidationGate, resolve_revalidate_seconds

INTERVAL = 30.0


class _Storage:
    """Stand-in for the knowledge base object in storage and its HEAD/load calls."""

    def __init__(self) -> None:
        self.etag: str | None = "v1"
        self.heads = 0
        self.loads = 0
        self.head_delay = 0.0
        self.head_fails = False
        self.on_load = None  # called while a load is running
        self._guard = threading.Lock()

    def load_space(self, space_id: str) -> SimpleNamespace:
        with self._guard:
            self.loads += 1
        built_from = self.etag
        if self.on_load:
            self.on_load()
        return SimpleNamespace(etag=None, checked_at=0.0, built_from=built_from)

    def read_etag(self, space_id: str) -> str | None:
        with self._guard:
            self.heads += 1
        time.sleep(self.head_delay)
        return None if self.head_fails else self.etag


def _service(storage: _Storage, interval: float = INTERVAL) -> CodeKBService:
    CodeKBService._constructing = True
    try:
        service = object.__new__(CodeKBService)
    finally:
        CodeKBService._constructing = False
    service._context_cache = OrderedDict()
    service._context_cache_lock = threading.Lock()
    service._space_load_locks = {}
    service._max_cached_spaces = 50
    service._refresh_check_ttl_s = interval
    service._revalidation = RevalidationGate()
    service.orchestrator = SimpleNamespace(load_space=storage.load_space)
    service._read_kb_etag = storage.read_etag
    return service


def _age(service: CodeKBService, seconds: float, space_id: str = "space-a") -> None:
    """Make the cached context look ``seconds`` older than it is."""
    service._context_cache[space_id].checked_at -= seconds


@pytest.fixture
def storage() -> _Storage:
    return _Storage()


def test_default_revalidate_interval_is_30_seconds(monkeypatch):
    monkeypatch.setattr("src.service.codekb_service.KnowledgeBaseManager", lambda: object())
    monkeypatch.setattr("src.service.codekb_service.AnalysisOrchestrator", lambda kb: object())
    monkeypatch.setattr("src.service.codekb_service.SourceCodeProvider", lambda *a, **k: object())

    CodeKBService._constructing = True
    try:
        service = CodeKBService()
    finally:
        CodeKBService._constructing = False
    assert service._refresh_check_ttl_s == 30.0


def test_a_changed_knowledge_base_is_served_fresh_after_the_interval(storage):
    service = _service(storage)
    assert service._load_context("space-a").built_from == "v1"

    storage.etag = "v2"  # another container re-analysed the space
    _age(service, INTERVAL + 1)

    assert service._load_context("space-a").built_from == "v2"
    assert storage.loads == 2


def test_a_cached_context_inside_the_interval_makes_no_head_request(storage):
    service = _service(storage)
    service._load_context("space-a")
    storage.heads = 0

    storage.etag = "v2"
    _age(service, INTERVAL - 5)
    for _ in range(5):
        assert service._load_context("space-a").built_from == "v1"

    assert storage.heads == 0


def test_concurrent_callers_past_the_interval_issue_one_head(storage):
    service = _service(storage)
    service._load_context("space-a")
    _age(service, INTERVAL + 1)
    storage.heads = 0
    storage.head_delay = 0.2

    with ThreadPoolExecutor(8) as pool:
        contexts = list(pool.map(lambda _: service._load_context("space-a"), range(8)))

    assert storage.heads == 1
    assert len({id(c) for c in contexts}) == 1
    assert storage.loads == 1


def test_a_failed_head_serves_the_cached_context_and_waits_one_interval(storage, caplog):
    service = _service(storage)
    cached = service._load_context("space-a")
    _age(service, INTERVAL + 1)
    storage.heads = 0
    storage.head_fails = True

    with caplog.at_level(logging.WARNING):
        results = [service._load_context("space-a") for _ in range(5)]

    assert all(r is cached for r in results)
    assert storage.heads == 1
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1

    # One interval later the check runs again, still without a second warning.
    _age(service, INTERVAL + 1)
    with caplog.at_level(logging.WARNING):
        assert service._load_context("space-a") is cached
    assert storage.heads == 2
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_a_recovered_head_picks_up_the_change_and_rearms_the_warning(storage, caplog):
    service = _service(storage)
    service._load_context("space-a")
    _age(service, INTERVAL + 1)
    storage.head_fails = True
    service._load_context("space-a")

    storage.head_fails = False
    storage.etag = "v2"
    _age(service, INTERVAL + 1)
    assert service._load_context("space-a").built_from == "v2"

    storage.head_fails = True
    _age(service, INTERVAL + 1)
    with caplog.at_level(logging.WARNING):
        service._load_context("space-a")
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2


def test_the_etag_is_read_before_the_load(storage):
    service = _service(storage)
    # Another container writes a new knowledge base while this one is loading the old one.
    storage.on_load = lambda: setattr(storage, "etag", "v2")

    loaded = service._load_context("space-a")
    assert loaded.built_from == "v1"
    assert loaded.etag == "v1"  # tagged with the version it was built from

    storage.on_load = None
    _age(service, INTERVAL + 1)
    assert service._load_context("space-a").built_from == "v2"


@pytest.mark.parametrize("hours, seconds", [(0, 30), (4, 0), (0, 0)])
def test_zero_disables_revalidation_in_either_setting(storage, hours, seconds):
    interval = resolve_revalidate_seconds(hours, seconds)
    assert interval == 0
    service = _service(storage, interval)
    service._load_context("space-a")
    storage.heads = 0

    storage.etag = "v2"
    _age(service, 10 * 24 * 3600)
    assert service._load_context("space-a").built_from == "v1"
    assert storage.heads == 0


@pytest.mark.parametrize(
    "hours, seconds, expected",
    [
        (4, 30, 30.0),
        (1, 30, 30.0),
        (0.001, 30, 3.6),
        (4, 7200, 7200.0),
        (1, 7200, 3600.0),
    ],
)
def test_the_shorter_positive_interval_wins(hours, seconds, expected):
    assert resolve_revalidate_seconds(hours, seconds) == pytest.approx(expected)


@pytest.mark.parametrize("bad", ["soon", None, -1, float("nan"), float("inf")])
def test_invalid_interval_falls_back_to_30_seconds_with_a_warning(bad, caplog):
    with caplog.at_level(logging.WARNING, logger=revalidation.logger.name):
        assert resolve_revalidate_seconds(4, bad) == 30.0
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_revalidation_and_the_load_lock_agree(storage):
    """Callers that find a dropped context together still load it once."""
    service = _service(storage)
    service._load_context("space-a")
    storage.etag = "v2"
    _age(service, INTERVAL + 1)
    storage.head_delay = 0.1
    storage.loads = 0
    storage.heads = 0

    with ThreadPoolExecutor(8) as pool:
        contexts = list(pool.map(lambda _: service._load_context("space-a"), range(8)))

    assert storage.heads == 2  # one revalidation, plus the ETag read before the one reload
    assert storage.loads == 1
    assert {c.built_from for c in contexts} <= {"v1", "v2"}
    assert service._load_context("space-a").built_from == "v2"
