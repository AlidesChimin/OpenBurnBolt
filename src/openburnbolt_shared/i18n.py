# SPDX-License-Identifier: GPL-3.0-or-later
"""Internationalization helper (pt_BR default, gettext-ready for future locales)."""

from __future__ import annotations

import gettext
import locale
import os
from pathlib import Path

DOMAIN = "openburnbolt"
DEFAULT_LOCALE_DIR = Path(__file__).resolve().parent / "locale"

_translation: gettext.NullTranslations = gettext.NullTranslations()


def setup_i18n(locale_dir: Path | None = None, languages: list[str] | None = None) -> None:
    """Initialize gettext catalog; falls back cleanly to Brazilian Portuguese strings."""
    global _translation
    loc_dir = locale_dir or DEFAULT_LOCALE_DIR
    if languages is None:
        env_lang = os.environ.get("OPENBURNBOLT_LANG")
        if env_lang:
            languages = [env_lang]
        else:
            try:
                sys_lang, _ = locale.getlocale()
                languages = [sys_lang] if sys_lang else ["pt_BR"]
            except Exception:
                languages = ["pt_BR"]
    try:
        _translation = gettext.translation(
            DOMAIN,
            localedir=str(loc_dir),
            languages=languages,
            fallback=True,
        )
    except Exception:
        _translation = gettext.NullTranslations()


def _(message: str) -> str:
    """Translate a UI or error message (source strings are pt_BR)."""
    return _translation.gettext(message)


def ngettext(singular: str, plural: str, n: int) -> str:
    """Translate singular/plural messages."""
    return _translation.ngettext(singular, plural, n)


setup_i18n()
