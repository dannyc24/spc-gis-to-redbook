"""High-level pipeline: discover layers, build grids and emit Redbook files."""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .edex import wmo_time_for_data_time
from .gis import DataSource, Feature
from .outlook import (
    OutlookArea,
    OutlookTimes,
    collect_times,
    hatch_ring,
    interior_point,
    is_known_product,
    label_point,
    legend_lines,
    point_in_ring,
    prepare_areas,
    product_id,
    ring_area,
)
from .projection import GridSpec, NorthPolarStereo, build_grid
from .redbook import (
    TextItem,
    VectorRing,
    build_redbook,
    verify_redbook,
)

ALL_LAYERS: Dict[int, List[str]] = {
    1: ["cat", "torn", "hail", "wind"],
    2: ["cat", "torn", "hail", "wind"],
    3: ["cat", "prob"],
    4: ["prob"],
    5: ["prob"],
    6: ["prob"],
    7: ["prob"],
    8: ["prob"],
}

_LAYER_ALIASES = {
    "severe": "prob",
    "probabilistic": "prob",
    "categorical": "cat",
    "tornado": "torn",
    "significant": "sig",
}


@dataclass
class ProductSummary:
    layer: str
    wmo: str
    path: str
    bytes_written: int
    areas: int
    vector_rings: int
    texts: int
    grid: str
    skipped: bool = False


def normalize_layer(layer: str) -> str:
    lower = layer.strip().lower()
    return _LAYER_ALIASES.get(lower, lower)


def expand_layers(source: DataSource, day: int, spec: str) -> List[str]:
    """Expand ``all`` and aliases into a list of physical/logical layers."""
    requested: List[str] = []
    for token in spec.split(","):
        token = token.strip()
        if not token:
            continue
        lower = token.lower()
        if lower == "all":
            requested.extend(ALL_LAYERS.get(day, ALL_LAYERS[1]))
        else:
            requested.append(normalize_layer(lower))
    # Remove duplicates while preserving order.
    result: List[str] = []
    for layer in requested:
        if layer not in result:
            result.append(layer)
    return result


def _empty_with_attrs(layer: str, attrs: Dict[str, str]) -> Feature:
    return Feature(layer=layer, rings=[], attrs=attrs)


def _first_time_attrs(source: DataSource, preferred: Sequence[str]) -> Dict[str, str]:
    for layer in preferred:
        try:
            features = source.layer(layer)
        except (KeyError, ValueError):
            continue
        for feature in features:
            if feature.attrs:
                return dict(feature.attrs)
    for layer in source.layer_names():
        try:
            features = source.layer(layer)
        except (KeyError, ValueError):
            continue
        for feature in features:
            if feature.attrs:
                return dict(feature.attrs)
    return {}


def _merge_layers(
    source: DataSource, target: str, layers: Sequence[str]
) -> List[Feature]:
    merged: List[Feature] = []
    seen_geometry = set()
    any_loaded = False
    for layer in layers:
        try:
            features = source.layer(layer)
        except (KeyError, ValueError):
            continue
        any_loaded = True
        for feature in features:
            if feature.empty:
                continue
            signature = feature.geometry_signature()
            if signature in seen_geometry:
                continue
            seen_geometry.add(signature)
            feature.layer = target
            merged.append(feature)
    if merged:
        return merged
    if any_loaded:
        # Preserve the timestamps from an empty but valid layer.
        attrs = _first_time_attrs(source, layers)
        return [_empty_with_attrs(target, attrs)]
    raise KeyError(
        f"none of the layers {', '.join(layers)} were found in {source.label}"
    )


def _significant_from(source: DataSource, target: str, layers: Sequence[str]) -> List[Feature]:
    merged: List[Feature] = []
    seen = set()
    for layer in layers:
        try:
            features = source.layer(layer)
        except (KeyError, ValueError):
            continue
        for feature in features:
            if feature.empty or not feature.significant:
                continue
            signature = feature.geometry_signature()
            if signature in seen:
                continue
            seen.add(signature)
            feature.layer = target
            merged.append(feature)
    if merged:
        return merged
    attrs = _first_time_attrs(source, layers)
    return [_empty_with_attrs(target, attrs)]


def load_layer_features(source: DataSource, layer: str) -> List[Feature]:
    """Resolve logical layer aliases and merged products to GIS features."""
    layer = normalize_layer(layer)

    if layer == "prob":
        try:
            return source.layer("prob")
        except (KeyError, ValueError):
            return _merge_layers(source, "prob", ("torn", "hail", "wind"))

    if layer == "sig":
        separate = [
            name
            for name in (
                "sigtorn",
                "sighail",
                "sigwind",
                "cigtorn",
                "cighail",
                "cigwind",
                "cigprob",
            )
            if name in source.layer_names()
        ]
        if separate:
            return _merge_layers(source, "sig", separate)
        return _significant_from(source, "sig", ("torn", "hail", "wind"))

    if layer in ("sigtorn", "sighail", "sigwind"):
        try:
            return source.layer(layer)
        except (KeyError, ValueError):
            hazard = layer[3:]
            return _significant_from(source, layer, (hazard,))

    return source.layer(layer)


