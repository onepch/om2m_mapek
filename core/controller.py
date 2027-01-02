"""規則式 MAPE-K。等級：0=保持本地、1=部分卸載、2=完全遷移。"""
from collections import deque

from core import config as C


class Controller:
    def __init__(self, mode, *, use_window=True, use_hysteresis=True, use_dwell=True):
        self.mode = mode                      # baseline / naive / mapek
        self.use_window = use_window
        self.use_hysteresis = use_hysteresis
        self.use_dwell = use_dwell
        self.level = 0
        self.last_switch = 0.0
        window_len = C.WINDOW if use_window else 1
        self.window = deque(maxlen=window_len)  # Knowledge：最近的觀測

    def update(self, now, rho_total, rho_high, queued):
        """Monitor 的資料進來 → Analyze → Plan，回傳新的等級。"""
        self.window.append((rho_total, rho_high, queued))
        if self.mode == "baseline":
            return self.level
        if self.mode == "naive":              # 對照組：單一門檻、立即切換
            new = 2 if rho_high >= C.UP_THRESHOLD else int(rho_total >= C.UP_THRESHOLD)
        else:
            new = self._plan(now, self._analyze())
        if new != self.level:
            self.level = new
            self.last_switch = now
        return self.level

    def _analyze(self):
        """回傳 (建議升到的等級, 是否可以降一級)。之後換 ML 就改這裡。"""
        req_window = C.WINDOW if self.use_window else 1
        req_votes = C.UP_VOTES if self.use_window else 1
        down_threshold = C.DOWN_THRESHOLD if self.use_hysteresis else C.UP_THRESHOLD
        if len(self.window) < req_window:
            return 0, False
        # 排隊訊號只在 L0 使用（卸載後殘留的佇列不該再推高等級）
        total_hits = sum(t >= C.UP_THRESHOLD or (self.level == 0 and q > C.QUEUE_ALERT)
                         for t, _, q in self.window)
        high_hits = sum(h >= C.UP_THRESHOLD for _, h, _ in self.window)
        up = 2 if high_hits >= req_votes else 1 if total_hits >= req_votes else 0

        # L2 降級看高優先需求；L1 降級看總需求
        index = 1 if self.level == 2 else 0
        calm = all(s[index] < down_threshold and s[2] <= C.QUEUE_CALM
                   for s in self.window)
        return up, calm

    def _plan(self, now, analysis):
        up, calm = analysis
        min_dwell = C.MIN_DWELL if self.use_dwell else 0.0
        if up > self.level:                   # 升級要快，不受駐留時間限制
            return up
        if calm and self.level > 0 and now - self.last_switch >= min_dwell:
            return self.level - 1             # 降級要慢，一次一級
        return self.level

    def route(self, priority):
        """Execute：依目前等級決定這筆請求送到哪裡。"""
        if self.level == 2 or (self.level == 1 and priority == "low"):
            return "cloud"
        return "local"
