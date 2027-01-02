"""Provide RF recommendations for MAPE-K control."""

from core.feature_adapter import prepare_metrics, build_features


class RFAdvisor:
    def __init__(self, model, cores, memory, symptom, score):
        if symptom not in (0, 1, 2):
            raise ValueError("Invalid symptom encoding")

        self.model = model
        self.cores = cores
        self.memory = memory
        self.symptom = symptom
        self.score = score

    def predict(self, sample):
        try:
            metrics = prepare_metrics(
                sample, self.cores, self.memory
            )

            features = build_features(
                metrics, self.symptom, self.score
            )

            if features is None:
                return {
                    "status": "skipped",
                    "reason": "incomplete_metrics",
                    "rf_level": None,
                }

            result = self.model.predict(features)
            prediction = result["prediction"]

            if prediction not in (0, 1, 2):
                raise ValueError("Invalid RF prediction")

            return {
                "status": "ok",
                "rf_prediction": prediction,
                "rf_level": prediction,
                "inference_ms": result["inference_ms"],
            }

        except Exception as error:
            return {
                "status": "error",
                "reason": str(error),
                "rf_level": None,
            }
