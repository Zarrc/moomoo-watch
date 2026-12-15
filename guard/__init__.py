"""guard —— 买入行为绊线（零 token）。watch.py 主循环 · detect.py 纯函数 · popup.py 置顶弹窗。

与 intraday/（行情异动 → 手机）平行：这里盯**户口变化**（qty 增减）→ PC 弹窗 + 可选 Telegram。
只读：只用 position_list_query / get_market_snapshot，没有任何下单调用。
"""
