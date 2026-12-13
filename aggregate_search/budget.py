"""Whole response limits are applied to the model-facing text, including markup."""
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import tempfile


# Match tiktoken_ext.openai_public.o200k_base and tiktoken.load.read_file_cached.
# Never ask get_encoding() to populate a missing or damaged cache.
_O200K_URL = b"https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"
_O200K_HASH = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"


def _cache_dir() -> str:
    for name in ("TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR"):
        if name in os.environ:
            return os.environ[name]
    return os.path.join(tempfile.gettempdir(), "data-gym-cache")


@lru_cache(maxsize=1)
def _cached_encoder(directory: str):
    if not directory:
        return None
    try:
        path = Path(directory) / hashlib.sha1(_O200K_URL, usedforsecurity=False).hexdigest()
        if not path.is_file() or path.stat().st_size != 3_613_922:
            return None
        if hashlib.sha256(path.read_bytes()).hexdigest() != _O200K_HASH:
            return None
        import tiktoken
        return tiktoken.get_encoding("o200k_base")
    except (ImportError, OSError, ValueError, RuntimeError):
        return None


@dataclass(frozen=True)
class ResponseBudget:
    max_bytes: int
    max_tokens: int = 0

    def fits(self, text: str) -> bool:
        size = len(text.encode("utf-8"))
        if size > self.max_bytes:
            return False
        # Every ordinary byte-level BPE token consumes at least one byte.
        if not self.max_tokens or size <= self.max_tokens:
            return True
        encoder = _cached_encoder(_cache_dir())
        return encoder is not None and len(encoder.encode_ordinary(text)) <= self.max_tokens
