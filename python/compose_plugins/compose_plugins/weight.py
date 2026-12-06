"""The weight of a message of a child: one budget, in the unit that memory is paid in.

Every limit on a line counts bytes on the wire, and memory is paid in decoded objects: a line
of 256 KiB that is a list of ``{}`` is held as 6 MiB. So one rule holds for every message that
a child sends and the host would keep or publish: the *decoded weight* of the message, an
estimate of what its objects take in memory, is at most ``MESSAGE_WEIGHT_MAX``. It is checked
twice, before anything is kept or published:

* :func:`too_heavy_unparsed`, on the raw line before ``json.loads``: counts four bytes at C
  speed. The count is at the same time an upper bound of the nodes outside strings and a LOWER
  bound of the weight (each counted byte is a node of at least ``NODE`` or a character of a
  text, which weighs at least 1), so a line that is over budget by its count is over budget,
  and is refused without a parse; a right message is never refused by it.
* :func:`has_long_digit_run`, on the raw line, also before the parse: an int of thousands of digits
  costs a quadratic time in the parse, with the GIL held, though the count above sees one comma;
* :func:`weight`, exactly, on what the parse made.

The host bus keeps up to ``ComposeIOBus._log_limit`` (1,000) messages and the last value of each
name, so what a child can make it hold is bounded by the number of messages times this budget,
not by the size of a line.
"""
from __future__ import annotations

#: the most that one message of a child may weigh, in bytes of memory (a right frame is under
#: 300 nodes, about 20 kB)
MESSAGE_WEIGHT_MAX = 64 * 1024

#: what the objects of a parse take, a place in the list or dict that holds them included: the
#: WORST that any supported Python (3.10 and later) takes, measured with ``tracemalloc`` and with
#: the allocator's own classes of 16 bytes on 3.9 to 3.14 (``held / weight`` is at most 1.0 for
#: each shape of the tests), so the weight is an upper bound of what a parse holds, not an
#: estimate to within a tenth. A text is priced by its worst storage: the header of one that is
#: not ASCII is bigger (72 bytes on 3.10 and 3.11) and it takes up to 4 bytes a character.
CONTAINER = 104       # a list or dict: 56 or 64 bytes, its array of places (32 for one) and its place
DICT_EXTRA = 64       # a dict that is not empty adds this: its table of at least 8 slots
ENTRY = 72            # a place of a dict (hash, key, value, index, and room for the table to grow)
NUMBER = 48           # a float, or an int under 2**30: 24 or 28 bytes rounded to 32, and its place
TEXT = 80             # an ASCII text: 49 bytes rounded to 16 and its place, and a byte for each character
TEXT_WIDE = 104       # a text with a character that is not ASCII, however short: its larger header
WIDE = 4              # a byte for each character of such a text, at most

#: the most digits in a row that a right message holds: ints of 64 bits are 20, the digits of a
#: float as ``repr`` writes it 17. A run of more is refused before the parse: Python takes a
#: quadratic time over an int of thousands of digits, with the GIL held.
DIGITS_MAX = 32
#: the scan for a run goes through a line this many bytes at a time, so that no one call holds
#: the GIL for long (a line may be 16 MiB)
SCAN_CHUNK = 256 * 1024

#: the bytes that make a node: ``[`` and ``{`` (containers), ``,`` (one more element) and ``:``
#: (a value of a dict)
_NODE_BYTES = (b"[", b"{", b",", b":")


def structure_count(raw: bytes, most: "int | None" = None) -> int:
    """How many bytes of *raw* may open or separate a node: at C speed, and no parse. With *most*
    it stops after the first of the four bytes that takes the count above it (the result is then
    above it too), so a line of 16 MiB of ``[]`` is one pass over it, not four."""
    total = 0
    for one in _NODE_BYTES:
        total += raw.count(one)
        if most is not None and total > most:
            break
    return total


_DIGITS = bytes(0x31 if 0x30 <= code <= 0x39 else 0x20 for code in range(256))


def has_long_digit_run(raw: bytes, most: int = DIGITS_MAX) -> bool:
    """Whether *raw* holds more than *most* digits in a row, in a text too (such a line is not
    a right message). C speed, a chunk at a time with its digits mapped to one byte: the scan
    holds a copy of one chunk, not of the line, and the other threads of the host run between
    chunks."""
    run = b"1" * (most + 1)
    for start in range(0, len(raw), SCAN_CHUNK):
        if run in raw[start:start + SCAN_CHUNK + most].translate(_DIGITS):
            return True
    return False


def too_heavy_unparsed(raw: bytes, most: int = MESSAGE_WEIGHT_MAX) -> bool:
    """Whether *raw*, a JSON line, is over *most* by its count alone (see the module text).
    A line that is not is not thereby right: :func:`weight` judges it after its parse."""
    return structure_count(raw, most) > most


def weight(value, most: int = MESSAGE_WEIGHT_MAX) -> int:
    """About what *value*, as ``json.loads`` makes it, takes in memory; it stops counting once
    it is above *most* (the result is then above *most* too), so a huge value costs no more than
    a right one. It does not recurse: a list of 20,000 lists is no problem."""
    size, left = 0, [value]
    while left:
        one = left.pop()
        if isinstance(one, str):
            size += TEXT + len(one) if one.isascii() else TEXT_WIDE + WIDE * len(one)
        elif isinstance(one, dict):
            size += CONTAINER + (DICT_EXTRA + ENTRY * len(one) if one else 0)
            if size <= most:
                left.extend(one)
                left.extend(one.values())
        elif isinstance(one, (list, tuple)):
            size += CONTAINER
            if size <= most:
                left.extend(one)
        elif isinstance(one, int) and not isinstance(one, bool):
            size += NUMBER + 4 * (one.bit_length() // 30 + 1)
        else:
            size += NUMBER
        if size > most:
            return size
    return size


def is_too_heavy(value, most: int = MESSAGE_WEIGHT_MAX) -> bool:
    """Whether *value* weighs more than *most*."""
    return weight(value, most) > most
