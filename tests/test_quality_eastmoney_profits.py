from datetime import date
import re

import pytest
import requests

from src.quality_pool import eastmoney_profits as em


ASOF = date(2026, 11, 2)
Q2, Q3 = '2026-06-30', '2026-09-30'
AMOUNTS = 'RPT_F10_QTR_MAINFINADATA'
RATES = 'RPT_F10_FINANCE_MAINFINADATA'
_REAL_FETCH = em.fetch


@pytest.fixture(autouse=True)
def _use_real_fetch(monkeypatch):
    """本模块测的就是东财取数本身，不使用 conftest 的全局空桩。"""
    monkeypatch.setattr(em, 'fetch', _REAL_FETCH)


class Response:
    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


def _amount(code, period, amount):
    return {'SECUCODE': code, 'REPORT_DATE': period + ' 00:00:00', 'DEDU_PARENT_PROFIT': amount}


def _yoy(code, period, yoy, *, published='2026-10-29', updated='2026-10-29'):
    return {'SECUCODE': code, 'REPORT_DATE': period + ' 00:00:00', 'DJD_DEDUCTDPNP_YOY': yoy,
            'NOTICE_DATE': published, 'UPDATE_DATE': updated}


def _install(monkeypatch, reports, *, fail=None):
    seen = []

    def get(session, url, *, params, timeout):
        assert url.startswith('https://datacenter.eastmoney.com/')
        assert 0 < timeout[0] <= 3 and 0 < timeout[1] <= 6
        kind, page = params['reportName'], int(params['pageNumber'])
        assert kind in reports
        codes = set(re.findall(r'"([^"]+)"', params['filter']))
        periods = set(re.findall(r"'([^']+)'", params['filter']))
        seen.append((kind, page, codes))
        if fail and fail(len(seen), kind, page):
            raise requests.Timeout('test timeout')
        rows = [r for r in reports[kind]
                if r['SECUCODE'] in codes and r['REPORT_DATE'][:10] in periods]
        size = int(params['pageSize'])
        return Response({'code': 0, 'result': {
            'count': len(rows), 'pages': (len(rows) + size - 1) // size,
            'data': rows[(page - 1) * size:page * size],
        }})

    monkeypatch.setattr(requests.Session, 'get', get)
    return seen


def test_fetch_pairs_exact_code_and_period_and_picks_latest_visible(monkeypatch):
    reports = {
        AMOUNTS: [
            _amount('600001.SH', Q3, 76.22), _amount('600001.SH', Q2, 42.),
            _amount('000001.SZ', Q3, 110.), _amount('000001.SZ', Q2, 100.),
            _amount('600002.SH', Q3, 50.),
            _amount('600003.SH', Q3, 45.),
            _amount('600004.SH', Q3, 31.), _amount('600004.SH', Q3, 32.),
            _amount('600006.SH', Q3, 9.),
        ],
        RATES: [
            _yoy('600001.SH', Q3, -20.69),
            _yoy('600001.SH', Q2, 10., published='2026-08-20', updated='2026-08-20'),
            _yoy('000001.SZ', Q3, 34., published='2026-11-03', updated='2026-11-03'),
            _yoy('000001.SZ', Q2, 20., published='2026-08-20', updated='2026-08-20'),
            _yoy('600002.SH', Q3, 30., updated='2026-11-03'),
            _yoy('600003.SH', Q3, 5.), _yoy('600003.SH', Q3, 6.),
            _yoy('600004.SH', Q3, 11.),
            _yoy('600005.SH', Q3, 7.),
            _yoy('600006.SH', Q3, 99.),
        ],
    }
    seen = _install(monkeypatch, reports)

    result = em.fetch(['600001', '000001', '600002', '600003', '600004', '600005'], ASOF)

    assert result['600001'].period == date(2026, 9, 30)
    assert result['600001'].metrics == pytest.approx((76.22, -20.69))
    # Q3 同比尚未在截止日前披露时，仍取该股可见的 Q2 配对。
    assert result['000001'].period == date(2026, 6, 30)
    assert result['000001'].metrics == pytest.approx((100., 20.))
    # 更新日晚于截止日、同比冲突、金额冲突、缺金额都无法配齐，但保留已知报告期。
    assert result['600002'].metrics is None
    assert result['600003'].metrics is None
    assert result['600004'].metrics is None
    assert result['600005'].period == date(2026, 9, 30) and result['600005'].metrics is None
    assert '600006' not in result
    requested = set().union(*(codes for _, _, codes in seen))
    assert requested == {'600001.SH', '000001.SZ', '600002.SH', '600003.SH', '600004.SH', '600005.SH'}
    assert all(page == 1 for _, page, _ in seen)


def test_fetch_returns_nothing_when_publication_is_after_asof(monkeypatch):
    reports = {
        AMOUNTS: [_amount('600001.SH', Q3, 76.22)],
        RATES: [_yoy('600001.SH', Q3, -20.69)],
    }
    _install(monkeypatch, reports)

    assert em.fetch(['600001'], date(2026, 10, 28)) == {}


def test_fetch_chunks_requests_and_stops_after_failure_without_retry(monkeypatch):
    monkeypatch.setattr(em, 'BATCH_SIZE', 2)
    codes = ['600001', '600002', '600003', '600004', '600005']
    reports = {
        AMOUNTS: [_amount(f'{c}.SH', Q3, 10.) for c in codes],
        RATES: [_yoy(f'{c}.SH', Q3, 20.) for c in codes],
    }
    seen = _install(monkeypatch, reports, fail=lambda n, kind, page: n == 3)

    result = em.fetch(codes, ASOF)

    # 第一批已完成配对；第二次批次的首个请求超时后停止，不再请求后续批次。
    assert set(result) == {'600001', '600002'}
    assert result['600001'].metrics == pytest.approx((10., 20.))
    assert len(seen) == 3
    assert [len(codes_in_call) for _, _, codes_in_call in seen] == [2, 2, 2]


def test_fetch_rejects_incomplete_payload_without_retry(monkeypatch):
    seen = []

    def get(session, url, *, params, timeout):
        seen.append(params['pageNumber'])
        return Response({'code': 0, 'result': {'count': 2, 'pages': 1, 'data': [_amount('600001.SH', Q3, 10.)]}})

    monkeypatch.setattr(requests.Session, 'get', get)

    assert em.fetch(['600001'], ASOF) == {}
    assert seen == [1]


@pytest.mark.parametrize('payload', [
    {'code': 0, 'result': {'count': 0, 'pages': 0, 'data': []}},
    {'code': 9201, 'result': None},
])
def test_fetch_treats_empty_response_as_no_data(monkeypatch, payload):
    monkeypatch.setattr(requests.Session, 'get', lambda *a, **k: Response(payload))

    assert em.fetch(['600001'], ASOF) == {}


def test_fetch_respects_total_timeout_before_first_request(monkeypatch):
    def get(*args, **kwargs):
        pytest.fail('no request allowed once the total timeout is exhausted')

    monkeypatch.setattr(requests.Session, 'get', get)

    assert em.fetch(['600001'], ASOF, total_timeout=0) == {}


def test_request_timeout_is_capped_by_remaining_budget(monkeypatch):
    recorded = []

    def get(session, url, *, params, timeout):
        recorded.append(timeout)
        return Response({'code': 0, 'result': {'count': 0, 'pages': 0, 'data': []}})

    monkeypatch.setattr(requests.Session, 'get', get)

    em.fetch(['600001'], ASOF, total_timeout=0.8)

    assert recorded and all(max(timeout) <= 0.8 for timeout in recorded)
