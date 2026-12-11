import pytest

from converter import font


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


CSS = """
@font-face {
  font-family: 'Inter';
  font-style: italic;
  font-weight: 700;
  src: url(https://example.test/italic.ttf) format('truetype');
}
@font-face {
  font-family: 'Inter';
  font-style: normal;
  font-weight: 700;
  src: url(https://example.test/bold.ttf) format('truetype');
}
"""


class TestCSSFontRefs:
    def test_picks_the_face_matching_style_and_weight(self, monkeypatch):
        monkeypatch.setattr(font, "request", lambda url: FakeResponse(CSS.encode("utf8")))

        refs = font.css_font_refs("Inter", "Bold")

        assert refs == [{"filename": "Inter-Bold.ttf", "url": "https://example.test/bold.ttf"}]

    def test_missing_face_is_reported_as_not_found(self, monkeypatch):
        monkeypatch.setattr(font, "request", lambda url: FakeResponse(CSS.encode("utf8")))

        with pytest.raises(font.FontNotFoundError):
            font.css_font_refs("Inter", "Light")


class TestStyleWeights:
    @pytest.mark.parametrize(
        ["subfamily", "weight"],
        [
            ("Regular", 400),
            ("Medium", 500),
            ("DemiBold", 600),
            ("Bold", 700),
            ("Bold Italic", 700),
            ("Black Oblique", 900),
        ],
    )
    def test_italic_suffix_does_not_hide_the_weight(self, subfamily, weight):
        assert font.SUBFAMILY_WEIGHT.get(font.normalize_style(subfamily), 400) == weight
