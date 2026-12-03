"""Recognize explicitly labeled phone fields without guessing ownership."""

import re

_MOBILE = (
    r"(?<!\w)(?:mobile(?:\s+phone)?|cell(?:\s*phone)?)(?!\w)"
    r"|هاتف\s+(?:متحرك|جوال)|携帯(?:電話)?"
)
_PHONE = r"(?<!\w)(?:telephone|phone|tel)(?!\w)|تليفون|هاتف|電話番号"
_CONTACT_LABEL = re.compile(rf"(?P<mobile>{_MOBILE})|(?P<phone>{_PHONE})", re.I)
_CONTACT_QUERY = re.compile(rf"{_MOBILE}|{_PHONE}|(?<!\w)contact\s+number(?!\w)", re.I)
_FIELD_PREFIX = re.compile(r"^(?:[\s.|:：#*]|no\b\.?|number\b|番号)+", re.I)
_NUMBER = re.compile(r"^(\+?\d[\d(). \-–]{5,23}\d)(?![\w-])")


def asks_for_phone(question: str) -> bool:
    return _CONTACT_QUERY.search(question) is not None


def asks_for_mobile(question: str) -> bool:
    return re.search(_MOBILE, question, re.I) is not None


def labeled_phone_fields(text: str) -> dict[str, list[str]]:
    """Read complete phone values next to a label, including split OCR table rows."""
    fields: dict[str, list[str]] = {}
    lines = text.splitlines()
    for index, line in enumerate(lines):
        labels = list(_CONTACT_LABEL.finditer(line))
        for position, label in enumerate(labels):
            end = (
                labels[position + 1].start()
                if position + 1 < len(labels)
                else len(line)
            )
            value_text = _FIELD_PREFIX.sub("", line[label.end() : end])
            if not value_text:
                if position + 1 == len(labels) and index + 1 < len(lines):
                    value_text = _FIELD_PREFIX.sub("", lines[index + 1]).rstrip(" |*")
                match = _NUMBER.fullmatch(value_text)
            else:
                match = _NUMBER.match(value_text)
            if match is None:
                continue
            number = match.group(1)
            if not 7 <= sum(char.isdecimal() for char in number) <= 15:
                continue
            kind = label.lastgroup
            if kind is not None:
                values = fields.setdefault(kind, [])
                if number not in values:
                    values.append(number)
    return fields
