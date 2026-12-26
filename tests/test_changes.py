"""What the kernel's events mean to the user."""

from __future__ import annotations

import pytest

from onedriveui.models import ActivityVerb as V
from onedriveui.sync.changes import Change, is_temporary, move, settle


@pytest.mark.parametrize("source, target, verb", [
    ("A/f.txt", "B/f.txt", V.MOVED),
    ("A/f.txt", "A/g.txt", V.RENAMED),
    ("A/f.txt", ".Trash-1000/files/f.txt", V.DELETED),
    (".Trash-1000/files/f.txt", "A/f.txt", V.RESTORED),
])
def test_what_a_rename_is(source, target, verb):
    assert move(source, target, False, 0.0).verb is verb


@pytest.mark.parametrize("source, target", [
    ("A/lu1.tmp", "A/f.odt"),               # saved through a temporary file
    ("A/f.odt", "A/f.odt~"),                # the old version, kept aside
])
def test_saving_a_file_is_not_a_change_of_name(source, target):
    assert move(source, target, False, 0.0) is None


def test_temporary_names():
    assert all(map(is_temporary, (".goutputstream-X", "~$a.docx", "a.PART")))
    assert not is_temporary("a.docx")


def test_deleting_a_folder_is_one_change():
    burst = [Change(V.DELETED, "A/x/1.txt", at=100.0),
             Change(V.DELETED, "A/x", is_dir=True, at=100.0),
             Change(V.DELETED, "A/xy.txt", at=100.0)]
    assert [c.path for c in settle(burst, {})] == ["A/x", "A/xy.txt"]


def test_a_file_that_came_back_or_was_brief_was_not_deleted():
    burst = [Change(V.DELETED, "saved.txt", at=100.0),
             Change(V.DELETED, "brief.txt", at=100.0),
             Change(V.DELETED, "old.txt", at=100.0)]
    appeared = {"saved.txt": 101.0, "brief.txt": 95.0, "old.txt": 10.0}
    assert [c.path for c in settle(burst, appeared)] == ["old.txt"]
