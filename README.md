# oneM2M / OM2M 規則式 MAPE-K 自動卸載實驗

## 0. 核心想法：過載由程式模擬，門檻與主機性能無關
閘道內用「容量模型」代表 CSE：固定 worker 數、固定服務時間、有限佇列。本地容量固定為 4 / 0.04 s = 100 req/s，門檻用「需求 ÷ 容量」的比例表示。

| 後端 | 需要 OM2M | 時間 | 用途 |
|---|---|---|---|
| `sim`（預設） | 否 | 虛擬時鐘，不到 1 秒跑完約 95 秒情境 | 調門檻、做主要比較；同種子結果相同 |
| `om2m` | 是 | 真實時間 | 驗證 oneM2M 寫入流程、整合 Demo |

`om2m` 模式沿用同一容量模型，之後才真的寫入 CSE。因此它展示的是「模擬過載＋真實 oneM2M 寫入」，**不能**宣稱量到了 OM2M 本身的過載極限。

## 1. 架構

```mermaid
flowchart LR
    W[workload.py<br/>固定種子負載] --> G[閘道：路由 Execute]
    G -->|local| L[容量模型 4 workers] -->|om2m 模式| MN[(MN-CSE :8282)]
    G -->|cloud +80ms| C[容量模型 32 workers] -->|om2m 模式| IN[(IN-CSE :8080)]
    G -. 到達率 .-> M[Monitor]
    L -. 佇列長度 .-> M
    M --> A[Analyze<br/>5 筆視窗] --> P[Plan<br/>遲滯與駐留] --> G
    K[(Knowledge<br/>config.py、視窗、目前等級)] --- A
    K --- P
    G --> R[CSV] --> Rep[report.py]
```

```mermaid
stateDiagram-v2
    [*] --> L0
    L0: L0 保持本地
    L1: L1 低優先上雲
    L2: L2 全部上雲
    L0 --> L1: 總需求 ≥ 0.75（或排隊 > 8）
    L0 --> L2: 高優先需求 ≥ 0.75
    L1 --> L2: 高優先需求 ≥ 0.75
    L2 --> L1: 高優先需求 < 0.55 且駐留 ≥ 5s
    L1 --> L0: 總需求 < 0.55 且駐留 ≥ 5s
```

## 2. 設計取捨

**卸載方式：閘道改路由。**
`<subscription>` 是先寫入本地再通知，本地寫入成本沒有減少，還多了通知成本。`<group>` 的 fanOut 由 CSE 代為分送，會增加本地負擔。改路由讓請求根本不進 MN-CSE，程式也最少。代價是資料分散在兩個 CSE，查詢端必須兩邊都讀，本專案未處理資料同步。

**監控指標：需求比例，而不是本地 CPU 或 RTT。**
卸載後本地 CPU 與 RTT 會立刻下降，若用它們決定恢復，系統會誤以為尖峰結束而切回，造成振盪。閘道看得到所有到達的請求，需求不受路由影響。排隊長度只用在 L0 升級，作為輔助警訊。限制是此法假設服務時間已知且穩定。

**三級決策。**
L1 只移走低優先（溫濕度），警報留在本地享有低延遲。只有當高優先流量本身就超過門檻時才進 L2，因為全部上雲會讓警報多出 80 ms。這與論文依嚴重度分三級的精神相同，但具體條件是本專案自訂的。

**防誤報。**
每 0.5 秒取樣，5 筆中至少 4 筆超標才升級。1 秒尖峰最多影響約 3 筆，因此不會觸發（Poisson 雜訊下是機率性的）。代價是反應延遲約 2 秒，這段時間請求會排隊。

**防振盪。**
升級門檻 0.75、降級門檻 0.55，中間是遲滯帶。降級要求整個視窗都平穩、停留至少 5 秒，且一次只降一級。升級不受駐留限制，原則是「升得快、降得慢」。

