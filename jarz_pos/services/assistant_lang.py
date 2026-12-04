"""Reply language of the Staff Assistant (Version 9): English or Egyptian Arabic.

The language of a reply is the language of the person's message: Latin letters in the majority -> English,
Arabic letters -> Arabic, a mix -> the majority. A request with no words (a photo only, the Briefing button)
uses the ``lang`` the app sent from its locale, else the Frappe user's language, else Arabic.

Everything the assistant itself writes reads the current language through ``current()``, which is a context
variable set with ``use(lang)`` around a request: functions called without it (tests, other callers) keep
writing Arabic, exactly as before Version 9. A person's own words (item names, notes, task titles) are never
translated.
"""

from __future__ import annotations

import contextlib
import contextvars
import re
from collections.abc import Iterator
from typing import Any

LANGS = ("en", "ar")
DEFAULT = "ar"

_ARABIC = re.compile("[؀-ۿݐ-ݿࢠ-ࣿﭐ-﷿ﹰ-﻿]")
_LATIN = re.compile("[A-Za-zÀ-ɏ]")

_current: contextvars.ContextVar[str] = contextvars.ContextVar("jarz_assistant_lang", default=DEFAULT)


def normalize(value: Any) -> str | None:
	"""``"en"`` / ``"ar"`` for ``en``, ``en-US``, ``EN_us``, ``ar-EG`` ...; ``None`` for anything else."""
	code = str(value or "").strip().lower().replace("_", "-").split("-", 1)[0]
	return code if code in LANGS else None


_NOISE = re.compile(r"https?://\S+|www\.\S+|[@#]\S+")


def detect(text: Any) -> str | None:
	"""The language of ``text`` by its WORDS, weighted to Arabic; ``None`` when undecided.

	Staff write Arabic sentences with English item names ("عملنا 40 Blueberry Medium"), links and times ("7pm"):
	Arabic script also drops short vowels, so counting letters would call those English. URLs, @handles and #tags
	are ignored; a message is Arabic when it has 2+ Arabic words or Arabic is at least 30% of its words.
	"""
	words = _NOISE.sub(" ", str(text or "")).split()
	arabic = sum(1 for w in words if _ARABIC.search(w))
	latin = sum(1 for w in words if not _ARABIC.search(w) and _LATIN.search(w))
	if not arabic and not latin:
		return None
	if arabic >= 2 or arabic >= 0.3 * (arabic + latin):
		return "ar"
	return "en"


def user_language(user: str | None) -> str | None:
	"""The language of the Frappe user's profile (``en`` / ``ar``), else ``None``."""
	if not user:
		return None
	try:
		import frappe

		return normalize(frappe.db.get_value("User", user, "language"))
	except Exception:
		return None


def resolve(text: Any = None, hint: Any = None, user: str | None = None) -> str:
	"""The reply language: the words, else the app's ``hint``, else the user's profile, else Arabic."""
	return detect(text) or normalize(hint) or user_language(user) or DEFAULT


def current() -> str:
	return _current.get()


def is_en() -> bool:
	return _current.get() == "en"


@contextlib.contextmanager
def use(lang: Any) -> Iterator[str]:
	"""Write replies in ``lang`` (``en`` / ``ar``, anything else = Arabic) inside the block."""
	token = _current.set(normalize(lang) or DEFAULT)
	try:
		yield _current.get()
	finally:
		_current.reset(token)


def pick(ar: str, en: str, lang: str | None = None) -> str:
	"""``ar`` or ``en`` by the current (or given) language."""
	return en if (lang or _current.get()) == "en" else ar


#: The paragraph the model gets when the reply must be English (nothing is added for Arabic).
PROMPT_EN = (
	"Reply language: ENGLISH. Write `say`, `ask_back`, `answer`, `transcript_note` and every other sentence you "
	"author in plain English, even where the rules above show Arabic example phrases (translate them: "
	"«أي فرع؟» = \"Which branch?\"). Keep draft values exactly as the person said them: item names, "
	"supplier and customer names, notes, task titles and reasons are never translated. Item names are matched to "
	"the catalog in English or Arabic (\"40 medium mango\" = 40 of the Mango Medium jar)."
)

#: The same for the question-answering model (assistant_ask).
ASK_EN = (
	"Answer in ENGLISH (the answer, the `say` line and every row label), even where the rules above show Arabic "
	"phrases. Keep item, supplier, customer and employee names as the system has them."
)
