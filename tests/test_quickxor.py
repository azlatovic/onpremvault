"""quickXorHash against a direct version of the published algorithm."""

import base64
import random

import pytest

from onpremvault.sharepoint.quickxor import EMPTY, QuickXorHash


def by_definition(data: bytes) -> str:
    """Byte i goes to bit 11 * i, wrapping around at 160; the length goes into the last 8 bytes."""
    bits = [0] * 160
    for i, byte in enumerate(data):
        for bit in range(8):
            bits[(11 * i + bit) % 160] ^= byte >> bit & 1
    result = bytearray(sum(bits[8 * n + bit] << bit for bit in range(8)) for n in range(20))
    for i, byte in enumerate(len(data).to_bytes(8, "little")):
        result[12 + i] ^= byte
    return base64.b64encode(result).decode()


def quickxor(*chunks: bytes) -> str:
    digest = QuickXorHash()
    for chunk in chunks:
        digest.update(chunk)
    return digest.digest()


def test_empty_content() -> None:
    assert quickxor() == quickxor(b"") == EMPTY == base64.b64encode(bytes(20)).decode()


@pytest.mark.parametrize("size", [1, 8, 14, 15, 19, 20, 21, 159, 160, 161, 320, 1000, 5003])
def test_in_one_piece(size: int) -> None:
    data = random.Random(size).randbytes(size)
    assert quickxor(data) == by_definition(data)
    assert quickxor(b"\xff" * size) == by_definition(b"\xff" * size)


@pytest.mark.parametrize("seed", range(20))
def test_in_random_pieces(seed: int) -> None:
    rng = random.Random(seed)
    data = rng.randbytes(20_000)
    chunks, start = [], 0
    while start < len(data):
        size = rng.choice([1, 7, 159, 160, 161, 4096])
        chunks.append(data[start : start + size])
        start += size
    assert quickxor(*chunks) == by_definition(data)


def test_order_and_length_matter() -> None:
    assert len({quickxor(data) for data in (b"ab", b"ba", b"ab\0", b"\0ab", b"\0" * 9)}) == 5
