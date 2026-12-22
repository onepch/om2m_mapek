# 預訓練 Random Forest 模型

## 模型來源

本專案使用作者提供的預訓練 Random Forest（RF）模型，不重新進行模型訓練。

下載來源：

https://huggingface.co/Youness35271/QoSModel

下載並解壓縮後，將模型放置於：

`models/random_forest_model.joblib`

## 模型參數

| 項目 | 數值 |
|---|---|
| 分類器 | RandomForestClassifier |
| 輸入特徵數量 | 12 |
| 決策樹數量 | 300 |
| 最大深度 | 10 |
| Random state | 42 |
| 分類類別 | 0、1、2 |
| scikit-learn 版本 | 1.5.2 |

## 模型完整性驗證

本專案使用的模型 SHA256：

```
9c03b1f3a3db0eba0f0bb9c0ffcab0183574872dae4acd1027e24c338b27e521
```

請於專案根目錄執行：

```bash
sha256sum models/random_forest_model.joblib
```

確認輸出的 SHA256 與上述數值一致，以確保實驗使用相同的模型檔案。

## 安全性與授權

載入 Joblib 序列化模型時可能執行任意程式碼，因此僅應載入可信任來源的模型。
由於尚未確認模型的重新散布授權，本專案不直接提供模型檔案，請自行從原始來源下載。

## 目前限制

目前已確認模型可以載入，且輸入特徵名稱、順序及分類類別符合預期。
部分特徵的前處理方式及數值尺度仍待確認，因此模型載入成功不代表已驗證其在本專案環境中的預測準確率。
