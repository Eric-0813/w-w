# Stock Research Audit

**Trace a US healthcare stock decision back to its SEC filings, cash-flow assumptions, and valuation.**

[中文](#中文) · [Model documentation](stock-research-model/README.md)

## Try the offline demo

Clone or download this repository, then run the following from its root. It takes Python 3.9+ on macOS or Linux and uses only the standard library. The demo runs without an account or network access.

```bash
python3 demo.py
```

Both cases use the **December 8, 2026 US close**. The demo reruns the same research rules as the main model and prints a link to each issuer's filing.

| Case | Historical model result | What drives it |
| --- | --- | --- |
| **MD** at $29.83 | Passes the stated scenario by $0.19 | An additional 2% labor-cost shock, with 100% cash-flow pass-through, gives a $30.02 review level under the model's yield and safety-margin assumptions. |
| **THC** at $275.69 | Insufficient evidence | A comparable full-year owner-cash baseline after the CommonSpirit contract transition was unavailable. |

The model ranks healthcare companies using five equal-weighted factors and tests valuation against an industry-specific cash-flow scenario. Its replay tool applies the same decision rules with configurable fees, spreads, and position limits. The demo shows how the model handled two dated research cases. [Model documentation](stock-research-model/README.md)

For current research, run `python3 stock-research-model/analyze.py CAH` with an authenticated Codex CLI. [Online setup and source verification](stock-research-model/README.md#运行)

## 中文

这是一个**可复核的美股医疗研究工具**。它把估值和现金流调整追溯到 SEC 原始披露，也会指出哪些证据缺失、哪些压力假设可能改变结论。

下载或克隆仓库后，用 macOS 或 Linux 上的 Python 3.9+，在仓库根目录执行 `python3 demo.py`。演示无需登录或联网，使用美国 **2026 年 12 月 8 日**的历史收盘快照。MD 在人工成本额外增加 2% 的情景下勉强通过，THC 因缺少可比的全年股东现金流基准暂缓判断。

[本地使用、数据核验与回放说明](stock-research-model/README.md)
