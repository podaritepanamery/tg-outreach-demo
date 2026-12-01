"""Исходы отправки, которые движок обрабатывает по-разному."""


class Skip(Exception):
    """Этой компании написать нельзя (нет Telegram, канал, бот, закрытая личка) — берём следующую."""


class FloodWait(Exception):
    """Telegram просит подождать N секунд — аккаунт на паузу, компания остаётся в очереди."""

    def __init__(self, seconds: int):
        super().__init__(f"FloodWait {seconds} с")
        self.seconds = seconds


class AccountLimited(Exception):
    """Telegram ограничил аккаунт (спам-блок) — аккаунт на долгую паузу, руководителю сообщение."""

    def __init__(self, reason: str, hours: int = 72):
        super().__init__(reason)
        self.hours = hours
