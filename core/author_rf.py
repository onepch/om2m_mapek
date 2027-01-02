"""Load the pretrained Random Forest QoS model."""

from pathlib import Path
from time import perf_counter

import joblib
import pandas as pd
from sklearn.ensemble import RandomForestClassifier

from core.feature_adapter import RF_FEATURES, validate_features


class AuthorRF:
    def __init__(self, model_path, *, trust_model=False):
        if not trust_model:
            raise ValueError("Loading requires a trusted model")

        path = Path(model_path)

        if not path.is_file():
            raise FileNotFoundError(path)

        self.model = joblib.load(path)

        if not isinstance(self.model, RandomForestClassifier):
            raise TypeError("Expected a Random Forest classifier")

        if self.model.n_features_in_ != len(RF_FEATURES):
            raise ValueError("Unexpected number of features")

        names = tuple(self.model.feature_names_in_)

        if names != RF_FEATURES:
            raise ValueError("Unexpected feature names or order")

        if set(self.model.classes_) != {0, 1, 2}:
            raise ValueError("Unexpected prediction classes")

    def predict(self, features):
        values = validate_features(features)
        frame = pd.DataFrame([values], columns=RF_FEATURES)

        start = perf_counter()
        prediction = self.model.predict(frame)
        elapsed_ms = (perf_counter() - start) * 1000

        return {
            "prediction": int(prediction[0]),
            "inference_ms": elapsed_ms,
        }
