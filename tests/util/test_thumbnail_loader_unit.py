"""Gcode thumbnail/metadata parsing and loaders."""

import pytest

from BlocksScreen.lib.utils.gcode_loader import (
    GcodeMetadataLoader,
    ThumbnailLoader,
    parse_embedded_thumbnail,
)

_PNG_1x1 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4"
    "z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)


def _header(*blocks) -> bytes:
    """Fake header with (keyword, w, h) thumbnails."""
    parts = []
    for keyword, width, height in blocks:
        sep = "x" if keyword == "thumbnail" else "*"
        parts.append(
            f"; {keyword} begin {width}{sep}{height} 100\n"
            f"; {_PNG_1x1}\n"
            f"; {keyword} end\n"
        )
    return "".join(parts).encode("latin-1")


class TestParse:
    def test_picks_largest_by_area(self):
        png = parse_embedded_thumbnail(
            _header(("thumbnail", 48, 48), ("thumbnail", 300, 300))
        )
        assert png is not None and png[:4] == b"\x89PNG"

    def test_handles_creality_png_variant(self):
        png = parse_embedded_thumbnail(_header(("png", 96, 96)))
        assert png is not None and png[:4] == b"\x89PNG"

    def test_none_when_absent(self):
        assert parse_embedded_thumbnail(b"; not a thumbnail\nG1 X0 Y0\n") is None


class _LoaderFactory:
    """Builds loaders and keeps them alive until drained."""

    def __init__(self):
        self.made = []

    def __call__(self, cls, rest):
        self.made.append(cls(rest))
        return self.made[-1]

    def drain(self):
        """Wait for every pool; waitForDone releases the GIL the workers need to exit."""
        for loader in self.made:
            loader._pool.waitForDone()


@pytest.fixture()
def make_loader():
    """Loader factory; a loader freed with a busy pool deadlocks on the GIL."""
    factory = _LoaderFactory()
    yield factory
    factory.drain()


class _FakeRest:
    def __init__(self, header):
        self._header = header
        self.calls = 0

    def get_gcode_header(self, rel_path, max_bytes=131072):
        self.calls += 1
        return self._header


class TestLoader:
    def test_emits_ready_with_decoded_image(self, qtbot, make_loader):
        loader = make_loader(
            ThumbnailLoader, _FakeRest(_header(("thumbnail", 300, 300)))
        )
        with qtbot.waitSignal(loader.ready, timeout=2000) as sig:
            loader.request_embedded("USB-X/cube.gcode")
        path, image = sig.args
        assert path == "USB-X/cube.gcode"
        assert image is not None and not image.isNull()
        assert loader.cached("USB-X/cube.gcode") is not None

    def test_no_thumbnail_does_not_emit(self, qtbot, make_loader):
        loader = make_loader(ThumbnailLoader, _FakeRest(b"G1 X0 Y0\n"))
        with qtbot.assertNotEmitted(loader.ready, wait=300):
            loader.request_embedded("x.gcode")

    def test_miss_is_cached_and_never_refetched(self, qtbot, make_loader):
        rest = _FakeRest(b"G1 X0 Y0\n")
        loader = make_loader(ThumbnailLoader, rest)
        loader.request_embedded("x.gcode")
        qtbot.waitUntil(lambda: "x.gcode" in loader._cache, timeout=2000)
        with qtbot.assertNotEmitted(loader.ready, wait=100):
            loader.request_embedded("x.gcode")
        assert rest.calls == 1
        assert loader.cached("x.gcode") is None

    def test_unread_header_is_retried(self, qtbot, make_loader):
        rest = _FakeRest(None)
        loader = make_loader(ThumbnailLoader, rest)
        for _ in range(2):
            loader.request_embedded("x.gcode")
            qtbot.waitUntil(lambda: not loader._inflight, timeout=2000)
        assert rest.calls == 2
        assert "x.gcode" not in loader._cache

    def test_forget_is_scoped_to_the_path(self, qtbot, make_loader):
        loader = make_loader(GcodeMetadataLoader, None)
        loader._cache.update({"USB-X/a.gcode": {}, "USB-XY/b.gcode": {}})
        loader._inflight.add("USB-X/c.gcode")
        loader.forget("USB-X")
        assert list(loader._cache) == ["USB-XY/b.gcode"]
        assert not loader._inflight

    def test_forgotten_fetch_result_is_dropped(self, qtbot, make_loader):
        """A pulled drive's late result must not re-cache it."""
        loader = make_loader(GcodeMetadataLoader, None)
        loader._inflight.add("USB-X/a.gcode")
        loader.forget("USB-X")
        with qtbot.assertNotEmitted(loader.ready):
            loader._on_result("USB-X/a.gcode", {"estimated_time": 1})
        assert "USB-X/a.gcode" not in loader._cache


class _EmptyMetaRest:
    """Serves gcode with no slicer comments, counting header reads."""

    def __init__(self):
        self.calls = 0

    def get_gcode_header(self, rel_path, max_bytes=131072):
        self.calls += 1
        return b"G1 X0 Y0\n"

    def get_gcode_tail(self, rel_path, max_bytes=131072):
        return b"G1 X1 Y1\n"


class _FakeMetaRest:
    """Serves a slicer footer for the metadata loader."""

    def get_gcode_header(self, rel_path, max_bytes=131072):
        return b"; generated by OrcaSlicer 2.3.2\n"

    def get_gcode_tail(self, rel_path, max_bytes=131072):
        return b"; estimated printing time (normal mode) = 1h 20m 2s\n"


class TestMetadataLoader:
    def test_emits_ready_with_parsed_metadata(self, qtbot, make_loader):
        """The subclass keeps its dict-typed ready signal."""
        loader = make_loader(GcodeMetadataLoader, _FakeMetaRest())
        with qtbot.waitSignal(loader.ready, timeout=2000) as sig:
            loader.request("USB-X/cube.gcode")
        path, meta = sig.args
        assert path == "USB-X/cube.gcode"
        assert meta["estimated_time"] == 4802
        assert loader.cached("USB-X/cube.gcode") == meta

    def test_metadata_miss_is_cached(self, qtbot, make_loader):
        """Parsed once, not on every list rebuild."""
        rest = _EmptyMetaRest()
        loader = make_loader(GcodeMetadataLoader, rest)
        loader.request("x.gcode")
        qtbot.waitUntil(lambda: "x.gcode" in loader._cache, timeout=2000)
        with qtbot.assertNotEmitted(loader.ready, wait=100):
            loader.request("x.gcode")
        assert rest.calls == 1
        assert loader.cached("x.gcode") is None
