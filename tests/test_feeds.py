"""feeds.py: RSS/Atom parsing, filtering, message building, feed_seen store."""

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from deals.feeds import (
    MAX_MESSAGE_CHARS,
    FeedError,
    FeedItem,
    build_feed_chunks,
    build_feed_messages,
    filter_items,
    parse_feed,
    partition_new,
)
from deals.store import Store

RSS_SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
<channel>
  <title>YVR Deals</title>
  <link>https://www.yvrdeals.com/</link>
  <item>
    <title>Vancouver to Tokyo - $713 CAD roundtrip</title>
    <link>https://example.com/yvr-nrt-713</link>
    <guid isPermaLink="false">post-1001</guid>
    <pubDate>Mon, 20 Jul 2026 09:49:22 -0600</pubDate>
    <description>&lt;img src="x.jpg"&gt;&lt;b&gt;ANA &amp;amp; JAL&lt;/b&gt; have dropped prices.</description>
  </item>
  <item>
    <title>Vancouver to Cancun - $348 CAD roundtrip</title>
    <link>https://example.com/yvr-cun-348</link>
    <pubDate>not a date at all</pubDate>
    <description>Flash sale.</description>
  </item>
  <item>
    <description>malformed: no title, no link</description>
  </item>
</channel>
</rss>
"""

ATOM_SAMPLE = """<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>YVR Deals</title>
  <id>tag:yvrdeals.com,2026:atom/</id>
  <updated>2026-08-02T00:45:55-06:00</updated>
  <entry>
    <title>Vancouver to Cambodia - $714 CAD roundtrip</title>
    <link rel="alternate" href="https://example.com/yvr-pnh-714"/>
    <id>tag:yvrdeals.com,:yvr-pnh-714</id>
    <updated>2026-08-02T00:45:55-06:00</updated>
    <published>2026-07-20T09:49:22-06:00</published>
    <content type="html">&lt;img src="x.jpg"&gt;XiamenAir has dropped September prices.</content>
  </entry>
  <entry>
    <title>Vancouver to Rome - $645 CAD roundtrip</title>
    <link href="https://example.com/yvr-fco-645"/>
    <updated>2026-07-18T08:00:00-06:00</updated>
    <summary>Condensed summary here.</summary>
  </entry>
  <entry>
    <updated>2026-07-17T08:00:00-06:00</updated>
  </entry>
