"""Find-results actions must not crash on a path the user cannot stat.

On Python <= 3.13 ``Path.is_file()`` raises PermissionError instead of
returning False; an unhandled error in a message handler ends the app.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from dunders.app import DundersApp


class _DeniedPath(type(Path())):
    def is_file(self, *a, **k):
        raise PermissionError(13, "Permission denied", str(self))

    def is_dir(self, *a, **k):
        raise PermissionError(13, "Permission denied", str(self))


@pytest.mark.parametrize(
    "handler",
    [
        "on_search_results_content_go_to_requested",
        "on_search_results_content_view_requested",
        "on_search_results_content_edit_requested",
    ],
)
async def test_result_action_on_unstattable_path_does_not_crash(tmp_path, handler):
    app = DundersApp(launch_mode="fm", initial_path=str(tmp_path))
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        event = SimpleNamespace(path=_DeniedPath(tmp_path / "locked" / "x"), content=None)
        getattr(app, handler)(event)
        await pilot.pause()
    assert app.return_code in (None, 0)
