"""Whole response limits are applied to the model-facing text, including markup."""
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import stat
import tempfile
from threading import Lock


# Match tiktoken_ext.openai_public.o200k_base and tiktoken.load.read_file_cached.
# Never ask get_encoding() to populate a missing or damaged cache.
_O200K_URL = b"https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"
_O200K_HASH = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"


def _cache_dir() -> str:
    for name in ("TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR"):
        if name in os.environ:
            return os.environ[name]
    return os.path.join(tempfile.gettempdir(), "data-gym-cache")


_VOCAB_FILE = hashlib.sha1(_O200K_URL, usedforsecurity=False).hexdigest()
_ENCODER_LOCK = Lock()
# A loaded encoder remains usable after the temporary vocabulary file disappears.
# Store only successes. A miss must not outlive a subsequent prewarm or installation.
_ready = None


def _encoder_state(directory: str):
    """Return the encoder and its version, or a safe, path-free failure reason."""
    global _ready
    if not directory:
        return None, "词表缓存目录已禁用"
    with _ENCODER_LOCK:
        if _ready is not None and _ready[0] == directory:
            return _ready[1]
        path = Path(directory) / _VOCAB_FILE
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != 3_613_922:
                return None, "词表校验失败"
            import tiktoken
            if hashlib.sha256(path.read_bytes()).hexdigest() != _O200K_HASH:
                return None, "词表校验失败"
            # Check the loader's actual cache location again before handing off.
            if directory != _cache_dir() or not path.is_file():
                return None, "词表目录或文件已变化"
            encoder = tiktoken.get_encoding("o200k_base")
            if encoder is None:
                return None, "分词器不可用"
            version = getattr(tiktoken, "__version__", None)
            if not version:
                from importlib import metadata
                version = metadata.version("tiktoken")
        except FileNotFoundError:
            return None, "本地词表缺失"
        except ImportError:
            return None, "tiktoken 未安装或不可用"
        except (OSError, ValueError, RuntimeError, AttributeError):
            return None, "分词器或词表加载失败"
        _ready = (directory, (encoder, version))
        return _ready[1]


def _cached_encoder(directory: str):
    return _encoder_state(directory)[0]


def tokenizer_status(max_bytes: int, max_tokens: int) -> str:
    """Describe the active limits without importing the optional library if disabled."""
    limits = f"完整返回上限 {max_bytes} 字节"
    if not max_tokens:
        return limits + "，Token 限制未开启。"
    limits += f" / {max_tokens} tokens"
    encoder, detail = _encoder_state(_cache_dir())
    if encoder is not None:
        return f"{limits}。tiktoken {detail}，o200k_base 已就绪，精确 Token 计数。"
    return (f"{limits}。⚠ o200k_base 未就绪（{detail}），已降级为 UTF-8 字节保守计数，"
            f"实际上限 {min(max_bytes, max_tokens)} 字节。")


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
