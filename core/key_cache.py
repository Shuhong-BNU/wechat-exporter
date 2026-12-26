"""Read the existing local exporter cache without modifying it."""
import json
import os
from typing import Dict, Optional

from . import constants


class MissingCacheError(Exception):
    pass


def load_cached_keys() -> Dict[str, str]:
    """Load the cached ``{salt_hex_or_"*": key_hex}`` map; ``{}`` if absent/bad."""
    path = os.path.expanduser(constants.KEY_CACHE)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    # Coerce to str->str and drop anything that is not a string pair.
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}


IMAGE_KEY_NAME = "_image_aes"
IMAGE_XOR_NAME = "_image_xor"


def load_image_key() -> Optional[str]:
    return load_cached_keys().get(IMAGE_KEY_NAME)


def load_image_xor() -> Optional[int]:
    v = load_cached_keys().get(IMAGE_XOR_NAME)
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None
