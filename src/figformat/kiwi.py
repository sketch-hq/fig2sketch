import codecs
import ctypes
from collections import OrderedDict
import zlib
import zstd
import struct
import io
import logging


class KiwiReader:
    def __init__(self, reader):
        self._reader = reader

    def byte(self):
        return self._reader.read(1)[0]

    def bool(self):
        return self.byte() > 0

    def uint(self):
        uint = 0
        shift = 0
        for shift in range(0, 36, 7):
            b = self.byte()
            uint |= (b & 127) << shift
            if b < 128:
                break

        return uint

    def uint64(self):
        # Eight groups of 7 bits followed by one full byte holding the top 8 bits, which
        # is how the kiwi format stores 64 bit values
        uint = 0
        for shift in range(0, 56, 7):
            b = self.byte()
            uint |= (b & 127) << shift
            if b < 128:
                return uint

        uint |= self.byte() << 56
        return uint

    def int64(self):
        v = self.uint64()
        return ~(v >> 1) if v & 1 else v >> 1

    def float(self):
        b = self.byte()
        if b == 0:
            return 0.0

        bits = b | self.byte() << 8 | self.byte() << 16 | self.byte() << 24
        bits = (bits << 23) | (bits >> 9)

        return ctypes.c_float.from_buffer(ctypes.c_uint32(bits)).value

    def int(self):
        v = self.uint()
        return ~(v >> 1) if v & 1 else v >> 1

    def string(self):
        string = ""
        decoder = codecs.lookup("utf8").incrementaldecoder()
        while not (string and string[-1] == "\x00"):
            ch = ""
            while not ch:
                ch = decoder.decode(self._reader.read(1))
            string += ch

        return string[:-1]


class KiwiSchema:
    def __init__(self, reader):
        kw = KiwiReader(reader)

        self.types = []
        for _ in range(kw.uint()):
            name = kw.string()
            kind = kw.byte()

            fields = OrderedDict()
            for _ in range(kw.uint()):
                field = KiwiSchema._decode_field(kw)

                fields[field["value"]] = field

            self.types.append({"name": name, "kind": kind, "fields": fields})

    def _decode_field(kw):
        return {
            "name": kw.string(),
            "type": kw.int(),
            "array": kw.bool(),
            "value": kw.uint(),
        }


class KiwiDecoder:
    TYPES = ["bool", "byte", "int", "uint", "float", "string", "int64", "uint64"]
    KINDS = ["ENUM", "STRUCT", "MESSAGE"]

    def __init__(self, schema, type_converters):
        self.schema = schema
        self.type_converters = type_converters

    def decode(self, reader, root):
        kw = KiwiReader(reader)
        root_type = [t for t in self.schema.types if t["name"] == root][0]
        return self._decode_message(kw, root_type)

    def _decode_message(self, kw, type):
        obj = {}
        while (fid := kw.uint()) != 0:
            field = type["fields"][fid]
            ftype = field["type"]

            obj[field["name"]] = self._decode_type(kw, ftype, field["array"])

        return obj

    def _decode_struct(self, kw, type):
        return {
            f["name"]: self._decode_type(kw, f["type"], f["array"])
            for f in type["fields"].values()
        }

    def _decode_enum(self, kw, type):
        value = kw.uint()
        return type["fields"][value]["name"]

    def _decode_type(self, kw, type_id, array):
        obj = self._decode_type_inner(kw, type_id, array)

        type_converter = self.type_converters.get(self.schema.types[type_id]["name"])
        if not array and type_converter:
            obj = type_converter(obj)

        return obj

    def _decode_type_inner(self, kw, type_id, array):
        if array:
            return [self._decode_type(kw, type_id, False) for i in range(kw.uint())]

        if type_id < 0:
            primitive = self.TYPES[~type_id]
            return kw.__getattribute__(primitive)()
        else:
            type = self.schema.types[type_id]
            match type["kind"]:
                case 0:
                    return self._decode_enum(kw, type)
                case 1:
                    return self._decode_struct(kw, type)
                case 2:
                    return self._decode_message(kw, type)
                case other:
                    raise "Unknown"


# `zstd` data will start with a magic number frame
# the value of which is `0xfd2fb528`
ZSTD_MAGIC_NUMBER = b"\x28\xb5\x2f\xfd"


def _read_segment(reader):
    segment_header = reader.read(4)
    size = struct.unpack("<I", segment_header)[0]
    compressed = reader.read(size)

    # Check to see if the first four bytes are the zstd magic number.
    # If so we need to use zstd to decompress, not zlib
    if compressed.startswith(ZSTD_MAGIC_NUMBER):
        return io.BytesIO(zstd.decompress(compressed))
    else:
        return io.BytesIO(zlib.decompress(compressed, wbits=-15))


def read_schema(reader):
    """Read the file header and the kiwi schema embedded in a fig file.

    Returns the fig version and the schema, leaving the reader at the data segment.
    """
    header = reader.read(12)
    fig_version = struct.unpack("<I", header[8:12])[0]

    return fig_version, KiwiSchema(_read_segment(reader))


def decode(reader, type_converters):
    MIN_SUPPORTED_VERSIONS = 15
    MAX_SUPPORTED_VERSION = 110

    fig_version, schema = read_schema(reader)
    if fig_version < MIN_SUPPORTED_VERSIONS:
        raise Exception(
            f"[FIG002] The .fig file has version {fig_version} which is older than the minimum supported ({MIN_SUPPORTED_VERSIONS}). Cannot convert"
        )
    elif fig_version > MAX_SUPPORTED_VERSION:
        logging.info(
            f"[FIG001] The .fig file has version {fig_version} which is newer than the maximum supported ({MAX_SUPPORTED_VERSION}). Some new properties may not be correctly converted"
        )

    data = _read_segment(reader)

    return KiwiDecoder(schema, type_converters).decode(data, "Message")
