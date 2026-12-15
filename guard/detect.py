"""guard/detect —— 纯函数区：持仓快照 diff → 事件；近期买入 → 大波动；弹窗文案与去重。

不碰 OpenD / 网络 / 文件系统。单测在 tests/test_guard.py。

事件类型（type）：
  NEW_POSITION  上轮无仓 / qty 0 → 本轮有仓                 → 弹窗
  ADD           加仓（qty 增加）                            → 弹窗
  AVERAGE_DOWN  加仓 且 该仓位浮亏（pl_val<0，缺则 价<成本）  → 弹窗（最高优先级 = fomo-guard R3）
  SELL          减仓 / 清仓                                  → 只记日志
  BIG_MOVE      近期买入的标的，买入后 |涨跌| ≥ 阈值           → 弹窗（同标的同方向去重）
  OPENDDOWN     OpenD 不可达                                  → 弹窗一次（恢复后再次断线再报）

文案原则（承 fomo-guard 三红线）：不恐吓 · 不宿命 · 不空谈 —— 每条弹窗末尾都是一个**物理动作**。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

BUY_TYPES = ("NEW_POSITION", "ADD", "AVERAGE_DOWN")
POPUP_TYPES = BUY_TYPES + ("BIG_MOVE", "OPENDDOWN")


def _f(v: Any) -> Optional[float]:
    """安全转 float；None / 空 / 'N/A' → None（futu 会拿 'N/A' 当缺失值）。"""
    if v is None or v == "" or (isinstance(v, str) and v.strip().upper() in ("N/A", "NAN")):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def sym(code: str) -> str:
    return code.split(".")[-1]


def hhmm(ts: str) -> str:
    try:
        return datetime.fromisoformat(ts).strftime("%H:%M")
    except (ValueError, TypeError):
        return "--:--"


# ---------------------------------------------------------------------------
# 归一化
# ---------------------------------------------------------------------------
def normalize_positions(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """position_list_query 行（可带快照价 `last`）→ {code: {...}}。

    futu 对已清仓的标的仍返回 qty=0 的行 → 必须过滤，否则「清仓」会被当成持仓。
    价：优先快照 `last`（实时），缺则 `nominal_price`（持仓接口自带，可能延迟）。
    """
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows or []:
        code = str(r.get("code") or "")
        qty = _f(r.get("qty")) or 0.0
        if not code or qty <= 0:
            continue
        last = _f(r.get("last"))
        out[code] = {
            "qty": qty,
            "cost": _f(r.get("cost_price")),
            "price": last if last else _f(r.get("nominal_price")),
            "price_source": "snapshot" if last else "position_api",
            "pl_val": _f(r.get("pl_val")),
            "name": str(r.get("stock_name") or r.get("name") or ""),
            "currency": r.get("currency"),
        }
    return out


def _is_losing(p: Dict[str, Any]) -> Optional[bool]:
    pl = p.get("pl_val")
    if pl is not None:
        return pl < 0
    price, cost = p.get("price"), p.get("cost")
    if price is not None and cost:
        return price < cost
    return None


# ---------------------------------------------------------------------------
# diff：上轮 vs 本轮
# ---------------------------------------------------------------------------
def _base_event(etype: str, code: str, now: datetime, **kw: Any) -> Dict[str, Any]:
    ev = {
        "id": f"{now.strftime('%Y%m%dT%H%M%S')}-{sym(code)}-{etype}",
        "ts": now.isoformat(timespec="seconds"),
        "type": etype,
        "code": code,
    }
    ev.update(kw)
    return ev


def diff_positions(prev: Dict[str, Dict[str, Any]], cur: Dict[str, Dict[str, Any]],
                   now: datetime) -> List[Dict[str, Any]]:
    """上轮 vs 本轮 → 事件列表（不含 BIG_MOVE）。只看 qty 增减。"""
    events: List[Dict[str, Any]] = []
    for code, c in cur.items():
        p = prev.get(code)
        pqty = float(p["qty"]) if p else 0.0
        cqty = float(c["qty"])
        if cqty > pqty + 1e-9:
            etype = "NEW_POSITION" if pqty <= 0 else "ADD"
            losing = _is_losing(c)
            if etype == "ADD" and losing:
                etype = "AVERAGE_DOWN"
            events.append(_base_event(
                etype, code, now,
                name=c.get("name"), qty_prev=pqty, qty_now=cqty,
                delta=round(cqty - pqty, 6), cost=c.get("cost"), price=c.get("price"),
                price_source=c.get("price_source"), pl_val=c.get("pl_val"),
                currency=c.get("currency"), losing=losing,
            ))
        elif cqty < pqty - 1e-9:
            events.append(_base_event(
                "SELL", code, now,
                name=c.get("name"), qty_prev=pqty, qty_now=cqty,
                delta=round(cqty - pqty, 6), price=c.get("price"),
                currency=c.get("currency"),
            ))
    for code, p in prev.items():
        if code not in cur:
            events.append(_base_event(
                "SELL", code, now,
                name=p.get("name"), qty_prev=float(p["qty"]), qty_now=0.0,
                delta=-float(p["qty"]), price=None, currency=p.get("currency"),
                cleared=True,
            ))
    return events


# ---------------------------------------------------------------------------
# BIG_MOVE：近期买入的标的，买入后波动
# ---------------------------------------------------------------------------
def _marked(markers: Dict[str, str], key: str, now: datetime, dedup_min: float) -> bool:
    ts = markers.get(key)
    if not ts:
        return False
    try:
        return (now - datetime.fromisoformat(ts)).total_seconds() < dedup_min * 60
    except (ValueError, TypeError):
        return False


def big_movers(recent: List[Dict[str, Any]], cur: Dict[str, Dict[str, Any]], now: datetime,
               recent_min: float, thr_pct: float, markers: Dict[str, str],
               dedup_min: float) -> List[Dict[str, Any]]:
    """近期买入（≤ recent_min 分钟）的标的，现价 vs 买入时价 |涨跌| ≥ thr → BIG_MOVE。

    去重键 = code|BIG_MOVE|up/down：同方向 dedup_min 分钟内只弹一次；反方向另算。
    买入时价缺失 → 跳过（没有基准就没有涨跌幅，宁缺毋假）。
    """
    out: List[Dict[str, Any]] = []
    for ev in recent:
        if ev.get("type") not in BUY_TYPES:
            continue
        try:
            age_min = (now - datetime.fromisoformat(ev["ts"])).total_seconds() / 60
        except (KeyError, ValueError, TypeError):
            continue
        if age_min > recent_min:
            continue
        base = _f(ev.get("price"))
        c = cur.get(ev["code"])
        last = _f(c.get("price")) if c else None
        if not base or not last:
            continue
        move = (last - base) / base * 100
        if abs(move) < thr_pct:
            continue
        side = "up" if move > 0 else "down"
        key = f"{ev['code']}|BIG_MOVE|{side}"
        if _marked(markers, key, now, dedup_min):
            continue
        out.append(_base_event(
            "BIG_MOVE", ev["code"], now,
            name=c.get("name"), buy_ts=ev["ts"], buy_type=ev.get("type"),
            buy_price=base, price=last, move_pct=round(move, 2), side=side,
            dedup_key=key, currency=c.get("currency"),
        ))
    return out


def prune_recent(recent: List[Dict[str, Any]], now: datetime, keep_min: float) -> List[Dict[str, Any]]:
    """只留 keep_min 分钟内的买入事件（BIG_MOVE 的候选池）。"""
    out = []
    for ev in recent:
        try:
            if (now - datetime.fromisoformat(ev["ts"])).total_seconds() <= keep_min * 60:
                out.append(ev)
        except (KeyError, ValueError, TypeError):
            continue
    return out


# ---------------------------------------------------------------------------
# 交易日
# ---------------------------------------------------------------------------
def is_trading_day(et_now: datetime, holidays: List[str]) -> bool:
    """周一~周五 且 不在 rollup.market_holidays。按**美东**日期判，勿用本地时间。"""
    if et_now.weekday() >= 5:
        return False
    return et_now.strftime("%Y-%m-%d") not in set(holidays or [])


def baseline_stale(state: Dict[str, Any], now: datetime, recent_min: float) -> bool:
    """上轮基线太旧（> recent_min）→ 中间的买入不知道几点发生的，不算「刚买入」。"""
    ts = state.get("updated_at")
    if not ts:
        return True
    try:
        return (now - datetime.fromisoformat(ts)).total_seconds() > recent_min * 60
    except (ValueError, TypeError):
        return True


# ---------------------------------------------------------------------------
# 弹窗 / 推送文案
# ---------------------------------------------------------------------------
def render_popup(ev: Dict[str, Any]) -> Dict[str, Any]:
    """事件 → {title, body, buttons, sound}。每个弹窗都以一个物理动作收尾。"""
    t = ev["type"]
    code, name, s = ev["code"], ev.get("name") or "", sym(ev["code"])
    if t == "NEW_POSITION":
        qty = ev.get("qty_now")
        qty_s = f"{qty:g}" if isinstance(qty, (int, float)) else str(qty)
        return {
            "title": f"🚨 刚买入 {s}",
            "body": (f"{code} {name}\n新仓 {qty_s} 股 · 成本 {ev.get('cost')} · {hhmm(ev['ts'])}\n\n"
                     f"卡呢？（标的 / 方向 / 入场 / 止损 / 仓位 / 目标 / 失效条件）\n"
                     f"止损挂了吗？\n\n没有卡 = 只能看盘不动手。"),
            "buttons": ["有卡，止损已挂", "没卡 → 现在挂 OCO", "关软件"],
            "sound": "exclamation",
        }
    if t == "ADD":
        return {
            "title": f"🚨 加仓 {s}",
            "body": (f"{code} {name}\n{ev.get('qty_prev'):g} → {ev.get('qty_now'):g} 股（+{ev.get('delta'):g}）"
                     f" · 成本 {ev.get('cost')} · {hhmm(ev['ts'])}\n\n"
                     f"这笔在卡上写了吗？\n卡上没写的加仓 = 计划外交易。"),
            "buttons": ["卡上有这笔", "没有 → 计划外", "关软件"],
            "sound": "exclamation",
        }
    if t == "AVERAGE_DOWN":
        pl = ev.get("pl_val")
        pl_s = f"{pl:g}" if isinstance(pl, (int, float)) else "未知"
        return {
            "title": f"🛑 这是摊平 {s}（R3）",
            "body": (f"{code} {name}\n浮亏中加仓 {ev.get('qty_prev'):g} → {ev.get('qty_now'):g}"
                     f"（+{ev.get('delta'):g}）· 浮亏 {pl_s} {ev.get('currency') or ''}\n\n"
                     f"你 11-23 自己写的：无计划摊平 ×3 = SNDG -72.6%。\n"
                     f"R3：摊平 = BLOCK。唯一例外 = 卡上预先写好的分批价。"),
            "buttons": ["卡上有这一笔", "没写 → 这就是 R3", "关软件"],
            "sound": "hand",
        }
    if t == "BIG_MOVE":
        mv = ev.get("move_pct") or 0
        arrow = "📈" if mv > 0 else "📉"
        return {
            "title": f"⚠️ {s} 买入后 {mv:+.1f}%",
            "body": (f"{code} {name} {arrow}\n{hhmm(ev.get('buy_ts', ''))} 买入（{ev.get('buy_price')}）"
                     f" → 现 {ev.get('price')}（{mv:+.1f}%）\n\n"
                     f"按卡执行：止损在卡上写的位置 —— 不改、不挪、不删。\n"
                     f"想加仓？那是 R3。想改止损？那是 R11。"),
            "buttons": ["按卡，不动", "想动 → 先开 fomo-guard", "关软件"],
            "sound": "exclamation",
        }
    if t == "OPENDDOWN":
        return {
            "title": "⚫ 绊线盲了：OpenD 连不上",
            "body": (f"{hhmm(ev['ts'])} OpenD 不可达 —— 脚本看不见户口变化。\n"
                     f"这段时间没有绊线。\n\n重启 OpenD，或者关软件。"),
            "buttons": ["知道了"],
            "sound": "hand",
        }
    return {"title": f"fomo-guard｜{t}", "body": str(ev), "buttons": ["知道了"], "sound": None}


def render_push(ev: Dict[str, Any]) -> Tuple[str, str]:
    """Telegram 文案：标题 ≤40 字自包含（Server酱只显标题，Telegram 完整）。"""
    t = ev["type"]
    s = sym(ev["code"])
    if t == "NEW_POSITION":
        return (f"🚨买入·{s} {ev.get('qty_now'):g}股",
                f"{ev['code']} 新仓 {ev.get('qty_now'):g} 股 · 成本 {ev.get('cost')} · {hhmm(ev['ts'])}\n"
                f"卡呢？止损挂了吗？没卡 = 只能看盘不动手。")
    if t == "ADD":
        return (f"🚨加仓·{s} +{ev.get('delta'):g}",
                f"{ev['code']} {ev.get('qty_prev'):g} → {ev.get('qty_now'):g} 股 · {hhmm(ev['ts'])}\n"
                f"这笔在卡上写了吗？没写 = 计划外。")
    if t == "AVERAGE_DOWN":
        return (f"🛑摊平·{s} +{ev.get('delta'):g}（R3）",
                f"{ev['code']} 浮亏中加仓 · 浮亏 {ev.get('pl_val')} {ev.get('currency') or ''}\n"
                f"你自己写的：无计划摊平 ×3 = SNDG -72.6%。R3 = BLOCK。")
    if t == "BIG_MOVE":
        return (f"⚠️{s} 买入后 {ev.get('move_pct', 0):+.1f}%",
                f"{ev['code']} {hhmm(ev.get('buy_ts', ''))} 买入 {ev.get('buy_price')} → {ev.get('price')}\n"
                f"止损不改不挪不删。想加仓 = R3，想改止损 = R11。")
    if t == "OPENDDOWN":
        return ("⚫绊线盲了·OpenD 断", f"{hhmm(ev['ts'])} OpenD 不可达，户口变化监测中断。重启 OpenD 或关软件。")
    return (f"fomo-guard·{t}", str(ev))
