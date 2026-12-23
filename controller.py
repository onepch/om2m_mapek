"""規則式 MAPE-K。等級：0=保持本地、1=部分卸載、2=完全遷移。"""
from collections import deque

import config as C


class Controller:
    def __init__(self, mode):
        self.mode = mode                      # baseline / naive / mapek
        self.level = 0
        self.last_switch = 0.0
        self.window = deque(maxlen=C.WINDOW)  # Knowledge：最近的觀測
        self.rf_window = deque(maxlen=C.WINDOW)

    def update(self, now, rho_total, rho_high, queued, rf_level=None):
        """Monitor 的資料進來 → Analyze → Plan，回傳新的等級。"""
        self.window.append((rho_total, rho_high, queued))
        if self.mode == "baseline":
            return self.level
        if self.mode == "naive":              # 對照組：單一門檻、立即切換
            new = 2 if rho_high >= C.UP_THRESHOLD else int(rho_total >= C.UP_THRESHOLD)
        else:
            analysis = self._analyze()

            if self.mode == "mapek-ml":
                analysis = self._combine_analysis(
                    analysis, rf_level
                )
            new = self._plan(now, analysis)
        if new != self.level:
            self.level = new
            self.last_switch = now
        return self.level

    def _analyze(self):
        """回傳 (建議升到的等級, 是否可以降一級)。之後換 ML 就改這裡。"""
        if len(self.window) < C.WINDOW:
            return 0, False
        # 排隊訊號只在 L0 使用（卸載後殘留的佇列不該再推高等級）
        total_hits = sum(t >= C.UP_THRESHOLD or (self.level == 0 and q > C.QUEUE_ALERT)
                         for t, _, q in self.window)
        high_hits = sum(h >= C.UP_THRESHOLD for _, h, _ in self.window)
        up = 2 if high_hits >= C.UP_VOTES else 1 if total_hits >= C.UP_VOTES else 0

        # L2 降級看高優先需求；L1 降級看總需求
        index = 1 if self.level == 2 else 0
        calm = all(s[index] < C.DOWN_THRESHOLD and s[2] <= C.QUEUE_CALM
                   for s in self.window)
        return up, calm

    def _combine_analysis(self, analysis, rf_level):
        """Combine rule-based analysis with RF recommendations."""
        rule_up, calm = analysis

        self.rf_window.append(rf_level)

        if rf_level is None:
            return analysis

        if len(self.rf_window) < C.WINDOW:
            return analysis

        high_hits = sum(
            level == 2
            for level in self.rf_window
        )

        total_hits = sum(
            level in (1, 2)
            for level in self.rf_window
        )

        rf_up = (
            2 if high_hits >= C.UP_VOTES
            else 1 if total_hits >= C.UP_VOTES
            else 0
        )

        up = max(rule_up, rf_up)

        if rf_up >= self.level and rf_up > 0:
            calm = False

        return up, calm

    def _plan(self, now, analysis):
        up, calm = analysis
        if up > self.level:                   # 升級要快，不受駐留時間限制
            return up
        if calm and self.level > 0 and now - self.last_switch >= C.MIN_DWELL:
            return self.level - 1             # 降級要慢，一次一級
        return self.level

    def route(self, priority):
        """Execute：依目前等級決定這筆請求送到哪裡。"""
        if self.level == 2 or (self.level == 1 and priority == "low"):
            return "cloud"
        return "local"
