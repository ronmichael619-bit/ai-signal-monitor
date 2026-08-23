"""Local archive tests.

The archive is the whole record when no mail channel is configured, so it has
to be correct on its own: a file per day, a history page that grows, and no
invented rows for days nothing was collected.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from monitor import archive
from conftest import daily_points, seed_daily


@pytest.fixture
def archived(tmp_path, monkeypatch):
    """Redirect all archive output into the test's own directory.

    Without this, publish_copies would default to the real Desktop and a test
    run would litter it -- a side effect no test should have.
    """
    monkeypatch.setattr(archive, "ROOT", tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    return tmp_path


def _seed(conn, as_of, days=5):
    seed_daily(conn, "price.h100.vast.ondemand", daily_points(as_of, days, 3.0, 0.05))
    seed_daily(conn, "availability.h100.vast.listings", daily_points(as_of, days, 50.0, 1.0))
    seed_daily(conn, "tokens.volume.a/b:standard.completion",
               daily_points(as_of, days, 1e12, 1e10))
    seed_daily(conn, "tokens.price.a/b.output", daily_points(as_of, days, 8.0, -0.05))


class TestDailyFile:
    def test_writes_one_file_per_day(self, conn, cfg, as_of, archived):
        _seed(conn, as_of)
        path = archive.write_daily_text(conn, cfg, as_of)
        assert path.name == f"{as_of.isoformat()}.txt"
        assert path.parent.name == "daily"

    def test_content_matches_the_notification(self, conn, cfg, as_of, archived):
        from monitor.alerts import build_picture_digest

        _seed(conn, as_of)
        _subject, body = build_picture_digest(conn, cfg, as_of)
        assert archive.write_daily_text(conn, cfg, as_of).read_text(encoding="utf-8") == body

    def test_earlier_days_are_preserved(self, conn, cfg, as_of, archived):
        _seed(conn, as_of)
        archive.write_daily_text(conn, cfg, as_of - timedelta(days=1))
        archive.write_daily_text(conn, cfg, as_of)
        assert len(list((archived / "output" / "daily").iterdir())) == 2


class TestHistoryPage:
    def test_is_rtl_and_carries_the_four_dimensions(self, conn, cfg, as_of, archived):
        _seed(conn, as_of)
        html = archive.write_history(conn, cfg, as_of).read_text(encoding="utf-8")
        assert '<html dir="rtl" lang="he">' in html
        for label in ("ביקוש", "היצע", "שימוש", "יעילות"):
            assert label in html

    def test_newest_day_first(self, conn, cfg, as_of, archived):
        _seed(conn, as_of, days=4)
        html = archive.write_history(conn, cfg, as_of).read_text(encoding="utf-8")
        today = html.index(as_of.isoformat())
        yesterday = html.index((as_of - timedelta(days=1)).isoformat())
        assert today < yesterday

    def test_days_with_nothing_collected_are_omitted(self, conn, cfg, as_of, archived):
        """An empty row would imply we looked and found nothing."""
        _seed(conn, as_of, days=2)
        html = archive.write_history(conn, cfg, as_of).read_text(encoding="utf-8")
        long_ago = (as_of - timedelta(days=40)).isoformat()
        assert long_ago not in html

    def test_rebuilt_not_appended(self, conn, cfg, as_of, archived):
        """Recomputing from stored data means a formula fix corrects history."""
        _seed(conn, as_of, days=3)
        first = archive.write_history(conn, cfg, as_of).read_text(encoding="utf-8")
        second = archive.write_history(conn, cfg, as_of).read_text(encoding="utf-8")
        assert first.count(as_of.isoformat()) == second.count(as_of.isoformat())

    def test_empty_database_produces_a_usable_page(self, conn, cfg, as_of, archived):
        html = archive.write_history(conn, cfg, as_of).read_text(encoding="utf-8")
        assert "עדיין אין ימים שנאספו" in html

    def test_numbers_are_ltr_isolated(self, conn, cfg, as_of, archived):
        _seed(conn, as_of)
        html = archive.write_history(conn, cfg, as_of).read_text(encoding="utf-8")
        # Values sit in a cell that forces LTR, so bidi cannot reorder them.
        assert 'class="val"' in html
        assert "direction:ltr" in html


class TestPublishedCopies:
    """Copies, not shortcuts.

    A Windows shortcut cannot reliably point at this project: it lives under a
    Hebrew directory name, and both shortcut formats mangle or reject that path.
    Copying the finished pages avoids the problem entirely.
    """

    def test_copies_land_with_readable_names(self, conn, cfg, as_of, archived, tmp_path):
        _seed(conn, as_of)
        published = tmp_path / "desktop-folder"
        cfg = {**cfg, "report": {"publish_dir": str(published)}}
        archive.write_history(conn, cfg, as_of)
        archive.publish_copies(cfg)
        assert (published / "היסטוריה.html").exists()

    def test_copy_is_identical_to_the_source(self, conn, cfg, as_of, archived, tmp_path):
        _seed(conn, as_of)
        published = tmp_path / "desktop-folder"
        cfg = {**cfg, "report": {"publish_dir": str(published)}}
        source = archive.write_history(conn, cfg, as_of)
        archive.publish_copies(cfg)
        assert (published / "היסטוריה.html").read_text(encoding="utf-8") == \
            source.read_text(encoding="utf-8")

    def test_publishing_can_be_switched_off(self, conn, cfg, as_of, archived, tmp_path):
        published = tmp_path / "desktop-folder"
        cfg = {**cfg, "report": {"publish": False, "publish_dir": str(published)}}
        assert archive.publish_copies(cfg) == []
        assert not published.exists()

    def test_an_unwritable_destination_does_not_break_the_run(self, conn, cfg, as_of,
                                                              archived, monkeypatch):
        """The originals in output/ are the record; a locked Desktop is cosmetic."""
        _seed(conn, as_of)
        archive.write_history(conn, cfg, as_of)

        def refuse(*_a, **_k):
            raise OSError("destination is not writable")

        monkeypatch.setattr(archive.Path, "mkdir", refuse)
        assert archive.publish_copies(cfg) == []


class TestWriteAll:
    def test_produces_the_core_artefacts(self, conn, cfg, as_of, archived):
        _seed(conn, as_of)
        cfg = {**cfg, "report": {"publish": False}}
        paths = archive.write_all(conn, cfg, as_of)
        assert {p.name for p in paths} == {f"{as_of.isoformat()}.txt", "history.html"}
        assert all(p.exists() for p in paths)

    def test_also_publishes_copies_when_enabled(self, conn, cfg, as_of, archived, tmp_path):
        _seed(conn, as_of)
        published = tmp_path / "desktop-folder"
        cfg = {**cfg, "report": {"publish_dir": str(published)}}
        names = {p.name for p in archive.write_all(conn, cfg, as_of)}
        assert "היסטוריה.html" in names and "היום.html" not in names  # dashboard not rendered here
