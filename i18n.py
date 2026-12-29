import json
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_LANG = os.getenv("BOT_LANG", "fr")
FALLBACK_CHAIN = ["en", "fr"]
SUPPORTED_LANGS = ["fr", "en", "ar", "pt", "es"]

TRANSLATIONS: dict[str, dict[str, str]] = {}


def load_translations() -> None:
    """(Re)charge toutes les locales disponibles."""
    TRANSLATIONS.clear()
    base = os.path.dirname(os.path.abspath(__file__))
    for lang in SUPPORTED_LANGS:
        path = os.path.join(base, "locales", f"{lang}.json")
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError(f"{path}: root must be an object")
            TRANSLATIONS[lang] = data
        except FileNotFoundError:
            logger.warning("Locale manquante : %s", path)
        except json.JSONDecodeError as e:
            logger.error("JSON invalide dans %s : %s", path, e)


load_translations()


class _SafeDict(dict):
    """Laisse les placeholders inconnus intacts au lieu de lever KeyError."""
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def t(key: str, lang: str = DEFAULT_LANG, **kwargs: Any) -> str:
    """Traduit une clé avec fallback en cascade (lang → en → fr → clé brute)."""
    text = None
    for candidate in (lang, *FALLBACK_CHAIN):
        if candidate in TRANSLATIONS:
            value = TRANSLATIONS[candidate].get(key)
            if value is not None:
                text = value
                break
    if text is None:
        return key
    if not kwargs:
        return text
    try:
        return text.format_map(_SafeDict(kwargs))
    except (ValueError, IndexError) as e:
        logger.warning("Format invalide pour %r (%s) : %s", key, lang, e)
        return text


def _lang_from_code(code: str | None) -> str:
    code = (code or DEFAULT_LANG).lower()[:2]
    return code if code in TRANSLATIONS else DEFAULT_LANG


def lang_from_user(user: Any) -> str:
    if user is None:
        return DEFAULT_LANG
    return _lang_from_code(getattr(user, "language_code", None))


def get_user_lang(update: Any) -> str:
    user = getattr(update, "effective_user", None)
    return lang_from_user(user)


def reload_translations() -> None:
    load_translations()
