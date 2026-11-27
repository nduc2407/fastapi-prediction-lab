"""Dịch vụ model: nạp một lần bằng joblib.load, dự đoán, cache đĩa bằng joblib.Memory."""

import threading
import warnings
from collections.abc import Callable
from pathlib import Path

warnings.filterwarnings("ignore")

import joblib
from sklearn.pipeline import Pipeline

from .config import CACHE_DIR, CACHE_SIZE
from .schemas import CacheStats, PredictionOutput, ScoredCategory

Ranked = tuple[tuple[str, float], ...]  # (nhãn, xác suất) giảm dần, bất biến nên an toàn để cache


class JoblibDiskCache:
    """Disk-based cache dùng joblib.Memory (Chapter 12: Caching results with Joblib),
    bọc lock để đếm chính xác hit/miss khi nhiều thread chạy song song."""

    def __init__(self, location: Path = CACHE_DIR, max_size: int = CACHE_SIZE) -> None:
        self._location = Path(location)
        self._location.mkdir(parents=True, exist_ok=True)
        self._max_size = max_size
        self._memory = joblib.Memory(location=str(self._location), verbose=0)
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0
        self._miss_flag = False
        self._compute_fn: Callable[[str], Ranked] | None = None

        @self._memory.cache
        def _cached_predict(text: str) -> Ranked:
            self._miss_flag = True
            if self._compute_fn is None:
                raise RuntimeError("Compute function chưa được thiết lập")
            return self._compute_fn(text)

        self._cached_predict = _cached_predict

    def get_or_compute(
        self, text: str, compute_fn: Callable[[str], Ranked]
    ) -> tuple[Ranked, bool]:
        """Trả về (kết quả, cached). Lần đầu miss sẽ tính toán và ghi xuống đĩa qua joblib.Memory."""
        with self._lock:
            self._miss_flag = False
            self._compute_fn = compute_fn
            try:
                ranked = self._cached_predict(text)
            finally:
                self._compute_fn = None

            if self._miss_flag:
                self.misses += 1
                return ranked, False
            self.hits += 1
            return ranked, True

    def clear(self) -> None:
        with self._lock:
            self._memory.clear(warn=False)
            self._location.mkdir(parents=True, exist_ok=True)
            self.hits = 0
            self.misses = 0

    def _disk_entry_count(self) -> int:
        if not self._location.exists():
            return 0
        return sum(1 for _ in self._location.rglob("output.pkl"))

    def stats(self) -> CacheStats:
        with self._lock:
            total = self.hits + self.misses
            return CacheStats(
                size=self._disk_entry_count(),
                max_size=self._max_size,
                hits=self.hits,
                misses=self.misses,
                hit_rate=round(self.hits / total, 4) if total else 0.0,
            )


class NewsgroupsModel:
    def __init__(self, cache_dir: Path = CACHE_DIR, cache_size: int = CACHE_SIZE) -> None:
        self.model: Pipeline | None = None
        self.targets: list[str] = []
        self.metadata: dict = {}
        self.cache = JoblibDiskCache(location=cache_dir, max_size=cache_size)

    def load(self, path: Path) -> None:
        loaded = joblib.load(path)
        # Backward-compat: support both 2-tuple and 3-tuple
        if len(loaded) == 3:
            self.model, self.targets, self.metadata = loaded
        else:
            self.model, self.targets = loaded
            self.metadata = {}

    @property
    def ready(self) -> bool:
        return self.model is not None

    def _rank(self, proba_row) -> Ranked:
        order = proba_row.argsort()[::-1]
        return tuple((self.targets[i], float(proba_row[i])) for i in order)

    @staticmethod
    def _output(ranked: Ranked, cached: bool, top_k: int = 3) -> PredictionOutput:
        top = [ScoredCategory(category=c, probability=round(p, 4)) for c, p in ranked[:top_k]]
        return PredictionOutput(
            category=top[0].category, confidence=top[0].probability, top=top, cached=cached
        )

    def _compute(self, cleaned_text: str) -> Ranked:
        if self.model is None:
            raise RuntimeError("Model chưa được nạp")
        return self._rank(self.model.predict_proba([cleaned_text])[0])

    def predict(self, text: str) -> PredictionOutput:
        if self.model is None:
            raise RuntimeError("Model chưa được nạp")
        cleaned = text.strip()
        ranked, cached = self.cache.get_or_compute(cleaned, self._compute)
        return self._output(ranked, cached=cached)

    def predict_batch(self, texts: list[str]) -> list[PredictionOutput]:
        """Batch predict: tận dụng joblib.Memory cache cho từng văn bản trong lô."""
        if self.model is None:
            raise RuntimeError("Model chưa được nạp")
        return [self.predict(t) for t in texts]
