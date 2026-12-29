"""quickXorHash, the only content hash that SharePoint reports for its files.

https://learn.microsoft.com/en-us/onedrive/developer/code-snippets/quickxorhash

Byte number i is rotated left by 11 * i bits within 160 bits, and all of them are combined with
XOR. The rotation repeats every 160 bytes, so whole blocks can first be combined with each other,
which Python's large integers do fast. The length is added at the end.
"""

import base64

_BITS = 160
_BLOCK = 160  # bytes after which the rotation repeats
_MASK = (1 << _BITS) - 1


class QuickXorHash:
    """Computes the hash of content that arrives in pieces."""

    def __init__(self) -> None:
        self._folded = 0
        self._size = 0

    def update(self, data: bytes) -> None:
        offset = self._size % _BLOCK
        self._size += len(data)
        value = int.from_bytes(data, "little") << (8 * offset)
        blocks = -(-(offset + len(data)) // _BLOCK)
        while blocks > 1:  # fold the upper half of the blocks onto the lower one
            blocks = (blocks + 1) // 2
            bits = 8 * _BLOCK * blocks
            value = (value & ((1 << bits) - 1)) ^ (value >> bits)
        self._folded ^= value

    def digest(self) -> str:
        """Return the hash in Base64, as Graph writes it."""
        result = 0
        for number, byte in enumerate(self._folded.to_bytes(_BLOCK, "little")):
            shifted = byte << (11 * number % _BITS)
            result ^= (shifted & _MASK) | (shifted >> _BITS)
        result ^= (self._size << (_BITS - 64)) & _MASK
        return base64.b64encode(result.to_bytes(_BITS // 8, "little")).decode()


EMPTY = QuickXorHash().digest()
