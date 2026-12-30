def normalize_caller_phone(value: str) -> str:
    phone_part = value.rsplit("+", maxsplit=1)[-1]
    return "".join(character for character in phone_part if character.isdigit())
