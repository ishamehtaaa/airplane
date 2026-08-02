from pathlib import Path

from deals.notify import DealAlert, build_digest
from deals.store import Store


def alert(dest: str = "Tokyo", price: str = "C$959") -> DealAlert:
    return DealAlert(
        dest_name=dest,
        route="YVR→NRT",
        dates="Wed Nov 25 → Sat Dec 05 (10d)",
        price=price,
        reason="27% below your median",
        link="https://example.com/book",
    )


class TestDigest:
    def test_single_deal_title_names_it(self):
        title, body = build_digest([alert()], max_lines=8)
        assert "Tokyo" in title and "C$959" in title
        assert "https://example.com/book" in body

    def test_multi_deal_digest_counts_and_truncates(self):
        alerts = [alert(dest=f"City{i}") for i in range(12)]
        title, body = build_digest(alerts, max_lines=8)
        assert "12 new flight deals" in title
        assert body.count("City") == 8
        assert "4 more" in body


class TestDedup(object):
    def make_store(self, tmp_path: Path) -> Store:
        return Store(tmp_path / "test.db")

    def test_unseen_deal_is_new(self, tmp_path):
        s = self.make_store(tmp_path)
        assert s.is_new_deal("YVR", "NRT", "2026-11-25", "2026-12-05", 95900, 5)

    def test_notified_deal_is_not_new(self, tmp_path):
        s = self.make_store(tmp_path)
        s.mark_notified("YVR", "NRT", "2026-11-25", "2026-12-05", 95900)
        assert not s.is_new_deal("YVR", "NRT", "2026-11-25", "2026-12-05", 95900, 5)
        # small wobble is still not new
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