</feed>
"""


def item(source="src", guid="g1", title="A deal", link="https://x.test/1",
         published=None, summary="") -> FeedItem:
    return FeedItem(source=source, guid=guid, title=title, link=link,
                    published=published, summary=summary)


# -- parsing ------------------------------------------------------------------

def test_parse_rss_items_and_skip_malformed():
    items = parse_feed(RSS_SAMPLE, "YVR Deals")
    assert len(items) == 2  # third item lacks title+link -> skipped
    first = items[0]
    assert first.source == "YVR Deals"
    assert first.guid == "post-1001"
    assert first.title == "Vancouver to Tokyo - $713 CAD roundtrip"
    assert first.link == "https://example.com/yvr-nrt-713"
    assert first.published == datetime.fromisoformat("2026-07-20T09:49:22-06:00")
    # description: tags stripped, entities unescaped
    assert first.summary == "ANA & JAL have dropped prices."


def test_parse_rss_guid_falls_back_to_link_and_bad_date_is_none():
    second = parse_feed(RSS_SAMPLE, "YVR Deals")[1]
    assert second.guid == second.link == "https://example.com/yvr-cun-348"
    assert second.published is None


def test_parse_atom():
    items = parse_feed(ATOM_SAMPLE, "YVR Deals")
    assert len(items) == 2  # entry without title/link skipped
    first = items[0]
    assert first.guid == "tag:yvrdeals.com,:yvr-pnh-714"
    assert first.link == "https://example.com/yvr-pnh-714"
    assert first.published == datetime.fromisoformat("2026-07-20T09:49:22-06:00")
    assert first.summary == "XiamenAir has dropped September prices."
    second = items[1]
    # no <id> -> guid falls back to link; no rel attr on link still works
    assert second.guid == "https://example.com/yvr-fco-645"
    # no <published> -> falls back to <updated>
    assert second.published == datetime.fromisoformat("2026-07-18T08:00:00-06:00")
    assert second.summary == "Condensed summary here."


def test_parse_summary_truncated():
    long = RSS_SAMPLE.replace("Flash sale.", "word " * 200)
    second = parse_feed(long, "s")[1]
    assert len(second.summary) <= 300
    assert second.summary.endswith("…")


def test_parse_garbage_raises_feed_error_with_source():
    with pytest.raises(FeedError, match="YVR Deals"):
        parse_feed("this is not xml <<<", "YVR Deals")
    with pytest.raises(FeedError, match="unrecognized"):
        parse_feed("<html><body>a page</body></html>", "YVR Deals")


# -- filtering ----------------------------------------------------------------

def test_filter_empty_include_passes_everything():
    items = [item(title="Anything"), item(guid="g2", title="Else")]
    assert filter_items(items, [], []) == items


def test_filter_include_is_case_insensitive_and_checks_summary():
    a = item(guid="a", title="Vancouver to Tokyo")
    b = item(guid="b", title="Calgary sale", summary="nothing relevant")
    c = item(guid="c", title="Seat sale", summary="from VANCOUVER this fall")
    assert filter_items([a, b, c], ["vancouver"], []) == [a, c]


def test_filter_exclude_wins_over_include():
    a = item(guid="a", title="Vancouver to Paris in Business Class")
    b = item(guid="b", title="Vancouver to Paris")
    assert filter_items([a, b], ["vancouver"], ["BUSINESS CLASS"]) == [b]


# -- message building ---------------------------------------------------------

def test_messages_escape_html_and_group_by_source():
    items = [
        item(source="YVR Deals", guid="1", title="Tokyo <$700 & falling", link="https://x.test/a?x=1&y=2",
             published=datetime(2026, 7, 20)),
        item(source="YVR Deals", guid="2", title="Cancun $348"),
        item(source="Other Blog", guid="3", title="Rome sale"),
    ]
    msgs = build_feed_messages(items)
    assert len(msgs) == 1
    m = msgs[0]
    assert "Tokyo &lt;$700 &amp; falling" in m
    assert 'href="https://x.test/a?x=1&amp;y=2"' in m
    assert m.count("<b>YVR Deals</b>") == 1  # one header per source group
    assert m.count("<b>Other Blog</b>") == 1
    assert "· Jul 20" in m
    assert "3 new deal posts" in m


def test_messages_chunk_under_budget():
    items = [
        item(guid=f"g{i}", title=f"Deal number {i} " + "x" * 200,
             link=f"https://x.test/{i}")
        for i in range(60)
    ]
    msgs = build_feed_messages(items)
    assert len(msgs) > 1
    assert all(len(m) <= MAX_MESSAGE_CHARS + 100 for m in msgs)  # +title headroom
    assert "(1/" in msgs[0]
    # every item appears exactly once across chunks
    chunks = build_feed_chunks(items)
    covered = [it for _, its in chunks for it in its]
    assert sorted(it.guid for it in covered) == sorted(it.guid for it in items)


def test_no_items_no_messages():
    assert build_feed_messages([]) == []


# -- store round-trip ---------------------------------------------------------

@pytest.fixture
def store(tmp_path: Path):
    s = Store(tmp_path / "deals.db")
    yield s
    s.close()


def test_unseen_mark_roundtrip(store):
    a, b = item(guid="a"), item(guid="b", title="B")
    assert store.unseen_feed_items([a, b]) == [a, b]
    store.mark_feed_seen([a])
    assert store.unseen_feed_items([a, b]) == [b]
    store.mark_feed_seen([a, b])  # re-marking is a no-op (INSERT OR IGNORE)
    assert store.unseen_feed_items([a, b]) == []


def test_same_guid_different_source_is_distinct(store):
    a = item(source="one", guid="g")
    b = item(source="two", guid="g")
    store.mark_feed_seen([a])
    assert store.unseen_feed_items([a, b]) == [b]


def test_partition_new_seeds_first_poll_then_announces(store):
    first_batch = [item(guid="a"), item(guid="b", title="B")]
    fresh, seed = partition_new(store, first_batch)
    assert fresh == [] and seed == first_batch  # never-seen source: all seeded
    store.mark_feed_seen(seed)

    new_post = item(guid="c", title="C")
    fresh, seed = partition_new(store, first_batch + [new_post])
    assert fresh == [new_post] and seed == []

    other = item(source="other", guid="a")  # brand-new source seeds independently
    fresh, seed = partition_new(store, [new_post, other])
    assert fresh == [new_post] and seed == [other]


def test_prune_feed_seen(store):
    old, recent = item(guid="old"), item(guid="recent")
    store.mark_feed_seen([old, recent])
    ancient = (datetime.now() - timedelta(days=120)).isoformat(timespec="seconds")
    store.conn.execute("UPDATE feed_seen SET seen_at = ? WHERE guid = 'old'", (ancient,))
    store.conn.commit()
    store.prune_feed_seen(days=90)
    assert store.unseen_feed_items([old, recent]) == [old]
