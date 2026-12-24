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
