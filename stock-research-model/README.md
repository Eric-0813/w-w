# 股票研究模型

输入股票代码，核对行情、财报、股本和同行数据，再复算自由现金流、估值和研究信号。程序输出研究结论，通过定时运行可提醒方向变化。

## 运行

在 macOS 或 Linux 上使用 Python 3.9 或更高版本。从 GitHub 仓库根目录进入模型目录。

```sh
cd stock-research-model
python3 analyze.py MD --as-of 2026-12-09 --input-json examples/md-2026-12-08.json --signal-only
```

离线示例只用 Python 标准库。它读取 MD 的历史数据，返回 JSON。旧快照缺少新规则需要的细分行业证据，因此会显示「证据不足」。复核旧口径时，可在这条命令上加 `--legacy-value-evidence`。它只对已有的离线输入生效。

在线分析需要已登录且可联网的 Codex CLI。

```sh
python3 analyze.py MD
python3 analyze.py MD --signal-only --monitor-state 定时信号状态.json --snapshot-dir 研究快照
```

如需自动读取 SEC Company Facts，在本地环境中设置 `STOCK_RESEARCH_SEC_CONTACT` 为操作者的有效联络邮箱。程序将 SEC 结果缓存到 `SEC缓存/`，也可用 `--sec-cache` 指定目录。离线时可用 `--sec-facts` 提供目标公司的原始文件。核验保留当时可得的申报日期和来源，已确认有冲突的数字暂停参与估值和评分。单独保存的研究快照可用于回放。 [SEC EDGAR 数据访问指引](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data)

美股行情另外核对挂牌、币种、常规收盘价、拆合股口径和过去一年总回报。可用 `--quote-cache` 指定已保存的 Yahoo 日线档案目录。若行情源无法取得，会显示缺口。 [Yahoo Finance](https://finance.yahoo.com/)

## 评分和价值复核

- 美股医疗主评分使用五因子等权。现金流质量、估值、成长、杠杆和动量各占 20%。可用 `--healthcare-annual-weights legacy` 切回旧权重。252 日新权重并行显示，仅在之后的回放里作对照。
- 报告、JSON 和提醒使用同一研究结论。JSON 的 `decision.action` 对应买入、持有、卖出、观望或证据不足，`decision.confidence` 说明结论依据。明确的基本面候选可以进入提醒。使用本地组合测算时，公开提醒仍按公开数据核算。
- 医疗价值复核检查护城河、正常化现金流及细分行业风险。药企评估专利集中和排他期，器械评估有机增长和现金转化，医院评估人工成本和维持性开支。情景用公开披露的风险敞口乘以明确的冲击比例和现金传导率，再评估价格安全边际。
- 伯克希尔 13F 和 Form 4 仅用作研究证据。13F 的期末申报余额变化不能确定实际成交日或成交价。压缩档案保留模型使用的公开持仓与交易字段。可通过 `import_berkshire_13f.py` 和 `import_berkshire_form4.py` 更新档案。 [SEC EDGAR](https://www.sec.gov/edgar/search/)

## 一年期回放

```sh
python3 replay_healthcare_policy.py replay-input.json --output replay-result.json
```

也可加 `--snapshot-dir 研究快照`，直接读取在线分析保存的快照。

输入 JSON 包含以下项目。报告视为在其时点可用，下一交易日常规收盘模拟成交。

| 字段 | 内容 |
|---|---|
| `sessions` | 按日期排序、无重复的美股已完成交易日 |
| `benchmark` | 美元计价行业基准的完整代码 |
| `prices` | 按完整证券代码索引。各项含 `source`、`currency` 和按交易日索引的 `closes`。使用含分红及拆合股的总回报价格，`spread_bps` 可选 |
| `snapshots` | 收集到的历史研究快照。各项含 `as_of`、`report`，可含 `observed_at` 及 SEC 核验数据 |
| `terminal_events` | 可选的退市或并购结算。各项含 `ticker`、`session`、`total_return_value` 和原始 `source` |

回放逐笔计入买卖价差、佣金和仓位约束，比较净收益和回撤。缺失价格、退市结算和不足 252 个交易日的窗口单独列出。旧训练档案中的前 20% 排名回测用于横向比较权重，完整研究信号的收益须使用有齐全证据的实际回放窗口。

重新训练需安装 DuckDB、NumPy 和 pandas，并自行准备历史行情、财报、证券身份、行业和交易日历。

```sh
python3 -m pip install duckdb numpy pandas
python3 train_healthcare_annual.py --help
python3 -m unittest discover
```
