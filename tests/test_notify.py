from datetime import date
from pathlib import Path
from types import SimpleNamespace

import httpx

from deals import notify as notify_mod
from deals.notify import (
    DealAlert,
    NotifyResult,
    TelegramNotifier,
    build_messages,
    send_alerts,
)
from deals.store import Store


def alert(dest: str = "Tokyo", price: str = "C$959", pct: float | None = None,
          depart: date = date(2026, 11, 25)) -> DealAlert:
    return DealAlert(
        dest_name=dest,
        route="YVR→NRT",
        depart=depart,
        ret=date(2026, 12, 5),
        days=10,
        price=price,
        pct_below=pct,
        link="https://example.com/book",
    )


class TestMessages:
    def test_single_deal(self):
        msgs = build_messages([alert()])
        assert len(msgs) == 1
        assert "1 new flight deal</b>" in msgs[0].text
        assert '<a href="https://example.com/book">' in msgs[0].text
        assert "Tokyo" in msgs[0].text and "C$959" in msgs[0].text

    def test_all_deals_included_no_dashboard_mention(self):
        msgs = build_messages([alert(dest=f"City{i:02d}") for i in range(12)], per_message=20)
        assert len(msgs) == 1
        assert msgs[0].text.count("example.com/book") == 12
        assert "dashboard" not in msgs[0].text.lower()
        assert "more" not in msgs[0].text.lower()

    def test_grouping_dedupes_destination_headers(self):
        msgs = build_messages([alert(), alert(price="C$999"), alert(dest="Lisbon")])
        assert msgs[0].text.count("<b>Tokyo</b>") == 1
        assert msgs[0].text.count("<b>Lisbon</b>") == 1

    def test_chunking_splits_and_numbers_messages(self):
        msgs = build_messages([alert(dest=f"City{i:02d}") for i in range(25)], per_message=10)
        assert len(msgs) == 3
        assert "(1/3)" in msgs[0].text and "(3/3)" in msgs[2].text
        assert sum(m.text.count("example.com/book") for m in msgs) == 25

    def test_pct_shown_only_when_set(self):
        with_pct = build_messages([alert(pct=27.4)])[0].text
        without = build_messages([alert()])[0].text
        assert "27%↓" in with_pct
        assert "↓" not in without

    def test_html_escaping(self):
        msgs = build_messages([alert(dest="A&W <Town>")])
        assert "A&amp;W &lt;Town&gt;" in msgs[0].text

    def test_each_message_knows_its_alerts(self):
        alerts = [alert(dest=f"City{i:02d}") for i in range(25)]
        msgs = build_messages(alerts, per_message=10)
        assert [len(m.alerts) for m in msgs] == [10, 10, 5]
        # every alert appears in exactly one message
        seen = [a for m in msgs for a in m.alerts]
        assert sorted(a.dest_name for a in seen) == sorted(a.dest_name for a in alerts)
        # and each message's text actually contains its alerts
        for m in msgs:
            for a in m.alerts:
                assert a.dest_name in m.text


class FakeNotifier:
    channel = "fake"

    def __init__(self, ok_pattern: list[bool]) -> None:
        self.ok_pattern = ok_pattern
        self.sent: list[str] = []

    def send(self, text: str) -> NotifyResult:
        ok = self.ok_pattern[len(self.sent)]
        self.sent.append(text)
        return NotifyResult(self.channel, ok, "" if ok else "rate limited")


def fake_cfg(max_lines: int = 10):
    return SimpleNamespace(notify=SimpleNamespace(max_lines=max_lines))