**指標避免被扭曲。**
RTT 從閘道送出端量，包含雲端網路延遲。拒絕與逾時都算失敗；RTT 只算成功者，所以必須和成功率一起看。本地 CPU 下降是卸載的必然結果，所以同時列出雲端 CPU 與卸載比例。

## 3. 檔案

| 檔案 | 用途 |
|---|---|
| `config.py` | 容量、門檻、視窗、負載曲線 |
| `workload.py` | 產生可重現的請求時間表 |
| `backends.py` | 容量模型、OM2M HTTP 客戶端 |
| `controller.py` | MAPE-K 決策與路由 |
| `run_experiment.py` | 主程式、虛擬時鐘、記錄 CSV |
| `report.py` | 摘要表與比較圖 |

三種模式：`baseline`（不卸載）、`naive`（單一門檻立即切換，用來對照防振盪效果）、`mapek`。

`requests.csv` 欄位：送出時間、階段、優先權、路由、等級、狀態（ok/rejected/timeout/error）、RTT。
`samples.csv` 欄位：時間、等級、總需求比、高優先需求比、本地佇列、本地與雲端模擬 CPU、MN 真實 CPU。

## 4. 操作步驟（WSL2 Ubuntu 22.04）

標示 **PowerShell** 的指令在 Windows 執行，其他都在 Ubuntu 終端機執行。`<...>` 要換成您自己的值，連角括號一起取代。建議先完成 A 部分，確認程式正常後再做 B 部分。

### A. 只跑模擬（不需要 OM2M）

#### A1. 安裝 WSL（已安裝可跳過）
1. 開始功能表搜尋 PowerShell，按右鍵選「以系統管理員身分執行」。
2. **PowerShell** 執行：
```powershell
wsl --install -d Ubuntu-22.04
```
3. 重新開機。開啟「Ubuntu 22.04」，依提示設定使用者名稱與密碼（輸入密碼時畫面不會顯示字元，是正常的）。
4. 確認版本，**PowerShell** 執行 `wsl -l -v`，Ubuntu-22.04 的 VERSION 欄應為 `2`。

#### A2. 安裝套件
```bash
sudo apt update
sudo apt install -y python3 python3-matplotlib unzip curl
python3 --version        # Ubuntu 22.04 預期是 3.10.x
```

#### A3. 複製並解壓縮專案
假設 `om2m_mapek.zip` 在 Windows 的「下載」資料夾：
```bash
ls /mnt/c/Users/                 # 查出您的 Windows 帳號資料夾名稱
cp /mnt/c/Users/<帳號>/Downloads/om2m_mapek.zip ~/
cd ~
unzip om2m_mapek.zip
cd om2m_mapek
ls
```
預期看到 `README.md`、`config.py`、`run_experiment.py`、`dashboard.py` 等檔案。之後的 `python3` 指令都要在這個資料夾內執行。

#### A4. 跑三種模式
```bash
python3 run_experiment.py --mode baseline --seed 1
python3 run_experiment.py --mode naive --seed 1
python3 run_experiment.py --mode mapek --seed 1
```
每次都應顯示 `完成：8863 筆請求 → results/sim_seed1/<模式>`。模擬使用虛擬時間，幾秒內就會結束。若您改過 `config.py`，筆數會不同。

#### A5. 看數字與圖
```bash
python3 report.py results/sim_seed1
```
終端機會列出各模式、優先權、階段的成功率與 RTT，並產生 `results/sim_seed1/compare.png`。先看每個模式的「全部」那一列，以及下方的 CPU、卸載比例、切換次數。

#### A6. 看動態儀表板
```bash
python3 dashboard.py results/sim_seed1
cd results/sim_seed1
explorer.exe .
cd ~/om2m_mapek
```
在跳出的檔案總管中，雙擊 `dashboard.html`（動態圖）或 `compare.png`（靜態比較圖）。

#### A7. 改參數再比較
```bash
cp config.py config.py.bak       # 先備份
nano config.py                   # Ctrl+O、Enter 存檔，Ctrl+X 離開
```
一次只改一個參數（例如 `UP_VOTES`），然後重做 A4 到 A6。結果會覆蓋同一資料夾；要保留舊結果，可在 `run_experiment.py` 後加 `--out results_new`，之後的路徑也改成 `results_new/sim_seed1`。

