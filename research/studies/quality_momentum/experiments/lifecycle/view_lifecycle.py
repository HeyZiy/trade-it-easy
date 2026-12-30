"""从已核验的全池、V0 和逐日明细生成离线逐股路径图。"""
import json
from pathlib import Path

import numpy as np
import pandas as pd

OUT = Path(__file__).resolve().parents[2] / 'results' / 'lifecycle'


def build():
    dates = pd.read_csv(OUT / 'coverage.csv').date.tolist()
    index = {date: i for i, date in enumerate(dates)}
    paths = pd.read_csv(OUT / 'paths.csv')
    groups = paths.groupby('episode', sort=False).indices
    opens, closes = paths.open_ratio.values, paths.close_ratio.values
    periods = paths.report_period.fillna('').values
    series = []
    for sample, name in [('V0','v0_picks'), ('全池','episodes')]:
        for x in pd.read_csv(OUT / (name+'.csv')).itertuples():
            ids = groups[x.episode][int(x.age):]
            assert paths.date.iat[ids[0]] == x.date and paths.date.iat[ids[-1]] == x.end_date
            returns = closes[ids].copy()
            if x.status != 'open':
                returns[-1] = opens[ids[-1]]
            line = np.cumprod(returns) / opens[ids[0]] - 1
            final = x.mark_return if x.status == 'open' else x.reference_return
            assert np.isclose(line[-1], final, atol=1e-6, equal_nan=True)
            events = []
            last = x.report_period
            for k, value in enumerate(periods[ids]):
                if value and value != last:
                    events.append([k, value])
                    last = value
            label = {'open':'期末在池','removed':'移出范围'}.get(x.status, x.exit_reason)
            series.append(dict(sample=sample, code=x.code[:6], start=index[x.date], end=x.end_date,
                               reason=label, ret=final, left=sample=='全池' and x.left_censored,
                               days=x.days, peak=x.mfe, low=x.mae, growth=x.growth, roe=x.roe,
                               pe=x.pe_used, pb=x.pb_ratio, rank=x.score_rank, period=x.report_period,
                               events=events, line=(line*100).round(3).tolist()))
    data = pd.DataFrame(series).to_json(orient='records', force_ascii=False, double_precision=8)
    html = (Path(__file__).with_name('lifecycle_view.html').read_text(encoding='utf8')
            .replace('/*DATES*/', json.dumps(dates)).replace('/*SERIES*/', data.replace('</', '<\\/')))
    (OUT / 'explore.html').write_text(html, encoding='utf8')


if __name__ == '__main__':
    build()