def _issue_from_filenames(source: DataSource, day: int) -> Optional[datetime]:
    """Estimate the Day 4-8 issue time from the issuance date in the filename.

    SPC's Day 4-8 shapefile ``.info`` sidecars contain valid/expire times but
    not the issue time.  Filenames look like ``day4otlk_20240425_prob.shp``;
    the outlook is issued that morning around 09Z.  When the DBF/GeoJSON
    carries an explicit issue time it is used instead.
    """
    if day < 4:
        return None
    for name in source.files:
        match = re.search(r"(?<!\d)(\d{8})(?!\d)", os.path.basename(name))
        if not match:
            continue
        try:
            issued = datetime.strptime(match.group(1), "%Y%m%d")
        except ValueError:
            continue
        return issued.replace(hour=9)
    return None


def _infer_times(
    features: Iterable[Feature],
    source: DataSource,
    layer: str,
    day: int,
) -> OutlookTimes:
    features = list(features)
    times = collect_times(features)
    if times.issue is None or times.valid is None or times.expire is None:
        fallback = collect_times([_empty_with_attrs(layer, _first_time_attrs(source, (layer,)))])
        times.issue = times.issue or fallback.issue
        times.valid = times.valid or fallback.valid
        times.expire = times.expire or fallback.expire

    if times.issue is None:
        times.issue = _issue_from_filenames(source, day)

    now = datetime.now(timezone.utc).replace(tzinfo=None, second=0, microsecond=0)
    if times.issue is None:
        times.issue = times.valid or now
    if times.valid is None:
        times.valid = times.issue
    if times.expire is None:
        # Every SPC outlook day is a 24-hour valid window.
        times.expire = times.valid + timedelta(hours=24)
    return times


def _all_lonlats(areas: Sequence[OutlookArea]) -> List[Tuple[float, float]]:
    points: List[Tuple[float, float]] = []
    for area in areas:
        for ring in area.rings:
            points.extend(ring)
    return points


def _area_rings(
    areas: Sequence[OutlookArea],
    grid: GridSpec,
    hatch: bool,
    hatch_spacing: float,
) -> List[VectorRing]:
    rings: List[VectorRing] = []
    for area in areas:
        for ring in area.rings:
            stored = [grid.to_stored(lon, lat) for lon, lat in ring]
            if len(stored) >= 2:
                rings.append(VectorRing(stored, closed=True))

        if hatch and area.significant:
            for ring in area.rings:
                for segment in hatch_ring(ring, grid, spacing=hatch_spacing):
                    stored = [
                        grid.stored_from_grid(gx, gy) for gx, gy in segment
                    ]
                    if len(stored) >= 2:
                        rings.append(VectorRing(stored, closed=False))
    return rings


def _label_box(x: int, y: int, text: str) -> Tuple[int, int, int, int]:
    """Approximate Redbook text bounds in grid cells."""
    # Plot-space characters are roughly 1x2 grid cells at common sizes; pad a
    # bit so adjacent labels don't visually collide.
    width = max(2, len(text)) * 2 + 2
    height = 3
    return (x - 1, y - 1, x + width, y + height)


def _boxes_overlap(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]) -> bool:
    return not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])


def _point_in_any_ring(
    lon: float, lat: float, rings: Sequence[Sequence[Tuple[float, float]]]
) -> bool:
    return any(point_in_ring(lon, lat, ring) for ring in rings)


def _choose_label_position(
    area: OutlookArea,
    grid: GridSpec,
    other_rings: Sequence[Sequence[Tuple[float, float]]],
    occupied: Sequence[Tuple[int, int, int, int]],
) -> Tuple[int, int]:
    ring = max(area.rings, key=lambda candidate: abs(ring_area(candidate)))
    base_lon, base_lat = interior_point(ring)
    base_gx, base_gy = grid.to_grid(base_lon, base_lat)

    # Try the natural interior point first, then nudge around it in grid space.
    # Grid-space offsets are more stable than lon/lat nudges across projections.
    candidates: List[Tuple[float, float]] = [(base_gx, base_gy)]
    for radius in (8, 16, 24, 36, 52, 72):
        for dx, dy in (
            (0, 1),
            (1, 0),
            (0, -1),
            (-1, 0),
            (1, 1),
            (1, -1),
            (-1, 1),
            (-1, -1),
        ):
            candidates.append((base_gx + dx * radius, base_gy + dy * radius))

    best: Optional[Tuple[int, int, int, float, float, Tuple[int, int]]] = None
    for gx, gy in candidates:
        px, py = grid.stored_from_grid(gx, gy)
        # Skip obvious legend area collisions.
        if px < 30 and py < 20:
            continue
        lon, lat = grid.projection.inverse(*_grid_xy_to_projected(grid, gx, gy))
        if not point_in_ring(lon, lat, ring):
            continue
        box = _label_box(px, py, area.label)
        overlap = 1 if any(_boxes_overlap(box, used) for used in occupied) else 0
        inside_other = 1 if _point_in_any_ring(lon, lat, other_rings) else 0
        dist = math.hypot(gx - base_gx, gy - base_gy)
        score = (overlap, inside_other, dist, abs(gx - base_gx), abs(gy - base_gy), (px, py))
        if best is None or score < best:
            best = score
    if best is not None:
        return best[-1]

    # Fallback: keep label inside the polygon even if it must overlap.
    for gx, gy in candidates:
        lon, lat = grid.projection.inverse(*_grid_xy_to_projected(grid, gx, gy))
        if point_in_ring(lon, lat, ring):
            return grid.stored_from_grid(gx, gy)

    lon, lat = label_point(area)
    return grid.to_stored(lon, lat)


