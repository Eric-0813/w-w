# 股票研究模型

输入股票代码，核对行情、财报、股本和同行数据，再复算现金流、估值和研究信号。美股医疗另有一年期评分、价值投资复核和伯克希尔公开披露对照。输出的买入、持有或减仓信号供研究使用，程序不接入券商下单。

## 运行

在 macOS 或 Linux 上使用 Python 3.9 或更高版本。从仓库根目录进入模型目录。

```sh
cd stock-research-model
python3 analyze.py MD --as-of 2026-12-09 --input-json examples/md-2026-12-08.json --signal-only
```

离线示例只用 Python 标准库。它读取 MD 的历史输入，输出 JSON 研究信号和评分明细。使用股票代码发起在线分析时，需要已登录且可联网的 Codex CLI。

```sh
python3 analyze.py MD
```

## 权重和证据

- 美股医疗一年期主评分使用五因子等权。现金流质量、估值、成长、杠杆和动量各占 20%。一年期训练目标使用未来 252 个交易日的收益。
- 旧权重保留，可加 `--healthcare-annual-weights legacy` 临时切换。用 252 日标签拟合的新权重继续并行观察。训练报告保留三组对照、交易成本假设和样本限制。
- 价值投资复核检查护城河、股东可得现金流和估值安全边际。伯克希尔 13F 和 Form 4 是有时间滞后的公开证据。13F 申报余额变化不能确定实际成交日或成交价，Form 4 档案覆盖所收录的公开申报。 [SEC EDGAR 原始披露](https://www.sec.gov/edgar/search/)

## 训练和复核

训练和回测脚本及结果随模型附上。重新训练需要安装 DuckDB、NumPy 和 pandas，并自行提供历史行情、财报、证券身份、行业和交易日历等数据。

```sh
python3 -m pip install duckdb numpy pandas
python3 train_healthcare_annual.py --help
python3 validate_berkshire_healthcare.py --help
```

压缩档案内包含实际供模型读取的伯克希尔 13F 持仓及 Form 4 交易资料。使用 `import_berkshire_13f.py` 和 `import_berkshire_form4.py` 可更新公开披露，重新生成的本地 JSON 优先读取。公开仓库包含训练结果，原始行情和完整训练样本需自行准备。
