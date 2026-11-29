"""视觉基线：证据哈希（防篡改）与感知 diff 判定（概率近似）严格分离。

对齐 harness-workflow §4.10 四子项，并吸收跨领域实证：
- baseline 文件 sha256 是**确定性**证据，用于防篡改与 protected_paths；
- diff_metric 是**概率近似**判定，用两级阈值（per-pixel YIQ 感知差 + 整图差异比例）；
- 首版基线由人确认（confirmed_by），AI 不得把当前渲染直接转正（RT-18）；
- 漂移必须归因分岔：代码回归修代码 / 有意 UI 变更人审更新基线。
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops

BASELINE_DIR_NAME = "baseline"
MANIFEST_NAME = "manifest.json"
# Playwright toHaveScreenshot 默认 threshold=0.2（YIQ 感知色差），整图比例阈值默认 0。
DEFAULT_PIXEL_THRESHOLD = 0.2
DEFAULT_MAX_DIFF_RATIO = 0.0


@dataclass
class BaselineRecord:
    """单场景基线元数据；confirmed_by 为空表示首版尚未被人确认。"""

    scene_id: str
    sha256: str
    viewport: dict[str, int]
    driver: str
    stable_at: str
    confirmed_by: str | None = None
    confirmed_at: str | None = None
    pixel_threshold: float = DEFAULT_PIXEL_THRESHOLD
    max_diff_ratio: float = DEFAULT_MAX_DIFF_RATIO
    drift_reason: str | None = None

    @property
    def confirmed(self) -> bool:
        return bool(self.confirmed_by)


@dataclass
class DiffResult:
    """感知比对结果：两个阈值独立命中才判视觉等价。"""

    scene_id: str
    actual_sha256: str
    baseline_sha256: str
    diff_pixel_ratio: float
    max_pixel_delta: float
    within_pixel_threshold: bool
    within_image_threshold: bool
    pixel_threshold: float
    max_diff_ratio: float

    @property
    def identical(self) -> bool:
        return self.actual_sha256 == self.baseline_sha256

    @property
    def visually_equal(self) -> bool:
        return self.within_pixel_threshold and self.within_image_threshold

    def as_fields(self) -> dict[str, Any]:
        """转成判据引擎的 meta 字段（不含 ok，判定权仍在 criteria.py）。"""
        return {
            "actualSha256": self.actual_sha256,
            "baselineSha256": self.baseline_sha256,
            "sha256": self.actual_sha256,
            "referenceSha256": self.baseline_sha256,
            "diffMetric": round(self.diff_pixel_ratio, 6),
            "maxPixelDelta": round(self.max_pixel_delta, 4),
            "verdictMachineDecidable": True,
            "diffMetricPresent": True,
        }


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _yiq(r: int, g: int, b: int) -> tuple[float, float, float]:
    y = 0.299 * r + 0.587 * g + 0.114 * b
    i = 0.596 * r - 0.274 * g - 0.322 * b
    q = 0.211 * r - 0.523 * g + 0.312 * b
    return y, i, q


def _perceptual_distance(left: tuple[int, ...], right: tuple[int, ...]) -> float:
    """YIQ 空间欧氏距离，与 Playwright pixelmatch 的感知阈值同量纲。"""
    ly, li, lq = _yiq(*left[:3])
    ry, ri, rq = _yiq(*right[:3])
    return math.sqrt((ly - ry) ** 2 + (li - ri) ** 2 + (lq - rq) ** 2) / math.sqrt(3 * 255**2)


def compare_images(
    actual: bytes,
    reference: bytes,
    scene_id: str,
    *,
    pixel_threshold: float = DEFAULT_PIXEL_THRESHOLD,
    max_diff_ratio: float = DEFAULT_MAX_DIFF_RATIO,
) -> DiffResult:
    """两级比对：先算每像素感知距离，再算整图超阈像素比例。"""
    actual_sha = sha256_bytes(actual)
    reference_sha = sha256_bytes(reference)
    import io

    with Image.open(io.BytesIO(actual)) as img_a, Image.open(io.BytesIO(reference)) as img_r:
        if img_a.size != img_r.size:
            # 尺寸不同：整图视为全差异，不用缩放抹平（缩放会掩盖布局回归）。
            return DiffResult(
                scene_id=scene_id,
                actual_sha256=actual_sha,
                baseline_sha256=reference_sha,
                diff_pixel_ratio=1.0,
                max_pixel_delta=1.0,
                within_pixel_threshold=False,
                within_image_threshold=False,
                pixel_threshold=pixel_threshold,
                max_diff_ratio=max_diff_ratio,
            )
        a = img_a.convert("RGB")
        r = img_r.convert("RGB")
        diff = ImageChops.difference(a, r)
        # tobytes() 避免 Pillow 14 移除 getdata() 的兼容风险。
        raw_a, raw_r = a.tobytes(), r.tobytes()
        pixels_a = [
            tuple(raw_a[i : i + 3]) for i in range(0, len(raw_a), 3)
        ]
        pixels_r = [
            tuple(raw_r[i : i + 3]) for i in range(0, len(raw_r), 3)
        ]
        hist = diff.histogram()
        # hist 每通道 256 桶；任通道非 0 的原始像素即候选差异，再用 YIQ 阈值过滤。
        total = len(pixels_a)
        over = 0
        max_delta = 0.0
        for pa, pr in zip(pixels_a, pixels_r):
            delta = _perceptual_distance(pa, pr)
            max_delta = max(max_delta, delta)
            if delta > pixel_threshold:
                over += 1
        ratio = over / total if total else 0.0
        # hist 仅用于快速判完全相同（无差异像素），不影响上面的感知判定。
        has_raw_diff = any(hist[i] for i in range(256)) or any(
            hist[256 + i] for i in range(256)
        ) or any(hist[512 + i] for i in range(256))
        within_pixel = not has_raw_diff or max_delta <= pixel_threshold
        return DiffResult(
            scene_id=scene_id,
            actual_sha256=actual_sha,
            baseline_sha256=reference_sha,
            diff_pixel_ratio=ratio,
            max_pixel_delta=max_delta,
            within_pixel_threshold=bool(within_pixel),
            within_image_threshold=ratio <= max_diff_ratio,
            pixel_threshold=pixel_threshold,
            max_diff_ratio=max_diff_ratio,
        )


class BaselineStore:
    """baseline 目录读写；此目录应入库并列 protected_paths，运行时证据不入库。"""

    def __init__(self, evidence_root: Path) -> None:
        self.dir = Path(evidence_root) / BASELINE_DIR_NAME

    def _path(self, scene_id: str) -> Path:
        return self.dir / f"{scene_id}.png"

    def manifest_path(self) -> Path:
        return self.dir / MANIFEST_NAME

    def load(self, scene_id: str) -> BaselineRecord | None:
        manifest = self.manifest_path()
        if not manifest.exists():
            return None
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        record = payload.get(scene_id)
        return BaselineRecord(**record) if record else None

    def save_candidate(self, scene_id: str, raw: bytes, **meta: Any) -> BaselineRecord:
        """仅生成**候选**基线（confirmed_by 为空）；首版必须人审后转正。"""
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self._path(scene_id)
        path.write_bytes(raw)
        record = BaselineRecord(
            scene_id=scene_id,
            sha256=sha256_bytes(raw),
            confirmed_by=None,
            confirmed_at=None,
            **meta,
        )
        self._write_record(scene_id, record)
        return record

    def confirm(self, scene_id: str, reviewer: str, at: str) -> BaselineRecord:
        """人审转正：只允许显式传入 reviewer，禁止 AI 自签。"""
        record = self.load(scene_id)
        if record is None:
            raise KeyError(f"no candidate baseline for scene: {scene_id}")
        raw = self._path(scene_id).read_bytes()
        if sha256_bytes(raw) != record.sha256:
            raise ValueError(f"baseline file drifted since candidate: {scene_id}")
        record.confirmed_by = reviewer
        record.confirmed_at = at
        self._write_record(scene_id, record)
        return record

    def read_baseline_bytes(self, scene_id: str) -> bytes | None:
        path = self._path(scene_id)
        return path.read_bytes() if path.exists() else None

    def verify_integrity(self, scene_id: str) -> bool:
        record = self.load(scene_id)
        raw = self.read_baseline_bytes(scene_id)
        return bool(record and raw and sha256_bytes(raw) == record.sha256)

    def _write_record(self, scene_id: str, record: BaselineRecord) -> None:
        manifest = self.manifest_path()
        payload = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
        payload[scene_id] = asdict(record)
        manifest.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


def classify_drift(diff: DiffResult, *, intentional_change_ticket: str | None) -> str:
    """漂移分岔：有人审工单且非等同 → 有意 UI 变更；否则一律代码回归。"""
    if diff.visually_equal:
        return "no_drift"
    if intentional_change_ticket and not diff.identical:
        return "intentional_ui_change"
    return "code_regression"
