import re
from collections.abc import Iterator


PARAMETER_REFERENCE = re.compile(
    r"(?<!\{)\{\{\s*params\.([\w-]+(?:\.[\w-]+)*)\s*\}\}(?!\})"
)


def literal_spans(text: str, *, interpolate_params: bool) -> Iterator[tuple[int, int]]:
    """Yield the ranges where proof syntax can occur outside parameter references."""
    start = 0
    if interpolate_params:
        for match in PARAMETER_REFERENCE.finditer(text):
            yield start, match.start()
            start = match.end()
    yield start, len(text)
