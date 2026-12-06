"""就绪核验（Kubernetes readiness）。

探针语义（与题目要求逐条对应）：

1. 每次核验都以发布台账中**最后一次完成的发布**为受检版本；两个卷的
   ``current.json`` 必须都指向该版本，索引文件摘要与每张瓦片的大小 / SHA256
   必须与台账记录一致。
2. 只有受检版本核验通过、且距核验完成未满 8 秒，探针才返回 200。
3. 新版发布完成会立即作废旧版的核验结果；之后的探针只认新版结果。
   发布进行中探针直接返回 503（此时指针正在切换，谈不上“当前发布”）。
4. 同一版本的并发探针共用一轮核验：只有第一个探针会启动新的一轮，其余
   等待同一轮的结果；每个探针最多等 200ms，到时仍没有有效的通过结果就
   返回 503。
5. 值班员设置的“下轮核验延时 / 瓦片读取故障”是一次性的：被下一轮核验
   消费，用来演示慢盘与读故障；失败的轮次结束后，后续探针会触发新的
   一轮核验，从而自然恢复。

核验在独立后台线程中执行，不占用 HTTP 请求线程；探针只在条件变量上
最多等待 200ms，因此慢盘不会把探针拖死。
"""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any

from . import config, storage

#: 核验结果的有效期：距“核验完成”严格小于 8 秒。
FRESH_WINDOW_S = 8.0
#: 单次探针最多等待一轮核验的时间。
PROBE_WAIT_S = 0.2
#: 响应里最多带回的差异条数（避免日志/JSON 过大）。
MAX_MISMATCHES = 40
#: 页面可展示最近完成的核验轮数。
RECENT_ROUNDS = 12


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def _clamp(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if v != v:  # NaN
        return default
    return min(hi, max(lo, v))


class _Round:
    """一轮核验：受检版本、注入配置、执行结果。"""

    def __init__(self, round_id: int, version: str, injection: dict):
        self.round_id = round_id
        self.version = version
        self.injection = dict(injection)
        self.started_mono = time.monotonic()
        self.started_iso = _now_iso()
        self.finished_mono: float | None = None
        self.finished_iso: str | None = None
        self.running = True
        self.ok = False
        self.error_code: str | None = None
        self.error: str | None = None
        self.checks: dict[str, Any] = {}

    def age_s(self, now: float | None = None) -> float | None:
        if self.finished_mono is None:
            return None
        return (now if now is not None else time.monotonic()) - self.finished_mono

    def public(self) -> dict[str, Any]:
        now = time.monotonic()
        finished = self.finished_mono
        return {
            "round_id": self.round_id,
            "version": self.version,
            "running": self.running,
            "started_at": self.started_iso,
            "finished_at": self.finished_iso,
            "duration_ms": (
                round((finished - self.started_mono) * 1000, 1)
                if finished is not None
                else None
            ),
            "age_ms": (
                round((now - finished) * 1000, 1) if finished is not None else None
            ),
            "ok": self.ok,
            "error_code": self.error_code,
            "error": self.error,
            "injection": dict(self.injection),
            "checks": dict(self.checks),
        }


class ReadinessVerifier:
    """在发布台账与两个 PVC 当前指针之间做一致性核验。"""

    def __init__(self, engine) -> None:
        self._engine = engine
        self._cv = threading.Condition(threading.Lock())

        # 当前“最后完成的发布”版本。发布完成时由 publish_completed() 原子更新。
        with engine.state_lock:
            self._version: str | None = (
                engine.publishes[-1]["version"] if engine.publishes else None
            )

        self._rounds: dict[str, _Round] = {}   # 每个受检版本最近的一轮
        self._recent: deque[_Round] = deque(maxlen=RECENT_ROUNDS)  # 展示用
        self._last_failed: _Round | None = None
        self._round_seq = 0
        self._publishing = False

        # 一次性“下轮核验”注入；在下一轮启动时消费。
        self._pending: dict[str, Any] = {"delay_ms": 0.0, "tile_read_fault": False}
        self._last_applied: dict[str, Any] | None = None

        self._stats: dict[str, Any] = {
            "rounds_started": 0,
            "rounds_ok": 0,
            "rounds_failed": 0,
            "probes_total": 0,
            "probes_ready": 0,
            "probes_not_ready": 0,
            "probes_shared_round": 0,
            "publish_windows": 0,
        }
        self._last_probe: dict[str, Any] | None = None

    # ------------------------------------------------------------------ #
    # 发布通知（由引擎在发布生命周期内调用）
    # ------------------------------------------------------------------ #
    def publish_started(self) -> None:
        """发布开始：指针即将被改写，期间不再采信旧的通过结果。"""
        with self._cv:
            self._publishing = True
            self._stats["publish_windows"] += 1

    def publish_aborted(self) -> None:
        with self._cv:
            self._publishing = False

    def publish_completed(self, version: str) -> None:
        """发布完成：切换受检版本并立即发起新版的核验轮次。"""
        with self._cv:
            self._publishing = False
            self._version = version
            rnd = self._rounds.get(version)
            if rnd is None or not rnd.running:
                self._start_round_locked(version)

    # ------------------------------------------------------------------ #
    # 一次性注入
    # ------------------------------------------------------------------ #
    def set_injection(self, patch: dict) -> dict:
        with self._cv:
            if patch.get("clear"):
                self._pending = {"delay_ms": 0.0, "tile_read_fault": False}
            else:
                if "delay_ms" in patch:
                    self._pending["delay_ms"] = _clamp(
                        patch.get("delay_ms"), 0.0, 0.0, 30000.0
                    )
                if "tile_read_fault" in patch:
                    self._pending["tile_read_fault"] = bool(patch.get("tile_read_fault"))
            return dict(self._pending)

    # ------------------------------------------------------------------ #
    # 探针
    # ------------------------------------------------------------------ #
    def probe(self) -> dict[str, Any]:
        """执行一次就绪探测，返回响应体（ready 决定 HTTP 200/503）。"""
        t0 = time.monotonic()
        with self._cv:
            version = self._version
            if version is None:
                return self._finish_locked(
                    t0, False, "no_completed_publish",
                    "尚无任何完成的发布，无法核验当前版本", version, None,
                )
            if self._publishing:
                return self._finish_locked(
                    t0, False, "publish_in_progress",
                    "正在发布新版地图，两个卷的当前指针正在切换", version, None,
                )

            rnd = self._rounds.get(version)
            now = time.monotonic()
            # 只有当前发布自己的核验通过、且距核验完成未满 8 秒才直接 200。
            if rnd is not None and rnd.ok and not rnd.running:
                age = rnd.age_s(now)
                if age is not None and age < FRESH_WINDOW_S:
                    return self._finish_locked(
                        t0, True, "ready",
                        "当前发布核验通过，且距核验完成未满 8 秒", version, rnd,
                    )

            if rnd is None or not rnd.running:
                # 没有可用于当前版本的核验在跑（从未核验 / 上一轮失败 /
                # 结果已过期）：由本探针发起新的一轮。
                just_failed = self._last_failed
                rnd = self._start_round_locked(version)
                if just_failed is not None and just_failed.version == version:
                    # 上一轮（如注入读故障的那轮）已失败：把原因如实报告给
                    # 本探针；后台已启动新一轮，后续探针可恢复就绪。
                    self._last_failed = None
                    return self._finish_locked(
                        t0, False, "verification_failed",
                        self._round_message(just_failed), version, just_failed,
                    )
            else:
                self._stats["probes_shared_round"] += 1

            # 最多等 PROBE_WAIT_S；同版并发探针等的是同一轮核验（rnd 对象）。
            deadline = t0 + PROBE_WAIT_S
            while True:
                if self._version != version:
                    return self._finish_locked(
                        t0, False, "version_changed",
                        "等待核验期间当前发布已切换，需等待新版的核验结果",
                        version, rnd,
                    )
                if rnd.finished_mono is not None:
                    if rnd.ok and (time.monotonic() - rnd.finished_mono) < FRESH_WINDOW_S:
                        return self._finish_locked(
                            t0, True, "ready",
                            "当前发布核验通过，且距核验完成未满 8 秒",
                            version, rnd,
                        )
                    return self._finish_locked(
                        t0, False,
                        "verification_failed" if not rnd.ok else "verification_stale",
                        self._round_message(rnd) if not rnd.ok
                        else "核验结果已超过 8 秒有效期",
                        version, rnd,
                    )

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return self._finish_locked(
                        t0, False, "verification_pending",
                        f"当前发布核验在 {int(PROBE_WAIT_S * 1000)}ms 等待预算内"
                        "仍未完成（慢盘或核验较慢）",
                        version, rnd,
                    )
                self._cv.wait(remaining)

    def _finish_locked(
        self,
        t0: float,
        ready: bool,
        reason: str,
        message: str,
        version: str | None,
        rnd: _Round | None,
    ) -> dict[str, Any]:
        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
        self._stats["probes_total"] += 1
        if ready:
            self._stats["probes_ready"] += 1
        else:
            self._stats["probes_not_ready"] += 1
        verified_age = None
        if rnd is not None and rnd.finished_mono is not None:
            verified_age = round((time.monotonic() - rnd.finished_mono) * 1000, 1)
        self._last_probe = {
            "at": _now_iso(),
            "status": 200 if ready else 503,
            "ready": ready,
            "reason": reason,
            "inspected_version": version,
            "elapsed_ms": elapsed_ms,
            "round_id": rnd.round_id if rnd is not None else None,
        }
        return {
            "ok": ready,
            "ready": ready,
            "status": "ready" if ready else "not_ready",
            "reason": reason,
            "message": message,
            "inspected_version": version,
            "verified_version": (
                rnd.version if rnd is not None and rnd.finished_mono is not None else None
            ),
            "verified_age_ms": verified_age,
            "fresh_window_s": FRESH_WINDOW_S,
            "probe_wait_budget_ms": int(PROBE_WAIT_S * 1000),
            "elapsed_ms": elapsed_ms,
            "publishing": self._publishing,
            "round": rnd.public() if rnd is not None else None,
            "pending_injection": dict(self._pending),
            "last_applied_injection": dict(self._last_applied) if self._last_applied else None,
        }

    @staticmethod
    def _round_message(rnd: _Round) -> str:
        detail = rnd.error or "核验未通过"
        return f"当前发布核验未通过：{detail}"

    # ------------------------------------------------------------------ #
    # 手动触发一轮核验（运维按钮；不改变探针语义）
    # ------------------------------------------------------------------ #
    def refresh(self, wait_ms: float = 800.0) -> dict[str, Any]:
        t0 = time.monotonic()
        with self._cv:
            version = self._version
            if version is None:
                return {"ok": False, "reason": "no_completed_publish", "version": None}
            rnd = self._rounds.get(version)
            if rnd is None or not rnd.running:
                rnd = self._start_round_locked(version)
            deadline = t0 + min(max(wait_ms, 0.0), 5000.0) / 1000.0
            while rnd.running:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cv.wait(remaining)
            return {
                "ok": rnd.ok,
                "version": version,
                "round": rnd.public(),
                "pending_injection": dict(self._pending),
                "last_applied_injection": (
                    dict(self._last_applied) if self._last_applied else None
                ),
            }

    # ------------------------------------------------------------------ #
    # 状态快照（页面展示：受检版本、未就绪原因、注入、探针统计）
    # ------------------------------------------------------------------ #
    def snapshot(self) -> dict[str, Any]:
        with self._cv:
            version = self._version
            rnd = self._rounds.get(version) if version else None
            now = time.monotonic()
            age = rnd.age_s(now) if rnd is not None else None
            fresh = bool(
                rnd is not None and not rnd.running and rnd.ok
                and age is not None and age < FRESH_WINDOW_S
            )

            if version is None:
                state = "no_completed_publish"
                message = "尚无任何完成的发布"
            elif self._publishing:
                state = "publish_in_progress"
                message = "正在发布新版，指针切换中"
            elif fresh:
                state = "ready"
                message = "当前发布核验通过且结果未过期"
            elif rnd is not None and rnd.running:
                state = "verification_running"
                message = "当前发布核验进行中"
            elif rnd is not None and not rnd.ok:
                state = "verification_failed"
                message = rnd.error or "当前发布核验未通过"
            elif rnd is not None:
                state = "verification_stale"
                message = "核验结果已超过 8 秒有效期，等待下一轮探针触发"
            else:
                state = "verification_stale"
                message = "当前发布尚未核验，等待下一轮探针触发"

            return {
                "endpoint": "/api/ready",
                "fresh_window_s": FRESH_WINDOW_S,
                "probe_wait_budget_ms": int(PROBE_WAIT_S * 1000),
                "state": state,
                "message": message,
                "version": version,
                "publishing": self._publishing,
                "fresh": fresh,
                "verified_age_ms": round(age * 1000, 1) if age is not None else None,
                "latest": self._recent[-1].public() if self._recent else None,
                "current_round": rnd.public() if rnd is not None else None,
                "rounds": [r.public() for r in self._recent],
                "pending_injection": dict(self._pending),
                "last_applied_injection": (
                    dict(self._last_applied) if self._last_applied else None
                ),
                "last_probe": dict(self._last_probe) if self._last_probe else None,
                "stats": dict(self._stats),
            }

    # ------------------------------------------------------------------ #
    # 轮次调度
    # ------------------------------------------------------------------ #
    def _start_round_locked(self, version: str) -> _Round:
        self._round_seq += 1
        injection = {
            "delay_ms": float(self._pending.get("delay_ms", 0.0) or 0.0),
            "tile_read_fault": bool(self._pending.get("tile_read_fault", False)),
        }
        if injection["delay_ms"] > 0 or injection["tile_read_fault"]:
            # 一次性注入：本轮消费即清空，后续轮次恢复正常。
            self._last_applied = {
                "round_id": self._round_seq,
                "version": version,
                "delay_ms": injection["delay_ms"],
                "tile_read_fault": injection["tile_read_fault"],
                "applied_at": _now_iso(),
            }
            self._pending = {"delay_ms": 0.0, "tile_read_fault": False}

        rnd = _Round(self._round_seq, version, injection)
        self._rounds[version] = rnd
        self._stats["rounds_started"] += 1
        self._prune_locked()
        threading.Thread(
            target=self._run_round,
            args=(rnd,),
            name=f"ready-{rnd.round_id}-{version}",
            daemon=True,
        ).start()
        return rnd

    def _prune_locked(self) -> None:
        """防止极端快速连载时 _rounds 无界增长：只保留当前版本的轮次。"""
        if len(self._rounds) <= 8:
            return
        for v in [
            v for v, r in self._rounds.items()
            if not r.running and v != self._version
        ][: len(self._rounds) - 8]:
            self._rounds.pop(v, None)

    def _run_round(self, rnd: _Round) -> None:
        try:
            delay = float(rnd.injection.get("delay_ms", 0.0) or 0.0)
            if delay > 0:
                time.sleep(delay / 1000.0)
            record = self._ledger_record(rnd.version)
            if record is None:
                checks = {
                    "ok": False,
                    "error_code": "ledger_record_missing",
                    "error": f"发布台账中找不到受检版本 {rnd.version}",
                }
            else:
                checks = self._verify_live(rnd.version, record, rnd.injection)
        except Exception as exc:  # noqa: BLE001 - 核验线程兜底
            checks = {
                "ok": False,
                "error_code": "verification_error",
                "error": f"核验线程异常：{exc!r}",
            }

        with self._cv:
            rnd.running = False
            rnd.finished_mono = time.monotonic()
            rnd.finished_iso = _now_iso()
            rnd.checks = checks
            rnd.ok = bool(checks.get("ok"))
            rnd.error_code = checks.get("error_code")
            rnd.error = checks.get("error")
            if rnd.ok:
                self._stats["rounds_ok"] += 1
                if (
                    self._last_failed is not None
                    and self._last_failed.version == rnd.version
                ):
                    self._last_failed = None
            else:
                self._stats["rounds_failed"] += 1
                # 失败结果不“冻结”：下一条探针会发起新一轮重试，因此读故障
                # 等一次性注入结束后可自然恢复。
                self._last_failed = rnd
            self._recent.append(rnd)
            self._cv.notify_all()

    def _ledger_record(self, version: str) -> dict[str, Any] | None:
        with self._engine.state_lock:
            for pub in reversed(self._engine.publishes):
                if pub.get("version") == version:
                    return {
                        "version": pub["version"],
                        "index_sha256": pub.get("index_sha256"),
                        "tile_count": pub.get("tile_count"),
                        "tiles": [
                            {
                                "path": t["path"],
                                "size": t["size"],
                                "sha256": t["sha256"],
                            }
                            for t in pub.get("tiles", [])
                        ],
                    }
        return None

    # ------------------------------------------------------------------ #
    # 实际核验：两卷指针 + 索引摘要 + 每张瓦片摘要
    # ------------------------------------------------------------------ #
    def _verify_live(
        self, version: str, record: dict[str, Any], injection: dict[str, Any]
    ) -> dict[str, Any]:
        entries = record["tiles"]
        checks: dict[str, Any] = {
            "ok": False,
            "error_code": None,
            "error": None,
            "target_version": version,
            "tiles_pointer_present": False,
            "index_pointer_present": False,
            "tiles_pointer_version": None,
            "index_pointer_version": None,
            "pointers_match": False,
            "index_present": False,
            "index_version_match": False,
            "index_sha_match": False,
            "index_sha256": None,
            "expected_index_sha256": record.get("index_sha256"),
            "index_tile_count_match": False,
            "tiles_total": len(entries),
            "tiles_checked": 0,
            "tiles_ok": 0,
            "tile_read_fault": False,
            "mismatches": [],
        }

        # ---- 1. 两个卷的当前指针必须指向最后一次完成的发布 ----
        try:
            tiles_ptr = storage.read_current(config.TILES_ROOT)
        except (OSError, ValueError) as exc:
            tiles_ptr = None
            checks["tiles_pointer_error"] = repr(exc)
        try:
            index_ptr = storage.read_current(config.INDEX_ROOT)
        except (OSError, ValueError) as exc:
            index_ptr = None
            checks["index_pointer_error"] = repr(exc)

        if isinstance(tiles_ptr, dict):
            checks["tiles_pointer_present"] = True
            checks["tiles_pointer_version"] = tiles_ptr.get("version")
        if isinstance(index_ptr, dict):
            checks["index_pointer_present"] = True
            checks["index_pointer_version"] = index_ptr.get("version")
        checks["pointers_match"] = (
            checks["tiles_pointer_present"]
            and checks["index_pointer_present"]
            and checks["tiles_pointer_version"] == version
            and checks["index_pointer_version"] == version
        )

        # ---- 2. 索引文件摘要与台账一致 ----
        index_file = config.INDEX_ROOT / "versions" / version / "index.json"
        index_manifest: dict[str, Any] | None = None
        if index_file.is_file():
            try:
                data = index_file.read_bytes()
                checks["index_present"] = True
                checks["index_sha256"] = storage.sha256_bytes(data)
                checks["index_sha_match"] = (
                    record.get("index_sha256") is not None
                    and checks["index_sha256"] == record.get("index_sha256")
                )
                index_manifest = json.loads(data.decode("utf-8"))
            except (OSError, ValueError) as exc:
                checks["index_error"] = repr(exc)
        else:
            checks["index_error"] = "index.json 缺失"

        if isinstance(index_manifest, dict):
            checks["index_version_match"] = index_manifest.get("version") == version
            checks["index_tile_count_match"] = (
                index_manifest.get("tile_count") == len(entries)
                and int(record.get("tile_count") or -1) == len(entries)
            )

        # ---- 3. 逐张瓦片读取并比对大小 + SHA256 ----
        fault_rel = None
        if injection.get("tile_read_fault"):
            paths = [e["path"] for e in entries]
            fault_rel = "2/1/1.png" if "2/1/1.png" in paths else (paths[0] if paths else None)

        for entry in entries:
            rel = entry["path"]
            checks["tiles_checked"] += 1
            if fault_rel is not None and rel == fault_rel:
                checks["tile_read_fault"] = True
                checks["mismatches"].append({
                    "path": rel, "problem": "injected_read_fault",
                })
                continue
            tile_file = config.TILES_ROOT / "versions" / version / rel
            try:
                actual = tile_file.read_bytes()
            except OSError as exc:
                checks["mismatches"].append({
                    "path": rel, "problem": "read_error", "detail": repr(exc),
                })
                continue
            if len(actual) != entry["size"] or storage.sha256_bytes(actual) != entry["sha256"]:
                checks["mismatches"].append({
                    "path": rel, "problem": "checksum_mismatch",
                    "expected_size": entry["size"], "actual_size": len(actual),
                })
                continue
            checks["tiles_ok"] += 1

        # ---- 4. 结论与未通过原因 ----
        if not checks["pointers_match"]:
            checks["error_code"] = "current_pointer_mismatch"
            checks["error"] = (
                "两个卷的 current 指针未同时指向最后一次完成的发布 "
                f"{version}（瓦片卷={checks['tiles_pointer_version']}，"
                f"索引卷={checks['index_pointer_version']}）"
            )
        elif not checks["index_present"]:
            checks["error_code"] = "index_missing"
            checks["error"] = f"索引卷中缺少 {version} 的 index.json"
        elif checks.get("index_error"):
            checks["error_code"] = "index_read_error"
            checks["error"] = f"索引读取失败：{checks['index_error']}"
        elif not checks["index_sha_match"] or not checks["index_version_match"]:
            checks["error_code"] = "index_digest_mismatch"
            checks["error"] = "索引内容与其版本或台账中的 SHA256 不一致"
        elif not checks["index_tile_count_match"]:
            checks["error_code"] = "index_tile_count_mismatch"
            checks["error"] = "索引清单瓦片数与台账不一致"
        elif checks["tile_read_fault"]:
            checks["error_code"] = "tile_read_fault"
            checks["error"] = f"读取瓦片 {fault_rel} 时发生注入的读故障"
        elif checks["mismatches"]:
            checks["error_code"] = "tile_digest_mismatch"
            checks["error"] = (
                f"{len(checks['mismatches'])} 张瓦片缺失或摘要与台账不一致"
                f"（另有 {checks['tiles_ok']}/{checks['tiles_total']} 张通过）"
            )
        elif checks["tiles_ok"] != checks["tiles_total"]:
            checks["error_code"] = "tile_count_mismatch"
            checks["error"] = "通过校验的瓦片数量不足"
        else:
            checks["error_code"] = None
            checks["error"] = None
            checks["ok"] = True

        if len(checks["mismatches"]) > MAX_MISMATCHES:
            checks["mismatches_truncated"] = True
            checks["mismatches"] = checks["mismatches"][:MAX_MISMATCHES]
        return checks
