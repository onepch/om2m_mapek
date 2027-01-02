# Pretrained Random Forest Model

## Model Source

This project uses the pretrained Random Forest (RF) model provided by the authors of the reference paper without retraining it.

Download the model from:

https://huggingface.co/Youness35271/QoSModel

After downloading and extracting the archive, place the model at:

`models/random_forest_model.joblib`

## Model Parameters

| Parameter | Value |
|---|---|
| Classifier | RandomForestClassifier |
| Number of input features | 12 |
| Number of trees | 300 |
| Maximum depth | 10 |
| Random state | 42 |
| Classes | 0, 1, 2 |
| scikit-learn version | 1.5.2 |

## Model Integrity Verification

SHA-256 checksum of the model used in this project:

```
9c03b1f3a3db0eba0f0bb9c0ffcab0183574872dae4acd1027e24c338b27e521
```

Run the following command from the project root:

```bash
sha256sum models/random_forest_model.joblib
```

Verify that the checksum matches the value above to ensure that the experiments use the same model file.

## Security and Licensing

Loading a model serialized with Joblib may execute arbitrary code. Only load models from trusted sources.

The model is not included in this repository because its redistribution rights have not been confirmed. Download it directly from the original source.

## Limitations

Model loading has been verified, and the input feature names, feature order, and output classes match the expected values.

Some feature preprocessing methods and numerical scales remain unconfirmed. Successful model loading does not establish prediction accuracy in this project's environment.

Tree threshold inspection (`diagnose.py --model ... --trust-model`) identifies distribution differences that may contribute to the pretrained model's tendency to output class `2` in our OM2M experiments:

- `timestamp` holds `44.8%` feature importance, with all 3,769 tree splits confined to a ~1,088-second window on `2024-08-17 18:41:04–18:59:12 UTC` (`1723920064`–`1723921152`), so real wall-clock timestamps fall above every split threshold.
- `symptom_encoded` holds `17.0%` importance (`0.5` / `1.5` splits) and is fixed to `1` during runs because dynamic encoding is unconfirmed.
- `ram` splits lie in `83.6%`–`96.4%` and `throughput` splits in `0.27`–`1.20 req/s`, whereas OM2M runs observe MN-CSE process RAM around `6.5%`–`7.0%` of host memory and `35`–`200 req/s`.

This repository keeps real wall-clock `timestamp` inputs intact (never spoofing 2024 timestamps to match training time leakage), diagnoses out-of-distribution behavior explicitly in `diagnose.py`, and provides opt-in safety guardrails (`--overload-floor` + `--recovery-policy rule`, or `--ml-guardrails` in `run_cse.py`) when mitigating unsafe RF predictions.
