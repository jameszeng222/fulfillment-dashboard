"""Site-local product lines keyed by platform and shipped SKU."""

from collections import defaultdict
from functools import lru_cache

from openpyxl import load_workbook

from . import core


WORKBOOK = core.ROOT / "reference" / "sku-product-lines.xlsx"


def version():
    try:
        info = WORKBOOK.stat()
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns


@lru_cache(maxsize=2)
def load(stamp):
    if stamp is None:
        return {}
    mapping = defaultdict(set)
    book = load_workbook(WORKBOOK, read_only=True, data_only=True)
    try:
        rows = book["SKU品线清单"].values
        header = next(rows)
        keys = [header.index(name) for name in ("所属平台", "实发SKU", "品线")]
        for row in rows:
            platform, sku, line = (str(row[i]).strip() if row[i] is not None else "" for i in keys)
            if platform and sku and line:
                mapping[platform.upper(), sku.upper()].add(line)
    finally:
        book.close()
    by_line = defaultdict(list)
    for key, lines in mapping.items():
        if len(lines) == 1:
            by_line[next(iter(lines))].append(key)
    return dict(by_line)


def join(stamp, line):
    if not line:
        return "", []
    pairs = load(stamp).get(line, ())
    platforms = [platform for platform, _ in pairs]
    skus = [sku for _, sku in pairs]
    return """SEMI JOIN (SELECT unnest(?::VARCHAR[]) AS platform, unnest(?::VARCHAR[]) AS sku) p
              ON p.platform=upper(trim(o.平台)) AND p.sku=upper(trim(s.sku))""", [platforms, skus]