### B. 接上 OM2M

#### B1. 安裝 Java 8
```bash
sudo apt install -y openjdk-8-jre-headless
sudo update-alternatives --config java    # 有多個版本時，輸入 Java 8 的編號
java -version                             # 預期版本字串以 1.8 開頭
```

#### B2. 下載 OM2M
1. 用 Windows 瀏覽器開啟 https://gitlab.eclipse.org/eclipse/om2m/om2m/-/releases 。
2. 下載正式版（本文件撰寫時，頁面列出的最新正式版是 v1.4.1）。請下載可執行版本，不是原始碼。
3. 解壓縮到 WSL 家目錄：
```bash
mkdir -p ~/om2m
cp /mnt/c/Users/<帳號>/Downloads/<OM2M 壓縮檔> ~/om2m/
cd ~/om2m
unzip <OM2M 壓縮檔>
find ~/om2m -name start.sh
```
`find` 應列出 IN-CSE 與 MN-CSE 各自的 `start.sh`。壓縮檔內的目錄層次我沒有實際驗證，請以 `find` 的結果為準。若解出的是另外兩個壓縮檔，再分別解壓縮。

#### B3. 檢查設定檔
分別編輯兩個資料夾裡的 `configuration/config.ini`。修改前先 `cp config.ini config.ini.bak`。

| 設定鍵 | IN-CSE | MN-CSE |
|---|---|---|
| `org.eclipse.om2m.cseType` | `IN` | `MN` |
| `org.eclipse.om2m.cseBaseId` | `in-cse` | `mn-cse` |
| `org.eclipse.om2m.cseBaseName` | `in-name` | `mn-name` |
| `org.eclipse.equinox.http.jetty.http.port` | `8080` | `8282` |
| `org.eclipse.om2m.remoteCseAddress` | 不需要 | `127.0.0.1` |
| `org.eclipse.om2m.remoteCsePort` | 不需要 | `8080` |
| `org.eclipse.om2m.remoteCseId` | 不需要 | `in-cse` |
| `org.eclipse.om2m.remoteCseName` | 不需要 | `in-name` |
| `org.eclipse.om2m.dbReset` | `true` | `true` |

`dbReset=true` 代表每次啟動都清空資料庫。要保留資料時改成 `false`。

#### B3-1. 清空資料庫（dbReset）
以下路徑適用於**從原始碼建置**、原始碼放在 `~/om2m/src` 的情況。其他安裝方式請改成自己的 `in-cse`、`mn-cse` 資料夾。
```bash
P=~/om2m/src/org.eclipse.om2m.site
MN=$P.mn-cse/target/products/mn-cse/linux/gtk/x86_64
IN=$P.in-cse/target/products/in-cse/linux/gtk/x86_64
sed -i 's/dbReset=false$/dbReset=true/' \
  $MN/configuration/config.ini \
  $IN/configuration/config.ini
# 兩行都要是 true
grep dbReset $MN/configuration/config.ini \
  $IN/configuration/config.ini
```
- 如果 `grep` 仍顯示 `false`，可能是行尾有空白或 Windows 換行字元，把 `sed` 樣式裡的 `$` 拿掉再執行一次。
- 如果 `grep` 沒有輸出，代表設定檔沒有這個鍵，請手動加上 `org.eclipse.om2m.dbReset=true`。
- `P`、`MN`、`IN` 只在目前的終端機有效，新開的終端機要重新設定。
- 重新建置 OM2M 後，`target` 內的設定可能被覆蓋，請再 `grep` 一次。

設定成 `true` 只是指定「下次啟動時清空」，必須重啟 CSE 才會生效。

