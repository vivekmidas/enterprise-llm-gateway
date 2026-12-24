# app/core/security.py
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, InvalidHash

# Global Argon2id hasher (argon2-cffi measures memory_cost in KiB, NOT MiB).
# Policy: OWASP floor memory_cost >= 19456 KiB; repo default 65536 KiB (64 MiB).
argon2_ph = PasswordHasher(
    time_cost=2,
    memory_cost=65536,  # 64 MiB (in KiB)
    parallelism=4,
    hash_len=32,
    salt_len=16,
    encoding="utf-8"
)

def get_password_hash(password: str) -> str:
    """Hash password using Argon2id (recommended for new projects)."""
    return argon2_ph.hash(password.strip())

def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify password against hash."""
    try:
        return argon2_ph.verify(hashed_password, plain_password.strip())
    except (VerifyMismatchError, InvalidHash):
        return False
    