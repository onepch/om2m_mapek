"""所有可調參數集中在這裡。"""

MNI = 10_000  # 每個 OM2M Container 可保留的 CIN 筆數

# ---- 模擬容量（決定「過載」的是這些數字，不是電腦性能）----
LOCAL_WORKERS = 4        # MN 同時可處理的請求數
CLOUD_WORKERS = 32       # IN（雲端）容量較大
SERVICE_TIME = 0.040     # 每個請求的服務時間（秒）→ 本地容量 = 4/0.04 = 100 req/s
QUEUE_LIMIT = 200        # 佇列滿了就拒絕
CLOUD_NET_DELAY = 0.080  # 到雲端多出的來回網路延遲（秒）
CLIENT_TIMEOUT = 1.5     # 超過視為失敗（秒）

# ---- MAPE-K ----
SAMPLE_INTERVAL = 0.5    # 監控週期（秒）
WINDOW = 5               # 滑動視窗筆數（2.5 秒）
UP_VOTES = 4             # 視窗內至少幾筆超標才升級
UP_THRESHOLD = 0.75      # 需求 / 本地容量，超過就升級
DOWN_THRESHOLD = 0.55    # 低於此值才可降級（遲滯帶 0.55~0.75）
MIN_DWELL = 5.0          # 切換後至少停留幾秒才可降級
QUEUE_ALERT = 8          # 本地排隊超過此數也視為超標（約多等 80ms）
QUEUE_CALM = 2           # 降級時本地排隊必須不超過此數
QOS_NORMAL_RTT_MS = 500.0    # 高於 calm/spike 平均 RTT (~208ms) 且低於佇列飽和 (2000ms)
QOS_CRITICAL_RTT_MS = 1500.0 # 低於請求逾時 (5000ms) 與滿佇列延遲 (~2000ms)

# ---- 負載曲線：(階段名稱, 秒數, 低優先 req/s, 高優先 req/s) ----
PHASES = [
    ("warmup", 10, 30, 5),
    ("spike", 1, 130, 5),        # 短暫尖峰：不應觸發
    ("calm", 9, 30, 5),
    ("peak", 20, 120, 15),       # 總量過載：應進入 L1
    *[("jitter", 2, low, 10) for low in (55, 75) * 5],  # 在門檻附近抖動
    ("alarm_storm", 15, 100, 100),  # 連警報都超載：應進入 L2
    ("recovery", 25, 30, 5),     # 應逐級回到 L0
]
