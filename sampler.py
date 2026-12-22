"""Background three-minute production sampling using the shared refresh coordinator."""

import logging
import threading

log = logging.getLogger(__name__)


class ProductionSampler:
    """Poll through RefreshCoordinator so manual and automatic reads share throttling."""

    def __init__(self, coordinator, store, interval_seconds=180):
        self.coordinator = coordinator
        self.store = store
        self.interval_seconds = float(interval_seconds)
        if self.interval_seconds <= 0:
            raise ValueError("interval_seconds must be greater than zero")
        self._stop = threading.Event()
        self._thread = None
        self._original_refresh = coordinator.refresh
        self._record_lock = threading.Lock()
        self._closed = False
        if getattr(coordinator.refresh, "__self__", None) is not None:
            owner = getattr(coordinator.refresh, "__self__", None)
            if isinstance(owner, ProductionSampler):
                raise RuntimeError("A ProductionSampler is already attached")
        coordinator.refresh = self._refresh_and_record

    def _refresh_and_record(self):
        result = self._original_refresh()
        if result.get("status") == "ok" and result.get("reading"):
            try:
                with self._record_lock:
                    self.store.record_reading(
                        result["reading"], result["last_successful_update"]
                    )
                    self.store.rollup_closed_hours(result["last_successful_update"])
                    self.store.prune_raw_samples(result["last_successful_update"])
            except Exception:
                log.exception("Could not store successful inverter reading")
        return result

    def sample_once(self):
        """Run one coordinated refresh; return its API-shaped result."""
        return self.coordinator.refresh()

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="hoymiles-production-sampler", daemon=True
        )
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            try:
                self.sample_once()
            except Exception:
                log.exception("Automatic production sample failed")
            self._stop.wait(self.interval_seconds)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        if getattr(self.coordinator.refresh, "__self__", None) is self:
            self.coordinator.refresh = self._original_refresh
