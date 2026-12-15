"""guard/popup —— 置顶弹窗（tkinter，stdlib 零依赖）。子进程运行，点击结果写 JSON 文件。

由 watch.py 以 Popen 调起（不阻塞轮询）；本脚本与 OpenD / 配置零关系，只认命令行参数。

用法：
  python guard/popup.py --result <path> --timeout 120 --severity high \
         --title "…" --body "…" --btn "A" --btn "B" --btn "C"
  python guard/popup.py --selftest                 # 20 秒自检弹窗，结果打到 stdout

结果文件（JSON）：{"response": "<按钮文字>|timeout|closed|no_display", "ts": "...", "error": null}
退出码：0 = 已写结果（点击 / 超时 / 关闭 / 无显示均算「已处理」）；2 = 参数错误。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")   # type: ignore[union-attr]
    except (AttributeError, OSError):
        pass

COLORS = {"high": ("#B00020", "#FFFFFF"), "mid": ("#E65100", "#FFFFFF"), "info": ("#37474F", "#FFFFFF")}
FONT = ("Microsoft YaHei UI", 10)
FONT_TITLE = ("Microsoft YaHei UI", 13, "bold")


def write_result(path: Path | None, response: str, error: str | None = None) -> None:
    payload = {"response": response, "ts": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
               "error": error}
    line = json.dumps(payload, ensure_ascii=False)
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(line, encoding="utf-8")
    print(line)


def beep(kind: str | None) -> None:
    try:
        import winsound
        winsound.MessageBeep({"exclamation": winsound.MB_ICONEXCLAMATION,
                              "hand": winsound.MB_ICONHAND}.get(kind or "", winsound.MB_ICONASTERISK))
    except (ImportError, RuntimeError, OSError):
        pass


def run(result: Path | None, timeout: int, severity: str, title: str, body: str,
        buttons: list[str]) -> None:
    import tkinter as tk
    from tkinter import ttk

    bg, fg = COLORS.get(severity, COLORS["mid"])
    root = tk.Tk()
    root.title("fomo-guard")
    root.geometry("560x440")
    root.resizable(False, False)
    root.configure(bg="#FAFAFA")
    root.attributes("-topmost", True)

    state = {"done": False}

    def finish(resp: str) -> None:
        if state["done"]:
            return
        state["done"] = True
        write_result(result, resp)
        try:
            root.destroy()
        except tk.TclError:
            pass

    def on_timeout() -> None:
        finish("timeout")

    def schedule_beep(remaining: int) -> None:
        """开场响一次；之后每 45 秒再响一次直到有人点（没人理的弹窗等于没弹）。"""
        if state["done"]:
            return
        beep(None)
        nxt = max(1, min(45, remaining))
        root.after(nxt * 1000, lambda: schedule_beep(max(0, remaining - nxt)))

    # ---- 布局 ----
    head = tk.Frame(root, bg=bg)
    head.pack(fill="x")
    tk.Label(head, text=title, bg=bg, fg=fg, font=FONT_TITLE, anchor="w", padx=16, pady=12).pack(fill="x")

    txt = tk.Text(root, wrap="word", font=FONT, height=11, relief="flat", bg="#FAFAFA",
                  padx=16, pady=10, borderwidth=0, highlightthickness=0)
    txt.insert("1.0", body)
    txt.config(state="disabled")
    txt.pack(fill="both", expand=True)

    foot = tk.Frame(root, bg="#FAFAFA")
    foot.pack(fill="x", padx=16, pady=(4, 12))
    countdown = tk.Label(foot, text="", font=("Microsoft YaHei UI", 8), fg="#888", bg="#FAFAFA")
    countdown.pack(anchor="w")

    bar = tk.Frame(root, bg="#FAFAFA")
    bar.pack(fill="x", padx=16, pady=(0, 16))
    for i, b in enumerate(buttons):
        style = "Accent.TButton" if i == 0 else "TButton"
        ttk.Button(bar, text=b, style=style, width=max(12, len(b) + 4),
                   command=lambda lbl=b: finish(lbl)).pack(side="left" if i == 0 else "right", padx=(0, 8) if i == 0 else (8, 0))
    try:
        ttk.Style().configure("Accent.TButton", font=("Microsoft YaHei UI", 10, "bold"))
    except tk.TclError:
        pass

    # ---- 计时 ----
    left = {"n": int(timeout)}

    def tick() -> None:
        if state["done"]:
            return
        countdown.config(text=f"{left['n']} 秒后自动关闭（记 timeout）")
        if left["n"] <= 0:
            on_timeout()
            return
        left["n"] -= 1
        root.after(1000, tick)

    root.protocol("WM_DELETE_WINDOW", lambda: finish("closed"))
    root.after(150, lambda: (root.lift(), root.focus_force()))
    root.after(int(timeout) * 1000, on_timeout)
    root.after(200, tick)
    root.after(100, lambda: schedule_beep(int(timeout)))
    root.mainloop()


def main() -> int:
    p = argparse.ArgumentParser(description="fomo-guard 置顶弹窗（子进程）")
    p.add_argument("--result", default=None, help="点击结果写这个 JSON 文件")
    p.add_argument("--timeout", type=int, default=120)
    p.add_argument("--severity", choices=list(COLORS), default="mid")
    p.add_argument("--title", default="fomo-guard")
    p.add_argument("--body", default="")
    p.add_argument("--btn", action="append", default=[])
    p.add_argument("--selftest", action="store_true", help="自检：弹一个假的「刚买入」20 秒")
    args = p.parse_args()

    if args.selftest:
        args.title = "🚨 刚买入 NVDA（自检）"
        args.body = ("US.NVDA NVIDIA\n新仓 2 股 · 成本 165.05 · 23:04\n\n"
                     "卡呢？（标的 / 方向 / 入场 / 止损 / 仓位 / 目标 / 失效条件）\n止损挂了吗？\n\n"
                     "没有卡 = 只能看盘不动手。\n\n这是 guard/popup.py --selftest 的假事件，20 秒后自动关闭。")
        args.btn = ["有卡，止损已挂", "没卡 → 现在挂 OCO", "关软件"]
        args.severity, args.timeout = "mid", 20

    result = Path(args.result) if args.result else None
    buttons = args.btn or ["知道了"]
    try:
        run(result, max(5, args.timeout), args.severity, args.title, args.body, buttons)
    except Exception as exc:                                        # noqa: BLE001 —— 无显示 / Tcl 缺失 → 写结果不崩
        write_result(result, "no_display", f"{type(exc).__name__}: {exc}")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