#### B4. 啟動兩個 CSE
開「終端機 1」啟動 IN-CSE，並保持開著：
```bash
cd <IN-CSE 的 start.sh 所在資料夾>
sh start.sh
```
等訊息停下來後，開「終端機 2」啟動 MN-CSE：
```bash
cd <MN-CSE 的 start.sh 所在資料夾>
sh start.sh
```

#### B5. 確認兩個 CSE 可用
開「終端機 3」：
```bash
curl -i -H "X-M2M-Origin: admin:admin" http://127.0.0.1:8080/~/in-cse/in-name
curl -i -H "X-M2M-Origin: admin:admin" http://127.0.0.1:8282/~/mn-cse/mn-name
```
兩者都應回 `200`，內容是 CSEBase 資源。任一失敗時，先解決再往下做。

#### B6. 找出 MN-CSE 的 PID
```bash
ss -ltnp | grep 8282
```
輸出中的 `pid=12345` 即為 PID（數字每次啟動都不同）。

#### B7. 執行實驗
在終端機 3：
```bash
cd ~/om2m_mapek
python3 run_experiment.py --backend om2m --mode baseline --seed 1 --mn-pid <PID>
```
每個模式約需 100 秒，期間沒有進度訊息是正常的。接著依 5.4 重啟兩個 CSE，改跑 `naive`，再重啟一次跑 `mapek`。

```bash
python3 report.py results/om2m_seed1
python3 dashboard.py results/om2m_seed1
```

**版本差異（未在真實 OM2M 上驗證）：** HTTP 路徑 `/~/<id>/<name>`、XML 的 `rn` 屬性與 `api` 格式可能因版本而異。

### C. 常見問題

| 現象 | 處理方式 |
|---|---|
| `can't open file ... run_experiment.py` | 不在專案資料夾，先 `cd ~/om2m_mapek`。 |
| `report.py` 顯示「未安裝 matplotlib」 | `sudo apt install -y python3-matplotlib` |
| `report.py` 顯示「找不到任何結果」 | 確認已跑過 A4，且路徑與 `--seed`、`--backend` 相符。 |
| `curl` 顯示 `Connection refused` | CSE 尚未啟動完成，或 port 設定不同。用 `ss -ltnp` 檢查。 |
| 啟動時顯示 port 已被使用 | 舊的 CSE 還在執行。用 `ss -ltnp` 找出 PID 後 `kill <PID>`。 |
| 建立資源失敗 HTTP 0 | 連不到 CSE，重做 B5。 |
| 建立資源失敗 HTTP 403 | 檢查 CSE 的帳密是否為 `admin:admin`。 |
| 建立資源失敗 HTTP 404 | 名稱不符，用 `--mn-id --mn-name --in-id --in-name` 指定。 |
| 建立資源失敗 HTTP 400 | 看 CSE 終端機的錯誤訊息，調整 `backends.py` 的 `setup()`。 |
| `om2m` 模式大量 `timeout` 或 `error` | 主機處理不及。把 `SERVICE_TIME` 加倍，並把 `PHASES` 的 req/s 全部減半。 |

## 5. 公平比較流程

### 5.1 模擬模式（主要比較，不需要啟動或重啟 OM2M）
下面的指令沒有 `--backend om2m`，跑的是模擬。
```bash
for s in 11 12 13 14 15; do
  for m in baseline naive mapek; do python3 run_experiment.py --mode $m --seed $s; done
  python3 report.py results/sim_seed$s
done
```
看五組的平均與最差值，不要只挑一次。

### 5.2 確認三種模式的請求時間表一致
相同的 `config.py` 與 `--seed` 會產生相同的時間表。用下面的指令確認（以 seed 11 為例），三行雜湊值應相同：
```bash
for m in baseline naive mapek; do
  echo -n "$m  "
  cut -d, -f2,3 results/sim_seed11/$m/requests.csv | md5sum
done
```
`om2m` 模式是真實時間，極接近的兩筆可能對調，改比各類筆數：
```bash
for m in baseline naive mapek; do
  echo "== $m"
  cut -d, -f2,3 results/om2m_seed11/$m/requests.csv | sort | uniq -c
done
```
結果檔不會記錄當時的參數。實驗前後各執行一次 `md5sum config.py`，確認內容沒有變。

