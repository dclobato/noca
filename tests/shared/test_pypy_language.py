#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The PyPy language survives database loading and uses Python editor support."""

from autojudge.sandbox import _runtime_isolate_dirs
from shared.language_registry import PYPY3_PATH, default_language_seed_rows, registry_from_rows
from shared.language_stubs import default_stub_for_language_id


def test_pypy_seed_round_trip() -> None:
    """Load the persisted configuration, including Python modes and source artifacts."""
    registry = registry_from_rows(default_language_seed_rows())
    pypy = registry["pypy3"]
    assert pypy.compile_cmd == [PYPY3_PATH, "-m", "py_compile", "/sandbox/source.py"]
    assert pypy.run_cmd == [PYPY3_PATH, "-u", "/sandbox/source.py"]
    assert pypy.artifact_is_source
    assert pypy.artifact_path == "/sandbox/source.py"
    assert pypy.default_extension == ".py"
    assert pypy.ace_mode == pypy.highlightjs_language == "python"
    assert pypy.version == "Python 3.12.15 / PyPy 8.0.1"
    assert pypy.compile_image != registry["python3"].compile_image
    assert default_stub_for_language_id("pypy3") == default_stub_for_language_id("python3")
    assert "--dir=/usr=/usr" in _runtime_isolate_dirs(pypy)
    assert pypy.profiling_repetitions_default == 3
    assert pypy.profiled_pids_floor == 32
