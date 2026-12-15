from figformat import kiwi
import fig_kiwi
import io
from zipfile import ZipFile
from converter.positioning import Matrix


def test_kiwi_decoders():
    path = "tests/data/structure.fig"

    fig = ZipFile(path).open("canvas.fig")
    pykiwi = kiwi.decode(fig, {})
    rskiwi = fig_kiwi.decode(path, {})

    assert pykiwi == rskiwi


def test_kiwi_type_converters():
    type_converters = {
        "GUID": lambda x: (x["sessionID"], x["localID"]),
        "Matrix": lambda m: Matrix(
            [[m["m00"], m["m01"], m["m02"]], [m["m10"], m["m11"], m["m12"]], [0, 0, 1]]
        ),
    }
    path = "tests/data/structure.fig"

    fig = ZipFile(path).open("canvas.fig")
    pykiwi = kiwi.decode(fig, type_converters)
    rskiwi = fig_kiwi.decode(path, type_converters)

    assert pykiwi == rskiwi


def test_uint64_reads_the_last_byte_as_a_full_byte():
    # Eight groups of 7 bits, then a full byte: bit 63 has to survive
    reader = io.BytesIO(bytes([0x80] * 8 + [0x80]))

    assert kiwi.KiwiReader(reader).uint64() == 2**63
    assert reader.tell() == 9


def test_uint64_uses_at_most_nine_bytes():
    reader = io.BytesIO(bytes([0xFF] * 8 + [0xFF, 0x7F]))

    assert kiwi.KiwiReader(reader).uint64() == 2**64 - 1
    assert reader.tell() == 9


def test_uint64_stops_at_the_first_short_group():
    reader = io.BytesIO(bytes([0x7F]))

    assert kiwi.KiwiReader(reader).uint64() == 127
    assert reader.tell() == 1