### 5.3 什麼時候需要重啟 OM2M

| 動作 | 是否重啟 CSE |
|---|---|
| `sim` 模式的 `run_experiment.py` | 不需要（也不用啟動） |
| `om2m` 模式的每一次 `run_experiment.py`（換模式、換種子都算） | 需要 |
| 修改 `config.ini` | 需要 |
| `report.py`、`dashboard.py` | 不需要 |

`om2m` 模式**不要**直接套用 5.1 的迴圈，因為中間不會重啟。

### 5.4 `om2m` 模式每一次執行的步驟
1. 確認 `dbReset=true`（B3-1）。
2. 按 Ctrl+C 停掉 MN-CSE，再停 IN-CSE。
3. 確認已停止，下面指令應沒有輸出：
```bash
ss -ltnp | grep -E '8080|8282'
```
4. 先啟動 IN-CSE，再啟動 MN-CSE（B4）。
5. 確認舊資料已清掉，兩個都應回 `404`：
```bash
curl -i -H "X-M2M-Origin: admin:admin" http://127.0.0.1:8282/~/mn-cse/mn-name/LOADTEST
curl -i -H "X-M2M-Origin: admin:admin" http://127.0.0.1:8080/~/in-cse/in-name/LOADTEST
```
程式遇到資源已存在（409）會直接繼續，不會提醒，所以這一步不要省略。

6. 啟動後固定等 60 秒，重新查 MN 的 PID（B6），再執行一次實驗（B7）。

### 5.5 降低其他干擾（主要影響 `om2m` 模式）
- 關閉瀏覽器（含儀表板）、影音、遊戲、雲端同步，避免同時掃毒或系統更新。
- 筆電接上電源，使用固定的電源模式。
- 開始前看 Windows 工作管理員，CPU 使用率應低且穩定。
- 輪換執行順序，讓每個模式都排過第一、第二、第三：

| 回合 | 種子 | 執行順序 |
|---|---|---|
| 1 | 11 | baseline → naive → mapek |
| 2 | 12 | naive → mapek → baseline |
| 3 | 13 | mapek → baseline → naive |

### 5.6 調參與種子
**調參**是正式實驗前，為了改善結果而修改 `config.py`（例如 `UP_THRESHOLD`、`DOWN_THRESHOLD`、`UP_VOTES`、`MIN_DWELL`）。

**種子**不用改檔案，用指令的 `--seed` 指定，沒寫時是 1：
```bash
python3 run_experiment.py --mode mapek --seed 11
python3 report.py results/sim_seed11
```
1. 用種子 1、2、3 反覆調參（不調參可跳過，見 5.7）。
2. 決定後固定 `config.py`，不再修改。
3. 用種子 11 到 15 跑最後結果並寫進報告。
4. 如果看完正式結果又改了參數，就換一組沒用過的種子。

### 5.7 一定要調參嗎
**不一定。** 目前的 `config.py` 已能跑出明顯對比。如果目標是 Demo 和比較「不卸載」與「規則式卸載」，可以跳過調參，直接用種子 11 到 15 跑最後結果。

調參的目的，是找一組讓卸載**反應夠快、又不亂切換**的數值：

| 參數（目前值） | 調低或調小 | 調高或調大 |
|---|---|---|
| `UP_THRESHOLD`（0.75） | 較早卸載，雲端用得多 | 較晚卸載，本地容易塞車 |
| `DOWN_THRESHOLD`（0.55） | 較晚切回本地，比較穩 | 較早切回，接近升級門檻時容易振盪 |
| `UP_VOTES`（5 筆中 4 筆） | 反應快，容易被短尖峰誤觸發 | 反應慢，排隊時間拉長 |
| `MIN_DWELL`（5 秒） | 恢復快，切換次數可能增加 | 穩定，但流量下降後仍在用雲端 |

