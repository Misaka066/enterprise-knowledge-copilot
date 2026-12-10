"""Dev split: topics D01–D14 (see corpus_dev_a.py and corpus_dev_b.py)."""

from __future__ import annotations

from corpus_dev_a import TOPICS as _FIRST
from corpus_dev_b import TOPICS as _SECOND

TOPICS = [*_FIRST, *_SECOND]
