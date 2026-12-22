"""Small, strict codec for the Curated v0.18 message subset, not a full FIX engine.

The adapter boundary is Codec.encode / Codec.read -> Message. Replace this module
with the existing codec when its source/API is available. Repeating tags remain
ordered; a plain dict is NOT a FIX message representation.
"""
from dataclasses import dataclass

SOH = b"\x01"
MAX_BODY = 1024 * 1024


class ProtocolError(RuntimeError):
    pass


@dataclass
class Message:
    fields: list

    def get(self, tag, default=None):
        values = [v for t, v in self.fields if t == tag]
        if len(values) > 1:
            raise ProtocolError("ambiguous tag %s; use groups()" % tag)
        return values[0] if values else default

    def require(self, tag):
        value = self.get(tag)
        if value is None:
            raise ProtocolError("missing tag %s" % tag)
        return value

    def groups(self, count_tag, delimiter):
        """Parse a final, non-nested group (W/268, X/268, y/146, normalized N/73).

        Unknown extension fields are retained until the next delimiter. These
        groups must be last in the normalized message body.
        """
        positions = [i for i, (t, _) in enumerate(self.fields) if t == count_tag]
        if len(positions) != 1:
            raise ProtocolError("missing/duplicate group count")
        pos = positions[0]
        count = int(self.fields[pos][1])
        if not 0 <= count <= 10000:
            raise ProtocolError("invalid group count")
        groups = []
        for tag, value in self.fields[pos + 1:]:
            if tag == 10:
                break
            if tag == delimiter:
                groups.append({})
            if not groups or tag in groups[-1]:
                raise ProtocolError("bad group delimiter/duplicate field")
            groups[-1][tag] = value
        if len(groups) != count:
            raise ProtocolError("group count mismatch")
        return groups


class Codec:
    @staticmethod
    def encode(fields):
        if not fields or fields[0][0] != 35:
            raise ProtocolError("MsgType must begin body")
        chunks = []
        for tag, value in fields:
            value = str(value)
            if tag in (8, 9, 10) or int(tag) <= 0:
                raise ProtocolError("invalid body tag")
            if not value or any(c in value for c in ("\x01", "\x00", "\n", "\r")):
                raise ProtocolError("invalid field value")
            chunks.append(str(tag).encode("ascii") + b"=" + value.encode("utf-8") + SOH)
        body = b"".join(chunks)
        if len(body) > MAX_BODY:
            raise ProtocolError("oversized message")
        head = b"8=FIX.4.4\x019=" + str(len(body)).encode("ascii") + SOH
        wire = head + body
        return wire + ("10=%03d\x01" % (sum(wire) % 256)).encode("ascii")

    @staticmethod
    def decode(wire):
        try:
            first = wire.index(SOH)
            second = wire.index(SOH, first + 1)
            if wire[:first] != b"8=FIX.4.4" or not wire[first + 1:second].startswith(b"9="):
                raise ProtocolError("invalid FIX header")
            length = int(wire[first + 3:second])
            if not 0 < length <= MAX_BODY or len(wire) != second + 1 + length + 7:
                raise ProtocolError("BodyLength mismatch")
            trailer = wire[-7:]
            if not trailer.startswith(b"10=") or trailer[-1:] != SOH or not trailer[3:6].isdigit():
                raise ProtocolError("invalid CheckSum field")
            if sum(wire[:-7]) % 256 != int(trailer[3:6]):
                raise ProtocolError("CheckSum mismatch")
            fields = []
            for field in wire[:-1].split(SOH):
                key, value = field.split(b"=", 1)
                if not key.isdigit() or not value:
                    raise ProtocolError("invalid tag/value")
                fields.append((int(key), value.decode("utf-8")))
            if fields[2][0] != 35 or fields[-1][0] != 10:
                raise ProtocolError("invalid field order")
            if any(t in (8, 9, 10) for t, _ in fields[2:-1]):
                raise ProtocolError("embedded header/trailer")
            return Message(fields)
        except (ValueError, UnicodeError, IndexError) as exc:
            raise ProtocolError("malformed FIX frame") from exc

    @staticmethod
    async def read(reader):
        first = await reader.readuntil(SOH)
        second = await reader.readuntil(SOH)
        if first != b"8=FIX.4.4\x01" or not second.startswith(b"9="):
            raise ProtocolError("invalid frame prefix")
        try:
            length = int(second[2:-1])
        except ValueError as exc:
            raise ProtocolError("invalid BodyLength") from exc
        if not 0 < length <= MAX_BODY:
            raise ProtocolError("oversized/empty message")
        return Codec.decode(first + second + await reader.readexactly(length + 7))
