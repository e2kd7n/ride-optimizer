"""
Compact route geometry for the analysis result files (#656).

route_groups.json and long_rides.json used to store every route as a
`[[lat, lon], ...]` list. They now store a Google encoded polyline under
`polyline` (precision 5, ~1 m, the same precision as the Strava and Garmin
tracks the routes come from): about 20x smaller on disk and half the peak
memory to load. Readers accept either form, so files written before the
change keep loading until the next analysis rewrites them.
"""

from typing import Any, Dict, List, Sequence, Tuple

import numpy as np
import polyline as _polyline

PRECISION = 5
_SCALE = 10 ** PRECISION


def encode_coords(coords: Sequence[Sequence[float]]) -> str:
    """Encode [(lat, lon), ...] as a polyline string ('' when empty)."""
    if not coords:
        return ''
    return _polyline.encode([(float(p[0]), float(p[1])) for p in coords], PRECISION)


def decode_coords(encoded: str) -> List[Tuple[float, float]]:
    """Decode a polyline to [(lat, lon), ...].

    Vectorised with numpy: the `polyline` package decodes in pure Python,
    which made loading the result files slower than parsing the old JSON
    arrays. Same output as polyline.decode(encoded, 5).
    """
    if not encoded:
        return []
    b = np.frombuffer(encoded.encode('ascii'), dtype=np.uint8).astype(np.int64) - 63
    ends = b < 0x20                                    # last 5-bit chunk of a value
    if b.min() < 0 or b.max() > 0x3F or not ends[-1]:
        raise ValueError('malformed polyline')
    value_id = np.concatenate(([0], np.cumsum(ends)[:-1]))
    starts = np.flatnonzero(np.concatenate(([True], ends[:-1])))
    shift = 5 * (np.arange(b.size) - starts[value_id])
    # bincount sums in float64, exact here: a value has at most 7 chunks (35 bits).
    values = np.bincount(value_id, weights=((b & 0x1F) << shift).astype(np.float64)).astype(np.int64)
    deltas = np.where(values & 1, ~(values >> 1), values >> 1)
    if deltas.size % 2:
        raise ValueError('truncated polyline')
    pts = np.cumsum(deltas.reshape(-1, 2), axis=0) / _SCALE
    return list(zip(pts[:, 0].tolist(), pts[:, 1].tolist()))


def coords_from(data: Dict[str, Any]) -> List[Tuple[float, float]]:
    """A route dict's coordinates, from `polyline` or a legacy `coordinates` list."""
    encoded = data.get('polyline')
    if isinstance(encoded, str):
        return decode_coords(encoded)
    return [tuple(p) for p in data.get('coordinates') or []]
