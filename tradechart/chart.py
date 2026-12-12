"""トレードのチャート画像を作る（ブリーフィングの定期タスクが使う）。

使い方:
  python3 chart.py input.json out.png

input.json:
  {"symbol": "OANDA:XAUUSD", "interval": "5m",
   "bars": {"t": [...], "o": [...], "h": [...], "l": [...], "c": [...]},   # TradingView get_ohlcv の columns 形式
   "side": "ロング" | "ショート",
   "entry_t": 1797000000, "entry": 3720.5, "exit_t": 1797003600, "exit": 3705.0,
   "sl": 3735.0, "tp": 3690.0,              # 無ければ省略可
   "ema": 50,                                # 描くEMAの期間（省略可）
   "title": "2026-12-14 XAUUSD short"}  # 文字化けを避けるため英数字
価格・時刻は入力の値だけを使い、何も推測しない。
"""
import json
import sys
from datetime import datetime, timezone

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

UP, DOWN = "#2e9e6a", "#d1495b"


def ema(values, n):
    out, k, e = [], 2 / (n + 1), None
    for v in values:
        e = v if e is None else v * k + e * (1 - k)
        out.append(e)
    return out


def main(src, dst):
    d = json.load(open(src, encoding="utf-8"))
    b = d["bars"]
    t, o, h, l, c = b["t"], b["o"], b["h"], b["l"], b["c"]
    n = len(t)
    fig, ax = plt.subplots(figsize=(12, 6), dpi=110)
    for i in range(n):
        col = UP if c[i] >= o[i] else DOWN
        ax.vlines(i, l[i], h[i], color=col, linewidth=0.8)
        ax.add_patch(plt.Rectangle((i - 0.35, min(o[i], c[i])), 0.7,
                                   max(abs(c[i] - o[i]), 1e-9), color=col))
    if d.get("ema"):
        ax.plot(range(n), ema(c, int(d["ema"])), color="#e0a100", linewidth=1.2,
                label=f"EMA{d['ema']}")

    def idx(ts):
        return min(range(n), key=lambda i: abs(t[i] - ts))

    lines = [("entry", "Entry", "#1f77b4"), ("sl", "SL", DOWN),
             ("tp", "TP", UP), ("exit", "Exit", "#555555")]
    for key, label, col in lines:
        if d.get(key) is not None:
            ax.axhline(d[key], color=col, linestyle="--", linewidth=1)
            ax.text(n - 0.5, d[key], f" {label} {d[key]:.2f}", color=col,
                    va="bottom", fontsize=9,
                    bbox=dict(facecolor="white", edgecolor="none", pad=1))
    if d.get("entry_t") and d.get("entry") is not None:
        mk = "^" if d.get("side") in ("ロング", "long", "buy") else "v"
        ax.scatter([idx(d["entry_t"])], [d["entry"]], marker=mk, s=120,
                   color="#1f77b4", zorder=5)
    if d.get("exit_t") and d.get("exit") is not None:
        ax.scatter([idx(d["exit_t"])], [d["exit"]], marker="x", s=120,
                   color="#333333", zorder=5)

    step = max(1, n // 8)
    ax.set_xticks(range(0, n, step))
    ax.set_xticklabels([datetime.fromtimestamp(t[i], timezone.utc).strftime("%m/%d %H:%M")
                        for i in range(0, n, step)], fontsize=8)
    ax.set_xlim(-1, n + 6)
    ax.grid(alpha=0.2)
    ax.set_title(d.get("title", d.get("symbol", "")) +
                 f" ({d.get('interval', '')}, UTC)", fontsize=11)
    if d.get("ema"):
        ax.legend(loc="upper left", fontsize=8)
    fig.tight_layout()
    fig.savefig(dst)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
