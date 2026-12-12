# Trade It Easy

A personal portfolio management and quantitative execution system tracking multi-strategy allocations, cash and custody balances, fund subscriptions and redemptions, and daily net-asset-value records.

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
