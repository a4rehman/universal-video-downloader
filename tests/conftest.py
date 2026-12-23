import os
import sys

# Ensure workspace root is in python path for pytest
root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def no_page_search(request, monkeypatch):
    """Only the page_finder tests may open pages; the others mock yt-dlp failures."""
    if "test_page_finder" not in request.node.nodeid:
        from src import page_finder

        monkeypatch.setattr(page_finder, "find_media", lambda *args, **kwargs: None)
