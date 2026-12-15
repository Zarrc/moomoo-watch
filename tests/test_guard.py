"""guard/detect 单测 —— 只测纯函数区，不碰 OpenD / 网络 / 文件系统 / 弹窗。

跑法（在仓库根）：python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from guard import detect as d   # noqa: E402

CST = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 2, 23, 4, 41, tzinfo=CST)


def pos(qty, cost=100.0, price=100.0, pl=None, name="X", ccy="USD"):
    return {"qty": qty, "cost": cost, "price": price, "price_source": "snapshot",
            "pl_val": pl, "name": name, "currency": ccy}


class NormalizeTests(unittest.TestCase):
    def test_drops_zero_qty_rows(self):
        rows = [{"code": "US.A", "qty": 2, "cost_price": 10, "nominal_price": 11},
                {"code": "US.B", "qty": 0, "cost_price": 1, "nominal_price": 1}]
        out = d.normalize_positions(rows)
        self.assertEqual(set(out), {"US.A"})

    def test_prefers_snapshot_last_and_tags_source(self):
        rows = [{"code": "US.A", "qty": 1, "cost_price": 10, "nominal_price": 11, "last": 12.5},
                {"code": "MY.1155", "qty": 100, "cost_price": 10.19, "nominal_price": 9.87}]
        out = d.normalize_positions(rows)
        self.assertEqual(out["US.A"]["price"], 12.5)
        self.assertEqual(out["US.A"]["price_source"], "snapshot")
        self.assertEqual(out["MY.1155"]["price"], 9.87)
        self.assertEqual(out["MY.1155"]["price_source"], "position_api")

    def test_na_values_become_none(self):
        rows = [{"code": "US.A", "qty": 1, "cost_price": "N/A", "nominal_price": ""}]
        out = d.normalize_positions(rows)
        self.assertIsNone(out["US.A"]["cost"])
        self.assertIsNone(out["US.A"]["price"])


class DiffTests(unittest.TestCase):
    def test_new_position(self):
        ev = d.diff_positions({}, {"US.NVDA": pos(2, 165.05, 165.05)}, NOW)
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["type"], "NEW_POSITION")
        self.assertEqual(ev[0]["delta"], 2)
        self.assertIn("NVDA", ev[0]["id"])

    def test_add_when_not_losing(self):
        prev = {"US.A": pos(2, 100, 101, pl=2)}
        ev = d.diff_positions(prev, {"US.A": pos(3, 100, 101, pl=3)}, NOW)
        self.assertEqual([e["type"] for e in ev], ["ADD"])

    def test_add_to_loser_is_average_down(self):
        prev = {"US.TSM": pos(1, 405, 363.6, pl=-41.4)}
        ev = d.diff_positions(prev, {"US.TSM": pos(2, 384, 363.6, pl=-41.4)}, NOW)
        self.assertEqual([e["type"] for e in ev], ["AVERAGE_DOWN"])
        self.assertTrue(ev[0]["losing"])

    def test_average_down_fallback_when_pl_missing(self):
        prev = {"US.A": pos(1, 100, 90, pl=None)}
        ev = d.diff_positions(prev, {"US.A": pos(2, 95, 90, pl=None)}, NOW)
        self.assertEqual([e["type"] for e in ev], ["AVERAGE_DOWN"])

    def test_add_when_losing_unknown_stays_add(self):
        prev = {"US.A": pos(1, None, None, pl=None)}
        ev = d.diff_positions(prev, {"US.A": pos(2, None, None, pl=None)}, NOW)
        self.assertEqual([e["type"] for e in ev], ["ADD"])
        self.assertIsNone(ev[0]["losing"])

    def test_sell_partial_and_cleared(self):
        prev = {"US.A": pos(4), "US.B": pos(1)}
        cur = {"US.A": pos(2)}
        ev = d.diff_positions(prev, cur, NOW)
        self.assertEqual(sorted(e["type"] for e in ev), ["SELL", "SELL"])
        cleared = [e for e in ev if e.get("cleared")]
        self.assertEqual(cleared[0]["code"], "US.B")
        self.assertEqual(cleared[0]["qty_now"], 0)

    def test_unchanged_no_events(self):
        p = {"US.A": pos(2)}
        self.assertEqual(d.diff_positions(p, dict(p), NOW), [])


class BigMoverTests(unittest.TestCase):
    def _buy(self, ts, price=100.0, code="US.A"):
        return {"type": "NEW_POSITION", "ts": ts.isoformat(timespec="seconds"), "code": code,
                "price": price, "name": "X"}

    def test_hit_when_move_exceeds_threshold(self):
        recent = [self._buy(NOW - timedelta(minutes=10), 100.0)]
        cur = {"US.A": pos(2, 100, 103.5)}
        out = d.big_movers(recent, cur, NOW, 60, 3.0, {}, 30)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["type"], "BIG_MOVE")
        self.assertEqual(out[0]["move_pct"], 3.5)
        self.assertEqual(out[0]["side"], "up")
        self.assertEqual(out[0]["dedup_key"], "US.A|BIG_MOVE|up")

    def test_skip_when_buy_too_old(self):
        recent = [self._buy(NOW - timedelta(minutes=61), 100.0)]
        self.assertEqual(d.big_movers(recent, {"US.A": pos(2, 100, 110)}, NOW, 60, 3.0, {}, 30), [])

    def test_skip_below_threshold(self):
        recent = [self._buy(NOW - timedelta(minutes=5), 100.0)]
        self.assertEqual(d.big_movers(recent, {"US.A": pos(2, 100, 102.9)}, NOW, 60, 3.0, {}, 30), [])

    def test_skip_when_buy_price_missing(self):
        recent = [self._buy(NOW - timedelta(minutes=5), None)]
        self.assertEqual(d.big_movers(recent, {"US.A": pos(2, 100, 110)}, NOW, 60, 3.0, {}, 30), [])

    def test_dedup_same_direction_within_window(self):
        recent = [self._buy(NOW - timedelta(minutes=5), 100.0)]
        markers = {"US.A|BIG_MOVE|down": (NOW - timedelta(minutes=10)).isoformat(timespec="seconds")}
        self.assertEqual(d.big_movers(recent, {"US.A": pos(2, 100, 95)}, NOW, 60, 3.0, markers, 30), [])

    def test_dedup_expired_allows_again(self):
        recent = [self._buy(NOW - timedelta(minutes=5), 100.0)]
        markers = {"US.A|BIG_MOVE|down": (NOW - timedelta(minutes=31)).isoformat(timespec="seconds")}
        out = d.big_movers(recent, {"US.A": pos(2, 100, 95)}, NOW, 60, 3.0, markers, 30)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["side"], "down")

    def test_ignores_non_buy_events(self):
        recent = [{"type": "SELL", "ts": NOW.isoformat(timespec="seconds"), "code": "US.A", "price": 100.0}]
        self.assertEqual(d.big_movers(recent, {"US.A": pos(2, 100, 120)}, NOW, 60, 3.0, {}, 30), [])

    def test_prune_recent(self):
        recent = [self._buy(NOW - timedelta(minutes=90)), self._buy(NOW - timedelta(minutes=10))]
        self.assertEqual(len(d.prune_recent(recent, NOW, 60)), 1)


class CalendarTests(unittest.TestCase):
    def test_weekend_and_holiday(self):
        fri = datetime(2026, 12, 4, 10, 0, tzinfo=CST)   # 周五
        sat = datetime(2026, 12, 5, 10, 0, tzinfo=CST)
        self.assertTrue(d.is_trading_day(fri, []))
        self.assertFalse(d.is_trading_day(sat, []))
        self.assertFalse(d.is_trading_day(fri, ["2026-12-04"]))

    def test_baseline_stale(self):
        self.assertTrue(d.baseline_stale({}, NOW, 60))
        self.assertTrue(d.baseline_stale({"updated_at": (NOW - timedelta(minutes=61)).isoformat(timespec="seconds")}, NOW, 60))
        self.assertFalse(d.baseline_stale({"updated_at": (NOW - timedelta(minutes=5)).isoformat(timespec="seconds")}, NOW, 60))


class RenderTests(unittest.TestCase):
    def _ev(self, t, **kw):
        base = {"id": f"x-{t}", "ts": NOW.isoformat(timespec="seconds"), "type": t, "code": "US.NVDA",
                "name": "NVIDIA", "qty_prev": 2, "qty_now": 4, "delta": 2, "cost": 165.05, "price": 160.0,
                "pl_val": -170.15, "currency": "USD", "buy_ts": NOW.isoformat(timespec="seconds"),
                "buy_price": 165.05, "move_pct": -3.05}
        base.update(kw)
        return base

    def test_every_type_renders_with_physical_action(self):
        for t in d.POPUP_TYPES:
            spec = d.render_popup(self._ev(t))
            self.assertTrue(spec["title"], t)
            self.assertIn("\n", spec["body"], t)
            self.assertGreaterEqual(len(spec["buttons"]), 1, t)
            if t != "OPENDDOWN":
                self.assertEqual(spec["buttons"][-1], "关软件", t)   # 每个弹窗末尾 = 物理动作
        self.assertIn("R3", d.render_popup(self._ev("AVERAGE_DOWN"))["title"])
        self.assertIn("R3", d.render_popup(self._ev("BIG_MOVE"))["body"])

    def test_push_title_self_contained_and_short(self):
        for t in d.POPUP_TYPES:
            title, body = d.render_push(self._ev(t))
            self.assertLessEqual(len(title), 40, f"{t}: {title}")
            self.assertIn("OpenD" if t == "OPENDDOWN" else "NVDA", title, t)   # 标题自包含
            self.assertTrue(body)


if __name__ == "__main__":
    unittest.main()