def _grid_xy_to_projected(grid: GridSpec, gx: float, gy: float) -> Tuple[float, float]:
    x = (gx + 0.5) / grid.m * (grid.maxx - grid.minx) + grid.minx
    y = (gy + 0.5) / grid.n * (grid.maxy - grid.miny) + grid.miny
    return (x, y)


def generate_product(
    source: DataSource,
    layer: str,
    day: int = 1,
    wmo: Optional[str] = None,
    width: int = 1024,
    height: int = 768,
    margin: float = 2.0,
    bounds: Optional[Sequence[float]] = None,
    central_lon: float = -95.0,
    lat_ts: float = 90.0,
    hatch: bool = True,
    hatch_spacing: float = 9.0,
    labels: bool = True,
    legend: bool = True,
    forecaster: Optional[str] = None,
    verify: bool = True,
) -> Tuple[bytes, ProductSummary]:
    """Build one Redbook product from a source, returning its bytes."""
    layer = normalize_layer(layer)
    features = load_layer_features(source, layer)
    times = _infer_times(features, source, layer, day)
    areas = prepare_areas(features, layer)

    wmo_id = wmo or product_id(day, layer)
    if wmo is None and not is_known_product(day, layer):
        # Keep going with the day's categorical ID, but make it visible to
        # callers/tests that this is not an official product mapping.
        wmo_id = product_id(day, "cat")

    projection = NorthPolarStereo(lat_ts=lat_ts, central_lon=central_lon)
    points = _all_lonlats(areas)
    grid = build_grid(
        points,
        width=width,
        height=height,
        margin_degrees=margin,
        bounds=bounds,
        projection=projection,
    )

    rings = _area_rings(areas, grid, hatch=hatch, hatch_spacing=hatch_spacing)

    texts: List[TextItem] = []
    if legend:
        lines = legend_lines(
            day=day,
            layer=layer,
            wmo=wmo_id,
            times=times,
            has_areas=bool(areas),
            has_significant=any(area.significant for area in areas),
            forecaster=forecaster,
        )
        for index, line in enumerate(lines):
            texts.append(TextItem(x=2, y=2 + index * 2, text=line))

    if labels:
        occupied: List[Tuple[int, int, int, int]] = []
        for index, area in enumerate(areas):
            other_rings = [
                ring
                for other_index, other in enumerate(areas)
                if other_index != index
                for ring in other.rings
            ]
            px, py = _choose_label_position(area, grid, other_rings, occupied)
            occupied.append(_label_box(px, py, area.label))
            texts.append(TextItem(x=px, y=py, text=area.label))

    # EDEX derives its DataTime from the WMO DTG and the WMO ID's forecast
    # hour, not from the plot-space validity time.  Backdate each layer by its
    # own rule so every layer in this outlook appears at the 12Z expiration.
    wmo_time = wmo_time_for_data_time(wmo_id, times.expire)

    data = build_redbook(
        grid=grid,
        wmo=wmo_id,
        issue_time=times.issue,
        valid_time=times.valid,
        expire_time=times.expire,
        wmo_time=wmo_time,
        rings=rings,
        texts=texts,
    )

    if verify:
        verify_redbook(data)

    summary = ProductSummary(
        layer=layer,
        wmo=wmo_id,
        path="",
        bytes_written=len(data),
        areas=len(areas),
        vector_rings=len(rings),
        texts=len(texts),
        grid=f"{grid.m}x{grid.n}",
    )
    return data, summary


def output_filename(wmo: str, layer: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in layer)
    return f"{wmo}_{safe}.rbk"


def write_product(
    data: bytes,
    out: str,
    wmo: str,
    layer: str,
    single: bool,
) -> str:
    """Write one product.  ``out`` ending in .rbk is an explicit filename."""
    low = out.lower()
    if out == "-":
        import sys

        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
        return "-"

    if low.endswith((".rbk", ".redbook")):
        if not single:
            raise ValueError(
                "--out must be a directory when generating multiple layers"
            )
        path = os.path.expanduser(out)
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
    else:
        directory = os.path.expanduser(out)
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, output_filename(wmo, layer))

    with open(path, "wb") as handle:
        handle.write(data)
    return path
