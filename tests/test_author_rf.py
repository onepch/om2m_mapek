import unittest
from pathlib import Path

from core.author_rf import AuthorRF
from core.feature_adapter import RF_FEATURES


MODEL_PATH = Path("models/random_forest_model.joblib")


class AuthorRFTest(unittest.TestCase):

    def test_untrusted_model(self):
        with self.assertRaises(ValueError):
            AuthorRF(MODEL_PATH)

    def test_missing_model(self):
        with self.assertRaises(FileNotFoundError):
            AuthorRF("missing.joblib", trust_model=True)

    @unittest.skipUnless(MODEL_PATH.is_file(), "RF model not downloaded")
    def test_model_loading(self):
        model = AuthorRF(MODEL_PATH, trust_model=True)

        self.assertEqual(model.model.n_features_in_, 12)
        self.assertEqual(
            tuple(model.model.feature_names_in_),
            RF_FEATURES,
        )
        self.assertEqual(
            set(model.model.classes_), {0, 1, 2}
        )

    @unittest.skipUnless(MODEL_PATH.is_file(), "RF model not downloaded")
    def test_prediction(self):
        model = AuthorRF(MODEL_PATH, trust_model=True)
        features = dict.fromkeys(RF_FEATURES, 1.0)

        result = model.predict(features)

        self.assertIn(result["prediction"], {0, 1, 2})
        self.assertGreaterEqual(result["inference_ms"], 0)

    @unittest.skipUnless(MODEL_PATH.is_file(), "RF model not downloaded")
    def test_incomplete_features(self):
        model = AuthorRF(MODEL_PATH, trust_model=True)

        with self.assertRaises(ValueError):
            model.predict({"rtt": 0.5})


if __name__ == "__main__":
    unittest.main()
