"""guard/watch —— 买入行为绊线：盯**户口变化**，刚买入就弹窗。零 token。

与 intraday/snapshot.py（行情异动 → 手机）的区别：这里盯的是户口 qty 增减，不是行情；
主通道是 **PC 置顶弹窗**（人在电脑前 = 点下单的那一刻），Telegram 只是备份。
脚本 = 身体（发现「刚买入 / 加仓 / 摊平 / 买入后大波动」），fomo-guard 子代理 = 大脑（弹窗之后要不要过闸）。

运行形态：
    计划任务 22:25 (MYT) 调起 → 盯 window_min 分钟（默认 120，覆盖开盘后 2 小时）→ 退出
    手动：python guard/watch.py                        # 按配置盯 2 小时
          python guard/watch.py --once --no-popup      # 轮询一次（联调：建基线 / 看 diff）
          python guard/watch.py --window-min 30        # 盯 30 分钟
          python guard/watch.py --status               # 看 events.jsonl 统计（本月忍住几次）

🚩 只读保证：只用 position_list_query / get_market_snapshot —— 本文件与 popup.py **没有任何**下单、
   改单、解锁交易的调用；机制上碰不到交易接口。

落点（均在 data/guard/，gitignore 由 data/ 兜住 —— 账户数据不进公开仓）：
    state.json       持仓基线 + 近期买入 + 去重标记（每轮有变化才写）
    events.jsonl     事件流水（append-only）：买入 / 加仓 / 摊平 / 卖出 / 大波动 / 断线 / 弹窗点击 RESPONSE
    popup_results/   弹窗子进程写的结果（ harvested 后即删，内容已进 events.jsonl）

退出码：0 = 正常（含「非交易日退出」「窗口内无事件」）；1 = 硬失败（配置坏 / 整个窗口 OpenD 从未可达）。
"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")   # type: ignore[union-attr]
    except (AttributeError, OSError):
        pass

from core import market as market_mod        # noqa: E402
from core import notifier                    # noqa: E402
from core.config import Config, PROJECT_ROOT  # noqa: E402
from guard import detect                     # noqa: E402
from intraday import snapshot as intraday_sn  # noqa: E402  复用「批量快照 → 逐标的回退」

log = logging.getLogger("moomoo-watch.guard")
CST = timezone(timedelta(hours=8))
POPUP_SCRIPT = Path(__file__).resolve().parent / "popup.py"
SEVERITY = {"AVERAGE_DOWN": "high", "OPENDDOWN": "info"}


# ===========================================================================
# IO
# ===========================================================================
def _read_json(path: Path) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _write_json(path: Path, obj: Dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def append_jsonl(path: Path, obj: Dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")


# ===========================================================================
# OpenD 只读取数
# ===========================================================================
def fetch_positions(cfg, host: str, port: int) -> Dict[str, Dict[str, Any]]:
    """持仓（qty>0）+ 快照现价 → detect.normalize_positions。任何失败抛异常由调用方降级。"""
    from futu import TrdEnv, TrdMarket

    mkt = getattr(TrdMarket, str(cfg.get("moomoo.account_market", "US")).upper(), TrdMarket.US)
    picked, _firm, tctx = market_mod._find_account(cfg, host, port, mkt)
    if picked is None:
        raise RuntimeError("未找到账户（security_firm 候选全部失败）")
    rows: List[Dict[str, Any]] = []
    try:
        acc_id = int(picked["acc_id"])
        env = TrdEnv.REAL if str(picked.get("trd_env")).upper() == "REAL" else TrdEnv.SIMULATE
        ret, pos = tctx.position_list_query(trd_env=env, acc_id=acc_id)
        if ret != 0:
            raise RuntimeError(f"position_list_query 失败：{str(pos)[:120]}")
        rows = pos.to_dict("records")
    finally:
        try:
            tctx.close()
        except Exception:                                          # noqa: BLE001
            pass

    live = [str(r.get("code")) for r in rows if (market_mod._f(r.get("qty")) or 0) > 0]
    prices: Dict[str, Optional[float]] = {}
    if live:
        for s in intraday_sn.fetch_snapshot_records(cfg, host, port, live):
            prices[str(s["code"])] = market_mod._f(s.get("last_price"))
    for r in rows:
        r["last"] = prices.get(str(r.get("code")))
    return detect.normalize_positions(rows)


# ===========================================================================
# 弹窗子进程 / 推送
# ===========================================================================
def spawn_popup(ev: Dict[str, Any], spec: Dict[str, Any], datadir: Path, timeout: int
                ) -> Optional[subprocess.Popen]:
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    exe = pythonw if pythonw.exists() else Path(sys.executable)
    result = datadir / "popup_results" / f"{ev['id']}.json"
    cmd = [str(exe), str(POPUP_SCRIPT), "--result", str(result), "--timeout", str(timeout),
           "--severity", SEVERITY.get(ev["type"], "mid"), "--title", spec["title"], "--body", spec["body"]]
    for b in spec["buttons"]:
        cmd += ["--btn", b]
    return subprocess.Popen(
        cmd, cwd=str(PROJECT_ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def harvest_popup_results(datadir: Path) -> List[Dict[str, Any]]:
    """收弹窗子进程写的结果 → RESPONSE 行（harvest 后删文件；events.jsonl 是唯一记录）。"""
    out: List[Dict[str, Any]] = []
    rdir = datadir / "popup_results"
    if not rdir.is_dir():
        return out
    for f in sorted(rdir.glob("*.json")):
        # 子进程 write_text 不是原子 —— 刚创建还没写完的文件读出来是空 / 坏 JSON → 下轮再收
        try:
            payload = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        out.append({"ts": payload.get("ts"), "type": "RESPONSE", "event_id": f.stem,
                    "response": payload.get("response"), "error": payload.get("error")})
        try:
            f.unlink()
        except OSError:
            pass
    return out


def push_event(cfg, ev: Dict[str, Any], no_push: bool) -> str:
    if no_push or not cfg.get("guard.push", True):
        return "off"
    title, body = detect.render_push(ev)
    try:
        res = notifier.send(cfg, title, body, "high")
    except Exception as exc:                                       # noqa: BLE001
        return f"fail:{type(exc).__name__}"
    if res.get("simulated"):
        return "simulated"
    return "ok" if res.get("ok") else f"fail:{str(res.get('error'))[:40]}"


# ===========================================================================
# 主流程
# ===========================================================================
def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="fomo-guard 绊线：盯户口变化，刚买入就弹窗（零 token）")
    p.add_argument("--config", default=None)
    p.add_argument("--mode", choices=["simulate", "live"], default=None)
    p.add_argument("--no-popup", action="store_true", help="不弹窗（联调）")
    p.add_argument("--no-push", action="store_true", help="不推送（联调）")
    p.add_argument("--once", action="store_true", help="只轮询一次就退出（联调）")
    p.add_argument("--force", action="store_true", help="无视交易日判定（联调）")
    p.add_argument("--window-min", type=int, default=None, help="盯多久（默认 config guard.window_min）")
    p.add_argument("--interval-sec", type=int, default=None, help="轮询间隔（默认 config guard.interval_sec）")
    p.add_argument("--status", action="store_true", help="只看 events.jsonl 统计，不轮询")
    return p.parse_args()


def setup_logging(cfg) -> None:
    logdir = cfg.path_for("logs")
    logdir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = TimedRotatingFileHandler(logdir / "guard.log", when="midnight", backupCount=30, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers[:] = [fh, sh]


def et_now():
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo(str("America/New_York")))


def show_status(datadir: Path) -> int:
    """本月 / 今日事件统计 + 最近 5 条（含弹窗点击）。给「这个月忍住几次」用。"""
    path = datadir / "events.jsonl"
    if not path.is_file():
        print("events.jsonl 还不存在 —— 还没跑过，或窗口内没事件。")
        return 0
    month, today, last = datetime.now(CST).strftime("%Y-%m"), datetime.now(CST).strftime("%Y-%m-%d"), []
    by_type_m: Dict[str, int] = {}
    by_type_d: Dict[str, int] = {}
    responses: Dict[str, int] = {}
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            d = str(e.get("ts", ""))[:10]
            if d.startswith(month):
                by_type_m[e["type"]] = by_type_m.get(e["type"], 0) + 1
                if e["type"] == "RESPONSE":
                    responses[str(e.get("response"))] = responses.get(str(e.get("response")), 0) + 1
            if d == today and e["type"] != "RESPONSE":
                by_type_d[e["type"]] = by_type_d.get(e["type"], 0) + 1
            last.append(e)
            last = last[-5:]
    print(f"本月 {month}：" + ("，".join(f"{k} {v}" for k, v in sorted(by_type_m.items())) or "无事件"))
    if responses:
        print("弹窗点击：" + "，".join(f"「{k}」×{v}" for k, v in responses.items()))
    print(f"今日 {today}：" + ("，".join(f"{k} {v}" for k, v in sorted(by_type_d.items())) or "无事件"))
    print("最近 5 条：")
    for e in last:
        if e["type"] == "RESPONSE":
            print(f"  {e.get('ts')}  点击「{e.get('response')}」 → {e.get('event_id')}")
        else:
            extra = e.get("move_pct") if e["type"] == "BIG_MOVE" else e.get("delta")
            print(f"  {e.get('ts')}  {e['type']:<13} {e.get('code')}  {extra}  popup={e.get('popup')} push={e.get('push')}")
    return 0


def main() -> int:
    args = parse_args()
    try:
        cfg = Config(Path(args.config) if args.config else None)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[致命] 配置加载失败：{exc}", file=sys.stderr)
        return 1
    if args.mode:
        cfg.raw["mode"] = args.mode
    datadir = PROJECT_ROOT / "data" / "guard"
    datadir.mkdir(parents=True, exist_ok=True)

    if args.status:
        return show_status(datadir)

    setup_logging(cfg)
    log.info("=" * 58)
    log.info("绊线启动 | mode=%s once=%s no_popup=%s no_push=%s force=%s",
             cfg.mode, args.once, args.no_popup, args.no_push, args.force)

    if not cfg.get("guard.enabled", True):
        log.info("guard.enabled = false → 退出")
        return 0

    et = et_now()
    holidays = list(cfg.get("rollup.market_holidays") or [])
    if not args.force and not args.once and cfg.get("guard.trading_days_only", True) \
            and not detect.is_trading_day(et, holidays):
        log.info("美东 %s 非交易日 → 退出", et.strftime("%Y-%m-%d %a"))
        return 0

    interval = int(args.interval_sec or cfg.get("guard.interval_sec", 60))
    window_min = int(args.window_min if args.window_min is not None else cfg.get("guard.window_min", 120))
    recent_min = float(cfg.get("guard.recent_buy_min", 60))
    move_thr = float(cfg.get("guard.move_pct", 3.0))
    dedup_min = float(cfg.get("guard.dedup_min", 30))
    popup_on = (not args.no_popup) and bool(cfg.get("guard.popup", True))
    popup_timeout = int(cfg.get("guard.popup_timeout_sec", 120))
    max_popups = int(cfg.get("guard.max_popups_per_run", 10))
    host, port = str(cfg.get("moomoo.host", "127.0.0.1")), int(cfg.get("moomoo.port", 11111))

    state_path = datadir / "state.json"
    events_path = datadir / "events.jsonl"
    state = _read_json(state_path)
    first_run = not state.get("initialized")
    recent: List[Dict[str, Any]] = list(state.get("recent") or [])
    markers: Dict[str, str] = dict(state.get("markers") or {})
    if first_run:
        log.info("首次运行：本轮只建基线，不判事件")

    started = datetime.now(CST)
    deadline = started + timedelta(minutes=window_min)
    active: Optional[subprocess.Popen] = None
    popups_spawned = 0
    polls = ok_polls = 0
    counts: Dict[str, int] = {}
    opend_reported = False

    def handle(ev: Dict[str, Any], stale: bool) -> None:
        nonlocal active, popups_spawned
        ev["stale_baseline"] = bool(stale)
        ev["popup"], ev["push"] = "off", "off"
        if stale:
            log.info("[基线过期，只记不弹] %s %s %s", ev["type"], ev["code"], ev.get("delta", ev.get("move_pct")))
        else:
            spec = detect.render_popup(ev)
            if popup_on and ev["type"] in detect.POPUP_TYPES:
                if active is not None and active.poll() is None:
                    ev["popup"] = "skipped_busy"
                elif popups_spawned >= max_popups:
                    ev["popup"] = "skipped_max"
                else:
                    active = spawn_popup(ev, spec, datadir, popup_timeout)
                    popups_spawned += 1
                    ev["popup"] = "spawned"
            ev["push"] = push_event(cfg, ev, args.no_push)
            log.warning("⚠️ %s %s %s | popup=%s push=%s", ev["type"], ev["code"],
                        ev.get("move_pct", ev.get("delta")), ev["popup"], ev["push"])
        append_jsonl(events_path, ev)
        counts[ev["type"]] = counts.get(ev["type"], 0) + 1

    while True:
        polls += 1
        now = datetime.now(CST)
        # ---- 收上一轮弹窗的点击结果 ----
        for r in harvest_popup_results(datadir):
            append_jsonl(events_path, r)
            log.info("弹窗点击：「%s」→ %s", r.get("response"), r.get("event_id"))

        probe = market_mod.opend_alive(cfg)
        if not probe["alive"]:
            log.warning("OpenD 不可用：%s", probe["detail"])
            if not opend_reported and not first_run:
                handle(detect._base_event("OPENDDOWN", "OPEND", now, detail=probe["detail"]), stale=False)
                opend_reported = True
            if args.once:
                return 1
        else:
            opend_reported = False
            try:
                cur = fetch_positions(cfg, host, port)
            except Exception as exc:                               # noqa: BLE001
                log.warning("持仓读取失败（本轮跳过，不动基线）：%s", exc)
                cur = None
            if cur is not None:
                prev = dict(state.get("positions") or {})
                if prev and not cur:
                    log.warning("持仓读成 0 个但基线有 %d 个 —— 可疑（接口抖动？），本轮不动基线", len(prev))
                else:
                    ok_polls += 1
                    if first_run:
                        log.info("基线建立：%d 个持仓（%s）", len(cur),
                                 "、".join(sorted(c.split(".")[-1] for c in cur)))
                        state["initialized"] = True
                        first_run = False
                    else:
                        stale = detect.baseline_stale(state, now, recent_min)
                        if stale:
                            log.info("基线已 %s 未更新 → 本轮差异只记不弹（不知道几点发生的）",
                                     state.get("updated_at"))
                        events = detect.diff_positions(prev, cur, now)
                        for ev in events:
                            handle(ev, stale)
                        # 本轮买入并入候选池 → 判「买入后大波动」
                        buys = [e for e in events if e["type"] in detect.BUY_TYPES]
                        recent = detect.prune_recent(recent + buys, now, recent_min)
                        markers = {k: v for k, v in markers.items()
                                   if (now - datetime.fromisoformat(v)).total_seconds() <= dedup_min * 60 * 2}
                        for ev in detect.big_movers(recent, cur, now, recent_min, move_thr, markers, dedup_min):
                            handle(ev, stale)
                            markers[ev["dedup_key"]] = ev["ts"]
                    state["positions"] = cur
                    state["recent"] = detect.prune_recent(recent, now, recent_min)
                    state["markers"] = markers
                    state["updated_at"] = now.isoformat(timespec="seconds")
                    _write_json(state_path, state)

        if args.once:
            break
        if datetime.now(CST) >= deadline:
            log.info("盯满 %d 分钟 → 退出", window_min)
            break
        elapsed = (datetime.now(CST) - now).total_seconds()
        time.sleep(max(1.0, interval - elapsed))

    # ---- 收尾：最后一次收点击结果 ----
    for r in harvest_popup_results(datadir):
        append_jsonl(events_path, r)
        log.info("弹窗点击：「%s」→ %s", r.get("response"), r.get("event_id"))

    summary = "，".join(f"{k} {v}" for k, v in sorted(counts.items())) or "无事件"
    log.info("结束 | 轮询 %d（成功 %d）| 弹窗 %d | 事件：%s", polls, ok_polls, popups_spawned, summary)
    if ok_polls == 0 and not first_run:
        log.error("整个窗口没有一次成功读取持仓 —— 绊线没生效，exit 1 让调度器留痕")
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:                                        # noqa: BLE001 —— 绝不让调度器看到崩溃栈
        logging.getLogger("moomoo-watch.guard").exception("未捕获异常：%s", exc)
        sys.exit(1)