class TestSendAlerts:
    def test_results_paired_with_alerts_on_partial_failure(self, monkeypatch):
        notifier = FakeNotifier([True, False])
        monkeypatch.setattr(notify_mod, "make_notifiers", lambda cfg: [notifier])
        alerts = [alert(dest=f"City{i:02d}") for i in range(15)]

        results = send_alerts(fake_cfg(max_lines=10), alerts, sleep=lambda s: None)

        assert len(results) == 2
        (r1, a1), (r2, a2) = results
        assert r1.ok and not r2.ok
        assert len(a1) == 10 and len(a2) == 5
        # the failed message's alerts are exactly the ones not in the ok message
        ok_names = {a.dest_name for a in a1}
        failed_names = {a.dest_name for a in a2}
        assert ok_names.isdisjoint(failed_names)
        assert ok_names | failed_names == {a.dest_name for a in alerts}

    def test_paces_between_consecutive_sends(self, monkeypatch):
        notifier = FakeNotifier([True, True, True])
        monkeypatch.setattr(notify_mod, "make_notifiers", lambda cfg: [notifier])
        sleeps: list[float] = []

        send_alerts(
            fake_cfg(max_lines=10),
            [alert(dest=f"City{i:02d}") for i in range(25)],
            sleep=sleeps.append,
        )

        assert len(notifier.sent) == 3
        assert sleeps == [1.1, 1.1]  # no sleep before the first send

    def test_no_alerts_sends_nothing(self, monkeypatch):
        monkeypatch.setattr(
            notify_mod, "make_notifiers", lambda cfg: [FakeNotifier([True])]
        )
        assert send_alerts(fake_cfg(), [], sleep=lambda s: None) == []


class TestDedup:
    def make_store(self, tmp_path: Path) -> Store:
        return Store(tmp_path / "test.db")

    def test_unseen_deal_is_new(self, tmp_path):
        s = self.make_store(tmp_path)
        assert s.is_new_deal("YVR", "NRT", "2026-11-25", "2026-12-05", 95900, 5)

    def test_notified_deal_is_not_new(self, tmp_path):
        s = self.make_store(tmp_path)
        s.mark_notified("YVR", "NRT", "2026-11-25", "2026-12-05", 95900)
        assert not s.is_new_deal("YVR", "NRT", "2026-11-25", "2026-12-05", 95900, 5)
        assert not s.is_new_deal("YVR", "NRT", "2026-11-25", "2026-12-05", 93000, 5)

    def test_price_drop_renotifies(self, tmp_path):
        s = self.make_store(tmp_path)
        s.mark_notified("YVR", "NRT", "2026-11-25", "2026-12-05", 95900)
        assert s.is_new_deal("YVR", "NRT", "2026-11-25", "2026-12-05", 85000, 5)

    def test_zero_pct_requires_strict_drop(self, tmp_path):
        s = self.make_store(tmp_path)
        s.mark_notified("YVR", "NRT", "2026-11-25", "2026-12-05", 95900)
        # equal price with pct=0 must NOT re-notify
        assert not s.is_new_deal("YVR", "NRT", "2026-11-25", "2026-12-05", 95900, 0)
        # any strictly lower price with pct=0 does
        assert s.is_new_deal("YVR", "NRT", "2026-11-25", "2026-12-05", 95899, 0)

    def test_different_dates_are_independent(self, tmp_path):
        s = self.make_store(tmp_path)
        s.mark_notified("YVR", "NRT", "2026-11-25", "2026-12-05", 95900)
        assert s.is_new_deal("YVR", "NRT", "2026-11-27", "2026-12-07", 95900, 5)

    def test_prune_drops_departed_trips(self, tmp_path):
        s = self.make_store(tmp_path)
        s.mark_notified("YVR", "NRT", "2020-01-01", "2020-01-10", 95900)
        s.mark_notified("YVR", "NRT", "2099-01-01", "2099-01-10", 95900)
        s.prune_notified()
        rows = s.conn.execute("SELECT depart_date FROM notified").fetchall()
        assert [r["depart_date"] for r in rows] == ["2099-01-01"]

    def test_currency_change_renotifies(self, tmp_path):
        s = self.make_store(tmp_path)
        s.mark_notified("YVR", "NRT", "2026-11-25", "2026-12-05", 95900, currency="CAD")
        # same currency: normal price-drop rules apply
        assert not s.is_new_deal(
            "YVR", "NRT", "2026-11-25", "2026-12-05", 95900, 5, currency="CAD"
        )
        # different currency: cents aren't comparable, always a new deal —
        # even at nominally higher cents
        assert s.is_new_deal(
            "YVR", "NRT", "2026-11-25", "2026-12-05", 99900, 5, currency="USD"
        )
        assert s.is_new_deal(
            "YVR", "NRT", "2026-11-25", "2026-12-05", 70000, 5, currency="USD"
        )