需要調參的情況：
- 改了負載或容量，例如 `PHASES`、`LOCAL_WORKERS`、`SERVICE_TIME`。
- 結果不符合預期，例如短尖峰也觸發卸載、等級頻繁跳動，或很久才反應。

不調參時，報告要寫明這些數值是**事先設定的經驗值，不是最佳值**。如果想增加說服力，可以只挑一個參數做比較，例如 `UP_VOTES` 設 2、3、4、5，觀察反應時間和切換次數的變化，說明選值理由。這類比較用種子 1 到 3。

## 6. 驗收清單（數值為 sim、seed 1）
- [ ] baseline 整體成功率約 61%，P95 RTT 接近 1.5 秒逾時值；mapek 約 100%。
- [ ] `spike` 階段 mapek 維持 L0（`samples.csv` 第 10 到 11 秒附近），naive 會切換。
- [ ] mapek 約在第 22 秒進 L1、第 62 秒進 L2、第 82 秒回 L0。
- [ ] mapek 只切換 4 次，naive 超過 20 次。
- [ ] 本地模擬 CPU 平均由約 69% 降到約 24%，雲端由 0% 升到約 8%。

注意：naive 在這組負載下的成功率與 RTT 不比 mapek 差。mapek 的優勢是穩定（切換少），因為本模擬沒有計入切換成本。

## 7. 已知限制與風險
- 單機模擬，沒有真實網路的頻寬、掉包與抖動；雲端延遲是固定 80 ms。
- 服務時間固定，真實 CSE 的資料庫成長、GC 暫停不會出現。
- 模擬 CPU 是 worker 使用率，不是真實 CPU。`--mn-pid` 的數值僅供觀察，100% 代表一顆核心。
- 逾時的請求會從模型中取消；真實伺服器常會繼續做白工，所以 baseline 可能比實際樂觀。
- L2 之後若雲端也過載，沒有再保護的手段。
- 虛擬時鐘使用 asyncio 內部屬性，已在 Python 3.12 測過，Ubuntu 22.04 內建的 3.10 未測。
- HTTP 模式只用假的 oneM2M 伺服器（一律回 201）測過。
- 主機太慢時 `om2m` 模式可能出現額外逾時。可同時把 `SERVICE_TIME` 加倍、各階段 req/s 減半，需求比例不變。

## 8. ML 擴充點
改 `controller.py` 的 `_analyze()`，維持回傳 `(建議等級, 可否降級)`；`_plan()` 的遲滯與駐留保留，當作安全護欄。特徵可由 `self.window` 取得（需求比、高優先需求比、佇列的平均、最大值、斜率）。

**標籤洩漏風險：**
- 若用規則產生標籤，又把 `rho_total`、`rho_high` 當特徵，隨機森林只是在背門檻，高準確率沒有意義。`level` 欄也不可當特徵。
- 較好的標籤是「未來結果」，例如接下來 3 秒本地是否會違反 SLA（P95 > 300 ms 或出現失敗）。特徵只能用當下及過去的資料。
- 相鄰樣本高度相關，要依整次實驗（種子或負載曲線）切分訓練與測試，不可隨機切列。
- 收集資料時若一直開著卸載，看不到「不卸載會怎樣」，需要用 baseline 資料產生標籤。
- 只用一種負載曲線會讓模型記住時間順序，需加入多種曲線。

## 9. 動態視覺化
操作方式見 4 節的 A6。改過 `config.py` 後，重跑三種模式再執行一次 `dashboard.py` 即可更新。動畫中的圓點是依請求量抽樣的示意，不是一點代表一筆請求。

### Paper-inspired QoS-gated control (experimental)

The original mapek mode is unchanged. New comparison modes:

- mapek-qos: five matching QoS classifications trigger the rule action.
- mapek-ml: the same gate triggers one local RF prediction; on
  missing features or inference failure the rule classification is used.

