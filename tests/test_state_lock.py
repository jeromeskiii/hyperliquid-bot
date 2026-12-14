from __future__ import annotations

import os

import pytest

from hlbot.state import StateStore


def test_second_lock_on_same_directory_fails(tmp_path):
    first = StateStore(tmp_path / "state.json")
    second = StateStore(tmp_path / "state.json")
    first.lock()
    try:
        with pytest.raises(RuntimeError, match="locked by another hlbot"):
            second.lock()
    finally:
        first.unlock()
    second.lock()
    second.unlock()


def test_lock_leaves_other_stores_usable_and_survives_replace(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.lock()
    try:
        store.save(store.load(100.0))
        assert (tmp_path / "state.json").is_file()
        assert (tmp_path / ".lock").is_file()
    finally:
        store.unlock()


def test_lock_released_on_process_exit(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.lock()
    os.close(store._lock_fd)  # what the kernel does at exit
    store._lock_fd = None
    StateStore(tmp_path / "state.json").lock()


