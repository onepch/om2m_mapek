"""Paper-inspired QoS gate and matched rule/RF control policies."""
import asyncio
from collections import deque

from core import config as C
from core.controller import Controller
from core.feature_adapter import normalize_cpu, normalize_ram, prepare_metrics


class QoSController(Controller):
    """Classify observations before inference, not predictions after inference.

    Class 2 has no workload measurements once all requests leave MN. A
    separately logged demand/probe recovery rule resumes partial offload.
    """

    def __init__(self, cores, memory, normal_rtt_ms, critical_rtt_ms,
                 recovery_policy="original", rule_cores=None, rule_memory=None,
                 enforce_overload_floor=False):
        if recovery_policy not in ("original", "rule"):
            raise ValueError("Invalid recovery policy")
        if rule_cores is not None and rule_cores <= 0:
            raise ValueError("Rule CPU capacity must be positive")
        if rule_memory is not None and rule_memory <= 0:
            raise ValueError("Rule memory capacity must be positive")
        self.recovery_policy = recovery_policy
        self.enforce_overload_floor = enforce_overload_floor
        super().__init__("mapek")
        self.cores = cores
        self.memory = memory
        self.rule_cores = cores if rule_cores is None else rule_cores
        self.rule_memory = memory if rule_memory is None else rule_memory
        self.normal_rtt_ms = normal_rtt_ms
        self.critical_rtt_ms = critical_rtt_ms
        self.qos_window = deque(maxlen=5)
        self.poll = 0
        self.last_change_poll = None

    def _classify(self, sample, rho_total, rho_high, queued, probe_ok):
        if self.level == 2:
            # Never treat missing CIN measurements or a successful GET as
            # evidence of good workload QoS.
            if (probe_ok and rho_high < C.DOWN_THRESHOLD
                    and queued <= C.QUEUE_CALM):
                return 1, "standby_recovery"
            return None, "standby_hold"

        try:
            metrics = prepare_metrics(sample, self.cores, self.memory)
        except (KeyError, TypeError, ValueError):
            return None, "invalid_metrics"

        rtt = metrics["rtt_ms"]
        cpu = (
            normalize_cpu(sample["mn_real_cpu_pct"], self.rule_cores)
            if self.rule_cores != self.cores else metrics["cpu_pct"]
        )
        ram = (
            normalize_ram(sample["mn_real_ram_mb"], self.rule_memory)
            if self.rule_memory != self.memory else metrics["ram_pct"]
        )
        rate = metrics["success_rate_pct"]

        # Known critical conditions take precedence over missing RTT.
        if ((rtt is not None and rtt > self.critical_rtt_ms)
                or (cpu is not None and cpu > 80)
                or (ram is not None and ram > 80)
                or (rate is not None and rate < 90)
                or rho_high >= C.UP_THRESHOLD):
            return 2, "qos"

        if any(v is None for v in (rtt, cpu, ram, rate)):
            return None, "incomplete_metrics"

        # "Near 100%" and "normal resource usage" are not specified
        # numerically in the paper. 99% and 65% are local choices.
        if (rtt < self.normal_rtt_ms and cpu <= 65
                and ram <= 65 and rate >= 99):
            # A calm MN under partial offload does not prove the full
            # incoming load can be served locally.
            if (self.level == 1 and
                    (rho_total >= C.DOWN_THRESHOLD
                     or queued > C.QUEUE_CALM)):
                return 1, "demand_guard"
            if (self.level == 0 and
                    (rho_total >= C.UP_THRESHOLD
                     or queued > C.QUEUE_ALERT)):
                return 1, "qos"
            return 0, "qos"

        return 1, "qos"

    async def decide(self, sample, rho_total, rho_high, queued,
                     probe_ok, advisor=None, cloud_probe=None):
        """Collect one poll; infer only after five matching observations."""
        self.poll += 1
        candidate, cause = self._classify(
            sample, rho_total, rho_high, queued, probe_ok
        )
        self.qos_window.append((candidate, cause))

        result = {
            "status": "not_triggered",
            "reason": "",
            "rule_class": candidate,
            "trigger_reason": cause,
            "decision_source": "hold",
            "window_samples": len(self.qos_window),
            "planned_level": self.level,
            "cloud_probe_status": "",
            "cloud_probe_ms": "",
            "mn_probe_ok": probe_ok,
        }

        if candidate is None or candidate == self.level:
            return result

        if (len(self.qos_window) < self.qos_window.maxlen
                or any(item != (candidate, cause)
                       for item in self.qos_window)):
            result["reason"] = "waiting_for_sustained_state"
            return result

        if (self.last_change_poll is not None
                and self.poll - self.last_change_poll < 3):
            result["reason"] = "minimum_dwell"
            return result

        target = candidate
        result["decision_source"] = "rule"
        result["status"] = "not_requested"

        if cause == "standby_recovery":
            # No synthetic RF input: first resume some MN traffic.
            result["decision_source"] = "standby_recovery"
        elif self.recovery_policy == "rule" and candidate < self.level:
            # The same five observations and demand guard still apply.
            result["decision_source"] = "rule_recovery"
        elif advisor is not None:
            prediction = await asyncio.to_thread(advisor.predict, sample)
            result.update(
                status=prediction["status"],
                reason=prediction.get("reason", ""),
                rf_prediction=prediction.get("rf_prediction", ""),
                inference_ms=prediction.get("inference_ms", ""),
            )
            if (prediction["status"] == "ok"
                    and prediction["rf_level"] in (0, 1, 2)):
                target = prediction["rf_level"]
                result["decision_source"] = "rf"
                if (self.enforce_overload_floor and candidate > self.level
                        and target < candidate):
                    target = candidate
                    result["decision_source"] = "overload_floor"
                if self.recovery_policy == "rule" and target < self.level:
                    # An escalation trigger cannot authorize a downgrade.
                    result["decision_source"] = "recovery_guard"
                    result["planned_level"] = target
                    return result
            else:
                result["decision_source"] = "rule_fallback"

        result["planned_level"] = target

        # Apply the same recovery safety guard to both experimental modes.
        if (target == 0 and self.level > 0
                and (rho_total >= C.DOWN_THRESHOLD
                     or queued > C.QUEUE_CALM)):
            result["decision_source"] = "demand_guard"
            return result

        if target > self.level:
            if cloud_probe is None:
                result["decision_source"] = "cloud_unavailable"
                return result
            health = await cloud_probe()
            result["cloud_probe_status"] = health["status"]
            result["cloud_probe_ms"] = health.get("elapsed_ms", "")
            if health["status"] != "ok":
                result["decision_source"] = "cloud_unavailable"
                return result

        if target != self.level:
            self.level = target
            self.last_change_poll = self.poll
            self.qos_window.clear()

        return result