Both require --backend om2m --probe --mn-pid PID --mn-ram-mb MiB
--qos-cpu-cores N. The ML mode also requires the local model and the
explicit --rf-symptom, --rf-score, and --trust-model options.
--rf-cpu-cores remains an alias.

The five-sample gate, post-transition window reset, three-poll dwell,
and cloud availability check are based on Algorithm 1 and Section 4.2
of DOI 10.1007/s10922-026-10071-4. A CSEBase GET is only a liveness
check; it is not a workload RTT or throughput measurement.

**Adaptations and limitations:**

- RTT thresholds default to the paper's 2000 and 4000 ms. The current
  1500 ms request timeout means successful RTT rarely reaches either;
  a comparative experiment should use predeclared, calibrated values
  with --qos-normal-rtt-ms and --qos-critical-rtt-ms for both
  modes. Defaults must not be interpreted as tuned OM2M thresholds.
- Critical CPU/RAM >80% or success <90% has priority over other
  conditions. Normal CPU/RAM <=65% and success >=99% are local
  definitions of qualitative thresholds; the rest is moderate.
- The original article uses server-level metrics and distinct
  latency/RTT; this implementation uses MN process measurements and
  client-observed successful CIN RTT. The rolling 5-second workload
  metrics, fixed symptom code, score proxy, timestamp units and
  published RF artifact's extra feature are not validated reproductions.
- Full offload stops MN CIN measurements. After five consecutive
  observations with fresh successful MN GET probes, low high-priority
  offered demand, and a calm local queue, the controller resumes
  partial offload without inventing RF inputs. Recovery to all-local
  processing also requires low total offered demand and a calm queue.
- If an upward transition is proposed, the IN CSEBase must answer a
  GET; otherwise the current level is retained and the event logged.
  This does not guarantee subsequent CIN writes succeed.
- This prototype invokes the local RF directly instead of the paper's
  remote prediction API, and routes HTTP requests rather than moving
  AE registrations, queued CINs or MQTT broker topics. No claim of
  exact algorithm or model reproduction is made.

Use identical QoS thresholds, probes, seeds, load and initial CSE
state for mapek-qos and mapek-ml. The original mapek can
remain a supplemental baseline, but it uses different rules.
rf_decisions.csv / control_decisions.csv record each poll, rule
class, trigger reason, RF status, planned and actual levels, recovery
or fallback source, and cloud health check. A not_triggered status
is expected during steady state or before sustained classification.
Only status=ok rows represent successful RF inference.

Validation: run python -m unittest discover -s tests -v in the
requirements-ml.txt environment. The real-model gate test compares
the triggered prediction to direct inference on the same observation;
it does not assert a correct overload label. Supply the trusted author
artifact at models/random_forest_model.joblib (do not commit it).

### 實驗逾時設定（Stage 8）

`--request-timeout` 為請求從送出到完成的時間上限（秒），`--probe-timeout` 為 CSE GET 探測的獨立時間上限（秒）。未指定時，兩者均維持原本的 1.5 秒預設值。

當 QoS 的 RTT 門檻設為 2000 ms 與 4000 ms 時，建議先以 5 秒的請求時間上限與 0.3 秒的探測時間上限進行測試，並確保所有對照組使用相同的設定。由於調整請求時間上限會改變成功率的判定條件，因此不宜直接將新舊設定的成功率進行比較。

GET 探測逾時後，若背景 HTTP 請求尚未完成，下次探測會記錄為 `busy`，避免重複送出探測請求。這並不代表 CSE 已停止處理原先的請求，也無法保證每次控制迴圈都能在 500 ms 內完成。本次尚未調整 CIN 寫入的同時連線數與請求取消機制。

使用 `--progress` 可每隔約 10 秒顯示實驗進度。每次實驗完成後，系統會另外產生 `run_config.json`，記錄請求與探測時間上限、QoS 門檻及模型特徵參數，以利後續確認實驗條件。

若某個階段沒有任何成功的請求，報表中的平均 RTT 與 P95 RTT 會顯示為 N/A，圖表也不會將該階段的 RTT 誤畫為 0。
