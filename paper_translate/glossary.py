"""User supplied terms that must survive translation unchanged."""

import re
from pathlib import Path


def normalize_terms(values):
    """Normalize terms from config, CLI or a text box while preserving order."""
    output = []
    seen = set()
    for value in values or ():
        if not isinstance(value, str):
            continue
        for term in re.split(r"[,;\n\r]+", value):
            term = term.strip()
            if term and term not in seen:
                seen.add(term)
                output.append(term)
    return output


def read_files(paths):
    terms = []
    for value in paths or ():
        path = Path(value).expanduser()
        if not path.is_file():
            raise ValueError(f"热词文件不存在：{path}")
        try:
            terms.append(path.read_text(encoding="utf-8-sig"))
        except UnicodeDecodeError as error:
            raise ValueError(f"热词文件不是 UTF-8：{path}") from error
    return normalize_terms(terms)


def merge(*sources):
    return normalize_terms([term for source in sources for term in (source or [])])
