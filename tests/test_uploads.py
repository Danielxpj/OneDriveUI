"""How far the upload of a folder is."""

from __future__ import annotations

import pytest

from onedriveui.models import QueueItem, TransferInfo
from onedriveui.sync.uploads import UploadTracker, common_folder


@pytest.fixture
def tracker(qapp):
    made = UploadTracker(endpoint=lambda: None, run=lambda work, done: None)
    yield made
    made.stop()


def items(*names: str) -> list[QueueItem]:
    return [QueueItem(name=name, id=at, size=100) for at, name in enumerate(names)]


def test_a_folder_is_followed_to_the_end(tracker):
    names = [f"Books/{n}.pdf" for n in "abcd"]
    tracker.take(items(*names), set(), set())
    tracker.take(items(*names[2:]), set(names[:2]), set())
    batch, = tracker.batches()
    assert (batch.folder, batch.done, batch.total) == ("Books", 2, 4)
    assert (batch.bytes, batch.size, batch.finished) == (200, 400, False)
    tracker.take([], set(names[2:]), set())
    assert tracker.batches()[0].finished


def test_leaving_the_queue_is_not_proof_of_arrival(tracker):
    names = [f"Books/{n}.pdf" for n in "abc"]
    tracker.take(items(*names), set(), set())
    tracker.take([], set(), set())
    assert tracker.batches()[0].done == 0


def test_a_file_deleted_while_it_waited_does_not_count(tracker):
    names = [f"Books/{n}.pdf" for n in "abcd"]
    tracker.take(items(*names), set(), set())
    tracker.take([], set(names[1:]), {names[0]})
    batch, = tracker.batches()
    assert (batch.done, batch.total) == (3, 3)


def test_a_file_half_way_counts_by_its_bytes(tracker):
    names = [f"Books/{n}.pdf" for n in "abc"]
    tracker.on_transfers([TransferInfo(name=names[0], size=100, bytes=40,
                                       src_fs="/cache", dst_fs="onedrive:")])
    tracker.take(items(*names), set(), set())
    assert tracker.batches()[0].bytes == 40


def test_a_file_or_two_are_left_to_the_feed(tracker):
    tracker.take(items("a.txt", "b.txt"), set(), set())
    assert tracker.batches() == ()


def test_the_folder_they_have_in_common():
    assert common_folder(["A/B/1", "A/B/C/2"]) == "A/B"
    assert common_folder(["A/1", "2"]) == ""


def test_what_arrives_is_announced(qapp):
    """The file manager asks about a waiting file only a few times by itself."""
    tracker = UploadTracker(endpoint=lambda: None, run=lambda work, done: None)
    seen: list[list[str]] = []
    tracker.arrived.connect(seen.append)
    try:
        tracker._answer((items("b", "c"), {"a"}, set()))
        tracker._answer((items("b", "c"), set(), set()))
        tracker._answer(None)
        assert seen == [["a"]]
    finally:
        tracker.stop()
