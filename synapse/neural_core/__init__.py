"""Experimental own hybrid neural core (ACA stage 1 research prototype).

This package is a from-scratch, byte-level miniature hybrid language model with
Transformer attention, a gated recurrent/SSM-style state mixer, sparse
Mixture-of-Experts, a value head and an auxiliary world-state prediction head.
It is trained only through an owner-approved candidate lifecycle from verified
user interactions; it is never activated or promoted automatically.

Importing this package does not require torch. Model/trainer modules import
torch lazily when used; configuration/tokenizer/registry/corpus helpers are
stdlib-only so status APIs work in base installs.
"""

from __future__ import annotations

from synapse.neural_core.config import (
    CoreConfig,
    DEFAULT_CORE_CONFIG,
    TINY_CORE_CONFIG,
    PROTOCOL_VERSION,
)
from synapse.neural_core.tokenizer import (
    BOS_ID,
    EOS_ID,
    PAD_ID,
    VOCAB_SIZE,
    ByteTokenizer,
)

__all__ = [
    "BOS_ID",
    "ByteTokenizer",
    "CoreConfig",
    "DEFAULT_CORE_CONFIG",
    "EOS_ID",
    "PAD_ID",
    "PROTOCOL_VERSION",
    "TINY_CORE_CONFIG",
    "VOCAB_SIZE",
]
