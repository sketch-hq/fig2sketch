import appdirs
import os
import re
import urllib.error
import urllib.request
import urllib.parse
import json
from converter import utils
from fontTools.ttLib import TTFont
from sketchformat.document import FontReference, JsonFileReference
from typing import IO, Tuple
from zipfile import ZipFile

fonts_cache_dir = appdirs.user_cache_dir("Fig2Sketch", "Sketch") + "/fonts"
os.makedirs(fonts_cache_dir, exist_ok=True)

# Google Fonts can be unreachable (firewall, region restrictions). Without a timeout the
# conversion blocks forever, so fail fast and let the caller warn and continue.
REQUEST_TIMEOUT = 5

# Used when the list endpoint cannot be reached, see css_font_refs
WEB_FONT_CSS_URL = "https://fonts.googleapis.com/css2?family="

# Set once a request failed for a network reason: retrying for every font of the document
# would make the conversion spend the timeout once per font. Reset per conversion.
_webfonts_unreachable = False


class FontNotFoundError(Exception):
    pass


def reset_webfont_state() -> None:
    global _webfonts_unreachable
    _webfonts_unreachable = False


def request(url: str) -> IO[bytes]:
    """Open a URL, reporting network failures as FontNotFoundError and remembering them."""
    global _webfonts_unreachable
    try:
        return urllib.request.urlopen(url, timeout=REQUEST_TIMEOUT)
    except urllib.error.HTTPError as e:
        # A server error or a proxy failure means the endpoint is not usable right now
        if e.code >= 500 or e.code == 403:
            _webfonts_unreachable = True
            raise FontNotFoundError(f"Google Fonts answered with HTTP {e.code}")
        raise
    except urllib.error.URLError as e:
        _webfonts_unreachable = True
        raise FontNotFoundError(f"Could not reach Google Fonts: {e}")


def retrieve_webfont_family(family):
    if _webfonts_unreachable:
        raise FontNotFoundError("Google Fonts is unreachable")

    WEB_FONT_LIST_URL = "https://fonts.google.com/download/list?family="
    list_url = WEB_FONT_LIST_URL + urllib.parse.quote(family)
    with request(list_url) as list_response:
        return json.loads(bytearray(list_response.read())[5:])


def css_font_refs(family, subfamily):
    """Get the font files for a single style from the Google Fonts CSS API.

    The list endpoint above is not reachable everywhere, while the CSS API is, so it is
    used as a fallback. The request has no user agent on purpose: the API then serves
    static TTF files, which is what Sketch stores, instead of WOFF2.
    """
    weight = SUBFAMILY_WEIGHT.get(normalize_style(subfamily), 400)
    style = "italic" if "italic" in subfamily.lower() else "normal"
    css_url = WEB_FONT_CSS_URL + urllib.parse.quote(family) + f":ital,wght@0,{weight};1,{weight}"

    with request(css_url) as response:
        css = response.read().decode("utf8")

    for block in re.findall(r"@font-face\s*{(.*?)}", css, re.S):
        face_style = re.search(r"font-style:\s*(\w+)", block)
        face_weight = re.search(r"font-weight:\s*(\d+)", block)
        face_url = re.search(r"url\((.*?)\)", block)
        if not (face_url and face_style and face_weight):
            continue
        if face_style.group(1) != style or int(face_weight.group(1)) != weight:
            continue
        return [{"filename": f"{family}-{subfamily}.ttf", "url": face_url.group(1)}]

    raise FontNotFoundError(f"Could not find font {family} {subfamily} via the CSS API")


def normalize_style(subfamily):
    # "Bold Italic" is the bold weight, the italic part is handled separately
    style = subfamily.lower().replace("italic", "").replace("oblique", "")
    return re.sub(r"[\s-]", "", style)


SUBFAMILY_WEIGHT = {
    "thin": 100,
    "hairline": 100,
    "extralight": 200,
    "ultralight": 200,
    "light": 300,
    "regular": 400,
    "normal": 400,
    "book": 400,
    "medium": 500,
    "semibold": 600,
    "demibold": 600,
    "bold": 700,
    "extrabold": 800,
    "ultrabold": 800,
    "black": 900,
    "heavy": 900,
}


def download_webfonts(font_file_urls):
    font_files = []

    for fi in font_file_urls:
        filename = fi["filename"].split("/")[-1]
        if not filename.endswith((".ttf", ".otf")):
            continue

        font_file_path = f"{fonts_cache_dir}/{filename}"
        if not os.path.exists(font_file_path):
            # Write next to the final path first so an interrupted download is not cached
            partial_path = f"{font_file_path}.part"
            with request(fi["url"]) as response:
                with open(partial_path, "wb") as font_file:
                    font_file.write(response.read())
            os.replace(partial_path, font_file_path)

        font_files.append(font_file_path)

    return font_files


def get_webfont(family, subfamily):
    font_refs = None
    if not _webfonts_unreachable:
        try:
            family_list = retrieve_webfont_family(family)
            font_refs = family_list["manifest"]["fileRefs"]
        except FontNotFoundError:
            # The list endpoint is unreachable, the CSS API handles one style at a time
            font_refs = None

    if font_refs is None:
        font_refs = css_font_refs(family, subfamily)

    font_files = download_webfonts(font_refs)

    for font_file_path in font_files:
        font_file = open(font_file_path, "rb")
        font_names = extract_names(font_file)

        if font_names["family"].lower() == family.lower() and (
            font_names["subfamily"].lower() == subfamily.lower()
            or font_names["subfamily"].replace(" ", "").lower()
            == subfamily.replace(" ", "").lower()
        ):
            font_file.seek(0)
            return font_file, font_names["postscript"]

    raise FontNotFoundError(f"Could not find font {family} {subfamily}")


def convert(
    name: Tuple[str, str], font_file: IO[bytes], postscript: str, output_zip: ZipFile
) -> FontReference:
    family, subfamily = name

    font_file.seek(0)
    data = font_file.read()

    sha = utils.generate_file_ref(data)
    path = f"fonts/{sha}"
    output_zip.open(path, "w").write(data)

    return FontReference(
        do_objectID=utils.gen_object_id((0, 0), bytes.fromhex(sha)),
        fontData=JsonFileReference(_ref_class="MSFontData", _ref=path),
        fontFamilyName=family,
        fontFileName=f"{family}-{subfamily}.ttf",
        postscriptNames=[postscript],
    )


def extract_names(font_file):
    font = TTFont(font_file)
    return {
        "family": font["name"].getBestFamilyName(),
        "subfamily": font["name"].getBestSubFamilyName(),
        "postscript": font["name"].getFirstDebugName((6,)),
    }


def font_matches(fig, font_names):
    return fig["postscript"] == font_names["postscript"] or (
        fig["family"] == font_names["family"] and fig["style"] == font_names["subfamily"]
    )
