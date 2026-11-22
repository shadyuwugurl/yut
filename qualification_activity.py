"""Content-free, process-local activity evidence for the scratch HTTP server.

Counters are observational only: no queue limits, timeouts, cancellation, model
options, or response behavior are changed. A disconnected client is not an idle
generation until its handler actually exits. No request contents are accepted.
"""
from contextlib import contextmanager
import hashlib
from pathlib import Path
import threading
import time
import uuid


class QualificationActivity:
    def __init__(self, *, enabled=False, server_source_sha256=None):
        self.enabled = enabled
        self.process_instance = uuid.uuid4().hex
        self.started = time.time()
        self.source_sha256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        self.server_source_sha256 = server_source_sha256
        self._lock = threading.Lock()
        self._accepted = self._terminal = self._inflight = self._queued = self._active = 0
        self._workers = 0

    def metadata(self):
        return {'enabled': self.enabled, 'schema_version': 2,
            'process_instance': self.process_instance, 'started': self.started,
            'source_sha256': self.source_sha256,
            'server_source_sha256': self.server_source_sha256}

    def snapshot(self):
        with self._lock:
            return dict(self.metadata(), accepted=self._accepted, terminal=self._terminal,
                inflight=self._inflight, queued=self._queued,
                # Existing idle observers check active==0. Include the worker
                # even after every HTTP handler has delivered its early result.
                active=self._active + self._workers, workers=self._workers)

    @contextmanager
    def worker(self):
        if self.enabled:
            with self._lock:
                self._workers += 1
        try:
            yield
        finally:
            if self.enabled:
                with self._lock:
                    self._workers -= 1

    @contextmanager
    def handler(self):
        ticket = _HandlerActivity(self)
        if self.enabled:
            with self._lock:
                self._accepted += 1
                self._inflight += 1
        try:
            yield ticket
        finally:
            if self.enabled:
                with self._lock:
                    # Nested context managers have already cleared their own
                    # queue/generation state, including exceptional exits.
                    self._inflight -= 1
                    self._terminal += 1


class _HandlerActivity:
    def __init__(self, owner):
        self.owner = owner
        self.stage = 'handler'

    @contextmanager
    def waiting(self):
        if self.owner.enabled:
            with self.owner._lock:
                if self.stage != 'handler':
                    raise RuntimeError('Invalid activity queue transition')
                self.stage = 'queued'
                self.owner._queued += 1
        try:
            yield
        finally:
            if self.owner.enabled:
                with self.owner._lock:
                    if self.stage == 'queued':
                        self.owner._queued -= 1
                    self.stage = 'handler'

    @contextmanager
    def running(self):
        if self.owner.enabled:
            with self.owner._lock:
                if self.stage != 'queued':
                    raise RuntimeError('Generation must follow queued activity')
                self.owner._queued -= 1
                self.owner._active += 1
                self.stage = 'active'
        try:
            yield
        finally:
            if self.owner.enabled:
                with self.owner._lock:
                    self.owner._active -= 1
                    self.stage = 'handler'
