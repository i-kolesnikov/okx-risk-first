# okx-risk-first

[English](README.md) | [Русский](README.ru.md) | **中文**

面向 [OKX Agent Trade Kit](https://github.com/okx/agent-trade-kit) 的 Risk-First Execution 技能。
它把交易想法变成带有硬性风控规则的订单：**先定风险，再定入场**。
你只需说明愿意亏多少，技能会据此计算仓位，检查强平价和账户限额，展示预览，并且只有在你明确同意后才发送附带止损的订单。

适用于日内和波段交易，不适用于剥头皮。`1R` = 入场价到止损价的距离 = 承担的风险金额。

> **非官方项目。** 与 OKX 无关联，未获 OKX 认可或赞助。“OKX”是其所有者的商标，此处仅用于说明本工具适用的交易所。

> 默认使用模拟盘；实盘交易需要显式开启，见[实盘模式](#实盘模式)。本项目不构成投资建议，见[免责声明](#免责声明)。

![基于模拟盘录制数据的仓位计算输出](assets/demo-preview.png)

## 功能

| 脚本 | 用途 |
|---|---|
| `scripts/size.py` | 按风险计算仓位，输出各种格式的目标位、盈亏比和手续费 |
| `scripts/targets.py` | 在不同格式之间换算止盈或止损 |
| `scripts/liq_check.py` | 按 OKX 仓位档位计算强平价并与止损比较 |
| `scripts/guard.py` | 开新仓前检查账户限额 |
| `scripts/execute.py` | 先预览，加 `--confirm` 后发送入场单、止损和止盈 |
| `scripts/close.py` | 加 `--confirm` 后按市价平仓，订单带有 Builder Code |
| `scripts/daily_check.py` | 每日风险报告 |
| `scripts/hedge_quote.py` | 为现货持仓报价：买入看跌期权、领口策略、做空永续 |
| `scripts/okx_client.py` | 对 `okx` CLI 的唯一封装 |

所有脚本都接收命令行参数并输出 JSON。退出码：`0` 成功，`2` 被拦截，`1` 错误。
智能体不自行计算，所有数字都来自脚本。

## 环境要求

- Python 3.10+（仅标准库；测试需要 `pytest`）
- `okx` CLI 1.5.3+：`npm install -g @okx_ai/okx-trade-cli`
- 处于合约模式的 OKX 模拟盘账户，并已通过 `okx config init` 配置密钥
- 你的 AI Builder Code，获取地址：<https://www.okx.com/agent-tradekit/builder>
- API 密钥只开启**读取**和**交易**权限。供智能体使用的密钥切勿开启**提币**权限，并尽量绑定你的 IP 地址。
- 你符合[使用条件](#使用条件)。

## 安装

```bash
git clone https://github.com/i-kolesnikov/okx-risk-first.git
cd okx-risk-first
cp config.example.toml config.toml      # 已在 .gitignore 中
okx --demo account balance --json       # 确认 CLI 已登录
```

把 Builder Code 写入 `config.toml`（`builder_code = "..."`），或设置环境变量
`OKX_AI_BUILDER_CODE`。它会以 `--aiBuilderCode` 随每一笔订单发送；未设置时执行脚本拒绝下单。
作为智能体技能使用时，把整个目录放到智能体的技能目录下（Claude Code 为
`~/.claude/skills/okx-risk-first`）。

API 密钥不会进入本仓库，也不会写入 `config.toml`。密钥只保存在 `okx` CLI 中，本技能不读取该文件。

## 快速开始

```bash
# 用默认预设预览波段多单（止损 = 4H 的 1.5 x ATR(14)）。不会发送任何订单。
python3 scripts/execute.py --inst SOL-USDT-SWAP --side long

# 你同意预览后，发送同一笔订单
python3 scripts/execute.py --inst SOL-USDT-SWAP --side long --confirm

# 自定义止损、目标位和风险
python3 scripts/execute.py --inst SOL-USDT-SWAP --side long \
  --stop=-2% --tp "50%@+5%, 50%@2R" --risk 1%

# 只计算仓位
python3 scripts/size.py --inst BTC-USDT-SWAP --side short --stop=-1.5% --tp 50%roe --leverage 10

# 反向模式：想赚 $200 需要多大仓位和风险？
python3 scripts/size.py --inst SOL-USDT-SWAP --side long --stop=-2% --tp +5% --target-profit '$200'

# 现在可以开新仓吗？
python3 scripts/guard.py --inst SOL-USDT-SWAP --side long --risk-pct 1 --leverage 3

# 每日风险报告
python3 scripts/daily_check.py

# 为现货 50 SOL 报对冲方案，可接受回撤 20%，期限 30 天
python3 scripts/hedge_quote.py --asset SOL --qty 50 --max-drawdown 20% --horizon 30
```

以负号开头的值要写成 `--stop=-2%`。

对智能体可以这样说：“做多 SOL，风险 1%，止损放在 58.6 下方，2R 平一半”、“止损 1.5% 的话我能做空多少
BTC？”、“我今天还能交易吗？”、“帮我对冲 50 个 SOL”。

## 预设

| 预设 | 风险 | 止盈 | 止损移到保本 | 盈亏比提醒 |
|---|---|---|---|---|
| `intraday` | 0.75% | 30% 在 2R，70% 在 4R | TP1 之后 | 低于 2 |
| `swing`（默认） | 1% | 25% 在 2R，25% 在 4R，50% 移动止损 2.5 x ATR(14, 1D) | 2R 之后 | 低于 3 |
| `runner` | 0.5% | 20% 在 3R，80% 移动止损 3 x ATR(14, 1D) | TP1 之后 | 低于 3 |

用 `--preset` 选择预设；任何值都可以用 `--risk`、`--tp`、`--be-after`、`--stop` 覆盖。
默认值在 `config.toml` 中修改。

## 止损与目标位

- 止损：价格（`59.0`，结构位可加 `--stop-buffer-atr 0.15`）、价格变动（`-2%`）、ROE（`-20%roe`）
  或 ATR（`atr1.5`）。不给 `--stop` 时，脚本使用入场周期的 1.5 x ATR(14)。
- 止盈：价格 `62.5`、价格变动 `+5%`、占权益比例 `+3%dep`、ROE `50%roe`、R 倍数 `2R`、金额 `+$100`、
  移动止损 `trail2.5atr` 或 `trail3%`。
- 多个目标位：`"25%@2R, 25%@4R, 50%@trail2.5atr"`。

## 脚本强制执行的规则

| 规则 | 默认值 | 结果 |
|---|---|---|
| 止损 | 始终要求 | 没有止损就不下单；止损附在入场单上 |
| 单笔风险 | 按预设，硬上限 3% | 拦截 |
| 到最后一个止盈的盈亏比 | 不低于 1.5 | 拦截（`--force-rr` 可解除） |
| 单日亏损 | 权益的 3%，按 UTC 日 | 拦截到次日 |
| 连续亏损笔数 | 5 | 暂停 4 小时 |
| 持仓数量 | 不设上限 | 超过 5 个时提醒 |
| 未平仓总风险 | 5% | 拦截 |
| 杠杆 | 高于 10x / 高于 20x | 提醒 / 拦截 |
| 给亏损仓位加仓 | 关闭 | 拦截 |
| 强平价与止损 | 距离小于 1.5 倍止损距离 | 拦截 |
| 确认 | 每一笔订单 | 没有 `--confirm` 不会发送 |
| 实盘账户 | 关闭 | 需要 `[live] enabled = true` 和 `--live`；单笔风险上限 1% |

公式与细节：[references/sizing.md](references/sizing.md)、
[references/guard-rules.md](references/guard-rules.md)、
[references/hedge-playbook.md](references/hedge-playbook.md)。给智能体的说明：[SKILL.md](SKILL.md)。

## 实盘模式

默认关闭。只有**同时**满足两个条件，命令才会发往实盘：`config.toml` 中设置了
`[live] enabled = true`，并且命令带有 `--live`。只有 `--live` 而没有该设置会报错；只有设置而没有
`--live` 仍然走模拟盘。

```toml
[live]
enabled = true                    # 由你自己开启
profile = ""                      # 存放实盘密钥的 okx CLI profile；留空 = 默认
max_risk_per_trade_pct = 1.0
```

```bash
python3 scripts/daily_check.py --live
python3 scripts/execute.py --inst SOL-USDT-SWAP --side long --live            # 预览
python3 scripts/execute.py --inst SOL-USDT-SWAP --side long --live --confirm  # 发送
```

- 每个 JSON 输出都会标明账户（`"environment": "demo"` 或 `"live"`）；实盘预览以
  `LIVE ACCOUNT. REAL MONEY.` 横幅开头。
- 每一笔订单仍需单独确认（`--confirm`），所有 Guard 限额照常生效。
- 实盘单笔风险受 `live.max_risk_per_trade_pct` 限制（默认 1%）。
- 实盘模式目前只通过模拟交易所的测试验证，作者**没有**在真实实盘账户上运行过。请先在模拟盘跑通你的配置，并从小仓位开始。

## 已在 OKX 模拟盘验证

2026-12-20，三笔交易走完了完整流程：预览、确认、入场、附带止损、止盈、与交易所核对。
每笔订单的 `tag` 字段都带有 Builder Code，客户端订单号以 `rf` 开头。

| # | 交易 | 成交价 | 止损 | 出场 |
|---|---|---|---|---|
| 1 | 做多 39.7 张 SOL-USDT-SWAP，风险 1%，3x | 59.80 | 58.60（标记价） | 19.85 张 @ 62.79，19.85 张 @ 62.20 |
| 2 | 做空 6.69 张 BTC-USDT-SWAP，风险 1%，10x | 46794.11 | 47497.43 | 6.69 张 @ 44455.73（50% ROE） |
| 3 | 做多 7.21 张 ETH-USDT-SWAP，`swing`，3x | 1544.25 | 1476.45 | 1.8 张 @ 1680.3（2R），1.8 张 @ 1816.2（4R），3.61 张移动止损，回调幅度 268.82 |

## 测试

```bash
python3 -m pip install pytest
python3 -m pytest -q
```

测试不访问网络，只回放从模拟盘录制并脱敏的响应（`tests/fixtures/`）。

## 局限

- 实盘模式未在真实账户上验证，只在模拟交易所的测试中验证过。
- 止损移到保本不是自动的。脚本会给出触发价和命令，经你同意后再修改止损。
- `hedge_quote.py` 只报价，不下期权订单，也未计入期权手续费。模拟盘的期权盘口经常为空，
  此时按标记价报价并给出提醒。
- 全仓模式下的强平价估算假设只有一个持仓。
- 附在入场单上的止损没有独立的客户端订单号（CLI 的限制）；入场单、止盈单和移动止损单都有。

## 使用条件

你使用的是自己的 OKX 账户和自己的 API 密钥；本项目不为任何人保管账户、资金或密钥。仅在以下条件全部满足时使用：

- 你已年满 18 周岁；
- 你拥有已完成身份认证的 OKX 账户，并已接受 OKX 服务条款；
- 你不是美国或 OKX 列为受限地区的居民，且 OKX 的服务在你所在地合法；
- 你不在任何制裁名单上。

衍生品并非在所有国家和地区都可交易，请自行确认。

## 免责声明

这是独立的开源项目，不是 OKX 的产品。它是风险管理工具，不构成投资建议。它不预测行情，也不保证盈利。止损可能滑点，交易所可能出故障。
每一笔交易由你自己决定并自行承担责任。

## 许可证

[MIT](LICENSE)
