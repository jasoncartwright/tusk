from django import template

register = template.Library()


@register.filter
def rows(value):
    """'1 row', '12,345 rows'."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return ""
    return f"{n:,} row" if n == 1 else f"{n:,} rows"


@register.filter
def thousands(value):
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return ""
