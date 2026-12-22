# Trade It Easy

A personal portfolio management and quantitative execution system tracking multi-strategy allocations, cash and custody balances, fund subscriptions and redemptions, and daily net-asset-value records.

## Strategy versions

**账户版** uses the Portfolio Ledger and Portfolio Config to generate recommendations. The user confirms trades before recording them. See [账户版策略规则](docs/ALLOCATION.md).

**研究版** runs experiments, backtests and comparisons. Its results do not change the Portfolio Ledger. See [研究版入口](research/README.md).

These names describe how a strategy is used. Report local changes and server deployments separately.

## Language

**Portfolio Ledger**:
The authoritative record of a portfolio's initial state, cash and security events, daily valuation records, and active strategy states.
_Avoid_: Account, ETF account, book

**Custody Account**:
A real-world brokerage or fund platform where cash and shares are physically held and settled.
_Avoid_: Trading account, account, channel account

**Sleeve**:
A logical partition of cash and holdings inside a Portfolio Ledger, consisting of either a managed strategy (`core`, `rotation`, `quality`) or the `holding_area`.
_Avoid_: Owner, sub-account, bucket

**Holding Area**:
The unassigned Sleeve inside a Portfolio Ledger that holds unallocated cash or positions awaiting assignment to a strategy.
_Avoid_: Unassigned, pool

**Portfolio Config**:
The declared target weights, strategy budgets, fee schedules, asset classifications, and Custody Account definitions governing a Portfolio Ledger.
_Avoid_: Settings, targets-and-budgets

**DCA Plan**:
A recurring schedule that generates periodic fund subscription events for a Sleeve and tracks due or missed installments.
_Avoid_: Fund plan, auto-invest

**Redemption Order**:
A pending off-exchange fund redemption that reserves shares until net-asset-value confirmation and cash settlement complete.
_Avoid_: Pending redeem
