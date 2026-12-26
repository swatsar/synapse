"""Byte-level tokenizer for the experimental own neural core.

Byte tokens 0..255 preserve arbitrary UTF-8 text (Russian, code, punctuation)
without a pretrained vocabulary or external dependency. Three special tokens
cover padding/BOS/EOS. This is deliberately small and fully deterministic.
"""

from __future__ import annotations

PROTOCOL_VERSION = "1.0"

PAD_ID = 256
BOS_ID = 257
EOS_ID = 258
VOCAB_SIZE = 259


class ByteTokenizer:
    """Deterministic UTF-8 byte tokenizer with BOS/EOS/PAD specials."""

    vocab_size: int = VOCAB_SIZE

    def encode(
        self,
        text: str,
        *,
        add_bos: bool = True,
        add_eos: bool = True,
        max_length: int | None = None,
    ) -> list[int]:
        raw = str(text or "").encode("utf-8")
        ids: list[int] = []
        if add_bos:
            ids.append(BOS_ID)
        ids.extend(raw)
        if add_eos:
            ids.append(EOS_ID)
        if max_length is not None:
            limit = int(max_length)
            if limit < 1:
                raise ValueError("max_length must be positive")
            if len(ids) > limit:
                if add_eos and limit >= 2:
                    ids = ids[: limit - 1] + [EOS_ID]
                else:
                    ids = ids[:limit]
        return ids

    def decode(self, ids: list[int] | tuple[int, ...], *, skip_special: bool = True) -> str:
        data = bytearray()
        for raw in ids:
            value = int(raw)
            if 0 <= value < 256:
                data.append(value)
            elif not skip_special:
                if value == PAD_ID:
                    data.extend(b"<pad>")
                elif value == BOS_ID:
                    data.extend(b"<bos>")
                elif value == EOS_ID:
                    data.extend(b"<eos>")
        return bytes(data).decode("utf-8", errors="replace")

    def __len__(self) -> int:
        return VOCAB_SIZE


__all__ = [
    "BOS_ID",
    "ByteTokenizer",
    "EOS_ID",
    "PAD_ID",
    "PROTOCOL_VERSION",
    "VOCAB_SIZE",
]
