"""Compatibility alias of gpt_support for test_gpt_council_rounds.py (#664): the council fixtures live in gpt_support."""
from __future__ import annotations

from gpt_support import DIGESTS, MEMBERS, MODEL_OF, QUESTION, REPLY_OF, CouncilFixture, digest
from test_work_roles_gemini import PLANNING_MODEL

__all__ = ["CouncilFixture", "DIGESTS", "MEMBERS", "MODEL_OF", "PLANNING_MODEL", "QUESTION", "REPLY_OF", "digest"]
