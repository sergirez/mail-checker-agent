"""Симметричное шифрование паролей почты (Fernet)."""
from __future__ import annotations

from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken


class SecretError(RuntimeError):
    """Не удалось зашифровать/расшифровать секрет."""


class SecretBox:
    """Хранит ключ в файле (600) или берёт его из переменной окружения."""

    def __init__(self, key_file: Path, env_key: str = "") -> None:
        env_key = (env_key or "").strip()
        if env_key:
            try:
                self._fernet = Fernet(env_key.encode())
            except (ValueError, TypeError) as exc:
                raise SecretError(
                    "Некорректный SECRET_KEY: ожидается ключ Fernet (base64, 32 байта)."
                ) from exc
            return

        key_file = Path(key_file)
        key_file.parent.mkdir(parents=True, exist_ok=True)
        if not key_file.exists():
            key_file.write_bytes(Fernet.generate_key())
            try:
                key_file.chmod(0o600)
            except OSError:
                # Windows/некоторые ФС не поддерживают chmod — не критично.
                pass
        key = key_file.read_bytes().strip()
        try:
            self._fernet = Fernet(key)
        except (ValueError, TypeError) as exc:
            raise SecretError(f"Файл ключа повреждён: {key_file}") from exc

    def encrypt(self, value: str) -> str:
        return self._fernet.encrypt(value.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str) -> str:
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError, UnicodeDecodeError) as exc:
            raise SecretError(
                "Не удалось расшифровать пароль почты. Введите пароль заново "
                "в «⚙️ Настройки»."
            ) from exc