class FakeResponse:
    def __init__(self, status_code: int = 200, payload: dict | None = None,
                 detail: str = "") -> None:
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self._detail = detail

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                self._detail or f"HTTP {self.status_code}",
                request=None,
                response=None,
            )


class TestTelegramNotifier:
    TOKEN = "123456:SECRET-TOKEN"

    def notifier(self, sleeps: list[float] | None = None) -> TelegramNotifier:
        sleep = sleeps.append if sleeps is not None else (lambda s: None)
        return TelegramNotifier(self.TOKEN, "42", sleep=sleep)

    def test_token_redacted_from_transport_error(self, monkeypatch):
        def boom(url, **kwargs):
            raise httpx.ConnectError(f"connect failed for {url}")

        monkeypatch.setattr(notify_mod.httpx, "post", boom)
        result = self.notifier().send("hi")
        assert not result.ok
        assert self.TOKEN not in result.detail
        assert "***" in result.detail

    def test_token_redacted_from_http_status_error(self, monkeypatch):
        resp = FakeResponse(
            500,
            detail=f"Server error for url https://api.telegram.org/bot{self.TOKEN}/sendMessage",
        )
        monkeypatch.setattr(notify_mod.httpx, "post", lambda url, **kw: resp)
        result = self.notifier().send("hi")
        assert not result.ok
        assert self.TOKEN not in result.detail
        assert "***" in result.detail

    def test_429_sleeps_retry_after_and_retries_once(self, monkeypatch):
        responses = [
            FakeResponse(429, payload={"parameters": {"retry_after": 7}}),
            FakeResponse(200),
        ]
        calls: list[str] = []
        monkeypatch.setattr(
            notify_mod.httpx, "post",
            lambda url, **kw: (calls.append(url), responses.pop(0))[1],
        )
        sleeps: list[float] = []
        result = self.notifier(sleeps).send("hi")
        assert result.ok
        assert sleeps == [7.0]
        assert len(calls) == 2

    def test_429_retry_after_is_capped(self, monkeypatch):
        responses = [
            FakeResponse(429, payload={"parameters": {"retry_after": 999}}),
            FakeResponse(200),
        ]
        monkeypatch.setattr(
            notify_mod.httpx, "post", lambda url, **kw: responses.pop(0)
        )
        sleeps: list[float] = []
        assert self.notifier(sleeps).send("hi").ok
        assert sleeps == [TelegramNotifier.MAX_RETRY_AFTER]

    def test_429_missing_retry_after_uses_default_wait(self, monkeypatch):
        responses = [FakeResponse(429, payload={"ok": False}), FakeResponse(200)]
        monkeypatch.setattr(
            notify_mod.httpx, "post", lambda url, **kw: responses.pop(0)
        )
        sleeps: list[float] = []
        assert self.notifier(sleeps).send("hi").ok
        assert sleeps == [3.0]

    def test_429_twice_fails_after_single_retry(self, monkeypatch):
        calls: list[str] = []

        def post(url, **kw):
            calls.append(url)
            return FakeResponse(429, payload={"parameters": {"retry_after": 1}})

        monkeypatch.setattr(notify_mod.httpx, "post", post)
        sleeps: list[float] = []
        result = self.notifier(sleeps).send("hi")
        assert not result.ok
        assert len(calls) == 2  # one retry, no more
        assert sleeps == [1.0]
