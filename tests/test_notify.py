from datetime import date
from pathlib import Path

from deals.notify import DealAlert, build_messages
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
        assert "1 new flight deal</b>" in msgs[0]
        assert '<a href="https://example.com/book">' in msgs[0]
        assert "Tokyo" in msgs[0] and "C$959" in msgs[0]

    def test_all_deals_included_no_dashboard_mention(self):
        msgs = build_messages([alert(dest=f"City{i:02d}") for i in range(12)], per_message=20)
        assert len(msgs) == 1
        assert msgs[0].count("example.com/book") == 12
        assert "dashboard" not in msgs[0].lower()
        assert "more" not in msgs[0].lower()

    def test_grouping_dedupes_destination_headers(self):
        msgs = build_messages([alert(), alert(price="C$999"), alert(dest="Lisbon")])
        assert msgs[0].count("<b>Tokyo</b>") == 1
        assert msgs[0].count("<b>Lisbon</b>") == 1

    def test_chunking_splits_and_numbers_messages(self):
        msgs = build_messages([alert(dest=f"City{i:02d}") for i in range(25)], per_message=10)
        assert len(msgs) == 3
        assert "(1/3)" in msgs[0] and "(3/3)" in msgs[2]
        assert sum(m.count("example.com/book") for m in msgs) == 25

    def test_pct_shown_only_when_set(self):
        with_pct = build_messages([alert(pct=27.4)])[0]
        without = build_messages([alert()])[0]
        assert "27%↓" in with_pct
        assert "↓" not in without

    def test_html_escaping(self):
        msgs = build_messages([alert(dest="A&W <Town>")])
        assert "A&amp;W &lt;Town&gt;" in msgs[0]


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
