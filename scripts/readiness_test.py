#!/usr/bin/env python3
"""就绪探针专项自测：慢盘、核验中换版、瓦片读故障恢复。

默认自启临时服务（Waitress 入口，与 Dockerfile 一致）；也可 --base-url 打
Compose 起的服务。输出逐项 PASS/FAIL 并写 readiness-report.json。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
CHECKS: list[dict] = []
TIMINGS: dict[str, float] = {}


def check(name: str, cond: bool, detail: str = "") -> bool:
    CHECKS.append({"name": name, "ok": bool(cond), "detail": detail})
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    return bool(cond)


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def get(self, path: str, timeout: float = 10.0):
        return requests.get(self.base + path, timeout=timeout)

    def post(self, path: str, body: dict | None = None, timeout: float = 60.0):
        return requests.post(self.base + path, json=body or {}, timeout=timeout)

    def ready(self, timeout: float = 10.0):
        t0 = time.monotonic()
        r = self.get("/api/ready", timeout=timeout)
        elapsed = round((time.monotonic() - t0) * 1000, 1)
        try:
            body = r.json()
        except ValueError:
            body = {}
        return r, body, elapsed

    def state(self) -> dict:
        return self.get("/api/state").json()


def start_server() -> tuple[subprocess.Popen, Path, object]:
    tmp = Path(tempfile.mkdtemp(prefix="gsb-readiness-"))
    data = tmp / "data"
    data.mkdir(parents=True)
    log_path = tmp / "server.log"
    logf = open(log_path, "wb")
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    env["MAP_DATA_ROOT"] = str(data)
    proc = subprocess.Popen(
        [sys.executable, "-m", "waitress", "--host=127.0.0.1", "--port=8124",
         "--threads=12", "app.server:app"],
        cwd=str(ROOT), env=env, stdout=logf, stderr=subprocess.STDOUT,
    )
    base = "http://127.0.0.1:8124"
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            logf.close()
            print(log_path.read_text(errors="replace")[-4000:])
            raise RuntimeError("server exited early")
        try:
            if requests.get(base + "/api/health", timeout=2).status_code == 200:
                break
        except requests.RequestException:
            time.sleep(0.3)
    else:
        proc.terminate()
        raise RuntimeError("server health timeout")
    return proc, tmp, logf


def wait_ready(c: Client, timeout: float = 6.0) -> tuple[int, dict, float]:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        r, body, elapsed = c.ready()
        if r.status_code == 200:
            return r.status_code, body, elapsed
        if body.get("reason") not in ("verification_pending", "verification_running"):
            # 需要显式触发下一轮（注入故障后第一次探针只报失败并启动重试）
            pass
        time.sleep(0.1)
    return r.status_code, body, elapsed


def wait_until_stale(c: Client, timeout: float = 14.0) -> bool:
    """等到当前核验结果超过 8s 有效期（且上一轮已结束），下一次探针才会发起新一轮。"""
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        st = c.get("/api/readiness").json()
        latest = st.get("latest")
        if (st.get("fresh") is False and latest is not None
                and not latest.get("running")
                and (st.get("verified_age_ms") or 0) >= 8000):
            return True
        time.sleep(0.2)
    return False


def run(base_url: str | None) -> int:
    owned = False
    proc = None
    tmpdir = None
    logf = None
    if base_url:
        c = Client(base_url)
        c.get("/api/health").raise_for_status()
        print(f"使用外部服务：{base_url}")
    else:
        proc, tmpdir, logf = start_server()
        c = Client("http://127.0.0.1:8124")
        owned = True
        print(f"已启动临时 Waitress 服务，数据目录：{tmpdir / 'data'}")

    try:
        # ---------------------------------------------------------------- #
        print("\n== A. 无发布 / 发布后基线 ==")
        r, body, ms = c.ready()
        check("无完成发布时 /api/ready 503", r.status_code == 503, f"status={r.status_code}")
        check("无发布时原因 no_completed_publish", body.get("reason") == "no_completed_publish", body.get("reason"))
        rh = c.get("/api/health")
        check("进程存活接口 /api/health 始终 200", rh.status_code == 200, f"status={rh.status_code}")

        v1 = c.post("/api/publish", {}).json()["publish"]["version"]
        r, body, ms = c.ready()
        TIMINGS["ready_after_publish_ms"] = ms
        check("发布后首次探针 200（发布完成即启动新版核验）",
              r.status_code == 200 and body.get("reason") == "ready",
              f"status={r.status_code} reason={body.get('reason')}")
        check("受检版本 = 最后一次完成的发布", body.get("inspected_version") == v1,
              f"inspected={body.get('inspected_version')} want={v1}")
        check("核验通过且核验龄 < 8s",
              body.get("verified_age_ms") is not None and body["verified_age_ms"] < 8000,
              f"age={body.get('verified_age_ms')}")

        # ---------------------------------------------------------------- #
        print("\n== B. 慢盘：注入 1.2s 后并发探针 ==")
        c.post("/api/readiness/injection", {"delay_ms": 1200})
        # 让上一轮 8s 有效期满，探针必须发起新一轮（否则不会消耗注入）
        stale_t0 = time.monotonic()
        check("等待核验结果超过 8s 有效期", wait_until_stale(c), "fresh 未变为 False")
        TIMINGS["wait_stale_s"] = round(time.monotonic() - stale_t0, 2)
        r, body, ms = c.ready()
        check("注入后有效期满的探针先 503（等待新一轮）",
              r.status_code == 503 and body.get("reason") == "verification_pending",
              f"status={r.status_code} reason={body.get('reason')}")

        results: list[tuple[int, str, float, int | None]] = []

        def hit():
            rr, bb, ee = c.ready()
            results.append((rr.status_code, bb.get("reason", ""), ee,
                            (bb.get("round") or {}).get("round_id")))

        threads = [threading.Thread(target=hit) for _ in range(8)]
        t0 = time.monotonic()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        burst = time.monotonic() - t0
        TIMINGS["slow_burst_total_s"] = round(burst, 2)
        check("慢盘并发探针全部 503", all(x[0] == 503 for x in results),
              f"results={results}")
        check("慢盘并发探针各自在 200ms 预算内返回（<=400ms 含网络余量）",
              all(x[2] <= 400 for x in results),
              f"max_ms={max(x[2] for x in results)}")
        check("慢盘并发探针共用同一轮核验",
              len({x[3] for x in results}) == 1,
              f"round_ids={sorted({x[3] for x in results})}")
        check("注入被该轮消费并清空",
              c.get("/api/readiness").json()["pending_injection"]["delay_ms"] == 0,
              json.dumps(c.get("/api/readiness").json()["pending_injection"]))
        check("上一轮注入记录为 1200ms",
              (c.get("/api/readiness").json().get("last_applied_injection") or {}).get("delay_ms") == 1200,
              json.dumps(c.get("/api/readiness").json().get("last_applied_injection")))

        code, body, ms = wait_ready(c, timeout=6)
        check("慢盘核验完成后探针恢复 200", code == 200 and body.get("reason") == "ready",
              f"status={code} reason={body.get('reason')}")

        # ---------------------------------------------------------------- #
        print("\n== C. 核验中换版：旧轮结果不得让探针 200 ==")
        c.post("/api/readiness/injection", {"delay_ms": 1500})
        # 等到结果过期，再让一个探针启动慢轮
        check("等待核验结果超过 8s 有效期", wait_until_stale(c), "fresh 未变为 False")
        rr, bb, ms = c.ready()
        check("换版场景：慢轮已启动且探针 503",
              rr.status_code == 503 and bb.get("reason") == "verification_pending",
              f"status={rr.status_code} reason={bb.get('reason')}")

        v2 = c.post("/api/publish", {}).json()["publish"]["version"]
        check("核验进行中发布成功", v2 != v1, v2)
        # 旧版 v1 的慢轮可能晚于 v2 的核验完成；无论先后，探针的通过结果
        # 必须来自 v2 自己的核验轮，旧轮只出现在展示记录中。
        for _ in range(80):
            st = c.get("/api/readiness").json()
            v1_rounds = [x for x in st.get("rounds", []) if x.get("version") == v1]
            if v1_rounds and all(not x.get("running") for x in v1_rounds):
                break
            time.sleep(0.1)
        r, body, ms = c.ready()
        check("换版后探针的通过结果只来自 v2 自己的核验轮",
              r.status_code == 200
              and body.get("verified_version") == v2
              and (body.get("round") or {}).get("version") == v2,
              f"status={r.status_code} verified={body.get('verified_version')} "
              f"round_version={(body.get('round') or {}).get('version')}")
        check("换版后受检版本已切到新版", body.get("inspected_version") == v2,
              f"inspected={body.get('inspected_version')} want={v2}")
        st = c.get("/api/readiness").json()
        v1_rounds = [x for x in st.get("rounds", []) if x.get("version") == v1]
        check("旧版 v1 的核验轮确实存在且已结束（但其结果不被 v2 采用）",
              bool(v1_rounds) and all(not x.get("running") for x in v1_rounds),
              json.dumps(v1_rounds, ensure_ascii=False)[:300])

        # ---------------------------------------------------------------- #
        print("\n== D. 瓦片读取故障：失败后自动恢复 ==")
        c.post("/api/readiness/injection", {"tile_read_fault": True})
        check("等待核验结果超过 8s 有效期", wait_until_stale(c, timeout=20), "fresh 未变为 False")
        rr, bb, ms = c.ready()  # 触发带故障的新轮
        check("读故障轮进行中返回 503", rr.status_code == 503, f"status={rr.status_code}")
        # 等待故障轮结束（以版本为该版、结束时间为准）
        for _ in range(80):
            st = c.get("/api/readiness").json()
            rounds = [x for x in st.get("rounds", []) if x.get("version") == v2]
            if rounds and not rounds[-1]["running"]:
                break
            time.sleep(0.1)
        latest = [x for x in c.get("/api/readiness").json()["rounds"]
                  if x.get("version") == v2][-1]
        check("注入读故障的轮次失败", latest["ok"] is False, json.dumps(latest, ensure_ascii=False)[:300])
        check("失败原因为 tile_read_fault", latest["error_code"] == "tile_read_fault", latest.get("error_code"))
        check("故障卷的检查明细包含注入读故障",
              [m for m in (latest["checks"].get("mismatches") or [])
               if m.get("problem") == "injected_read_fault"],
              json.dumps(latest["checks"].get("mismatches"), ensure_ascii=False)[:200])
        rr, bb, ms = c.ready()
        check("故障轮结束后首个探针 503 并如实报告原因",
              rr.status_code == 503 and bb.get("reason") == "verification_failed",
              f"status={rr.status_code} reason={bb.get('reason')}")
        # 这条探针已启动新一轮（无注入，应很快通过）
        code, body, ms = wait_ready(c, timeout=6)
        check("读故障后自动恢复 200", code == 200 and body.get("reason") == "ready",
              f"status={code} reason={body.get('reason')}")
        check("自动恢复的核验轮未再带读故障",
              (body.get("round") or {}).get("injection", {}).get("tile_read_fault") is False,
              json.dumps(body.get("round"), ensure_ascii=False)[:200])
        check("恢复后注入已清空（一次性消费）",
              all(c.get("/api/readiness").json()["pending_injection"][k] in (0, 0.0, False)
                  for k in ("delay_ms", "tile_read_fault")),
              json.dumps(c.get("/api/readiness").json()["pending_injection"]))

        # ---------------------------------------------------------------- #
        print("\n== E. 指针/摘要真正不一致时探针拒绝 ==")
        # 人为把索引卷 current 指针改回上一版，核验应失败且探针 503。
        index_root = Path(c.get("/api/health").json()["index_root"])
        current = json.loads((index_root / "current.json").read_text())
        bad = dict(current)
        bad["version"] = v1
        (index_root / "current.json").write_text(json.dumps(bad))
        check("等待核验结果超过 8s 有效期", wait_until_stale(c), "fresh 未变为 False")
        rr, bb, ms = c.ready()
        check("索引卷指针回退时探针 503", rr.status_code == 503, f"status={rr.status_code}")
        # 等这轮结束（以版本为 v2、结束时间为准）
        for _ in range(80):
            st = c.get("/api/readiness").json()
            rounds = [x for x in st.get("rounds", []) if x.get("version") == v2]
            if rounds and not rounds[-1]["running"]:
                break
            time.sleep(0.1)
        latest = [x for x in c.get("/api/readiness").json()["rounds"]
                  if x.get("version") == v2][-1]
        check("未通过原因是 current_pointer_mismatch",
              latest["error_code"] == "current_pointer_mismatch", latest.get("error_code"))
        check("未通过原因记录了两卷指针的实际版本",
              latest["checks"].get("tiles_pointer_version") == v2
              and latest["checks"].get("index_pointer_version") == v1,
              json.dumps({"tiles": latest["checks"].get("tiles_pointer_version"),
                          "index": latest["checks"].get("index_pointer_version")}))
        # 复原指针（从落盘的索引版本文件重建，保证与台账一致）
        import hashlib
        index_file = index_root / "versions" / v2 / "index.json"
        manifest = json.loads(index_file.read_text())
        rebuilt = {
            "version": v2,
            "published_at": manifest["published_at"],
            "index_path": f"versions/{v2}/index.json",
            "index_sha256": hashlib.sha256(index_file.read_bytes()).hexdigest(),
            "tile_count": manifest["tile_count"],
        }
        (index_root / "current.json").write_text(json.dumps(rebuilt))
        code, body, ms = wait_ready(c, timeout=6)
        check("指针修复后探针恢复 200", code == 200 and body.get("reason") == "ready",
              f"status={code} reason={body.get('reason')}")

        # ---------------------------------------------------------------- #
        print("\n== F. 存活与就绪分离 / 状态接口 ==")
        check("未就绪期间 /api/health 仍 200（存活不受就绪影响）",
              c.get("/api/health").status_code == 200)
        st = c.state()
        rdy = st["readiness"]
        check("状态接口给出受检版本、注入与探针统计",
              {"state", "version", "pending_injection", "stats", "last_probe",
               "fresh_window_s", "probe_wait_budget_ms"} <= set(rdy),
              json.dumps(sorted(rdy.keys()), ensure_ascii=False))
        check("探针等待预算为 200ms", rdy["probe_wait_budget_ms"] == 200,
              str(rdy["probe_wait_budget_ms"]))
        check("核验有效期 8s", rdy["fresh_window_s"] == 8.0, str(rdy["fresh_window_s"]))
        check("探针统计含 200/503 计数",
              rdy["stats"]["probes_ready"] > 0 and rdy["stats"]["probes_not_ready"] > 0,
              json.dumps(rdy["stats"]))

        report = {
            "base_url": c.base,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "checks_total": len(CHECKS),
            "checks_passed": sum(1 for x in CHECKS if x["ok"]),
            "timings_s": TIMINGS,
            "versions": {"v1": v1, "v2": v2},
            "checks": CHECKS,
        }
        out = ROOT / "readiness-report.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入 {out}")
        return 0 if all(x["ok"] for x in CHECKS) else 1
    finally:
        if owned and proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
        if logf is not None:
            logf.close()
        if tmpdir is not None and "--keep-data" not in sys.argv:
            shutil.rmtree(tmpdir, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--keep-data", action="store_true")
    args = parser.parse_args()
    try:
        return run(args.base_url)
    except Exception as exc:  # noqa: BLE001
        print(f"\n[READINESS TEST ERROR] {exc!r}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
