"""Session-local playback scaling using integer percentages."""

DEFAULT_OUTPUT_PERCENT = 100


def validate_output_channel(channel: object) -> str:
    if channel not in ("A", "B"):
        raise ValueError("请选择 A 或 B 通道")
    return channel


def validate_output_percent(percent: object) -> int:
    if type(percent) is not int or not 50 <= percent <= 150 or percent % 5:
        raise ValueError("输出倍数须在 0.50× 到 1.50× 之间，每格 0.05×")
    return percent


def scaled_strength(strength: int, percent: int) -> int:
    product = strength * percent
    return (product + (99 if percent > DEFAULT_OUTPUT_PERCENT else 0)) // 100
