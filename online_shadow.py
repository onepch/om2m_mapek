"""Run exploratory RF predictions during experiments."""

import asyncio

from feature_adapter import RF_FEATURES, prepare_metrics
from shadow_rf import build_features


SHADOW_FIELDS = (
    "t",
    "rule_level",
    "status",
    "reason",
    "rf_prediction",
    "inference_ms",
    *RF_FEATURES,
)


class OnlineShadow:
    def __init__(self, model, cores, memory, score):
        self.model = model
        self.cores = cores
        self.memory = memory
        self.score = score
        self.rows = []
        self.pending = None

    def _base(self, sample, symptom):
        return {
            "t": sample["t"],
            "rule_level": sample["level"],
            "symptom_encoded": symptom,
            "performance_score": self.score,
        }

    def _predict(self, sample):
        metrics = prepare_metrics(
            sample, self.cores, self.memory
        )

        rows = []

        for symptom in (0, 1, 2):
            base = self._base(sample, symptom)
            features = build_features(
                metrics, symptom, self.score
            )

            if features is None:
                rows.append({
                    **base,
                    "status": "skipped",
                    "reason": "incomplete_metrics",
                })
                continue

            result = self.model.predict(features)

            rows.append({
                **base,
                **features,
                "status": "ok",
                "rf_prediction": result["prediction"],
                "inference_ms": result["inference_ms"],
            })

        return rows

    async def _run(self, sample):
        try:
            rows = await asyncio.to_thread(
                self._predict, sample
            )
            self.rows.extend(rows)

        except Exception as error:
            for symptom in (0, 1, 2):
                self.rows.append({
                    **self._base(sample, symptom),
                    "status": "error",
                    "reason": str(error),
                })

    def submit(self, sample):
        if self.pending and not self.pending.done():
            for symptom in (0, 1, 2):
                self.rows.append({
                    **self._base(sample, symptom),
                    "status": "skipped",
                    "reason": "worker_busy",
                })
            return

        self.pending = asyncio.create_task(
            self._run(sample.copy())
        )

    async def finish(self):
        if self.pending is not None:
            await self.pending

        self.rows.sort(
            key=lambda row: (
                row["t"], row["symptom_encoded"]
            )
        )
