from datetime import timezone


def rfc3339(value, *, fractional=False):
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    local = value.astimezone()
    result = local.strftime("%Y-%m-%dT%H:%M:%S")
    if fractional and local.microsecond:
        result += f".{local.microsecond:06d}".rstrip("0")
    offset = local.strftime("%z")
    return result + ("Z" if offset == "+0000" else f"{offset[:3]}:{offset[3:5]}")
