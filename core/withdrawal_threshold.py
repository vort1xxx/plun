"""Policy for the scheduled withdrawal balance threshold."""
import re
from decimal import Decimal

MIN_THRESHOLD_RUB = 500
DEFAULT_THRESHOLD_RUB = 1000
MAX_THRESHOLD_RUB = 999_999_999


def validate_threshold_rub(value):
    if type(value) is not int or not MIN_THRESHOLD_RUB <= value <= MAX_THRESHOLD_RUB:
        raise ValueError("Введи целое число от 500 до 999 999 999 ₽.")
    return value


def parse_threshold_rub(raw):
    text = raw.strip()
    if not re.fullmatch(r"[0-9]{1,9}", text):
        raise ValueError("Введи целое число от 500 до 999 999 999 ₽.")
    return validate_threshold_rub(int(text))


def can_auto_withdraw(balance, threshold):
    threshold = validate_threshold_rub(threshold)
    if type(balance) not in (int, float, Decimal):
        return False
    amount = Decimal(str(balance))
    return amount.is_finite() and amount > threshold
