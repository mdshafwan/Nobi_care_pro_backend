import random
import string
from datetime import datetime


def get_current_time_str() -> str:
    """Returns time formatted as '09:42 AM'"""
    return datetime.now().strftime("%I:%M %p")


def get_current_date_str() -> str:
    """Returns date formatted as '2025-02-16'"""
    return datetime.now().strftime("%Y-%m-%d")


def generate_mrn() -> str:
    """Generates institutional MRN: e.g. MRN-459220"""
    digits = "".join(random.choices(string.digits, k=6))
    return f"MRN-{digits}"


def generate_request_id() -> str:
    """Generates token request ID: e.g. REQ-104928"""
    digits = "".join(random.choices(string.digits, k=6))
    return f"REQ-{digits}"


def generate_queue_id() -> str:
    """Generates queue ID: e.g. Q-104"""
    digits = "".join(random.choices(string.digits, k=3))
    return f"Q-{digits}"


def generate_token_number(seq_num: int) -> str:
    """Generates daily token number: e.g. TK-101, TK-102"""
    return f"TK-{100 + seq_num}"


def generate_tx_id() -> str:
    """Generates transaction ID: e.g. TX-48291"""
    digits = "".join(random.choices(string.digits, k=5))
    return f"TX-{digits}"