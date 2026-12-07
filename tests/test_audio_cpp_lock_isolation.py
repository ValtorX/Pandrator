"""The test session never shares the machine-wide audio.cpp lock with a running app."""

from __future__ import annotations

from pathlib import Path

from pandrator.logic import audio_cpp_execution


def test_tests_take_a_session_lock_outside_the_home_cache():
    path = audio_cpp_execution._lock_path()

    assert not path.is_relative_to(Path.home() / ".cache" / "pandrator")
    assert path.name == "audio-cpp.lock"
