# apps/rat_alignment_cli.py

# This software was developed by the Federal Highway Administration (FHWA),
# an agency of the U.S. Department of Transportation (U.S. DOT).
#
# To the extent possible under law, the Federal Highway Administration (FHWA)
# has waived all copyright and related or neighboring rights to this software.
#
# This software is dedicated to the public domain under the CC0 1.0 Universal
# Public Domain Dedication. You can copy, modify, distribute, and perform the
# work, even for commercial purposes, all without asking permission.
#
# For more information, please see the LICENSE file or visit:
# https://creativecommons.org/publicdomain/zero/1.0/

"""
RAT BULK ALIGNMENT ENGINE v3.3
--------------------------------------------------------------------------------
ROLE: National batch processor for statewide horizontal and vertical curve detection.
DESCRIPTION:
Ingests HPMS datasets (via Socrata API or local files) and iterates through
routes to extract geometric curves. Run from the Unified GUI, which passes
the run's settings in run_params.json, or from the command line.

Each route is stitched into continuity chunks (core.rat_core.
build_route_continuity_chunks); very long chunks are split into padded
pieces for parallel processing. Each piece reports only the grades and
vertices within its own milepost range. A curve near a cut can be found by
both pieces, a little differently in each, so each piece reports every
curve that reaches into its own range, and the curves at each cut are
settled once all the pieces are back (resolve_split_curves): each stretch
of road gets its curves from one piece only. Elevations come from the USGS
3DEP 1 m DEM, cached in align_1m_cache under the DEM directory.

The vertex table is kept on disk while the run works on it (VertexStore),
so the size of a State's table is not limited by memory: the workers'
vertices are written to a work folder as they arrive, the duplicate check,
the sort and every output written from the table go one group of routes at
a time, and the network crossings are found one latitude band at a time.

CREATED BY: Federal Highway Administration, Office of Highway Policy Information.
VERSION: 3.3, December 30, 2026
"""
import os
import glob
import warnings
import sys
import json
import time
import logging
import argparse
import math
import pickle
import shutil
from datetime import datetime
import numpy as np
import pandas as pd
import geopandas as gpd
import shapely
import fiona
import fiona.crs
from shapely.geometry import LineString
import folium
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

# ----------------------------
# Path bootstrap for core import
# ----------------------------
THIS_DIR = os.path.dirname(os.path.abspath(__file__))
RAT_SUITE_DIR = os.path.dirname(THIS_DIR)
if RAT_SUITE_DIR not in sys.path:
    sys.path.insert(0, RAT_SUITE_DIR)

from core.rat_core import (
    SOCRATA_DEFAULT,
    build_params,
    SIGHT_WARNING_FT,
    sight_warning_mask,
    SOCRATA_TOKEN as ENV_SOCRATA_TOKEN,
    write_gdf_with_retry,
    audit_route_ordering,
    build_route_continuity_chunks,
    route_spans_several_fsystems,
    log_fsystem_summary,
    describe_smoothing_factors,
    split_chunks_for_parallelism,
    smooth_plan_profile_from_linestring,
    profile_result_ok,
    analyze_horizontal_curvature,
    analyze_vertical_parabolic,
    vertical_curves_on_measured,
    build_grade_segments,
    label_vertices_by_segments,
    add_speed_reference,
    merge_horizontal_curves,
    fetch_socrata_state,
    load_local_hpms,
    filter_local_df_to_state,
    apply_facility_fsystem_filters,
    record_filter_args,
    record_filter_rows,
    run_label,
    FEET_PER_METER,
    calculate_headings,
    get_tangent_grade,
    fetch_nbi_nti_state,
    compute_padded_bbox,
    init_worker_nbi,
    run_bounded_parallel,
    DemCacheUnavailable,
    require_dem_cache,
    ensure_dem_cells_cached,
    claim_output_version,
    release_output_version,
    raise_if_dem_cache_lost,
    STRUCTURE_TIER_LABELS,
    STRUCTURE_KIND_LABELS,
    STRUCTURE_RECORD_LABELS,
    map_network_crossings,
    CROSSING_SEARCH_DEG,
)
from core.rat_lidar import ELEV_SOURCE_LABELS
from core.rat_param_summary import build_run_param_summary, render_param_panel_html
from core.rat_structure_report import build_structure_span_table
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s: %(message)s")
# matplotlib reports at INFO when chart labels look like numbers (FS "1",
# "2", ...); that is intended here and only clutters the Run Log.
logging.getLogger("matplotlib.category").setLevel(logging.WARNING)

# ===========================================================================
# VERTICES TABLE (same columns as rat_plan_profile_cli.build_vertices_df)
# ===========================================================================
def build_vertices_df(
    res: dict,
    route_id: str,
    f_sys: int,
    state_id: str,
    chunk_s_mp: float,
    chunk_e_mp: float,
    global_start_dist_m: float,
    params: dict,
) -> pd.DataFrame:
    """
    Build a per-point vertex table for one stitched chunk using vectorized arrays.
    """
    coords_wgs      = np.array(res["coords_wgs_smooth"])
    z               = np.array(res["z_smooth"])
    spacing         = res["spacing_m"]
    coords_wgs_raw  = np.array(res["coords_wgs_raw"])
    z_raw           = np.array(res["z_raw"])
    coords_m_smooth = res["coords_m_smooth"]

    n_pts           = len(z)
    structure_tier  = res.get("structure_tier", np.zeros(n_pts, dtype=int))
    structure_kind  = res.get("structure_kind", np.zeros(n_pts, dtype=int))
    structure_rec   = res.get("structure_record", np.zeros(n_pts, dtype=int))
    iri_proxy       = res.get("iri_proxy_in", np.zeros(n_pts, dtype=float))
    asd             = res.get("available_sight_dist_ft", np.zeros(n_pts, dtype=float))
    elev_source     = res.get("elev_source", np.zeros(n_pts, dtype=int))

    tier_labels = np.array([STRUCTURE_TIER_LABELS[i] for i in range(4)])
    source_labels = np.array([ELEV_SOURCE_LABELS[i] for i in range(len(ELEV_SOURCE_LABELS))])
    kind_labels = np.array([STRUCTURE_KIND_LABELS[i] for i in range(3)])
    rec_labels  = np.array([STRUCTURE_RECORD_LABELS[i] for i in range(3)])

    headings_unwrapped = calculate_headings(coords_m_smooth)

    # Calculate tangent grades
    grads = np.array([get_tangent_grade(z, i, spacing, params["REGRESSION_WINDOW_M"]) for i in range(n_pts)])
    total_len = max(float(res["d_axis"][-1]), 1.0)

    # Vectorize distance and milepost math
    local_dist_m  = np.arange(n_pts) * spacing
    frac          = local_dist_m / total_len
    mps           = chunk_s_mp + frac * (chunk_e_mp - chunk_s_mp)
    dist_mi       = (global_start_dist_m + local_dist_m) / 1609.344

    return pd.DataFrame({
        "State_ID":                 state_id,
        "RouteId":                  route_id,
        "FSystem":                  f_sys,
        "Milepost":                  np.round(mps, 4),
        "Dist_Mi":                  np.round(dist_mi, 4),
        "Lon":                      coords_wgs[:, 0],
        "Lat":                      coords_wgs[:, 1],
        "Elev_Ft":                  np.round(z * FEET_PER_METER, 3),
        "Raw_Lon":                  coords_wgs_raw[:, 0],
        "Raw_Lat":                  coords_wgs_raw[:, 1],
        "Elev_Raw_Ft":              np.round(z_raw * FEET_PER_METER, 3),
        "Elev_Source":              source_labels[np.clip(elev_source, 0, len(source_labels) - 1)],
        "Grade_Pct":                np.round(grads, 3),
        "Heading_Deg_Unwrapped":    np.round(headings_unwrapped, 5),
        "Structure_Tier":           tier_labels[np.clip(structure_tier, 0, 3)],
        "Structure_Kind":           kind_labels[np.clip(structure_kind, 0, 2)],
        "Structure_Record":         rec_labels[np.clip(structure_rec, 0, 2)],
        "Micro_Jitter_Inches":      np.round(iri_proxy, 4),
        "Available_Sight_Dist_Ft":  np.round(asd, 1),
    })


# ===========================================================================
# SECTION-SCORE HELPER
# ===========================================================================
def assign_section_scores(
    df_input: pd.DataFrame,
    df_h: pd.DataFrame,
    df_g: pd.DataFrame,
) -> pd.DataFrame:
    """
    Return df_input with two new columns:
        H_Curve_Bin   - predominant horizontal curve class (A-F)
        V_Grade_Bin   - predominant grade class (A-F)

    The predominant class is the one covering the most length of the
    section. Horizontal curves cover only part of a route; the rest of the
    section is tangent and counts as class A. Grade segments (df_g) cover
    the whole route; any part of a section they do not reach also counts
    as A. Where two classes cover equal length, the more severe is kept.
    Sections overlapping nothing are A.
    """
    bins = list("ABCDEF")
    df_out = df_input.copy()
    df_out["H_Curve_Bin"] = "A"
    df_out["V_Grade_Bin"] = "A"
    df_out["_orig_idx"] = np.arange(len(df_out))

    def _apply_predominant_bin(df_items, bin_col, out_col):
        required = {"RouteId", "Calibrated_Start_MP", "Calibrated_End_MP", bin_col}
        if df_items is None or df_items.empty or not required.issubset(df_items.columns):
            return
        left = df_out[["_orig_idx", "RouteId", "Start_MP", "End_MP"]]
        right = df_items[["RouteId", "Calibrated_Start_MP", "Calibrated_End_MP", bin_col]]
        merged = left.merge(right, on="RouteId", how="inner")
        if merged.empty:
            return
        overlap = (np.minimum(merged["End_MP"], merged["Calibrated_End_MP"])
                   - np.maximum(merged["Start_MP"], merged["Calibrated_Start_MP"]))
        merged = merged.assign(_len=overlap.clip(lower=0.0))
        merged = merged[merged["_len"] > 0]
        if merged.empty:
            return
        lengths = (merged.pivot_table(index="_orig_idx", columns=bin_col, values="_len",
                                      aggfunc="sum", fill_value=0.0)
                   .reindex(columns=bins, fill_value=0.0))
        sec = df_out.set_index("_orig_idx").loc[lengths.index]
        sec_len = (sec["End_MP"] - sec["Start_MP"]).clip(lower=0.0).to_numpy()
        non_a = lengths[bins[1:]].sum(axis=1).to_numpy()
        lengths["A"] = np.maximum(sec_len - non_a, lengths["A"].to_numpy())
        # Reverse the columns so idxmax resolves ties toward the more severe class.
        best = lengths[bins[::-1]].idxmax(axis=1)
        df_out.loc[df_out["_orig_idx"].isin(best.index), out_col] = (
            df_out.loc[df_out["_orig_idx"].isin(best.index), "_orig_idx"].map(best).to_numpy())

    _apply_predominant_bin(df_h, "Bin", "H_Curve_Bin")
    _apply_predominant_bin(df_g, "Grade_Bin", "V_Grade_Bin")
    return df_out.drop(columns=["_orig_idx"])


# ===========================================================================
# CONSTANTS & DEFAULTS
# ===========================================================================
ALL_FIPS = [
    "01", "02", "04", "05", "06", "08", "09", "10", "11", "12",
    "13", "15", "16", "17", "18", "19", "20", "21", "22", "23",
    "24", "25", "26", "27", "28", "29", "30", "31", "32", "33",
    "34", "35", "36", "37", "38", "39", "40", "41", "42", "44",
    "45", "46", "47", "48", "49", "50", "51", "53", "54", "55", "56", "72"
]

# ---------------------------------------------------------------------------
# The vertex table on disk
# ---------------------------------------------------------------------------
# A State's vertex table can be larger than the computer's memory: California,
# all functional systems, has 195.7 million vertices, and the run of December
# 22, 2026 stopped for lack of memory when they were put together into one
# table after 13 hours of route processing. The vertices are therefore kept in
# a work folder while the run works on them, and the table is never held whole.
# Each can be changed in run_params.json under the same name.
VTX_SPILL_ROWS = 1_000_000          # vertices held in memory before they are written to the work folder
VTX_GROUP_ROWS = 4_000_000          # about this many vertices to a group of routes (worked through one at a time)
VTX_BAND_ROWS = 10_000_000          # about this many vertices to a latitude band (crossings found one band at a time)
DASHBOARD_MAX_VERTICES = 5_000_000  # the dashboard's two vertex charts use at most this many (every n-th vertex beyond)
VTX_WORK_DIR = ""                   # work folder; empty: align_vertex_work in the DEM folder, which should be a local drive

TOPOLOGY_CLASSES = ("At-Grade", "Grade-Separated", "Unknown Clearance")


def vertex_work_dir(dem_dir: str, params: dict, label: str, stamp: str, version: int) -> str:
    """The run's own work folder for its vertex table (removed when the run ends)."""
    base = params.get("VTX_WORK_DIR") or VTX_WORK_DIR or os.path.join(dem_dir, "align_vertex_work")
    return os.path.join(base, f"{label}_{stamp}_v{version}")


def _common_dtypes(heads: list) -> dict:
    """The column types the vertex table would have as one table: pandas' own rule
    for putting tables together, applied to one row of each group."""
    heads = [h for h in heads if h is not None and len(h)]
    if not heads:
        return {}
    return pd.concat(heads, ignore_index=True).dtypes.to_dict()


class VertexStore:
    """The vertex table of a State run, kept in a work folder.

    Routes are put into groups of whole routes, in RouteId order, of about
    VTX_GROUP_ROWS vertices each (estimated from the routes' miles). A route's
    vertices are all in one group, so the duplicate check (RouteId, Milepost)
    and the sort (RouteId, Part, Milepost) can be done one group at a time and
    give the same table, group after group, as for the whole State at once.

    Vertex tables are added as the workers return them and written out
    (pickle files) every VTX_SPILL_ROWS vertices; the files of a group are read
    back in the order written, which is the order the vertices arrived.
    """

    def __init__(self, work_dir: str, routes_sorted: list, route_miles: dict, params: dict):
        self.dir = work_dir
        os.makedirs(self.dir, exist_ok=True)
        self.routes = list(routes_sorted)
        self.code = {r: i for i, r in enumerate(self.routes)}
        spacing_ft = float(params.get("DENSIFY_SPACING_FT", 5.0)) or 5.0
        per_mile = 5280.0 / spacing_ft
        group_rows = float(params.get("VTX_GROUP_ROWS", VTX_GROUP_ROWS))
        self.spill_rows = int(params.get("VTX_SPILL_ROWS", VTX_SPILL_ROWS))
        self.group_of = {}
        g, acc = 0, 0.0
        for r in self.routes:
            est = float(route_miles.get(r, 0.0)) * per_mile
            if acc > 0 and acc + est > group_rows:
                g += 1; acc = 0.0
            self.group_of[r] = g
            acc += est
        self.n_groups = g + 1 if self.routes else 0
        self.parts = {k: [] for k in range(self.n_groups)}
        self.buf, self.buf_rows, self.seq = {}, 0, 0
        self.sorted_files = {}      # group -> its sorted table
        self.n_rows = {}            # group -> vertices after the duplicate check
        self.offset = {}            # group -> row of its first vertex in the State's table
        self.dtypes = {}
        self.total = 0

    def add(self, vtx_dfs: list):
        for d in vtx_dfs:
            if d is None or d.empty:
                continue
            g = self.group_of.get(d["RouteId"].iloc[0])
            if g is None:            # a route not among the work items (should not happen)
                g = self.n_groups - 1
            self.buf.setdefault(g, []).append(d)
            self.buf_rows += len(d)
        if self.buf_rows >= self.spill_rows:
            self.flush()

    def flush(self):
        for g, frames in self.buf.items():
            path = os.path.join(self.dir, f"group_{g:05d}_part_{self.seq:06d}.pkl")
            pd.concat(frames, ignore_index=True).to_pickle(path)
            self.parts[g].append(path)
            self.seq += 1
        self.buf, self.buf_rows = {}, 0

    def size_gb(self) -> float:
        n = 0
        for f in glob.glob(os.path.join(self.dir, "*")):
            try:
                n += os.path.getsize(f)
            except OSError:
                pass
        return n / 1e9

    def sort_groups(self, band_edges: np.ndarray, band_reach: float):
        """The duplicate check and the sort, one group of routes at a time; each
        group's sorted table is written back, with the slim copy of its points
        (row in the State's table, position, route, elevation, structure) that
        the crossing search reads, by latitude band."""
        self.flush()
        part_missing = False
        heads = []
        slim = SlimBands(self.dir, band_edges, band_reach, self.spill_rows * 5)
        for g in range(self.n_groups):
            files = self.parts.get(g, [])
            self.offset[g] = self.total
            if not files:
                self.n_rows[g] = 0
                continue
            d = pd.concat([pd.read_pickle(f) for f in files], ignore_index=True)
            # Work items do not overlap (see process_chunk); the duplicate check is only a safeguard.
            d.drop_duplicates(subset=["RouteId", "Milepost"], keep="first", inplace=True)
            if "Part" not in d.columns:
                d["Part"] = 0.0
                part_missing = True
            d.sort_values(by=["RouteId", "Part", "Milepost"], inplace=True)
            d.reset_index(drop=True, inplace=True)
            path = os.path.join(self.dir, f"group_{g:05d}_sorted.pkl")
            d.to_pickle(path)
            for f in files:
                os.remove(f)
            self.parts[g] = []
            self.sorted_files[g] = path
            self.n_rows[g] = len(d)
            heads.append(d.head(1))
            # A point is on a structure if a bridge/tunnel span was detected
            # there or an HPMS/NBI record matches it (e.g. a bridge over it).
            on_structure = np.zeros(len(d), dtype=bool)
            if "Structure_Kind" in d.columns:
                on_structure |= d["Structure_Kind"].to_numpy() != "None"
            if "Structure_Record" in d.columns:
                on_structure |= d["Structure_Record"].to_numpy() != "None"
            slim.add(np.arange(self.total, self.total + len(d), dtype=np.int64),
                     d["Lon"].to_numpy(float), d["Lat"].to_numpy(float),
                     d["RouteId"].map(self.code).to_numpy(np.int64),
                     d["Elev_Ft"].to_numpy(float), on_structure)
            self.total += len(d)
            del d
        slim.flush()
        if part_missing:
            logging.warning("Part column missing from vertices - routes may have no detected curves. Adding default Part values.")
        self.dtypes = _common_dtypes(heads)
        return slim

    def groups(self):
        """Each group's sorted table, in order, with the row of its first vertex
        in the State's table, in the column types of the whole table."""
        for g in range(self.n_groups):
            path = self.sorted_files.get(g)
            if path is None:
                continue
            d = pd.read_pickle(path)
            for c, t in self.dtypes.items():
                if c in d.columns and d[c].dtype != t:
                    d[c] = d[c].astype(t)
            yield self.offset[g], d


class SlimBands:
    """The points of the vertex table in latitude bands, for the crossing search:
    each band holds its own points and, as context, the points of the bands on
    either side that lie within the crossing search radius of its edges, so every
    pair within the radius of one of a band's own points is in that band."""

    def __init__(self, work_dir: str, edges: np.ndarray, reach: float, flush_rows: int):
        self.dir = work_dir
        self.edges = np.asarray(edges, float)     # the inner edges (latitudes), increasing
        self.reach = float(reach)
        self.n = len(self.edges) + 1
        self.flush_rows = flush_rows
        self.buf, self.buf_rows, self.seq = {}, 0, 0
        self.files = {b: [] for b in range(self.n)}

    def add(self, gid, lon, lat, code, elev, on_structure):
        band = np.searchsorted(self.edges, lat, side="right")
        for b in np.unique(band):
            sel = band == b
            self._put(b, sel, True, gid, lon, lat, code, elev, on_structure)
        if self.n > 1:
            # the points beyond each edge, within the search radius of it
            for k, e in enumerate(self.edges):
                below, above = k, k + 1          # the bands on either side of edge k
                self._put(below, (band == above) & (lat <= e + self.reach), False, gid, lon, lat, code, elev, on_structure)
                self._put(above, (band == below) & (lat >= e - self.reach), False, gid, lon, lat, code, elev, on_structure)
        if self.buf_rows >= self.flush_rows:
            self.flush()

    def _put(self, b, sel, own, gid, lon, lat, code, elev, on_structure):
        if not sel.any():
            return
        self.buf.setdefault(int(b), []).append(dict(
            gid=gid[sel], lon=lon[sel], lat=lat[sel], code=code[sel], elev=elev[sel],
            on_structure=on_structure[sel], own=np.full(int(sel.sum()), own)))
        self.buf_rows += int(sel.sum())

    def flush(self):
        for b, pieces in self.buf.items():
            path = os.path.join(self.dir, f"band_{b:04d}_part_{self.seq:06d}.pkl")
            with open(path, "wb") as f:
                pickle.dump({k: np.concatenate([p[k] for p in pieces]) for k in pieces[0]}, f, protocol=pickle.HIGHEST_PROTOCOL)
            self.files[b].append(path)
            self.seq += 1
        self.buf, self.buf_rows = {}, 0

    def band(self, b):
        files = self.files.get(b, [])
        if not files:
            return None
        pieces = []
        for path in files:
            with open(path, "rb") as f:
                pieces.append(pickle.load(f))
        out = {k: np.concatenate([p[k] for p in pieces]) for k in pieces[0]}
        order = np.argsort(out["gid"], kind="stable")     # the band's points in the order of the State's table
        return {k: v[order] for k, v in out.items()}

    def remove(self, b):
        for path in self.files.get(b, []):
            try:
                os.remove(path)
            except OSError:
                pass
        self.files[b] = []


def latitude_band_edges(df: pd.DataFrame, params: dict) -> np.ndarray:
    """Latitudes that cut the State into bands of about VTX_BAND_ROWS vertices
    each, estimated from where its HPMS records lie and their miles."""
    band_rows = float(params.get("VTX_BAND_ROWS", VTX_BAND_ROWS))
    spacing_ft = float(params.get("DENSIFY_SPACING_FT", 5.0)) or 5.0
    geoms = np.asarray(df["geom_obj"].values, dtype=object)
    lat = shapely.get_y(shapely.centroid(geoms))
    if "Start_MP" in df.columns and "End_MP" in df.columns:
        miles = (pd.to_numeric(df["End_MP"], errors="coerce") - pd.to_numeric(df["Start_MP"], errors="coerce")).abs().to_numpy(float)
    else:
        miles = shapely.length(geoms) * 69.0     # degrees to miles, roughly
    ok = np.isfinite(lat) & np.isfinite(miles)
    lat, miles = lat[ok], miles[ok]
    total = float(miles.sum()) * 5280.0 / spacing_ft
    k = int(math.ceil(total / band_rows)) if total > 0 else 1
    if k <= 1 or len(lat) == 0:
        return np.array([], dtype=float)
    order = np.argsort(lat)
    cw = np.cumsum(miles[order])
    edges = lat[order][np.clip(np.searchsorted(cw, cw[-1] * np.arange(1, k) / k), 0, len(lat) - 1)]
    kept = []
    for e in np.unique(edges):           # bands at least 0.01 degree tall
        if not kept or e - kept[-1] >= 0.01:
            kept.append(float(e))
    return np.array(kept, dtype=float)


def map_crossings_by_band(slim: SlimBands, n_total: int, state_fips: str):
    """The network crossings (core.rat_core.map_network_crossings), one latitude
    band at a time. Each band's points are in the order of the State's table, so
    where a vertex is near several other routes the pair kept is the one the
    search over the whole table would keep. Returns the crossing vertices (row in
    the State's table, class, the other route's code, height difference), sorted
    by row, and the number of pairs of each class."""
    counts = {c: 0 for c in TOPOLOGY_CLASSES}
    out_gid, out_cls, out_other, out_dz = [], [], [], []
    for b in range(slim.n):
        p = slim.band(b)
        if p is None:
            continue
        topology, intersecting, elev_diff, c = map_network_crossings(
            p["lon"], p["lat"], p["code"], p["elev"], p["on_structure"], count_mask=p["own"])
        for k in counts:
            counts[k] += c.get(k, 0)
        hit = p["own"] & pd.notna(topology)
        if hit.any():
            out_gid.append(p["gid"][hit])
            out_cls.append(np.array([TOPOLOGY_CLASSES.index(t) for t in topology[hit]], dtype=np.int8))
            out_other.append(np.asarray(intersecting[hit], dtype=np.int64))
            out_dz.append(np.asarray(elev_diff[hit], dtype=float))
        slim.remove(b)
        if slim.n > 1:
            logging.info(f"[{state_fips}]   crossings: latitude band {b + 1} of {slim.n} done ({int(p['own'].sum()):,} vertices)")
    if out_gid:
        gid = np.concatenate(out_gid); order = np.argsort(gid)
        return (gid[order], np.concatenate(out_cls)[order], np.concatenate(out_other)[order],
                np.concatenate(out_dz)[order]), counts
    return (np.array([], np.int64), np.array([], np.int8), np.array([], np.int64), np.array([], float)), counts


# ---------------------------------------------------------------------------
# Curves at the cuts between split pieces
# ---------------------------------------------------------------------------
SPLIT_CURVE_COLS = ["_Emit_Start_MP", "_Emit_End_MP", "_Split"]


def resolve_split_curves(df: pd.DataFrame, kind: str, state_fips: str) -> pd.DataFrame:
    """The curves of split chunks with each stretch of road taken from one piece.

    A long chunk is split into pieces that are smoothed separately, each with
    extra line on both sides (core.rat_core.split_chunks_for_parallelism). A
    curve near a cut is found by both pieces, and the two can place or divide
    it a little differently, so a rule that each piece applies by itself
    (such as keeping the curves whose midpoint is in its range) can keep both
    versions. Here the pieces of a chunk are taken in order. A piece keeps its
    curves that start in its own range, or before it if they run into it, and
    that do not start before the end of a curve already kept from the pieces
    before it. So the piece before a cut keeps a curve that crosses the cut,
    and the piece after it starts where that curve ends.

    Curves of chunks that were not split are not changed. The marker columns
    (_Emit_Start_MP, _Emit_End_MP, _Split) are removed.
    """
    if df.empty or "_Split" not in df.columns:
        return df.drop(columns=SPLIT_CURVE_COLS, errors="ignore")
    split = df["_Split"].fillna(False).astype(bool).to_numpy()
    drop_idx = []
    if split.any():
        eps = 1e-9
        for _, grp in df[split].groupby(["RouteId", "Part"], sort=False):
            covered = -np.inf       # end of the curves kept from the pieces before
            for (a, b), piece in grp.groupby(["_Emit_Start_MP", "_Emit_End_MP"], sort=True):
                s = piece["Calibrated_Start_MP"].to_numpy(float)
                e = piece["Calibrated_End_MP"].to_numpy(float)
                keep = (s >= covered - eps) & (s < b) & (e > a)
                drop_idx.extend(piece.index[~keep])
                if keep.any():
                    covered = max(covered, float(e[keep].max()))
    if drop_idx:
        logging.info(f"[{state_fips}] {len(drop_idx):,} {kind} curve(s) found by both pieces at a cut "
                     f"between split pieces were dropped (the other piece's curves were kept).")
    return df.drop(index=drop_idx).drop(columns=SPLIT_CURVE_COLS, errors="ignore")


# ---------------------------------------------------------------------------
# Multiprocessing Worker Function
# ---------------------------------------------------------------------------
def process_chunk(route_id: str, item: dict, dem_dir: str, params: dict,
                   subset: pd.DataFrame, nbi_nti_gdf: gpd.GeoDataFrame = None):
    """
    Smoothing, curve and grade detection, and the vertex table for one
    work item: a whole continuity chunk, or one padded piece of a long
    chunk (see split_chunks_for_parallelism).

    For a split piece, the vertices and grade segments are cut to the
    piece's own (unpadded) milepost range. The curves are every curve that
    reaches into that range, marked with the range (_Emit_Start_MP,
    _Emit_End_MP, _Split); where two pieces report the same stretch of road,
    resolve_split_curves keeps one piece's curves once all pieces are back.
    """
    h_all, v_all, g_all, health_stats, vtx_dfs = [], [], [], [], []

    calib_start_mp = item["calib_start_mp"]
    calib_end_mp   = item["calib_end_mp"]
    emit_start_mp  = item["emit_start_mp"]
    emit_end_mp    = item["emit_end_mp"]

    res = smooth_plan_profile_from_linestring(
        item["geom"], dem_dir, params,
        route_id=route_id, chunk_s_mp=calib_start_mp, chunk_e_mp=calib_end_mp,
        hpms_subset=subset, nbi_nti_gdf=nbi_nti_gdf
    )
    if not profile_result_ok(res):
        return h_all, v_all, g_all, health_stats, vtx_dfs

    try:
        if "z_raw" in res and "z_smooth" in res:
            v_dev = np.abs(res["z_raw"] - res["z_smooth"])
            rmse_v_ft = np.sqrt(np.mean(v_dev**2)) * FEET_PER_METER

            lon_raw = np.array([pt[0] for pt in res["coords_wgs_raw"]])
            lat_raw = np.array([pt[1] for pt in res["coords_wgs_raw"]])
            lon_sm = np.array([pt[0] for pt in res["coords_wgs_smooth"]])
            lat_sm = np.array([pt[1] for pt in res["coords_wgs_smooth"]])

            lat_dev_ft = (lat_raw - lat_sm) * 364000
            lon_dev_ft = (lon_raw - lon_sm) * (364000 * np.cos(np.radians(lat_sm)))
            rmse_h_ft = np.sqrt(np.mean(lat_dev_ft**2 + lon_dev_ft**2))

            health_stats.append({
                "RouteId": route_id,
                "FSystem": item["f_sys"],
                "RMSE_V_ft": rmse_v_ft,
                "RMSE_H_ft": rmse_h_ft
            })
    except ValueError as e:
        logging.debug(f"Could not compute RMSE health stats for route {route_id}: {e}")
    except KeyError as e:
        logging.warning(f"Result dictionary missing field {e} for route {route_id}")
    except Exception as e:
        logging.error(f"Unexpected error computing RMSE stats for route {route_id}: {type(e).__name__}: {e}")

    spacing_m = res["spacing_m"]
    coords_wgs_smooth = res["coords_wgs_smooth"]
    z_smooth = res["z_smooth"]
    n_pts = len(z_smooth)
    total_len = max(res["d_axis"][-1], 1.0)
    mp_span = calib_end_mp - calib_start_mp
    offset_m = item["global_start_dist_m"]

    h_curves = analyze_horizontal_curvature(res["coords_m_smooth"], spacing_m, params)
    if params.get("ENABLE_MERGE", False):
        h_curves = merge_horizontal_curves(h_curves, params, res["coords_m_smooth"], spacing_m)
    v_curves = analyze_vertical_parabolic(z_smooth, spacing_m, params, z_fit=res.get("z_fixed"))
    segments = build_grade_segments(z_smooth, spacing_m, v_curves)
    # Curves where measured bridge deck meets a stretch with no lidar points
    # are left out (see vertical_curves_on_measured); the grades keep them.
    v_curves = vertical_curves_on_measured(v_curves, res, spacing_m)

    pad_ft = float(params.get("CHUNK_SPLIT_PADDING_FT", 20000.0))

    def _mp(dist_m):
        return calib_start_mp + (dist_m / total_len) * mp_span

    def _geometry(d0, d1, kind):
        i0 = max(0, int(d0 / spacing_m))
        i1 = min(n_pts - 1, int(d1 / spacing_m))
        if i1 > i0:
            return LineString(coords_wgs_smooth[i0:i1 + 1])
        logging.debug(f"No geometry for {kind} on route {route_id}: {d0:.1f}-{d1:.1f} m")
        return None

    def _finalize_curves(curves, kind: str):
        kept = []
        for c in curves:
            c["RouteId"] = route_id
            c["Part"] = item["part_id"]
            c["Calibrated_Start_MP"] = _mp(c["Start_Dist"])
            c["Calibrated_End_MP"] = _mp(c["End_Dist"])
            if "PI_Dist" in c:
                c["PI_MP"] = _mp(c["PI_Dist"])
            c["FSystem"] = item["f_sys"]
            c["geometry"] = _geometry(c["Start_Dist"], c["End_Dist"], f"{kind} curve")

            # Every curve that reaches into this item's own range is
            # reported, with the range; at a cut between split pieces the
            # curves are settled later (resolve_split_curves). For unsplit
            # chunks this keeps everything.
            if c["Calibrated_End_MP"] <= emit_start_mp or c["Calibrated_Start_MP"] >= emit_end_mp:
                continue
            c["_Emit_Start_MP"] = emit_start_mp
            c["_Emit_End_MP"] = emit_end_mp
            c["_Split"] = bool(item.get("is_split", False))

            if item.get("is_split", False):
                curve_len_ft = (c["End_Dist"] - c["Start_Dist"]) * FEET_PER_METER
                if curve_len_ft >= 0.9 * pad_ft:
                    logging.warning(
                        f"Route {route_id} Part {item['part_id']:.4f}: {kind} curve "
                        f"length {curve_len_ft:.0f} ft is within 90% of "
                        f"CHUNK_SPLIT_PADDING_FT ({pad_ft:.0f} ft). Consider raising "
                        f"CHUNK_SPLIT_PADDING_FT so long curves near a split boundary "
                        f"aren't at risk of truncation."
                    )
            kept.append(c)
        return kept

    def _finalize_segments(segs):
        # Segments are clipped to the emit range (not assigned by midpoint)
        # so the pieces of a split chunk meet exactly at their boundaries.
        if mp_span > 0:
            d_lo = (emit_start_mp - calib_start_mp) / mp_span * total_len
            d_hi = (emit_end_mp - calib_start_mp) / mp_span * total_len
        else:
            d_lo, d_hi = 0.0, total_len
        kept = []
        for sg in segs:
            d0, d1 = max(sg["Start_Dist"], d_lo), min(sg["End_Dist"], d_hi)
            if d1 <= d0:
                continue
            kept.append({
                "RouteId": route_id,
                "Part": item["part_id"],
                "FSystem": item["f_sys"],
                "Start_Dist": d0,
                "End_Dist": d1,
                "Calibrated_Start_MP": _mp(d0),
                "Calibrated_End_MP": _mp(d1),
                "Length_ft": (d1 - d0) * FEET_PER_METER,
                "Grade_Pct": sg["Grade_Pct"],
                "Grade_Bin": sg["Grade_Bin"],
                "geometry": _geometry(d0, d1, "grade segment"),
            })
        return kept

    vtx_df = None
    try:
        vtx_df = build_vertices_df(
            res, route_id, item["f_sys"], item["state_id"],
            calib_start_mp, calib_end_mp, offset_m, params,
        )
        vtx_df["Part"] = item["part_id"]

        # Vertex labels come from every curve found in this (possibly
        # padded) piece, by point index, before the vertices are cut to
        # the emit range below.
        h_type = np.full(n_pts, "Tangent", dtype=object)
        h_bin = np.full(n_pts, "A", dtype=object)
        v_type = np.full(n_pts, "Tangent", dtype=object)
        v_class = np.full(n_pts, "A", dtype=object)
        bridge = (vtx_df["Structure_Kind"] == "Bridge").to_numpy()
        for c in h_curves:
            i0, i1 = int(round(c["Start_Dist"] / spacing_m)), int(round(c["End_Dist"] / spacing_m))
            h_type[i0:i1 + 1] = c["Dir"]
            h_bin[i0:i1 + 1] = c["Bin"]
        for c in v_curves:
            i0, i1 = int(round(c["Start_Dist"] / spacing_m)), int(round(c["End_Dist"] / spacing_m))
            v_type[i0:i1 + 1] = c["Type"]
            v_class[i0:i1 + 1] = c["VC_Class"]
            # A SAG curve lying on a bridge span means the span line didn't hold.
            c["False_Valley_Warning"] = bool(c["Type"] == "SAG" and bridge[i0:i1 + 1].any())
        seg_grade, seg_bin = label_vertices_by_segments(n_pts, spacing_m, segments)

        vtx_df["H_Curve_Type"] = h_type
        vtx_df["V_Curve_Type"] = v_type
        vtx_df["H_Curve_Bin"] = h_bin
        vtx_df["V_Curve_Class"] = v_class
        vtx_df["Seg_Grade_Pct"] = np.round(seg_grade, 3)
        vtx_df["V_Grade_Bin"] = seg_bin

        vtx_df['IRI_Reported'] = np.nan
        iri_col = next((c for c in subset.columns if c.upper() == 'IRI'), None)
        if iri_col:
            for _, row in subset.iterrows():
                mask = (vtx_df["Milepost"] >= row["Start_MP"]) & (vtx_df["Milepost"] <= row["End_MP"])
                vtx_df.loc[mask, "IRI_Reported"] = pd.to_numeric(row[iri_col], errors='coerce')

        # Keep only the vertices in this item's own (unpadded) MP range.
        vtx_df = vtx_df[(vtx_df["Milepost"] >= emit_start_mp) & (vtx_df["Milepost"] <= emit_end_mp)].copy()
    except KeyError as e:
        logging.warning(f"Vertices build failed for route {route_id} Part {item['part_id']:.4f}: missing field {e}")
        vtx_df = None
    except ValueError as e:
        logging.warning(f"Vertices build failed for route {route_id} Part {item['part_id']:.4f}: invalid data - {e}")
        vtx_df = None
    except Exception as exc:
        logging.error(f"Unexpected error building vertices for route {route_id} Part {item['part_id']:.4f}: {type(exc).__name__}: {exc}")
        vtx_df = None

    h_curves = _finalize_curves(h_curves, "horizontal")
    v_curves = _finalize_curves(v_curves, "vertical")
    add_speed_reference(v_curves, subset, item["f_sys"])
    g_all.extend(_finalize_segments(segments))

    # Distances along the route, on the same basis as the vertices' Dist_Mi.
    for c in h_curves + v_curves + g_all:
        for key in ("Start_Dist", "End_Dist", "Run_Start_Dist", "Run_End_Dist", "PI_Dist", "VPI_Dist"):
            if key in c and c[key] is not None and not pd.isna(c[key]):
                c[key] += offset_m
    h_all.extend(h_curves)
    v_all.extend(v_curves)
    if vtx_df is not None:
        vtx_dfs.append(vtx_df)

    return h_all, v_all, g_all, health_stats, vtx_dfs

# ---------------------------------------------------------------------------
# Output Generators
# ---------------------------------------------------------------------------
# Grades map: falling grades in blues, rising grades in reds, class A gray.
GRADE_SIGN_COLORS = {
    "-F": "#0a2a52", "-E": "#174a8f", "-D": "#2a78d6", "-C": "#6aa6e8", "-B": "#b5d3f4",
    "A": "#9a9a96",
    "+B": "#f6b7b3", "+C": "#ee7a72", "+D": "#d93a32", "+E": "#9e1d1d", "+F": "#5c0a0a",
}
GRADE_LEGEND_ROWS = [
    ("+F", "+8.5% or more (F)"), ("+E", "+6.5 to +8.4% (E)"), ("+D", "+4.5 to +6.4% (D)"),
    ("+C", "+2.5 to +4.4% (C)"), ("+B", "+0.5 to +2.4% (B)"), ("A", "under 0.5% (A)"),
    ("-B", "-0.5 to -2.4% (B)"), ("-C", "-2.5 to -4.4% (C)"), ("-D", "-4.5 to -6.4% (D)"),
    ("-E", "-6.5 to -8.4% (E)"), ("-F", "-8.5% or more (F)"),
]

def export_intersections_gpkg(df_vtx: pd.DataFrame, out_path: str):
    """
    Extracts deduplicated intersection nodes (Route A x Route B) and saves
    them to a spatial GeoPackage (GPKG) for desktop GIS software.
    """
    if df_vtx.empty or 'Topology_Node' not in df_vtx.columns:
        return

    # Unknown Clearance crossings are included so they can be reviewed.
    intersections = df_vtx[df_vtx['Topology_Node'].isin(["At-Grade", "Grade-Separated", "Unknown Clearance"])]
    if intersections.empty:
        return

    # Deduplicate to keep one point per crossing pair
    unique_intersections = intersections.drop_duplicates(subset=['RouteId', 'Intersecting_Route'])
    combined_rows = []
    seen_pairs = set()
    uix = unique_intersections.set_index(['RouteId', 'Intersecting_Route'], drop=False)

    for key, row in unique_intersections.set_index(['RouteId', 'Intersecting_Route'], drop=False).iterrows():
        route_a, route_b = key
        if key in seen_pairs:
            continue
        seen_pairs.add(key)

        # Check for the mirror record (Route B x Route A) to pair their mileposts
        mirror_key = (route_b, route_a)

        base_data = {
            "Topology_Node": row["Topology_Node"],
            "Elev_A_Ft": row["Elev_Ft"],
            "Elev_Diff_Ft": row["Elev_Diff_Ft"],
            "Lon": row["Lon"],
            "Lat": row["Lat"],
            "Route_A": route_a,
            "MP_A": row["Milepost"],
            "Route_B": route_b,
        }

        if mirror_key in uix.index and mirror_key not in seen_pairs:
            mirror_row = uix.loc[mirror_key]
            if isinstance(mirror_row, pd.DataFrame):
                mirror_row = mirror_row.iloc[0]
            seen_pairs.add(mirror_key)
            base_data["MP_B"] = mirror_row["Milepost"]
            base_data["Elev_B_Ft"] = mirror_row["Elev_Ft"]
        else:
            base_data["MP_B"] = None
            base_data["Elev_B_Ft"] = None

        combined_rows.append(base_data)

    # Build the GeoDataFrame and export
    df_int = pd.DataFrame(combined_rows)
    if not df_int.empty:
        gdf_int = gpd.GeoDataFrame(
            df_int,
            geometry=gpd.points_from_xy(df_int.Lon, df_int.Lat),
            crs="EPSG:4326"
        )
        write_gdf_with_retry(gdf_int, out_path, driver="GPKG")
        logging.info(f"Saved Intersections GPKG to: {out_path}")

def _save_map_if_under_limit(m, out_path: str, max_size_mb: float, map_label: str) -> bool:
    """
    Renders a folium.Map to HTML in memory and writes it only if it is
    under max_size_mb, so an oversized map never fills the disk.

    The HTML maps are previews made after the CSV/GeoJSON/GPKG exports are
    saved, so any rendering failure is logged and skipped rather than
    ending a long run at its last step.

    Returns True if the file was written, False if it was skipped (either
    for size or because rendering itself failed).
    """
    try:
        html_str = m.get_root().render()
    except Exception as e:
        logging.warning(
            f"Could not render {map_label}: {type(e).__name__}: {e}\n"
            f"  The same data is still available in the CSV/GeoJSON/GPKG "
            f"exports for this state -- only this HTML preview was skipped."
        )
        return False

    size_mb = len(html_str.encode("utf-8")) / 1e6

    if size_mb > max_size_mb:
        logging.warning(
            f"Skipped saving {map_label} ({size_mb:.0f} MB, exceeds "
            f"MAX_MAP_HTML_SIZE_MB={max_size_mb:.0f}): {out_path}\n"
            f"  The same data is still available in the CSV/GeoJSON/GPKG "
            f"exports for this state -- only this HTML preview was skipped."
        )
        return False

    try:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(html_str)
        logging.info(f"Saved {map_label} ({size_mb:.0f} MB) to: {out_path}")
        return True
    except OSError as e:
        logging.warning(
            f"Could not write {map_label} to {out_path}: {e}\n"
            f"  The same data is still available in the CSV/GeoJSON/GPKG "
            f"exports for this state -- only this HTML preview was skipped."
        )
        return False


# Curve map tooltips: (column, label, decimals). Decimals None shows the
# value as text. Radius and length are in feet, as on the plan and profile
# sheets. Columns missing from a table are left out of its tooltip.
H_TOOLTIP_FIELDS = [
    ("RouteId", "Route", None),
    ("Calibrated_Start_MP", "Start RP", 3),
    ("Calibrated_End_MP", "End RP", 3),
    ("Bin", "Curve Class", None),
    ("Radius_ft", "Radius (ft)", 0),
    ("Min_Radius_ft", "Min Radius (ft)", 0),
    ("Delta", "Delta (deg)", 1),
    ("Tangent_ft", "Tangent T (ft)", 0),
    ("PI_MP", "PI RP", 3),
    ("Dir", "Direction", None),
    ("Length_ft", "Length (ft)", 0),
    ("Merge_Status", "Curve Type", None),
]
V_TOOLTIP_FIELDS = [
    ("RouteId", "Route", None),
    ("Calibrated_Start_MP", "Start RP", 3),
    ("Calibrated_End_MP", "End RP", 3),
    ("Type", "Type", None),
    ("VC_Class", "Vertical Curve Class", None),
    ("Length_ft", "Length (ft)", 0),
    ("Grade_In", "Grade In (%)", 2),
    ("Grade_Out", "Grade Out (%)", 2),
    ("Alg_Diff", "Algebraic Difference (%)", 2),
    ("K_Value", "K (ft/%)", 1),
    ("Design_Speed_Supported_Mph", "Design Speed Supported (mph)", 0),
    ("SSD_Provided_Ft", "Sight Distance Provided (ft)", 0),
]


def _tooltip_layer(gdf, fields, style_cols):
    """Return the columns a curve map layer needs: the style columns, the
    tooltip fields as display text (prefixed "Tip_" so they do not replace
    the style columns), and the geometry. Writing only these keeps the map
    file small; the full tables are in the CSV, GeoJSON and GeoPackage files.
    Min_Radius_ft is made from Min_Radius_m. Blank values show as "-"."""
    src = gdf.copy()
    if "Min_Radius_m" in src.columns:
        src["Min_Radius_ft"] = pd.to_numeric(src["Min_Radius_m"], errors="coerce") * FEET_PER_METER
    out = gpd.GeoDataFrame(src[[c for c in style_cols if c in src.columns]].copy(),
                           geometry=src.geometry, crs=src.crs)
    for col, _, dec in fields:
        if col not in src.columns:
            continue
        if dec is None:
            out["Tip_" + col] = src[col].fillna("-").astype(str)
        else:
            v = pd.to_numeric(src[col], errors="coerce")
            out["Tip_" + col] = [f"{x:,.{dec}f}" if pd.notna(x) else "-" for x in v]
    return out


def _tooltip(gdf, fields):
    """GeoJsonTooltip for a layer made by _tooltip_layer."""
    present = [(col, label) for col, label, _ in fields if "Tip_" + col in gdf.columns]
    return folium.GeoJsonTooltip(fields=["Tip_" + c for c, _ in present],
                                 aliases=[label for _, label in present])


def generate_html_map(df_h, df_v, df_g, df_vtx, out_html, params):
    """
    Generates three separate HTML map files instead of one combined map:
    - out_html: horizontal/vertical curves only.
    - out_html with "_grades" inserted before the extension: grade
      segments colored by signed grade.
    - out_html with "_intersections" inserted before the extension:
      at-grade and grade-separated (interchange) markers only.

    The intersections are on their own map because on dense state
    networks they would make a combined file too large to open in a
    browser.
    """
    import numpy as np
    out_html_curves = out_html
    base, ext = os.path.splitext(out_html)
    out_html_intersections = f"{base}_intersections{ext}"
    out_html_grades = f"{base}_grades{ext}"

    color_map = {'A': 'green', 'B': '#a6d96a', 'C': '#fdae61', 'D': '#d7191c', 'E': '#9e0142', 'F': 'purple'}

    # ============================================================
    # BASEMAP
    # ============================================================
    # Esri World Light Gray Base: free, needs no key, and a muted
    # background the class colors read well against. The OpenStreetMap
    # tile servers do not allow programmatic use at this scale, and CARTO's
    # free tiles now require a key. Another source can be set with
    # params["BASEMAP_TILE_URL"] and params["BASEMAP_ATTR"]. A full URL is
    # used rather than a provider name, whose spelling varies between
    # folium/xyzservices versions.
    #
    # This service has tiles only through zoom 16; past that it returns a
    # "Map data not yet available" image. MAX_NATIVE_ZOOM tells Leaflet to
    # enlarge the zoom-16 tiles instead, and MAX_ZOOM is set higher so the
    # curve and intersection layers can still be zoomed in further.
    default_tile_url = "https://services.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}"
    default_tile_attr = 'Tiles &copy; Esri &mdash; Esri, HERE, Garmin, &copy; OpenStreetMap contributors, and the GIS user community'
    basemap_tile_url = params.get("BASEMAP_TILE_URL", default_tile_url)
    basemap_attr = params.get("BASEMAP_ATTR", default_tile_attr)
    basemap_max_native_zoom = params.get("BASEMAP_MAX_NATIVE_ZOOM", 16)
    basemap_max_zoom = params.get("BASEMAP_MAX_ZOOM", 19)

    def _add_basemap(m):
        """Attach the configured basemap tile layer to a fresh folium.Map
        that was created with tiles=None, using max_native_zoom so deep
        zoom never hits a "Map data not yet available" placeholder tile."""
        folium.TileLayer(
            tiles=basemap_tile_url,
            attr=basemap_attr,
            name="Basemap",
            max_zoom=basemap_max_zoom,
            max_native_zoom=basemap_max_native_zoom,
            control=False,
        ).add_to(m)

    # ============================================================
    # RUN-PARAMETERS CORNER PANEL (core.rat_param_summary), on every map
    # ============================================================
    route_ids_present = None
    if not df_h.empty and "RouteId" in df_h.columns:
        route_ids_present = df_h["RouteId"].nunique()
    elif not df_v.empty and "RouteId" in df_v.columns:
        route_ids_present = df_v["RouteId"].nunique()
    route_label = None
    if route_ids_present == 1:
        route_label = str((df_h["RouteId"].iloc[0] if not df_h.empty else df_v["RouteId"].iloc[0]))
    elif route_ids_present and route_ids_present > 1:
        route_label = f"{route_ids_present:,} routes"
    param_summary = build_run_param_summary(params, route_id=route_label)
    param_panel_html = render_param_panel_html(param_summary)

    # ============================================================
    # MAP 1: CURVES
    # ============================================================
    m_curves = folium.Map(
        location=[39.5, -98.35], zoom_start=6,
        tiles=None, max_zoom=basemap_max_zoom,
    )
    _add_basemap(m_curves)
    bounds_list = []

    if not df_h.empty and "geometry" in df_h.columns:
        gdf_h = gpd.GeoDataFrame(df_h, geometry="geometry", crs="EPSG:4326")
        if params.get("SIMPLIFY_GEOMETRY", True):
            gdf_h["geometry"] = gdf_h["geometry"].simplify(tolerance=0.00005, preserve_topology=True)
        bounds_list.append(gdf_h.total_bounds)
        gdf_h = _tooltip_layer(gdf_h, H_TOOLTIP_FIELDS, ["Bin", "Merge_Status"])
        folium.GeoJson(
            gdf_h, name="Horizontal Curves",
            style_function=lambda f: {
                "color": color_map.get(f['properties'].get('Bin', 'A'), 'gray'),
                "weight": 4, "dashArray": '10, 10' if f['properties'].get('Merge_Status') == 'Compound' else ''
            },
            tooltip=_tooltip(gdf_h, H_TOOLTIP_FIELDS)
        ).add_to(m_curves)

    if not df_v.empty and "geometry" in df_v.columns:
        gdf_v = gpd.GeoDataFrame(df_v, geometry="geometry", crs="EPSG:4326")
        if params.get("SIMPLIFY_GEOMETRY", True):
            gdf_v["geometry"] = gdf_v["geometry"].simplify(tolerance=0.00005, preserve_topology=True)
        bounds_list.append(gdf_v.total_bounds)
        gdf_v = _tooltip_layer(gdf_v, V_TOOLTIP_FIELDS, ["VC_Class"])
        folium.GeoJson(
            gdf_v, name="Vertical Curves",
            style_function=lambda f: {"color": color_map.get(f['properties'].get('VC_Class', 'A'), 'gray'), "weight": 4},
            tooltip=_tooltip(gdf_v, V_TOOLTIP_FIELDS)
        ).add_to(m_curves)

    if bounds_list:
        b = np.vstack(bounds_list)
        minx, miny, maxx, maxy = np.min(b[:, 0]), np.min(b[:, 1]), np.max(b[:, 2]), np.max(b[:, 3])
        m_curves.fit_bounds([[miny, minx], [maxy, maxx]])

    legend_html = '''<div style="position: fixed; bottom: 50px; right: 50px; width: 160px; border:2px solid grey; z-index:9999; background:white; padding: 10px; font-family: sans-serif; font-size: 12px;">
    <b>Curve Class</b><br><i style="background:green; width:10px; height:10px; display:inline-block;"></i> A<br><i style="background:#a6d96a; width:10px; height:10px; display:inline-block;"></i> B<br><i style="background:#fdae61; width:10px; height:10px; display:inline-block;"></i> C<br><i style="background:#d7191c; width:10px; height:10px; display:inline-block;"></i> D<br><i style="background:#9e0142; width:10px; height:10px; display:inline-block;"></i> E<br><i style="background:purple; width:10px; height:10px; display:inline-block;"></i> F<br>
    <hr style="margin: 5px 0; border: 0; border-top: 1px solid #ccc;"><b>Curve Type</b><br><i style="border-top: 3px solid black; width:15px; display:inline-block; margin-bottom: 3px;"></i> Simple / Vertical<br><i style="border-top: 3px dashed black; width:15px; display:inline-block; margin-bottom: 3px;"></i> Compound (H)<br>
    <hr style="margin: 5px 0; border: 0; border-top: 1px solid #ccc;">Horizontal: degree of curve.<br>Vertical: design speed supported<br>(A 70+ mph ... F 25 mph or less).</div>'''
    m_curves.get_root().html.add_child(folium.Element(legend_html))
    m_curves.get_root().html.add_child(folium.Element(param_panel_html))
    folium.LayerControl().add_to(m_curves)
    max_map_mb = params.get("MAX_MAP_HTML_SIZE_MB", 500.0)
    _save_map_if_under_limit(m_curves, out_html_curves, max_map_mb, "Curves Map")

    # ============================================================
    # MAP 2: GRADES
    # ============================================================
    if df_g is not None and not df_g.empty and "geometry" in df_g.columns:
        m_grades = folium.Map(
            location=[39.5, -98.35], zoom_start=6,
            tiles=None, max_zoom=basemap_max_zoom,
        )
        _add_basemap(m_grades)
        gdf_g = gpd.GeoDataFrame(df_g[df_g["geometry"].notna()], geometry="geometry", crs="EPSG:4326")
        if params.get("SIMPLIFY_GEOMETRY", True):
            gdf_g["geometry"] = gdf_g["geometry"].simplify(tolerance=0.00005, preserve_topology=True)
        gdf_g["Grade_Label"] = gdf_g["Grade_Pct"].map(lambda g: f"{g:+.2f}%")
        gdf_g["Signed_Class"] = [
            "A" if b == "A" else ("+" if g > 0 else "-") + b
            for g, b in zip(gdf_g["Grade_Pct"], gdf_g["Grade_Bin"])
        ]
        folium.GeoJson(
            gdf_g[["RouteId", "Calibrated_Start_MP", "Calibrated_End_MP", "Length_ft",
                   "Grade_Label", "Grade_Bin", "Signed_Class", "geometry"]],
            name="Grades",
            style_function=lambda f: {"color": GRADE_SIGN_COLORS.get(f['properties'].get('Signed_Class'), 'gray'),
                                      "weight": 4},
            tooltip=folium.GeoJsonTooltip(
                fields=["RouteId", "Calibrated_Start_MP", "Calibrated_End_MP", "Grade_Label", "Grade_Bin", "Length_ft"],
                aliases=["Route", "Start RP", "End RP", "Grade", "Grade Class", "Length (ft)"],
            ),
        ).add_to(m_grades)
        minx, miny, maxx, maxy = gdf_g.total_bounds
        m_grades.fit_bounds([[miny, minx], [maxy, maxx]])

        rows = []
        for key, label in GRADE_LEGEND_ROWS:
            rows.append(f'<i style="background:{GRADE_SIGN_COLORS[key]}; width:10px; height:10px; '
                        f'display:inline-block;"></i> {label}<br>')
        grade_legend_html = (
            '<div style="position: fixed; bottom: 50px; right: 50px; width: 190px; border:2px solid grey; '
            'z-index:9999; background:white; padding: 10px; font-family: sans-serif; font-size: 12px;">'
            '<b>Grade</b><br>' + "".join(rows) +
            '<hr style="margin: 5px 0; border: 0; border-top: 1px solid #ccc;">'
            '+ rises, - falls, in the direction of increasing reference point.</div>'
        )
        m_grades.get_root().html.add_child(folium.Element(grade_legend_html))
        m_grades.get_root().html.add_child(folium.Element(param_panel_html))
        folium.LayerControl().add_to(m_grades)
        _save_map_if_under_limit(m_grades, out_html_grades, max_map_mb, "Grades Map")

    # ============================================================
    # MAP 3: INTERSECTIONS (At-Grade + Grade-Separated)
    # ============================================================
    m_intersections = folium.Map(
        location=[39.5, -98.35], zoom_start=6,
        tiles=None, max_zoom=basemap_max_zoom,
    )
    _add_basemap(m_intersections)
    marker_bounds = []

    if not df_vtx.empty and 'Topology_Node' in df_vtx.columns:
        # Unknown Clearance (5-10 ft elevation difference) gets its own
        # layer so those crossings can be reviewed.
        intersections = df_vtx[df_vtx['Topology_Node'].isin(["At-Grade", "Grade-Separated", "Unknown Clearance"])]

        # One point per pair of crossing routes keeps the map responsive.
        if not intersections.empty:
            # Deduplicated on the route pair, not the crossing route alone:
            # the latter would merge every crossing of one route (every
            # street crossing 14th St NW in DC, say) into a single marker.
            unique_intersections = intersections.drop_duplicates(subset=['RouteId', 'Intersecting_Route'])

            # Combine the two markers that represent the same physical
            # crossing (RouteId=A/Intersecting_Route=B and RouteId=B/
            # Intersecting_Route=A) into a single marker showing both
            # routes' own reference points, instead of one marker per
            # route per crossing.
            combined_rows = []
            seen_pairs = set()
            uix = unique_intersections.set_index(['RouteId', 'Intersecting_Route'], drop=False)
            for key, row in unique_intersections.set_index(['RouteId', 'Intersecting_Route'], drop=False).iterrows():
                route_a, route_b = key
                if key in seen_pairs:
                    continue
                seen_pairs.add(key)
                mirror_key = (route_b, route_a)
                if mirror_key in uix.index and mirror_key not in seen_pairs:
                    mirror_row = uix.loc[mirror_key]
                    if isinstance(mirror_row, pd.DataFrame):
                        mirror_row = mirror_row.iloc[0]
                    seen_pairs.add(mirror_key)
                    combined_rows.append({
                        "Topology_Node": row["Topology_Node"],
                        "elev_a": row["Elev_Ft"],
                        "elev_b": mirror_row["Elev_Ft"],
                        "elev_diff": row["Elev_Diff_Ft"],
                        "Lat": row["Lat"], "Lon": row["Lon"],
                        "route_a": route_a, "mp_a": row["Milepost"],
                        "route_b": route_b, "mp_b": mirror_row["Milepost"],
                        "lat_b": mirror_row["Lat"], "lon_b": mirror_row["Lon"],
                    })
                else:
                    combined_rows.append({
                        "Topology_Node": row["Topology_Node"],
                        "elev_a": row["Elev_Ft"],
                        "elev_b": None,
                        "elev_diff": None,
                        "Lat": row["Lat"], "Lon": row["Lon"],
                        "route_a": route_a, "mp_a": row["Milepost"],
                        "route_b": route_b, "mp_b": None,
                        "lat_b": None, "lon_b": None,
                    })

            # GeoJson circle-marker layers rather than individual
            # folium.Marker objects, each of which carries its own icon and
            # popup HTML. At California scale (about 656,000 crossings) the
            # Marker version filled the disk; this is about 74% smaller.
            # The points do not cluster at low zoom.
            df_int = pd.DataFrame(combined_rows)
            gdf_int = gpd.GeoDataFrame(
                df_int,
                geometry=gpd.points_from_xy(df_int["Lon"], df_int["Lat"]),
                crs="EPSG:4326",
            )

            for node_type, color, layer_name in [
                ("At-Grade", "green", "At-Grade Intersections"),
                ("Grade-Separated", "orange", "Interchanges (Grade-Separated)"),
                ("Unknown Clearance", "gray", "Unknown Clearance (Needs Review)"),
            ]:
                subset = gdf_int[gdf_int["Topology_Node"] == node_type]
                if subset.empty:
                    continue
                folium.GeoJson(
                    subset,
                    name=layer_name,
                    marker=folium.CircleMarker(radius=4, fill=True, fill_opacity=0.85, weight=1),
                    style_function=lambda f, c=color: {"color": c, "fillColor": c},
                    tooltip=folium.GeoJsonTooltip(
                        fields=["Topology_Node", "route_a", "route_b"],
                        aliases=["Type", "Route A", "Route B"],
                    ),
                    popup=folium.GeoJsonPopup(
                        fields=["Topology_Node", "route_a", "mp_a", "elev_a", "route_b", "mp_b", "elev_b", "elev_diff"],
                        aliases=["Node Type", "Route A", "MP A", "Elev A (ft)", "Route B", "MP B", "Elev B (ft)", "Elev Diff (ft)"],
                    ),
                ).add_to(m_intersections)
                marker_bounds.extend(zip(subset["Lat"], subset["Lon"]))

    if marker_bounds:
        lats = [p[0] for p in marker_bounds]
        lons = [p[1] for p in marker_bounds]
        m_intersections.fit_bounds([[min(lats), min(lons)], [max(lats), max(lons)]])

    m_intersections.get_root().html.add_child(folium.Element(param_panel_html))
    folium.LayerControl().add_to(m_intersections)
    _save_map_if_under_limit(m_intersections, out_html_intersections, max_map_mb, "Intersections Map")

def generate_dashboard(df_h, df_v, df_g, df_health, out_html, out_dir, state_fips="", df_vtx=None, params=None):
    import matplotlib.ticker as mticker

    def _save(fig, path):
        try:
            fig.tight_layout()
            fig.savefig(path, dpi=120)
            plt.close(fig)
            return path
        except Exception:
            plt.close(fig)
            return None

    BIN_ORDER  = list("ABCDEF")
    BIN_COLORS = ["#1a9641", "#a6d96a", "#fdae61", "#d7191c", "#9e0142", "#4d0055"]
    FS_LABEL   = "Functional System (1 = Interstate, 7 = Local)"

    # --- Chart 1: Horizontal curve bins ---
    chart_h = os.path.join(out_dir, "chart_horizontal_bins.png")
    if not df_h.empty and "Bin" in df_h.columns:
        vc = df_h["Bin"].value_counts().reindex(BIN_ORDER, fill_value=0)
        fig, ax = plt.subplots(figsize=(6, 4))
        ax.bar(BIN_ORDER, vc.values, color=BIN_COLORS)
        ax.set_title("Horizontal Curve Count by Severity Class")
        ax.set_xlabel("Severity Class"); ax.set_ylabel("Count")
        _save(fig, chart_h)

    # --- Chart 2: Vertical curve classes ---
    chart_v = os.path.join(out_dir, "chart_vertical_bins.png")
    if not df_v.empty and "VC_Class" in df_v.columns:
        vc = df_v["VC_Class"].value_counts().reindex(BIN_ORDER, fill_value=0)
        fig, ax = plt.subplots(figsize=(6, 4))
        ax.bar(BIN_ORDER, vc.values, color=BIN_COLORS)
        ax.set_title("Vertical Curve Count by Vertical Curve Class\n(design speed supported)")
        ax.set_xlabel("Vertical Curve Class"); ax.set_ylabel("Count")
        _save(fig, chart_v)

    # --- Chart 2b: Miles by grade class ---
    chart_g = os.path.join(out_dir, "chart_grade_miles.png")
    if df_g is not None and not df_g.empty and "Grade_Bin" in df_g.columns:
        miles = (df_g.groupby("Grade_Bin")["Length_ft"].sum() / 5280.0).reindex(BIN_ORDER, fill_value=0)
        fig, ax = plt.subplots(figsize=(6, 4))
        ax.bar(BIN_ORDER, miles.values, color=BIN_COLORS)
        ax.set_title("Miles by Grade Class")
        ax.set_xlabel("Grade Class"); ax.set_ylabel("Route-Miles")
        _save(fig, chart_g)

    # --- Chart 3: Horizontal curves by functional system ---
    chart_fs_h = os.path.join(out_dir, "chart_fsystem_horizontal.png")
    if not df_h.empty and "Bin" in df_h.columns and "FSystem" in df_h.columns:
        ct = pd.crosstab(df_h["FSystem"], df_h["Bin"]).reindex(columns=BIN_ORDER, fill_value=0)
        fig, ax = plt.subplots(figsize=(8, 5))
        ct.plot(kind="bar", stacked=True, color=BIN_COLORS, ax=ax)
        ax.set_title("Horizontal Curves by Functional System")
        ax.set_ylabel("Count"); ax.set_xlabel(FS_LABEL)
        ax.legend(title="Severity Class", bbox_to_anchor=(1.05, 1), loc="upper left")
        ax.tick_params(axis="x", rotation=0)
        _save(fig, chart_fs_h)

    # --- Chart 4: Vertical curves by functional system ---
    chart_fs_v = os.path.join(out_dir, "chart_fsystem_vertical.png")
    if not df_v.empty and "VC_Class" in df_v.columns and "FSystem" in df_v.columns:
        ct = pd.crosstab(df_v["FSystem"], df_v["VC_Class"]).reindex(columns=BIN_ORDER, fill_value=0)
        fig, ax = plt.subplots(figsize=(8, 5))
        ct.plot(kind="bar", stacked=True, color=BIN_COLORS, ax=ax)
        ax.set_title("Vertical Curves by Functional System")
        ax.set_ylabel("Count"); ax.set_xlabel(FS_LABEL)
        ax.legend(title="Vertical Curve Class", bbox_to_anchor=(1.05, 1), loc="upper left")
        ax.tick_params(axis="x", rotation=0)
        _save(fig, chart_fs_v)

    # --- Chart 4b: Grade class miles by functional system ---
    chart_fs_g = os.path.join(out_dir, "chart_fsystem_grades.png")
    if df_g is not None and not df_g.empty and "Grade_Bin" in df_g.columns and "FSystem" in df_g.columns:
        ct = (df_g.pivot_table(index="FSystem", columns="Grade_Bin", values="Length_ft",
                               aggfunc="sum", fill_value=0.0)
              .reindex(columns=BIN_ORDER, fill_value=0.0) / 5280.0)
        fig, ax = plt.subplots(figsize=(8, 5))
        ct.plot(kind="bar", stacked=True, color=BIN_COLORS, ax=ax)
        ax.set_title("Grade Class by Functional System")
        ax.set_ylabel("Route-Miles"); ax.set_xlabel(FS_LABEL)
        ax.legend(title="Grade Class", bbox_to_anchor=(1.05, 1), loc="upper left")
        ax.tick_params(axis="x", rotation=0)
        _save(fig, chart_fs_g)

    # --- Chart 5: System Health RMSE with P50/P80/P95 bands ---
    chart_health = os.path.join(out_dir, "chart_health_rmse.png")
    if not df_health.empty and "FSystem" in df_health.columns:
        grp_h  = df_health.groupby("FSystem")["RMSE_H_ft"]
        grp_v  = df_health.groupby("FSystem")["RMSE_V_ft"]
        fs_vals = sorted(df_health["FSystem"].unique())
        x, width = np.arange(len(fs_vals)), 0.35

        def _pct(grp, f, q):
            return grp.get_group(f).quantile(q) if f in grp.groups else 0

        h_p50 = [_pct(grp_h, f, 0.50) for f in fs_vals]
        h_p80 = [_pct(grp_h, f, 0.80) for f in fs_vals]
        h_p95 = [_pct(grp_h, f, 0.95) for f in fs_vals]
        v_p50 = [_pct(grp_v, f, 0.50) for f in fs_vals]
        v_p80 = [_pct(grp_v, f, 0.80) for f in fs_vals]
        v_p95 = [_pct(grp_v, f, 0.95) for f in fs_vals]

        fig, ax = plt.subplots(figsize=(10, 5))
        ax.bar(x - width/2, h_p50, width, label="H Drift (P50)", color="coral",          alpha=0.9)
        ax.bar(x + width/2, v_p50, width, label="V Drift (P50)", color="mediumseagreen", alpha=0.9)
        ax.errorbar(x - width/2, h_p80,
                    yerr=[np.zeros(len(fs_vals)), np.array(h_p95) - np.array(h_p80)],
                    fmt="none", color="darkred",   capsize=4, label="H P80–P95")
        ax.errorbar(x + width/2, v_p80,
                    yerr=[np.zeros(len(fs_vals)), np.array(v_p95) - np.array(v_p80)],
                    fmt="none", color="darkgreen", capsize=4, label="V P80–P95")
        ax.set_title("System Health: Spline Deviation by Functional System\n"
                     "(Bars = median; error bars extend from 80th to 95th percentile)")
        ax.set_ylabel("RMSE Deviation (ft)"); ax.set_xlabel(FS_LABEL)
        ax.set_xticks(x); ax.set_xticklabels(fs_vals); ax.legend()
        _save(fig, chart_health)

    # --- Chart 6: Horizontal scatter — Length vs. Radius ---
    chart_scatter_h = os.path.join(out_dir, "chart_scatter_horizontal.png")
    if not df_h.empty and "Radius_m" in df_h.columns and "Length_m" in df_h.columns:
        fig, ax = plt.subplots(figsize=(8, 5))
        ax.scatter(df_h["Radius_m"] * FEET_PER_METER, df_h["Length_m"] * FEET_PER_METER,
                   alpha=0.4, c="darkorange", edgecolor="black", s=18)
        ax.set_title("Horizontal Curve Diagnostics: Length vs. Radius")
        ax.set_xlabel("Radius (ft)"); ax.set_ylabel("Curve Length (ft)")
        ax.set_xlim(0, 15000); ax.grid(True, linestyle="--", alpha=0.5)
        _save(fig, chart_scatter_h)

    # --- Chart 7: Vertical K-Value distribution ---
    chart_hist_v = os.path.join(out_dir, "chart_hist_vertical.png")
    if not df_v.empty and "K_Value" in df_v.columns:
        fig, ax = plt.subplots(figsize=(8, 5))
        df_v["K_Value"].clip(upper=1500).plot(kind="hist", bins=40, color="teal",
                                               edgecolor="black", ax=ax)
        ax.set_title("Vertical Curve Diagnostics: K-Value Distribution (capped at 1,500)")
        ax.set_xlabel("K-Value (ft per % grade change)"); ax.set_ylabel("Frequency")
        ax.grid(True, linestyle="--", alpha=0.5)
        _save(fig, chart_hist_v)

    # --- Chart 7b: IRI Reported vs. Micro Jitter ---
    # IRI_Reported is the HPMS section value (in/mi), drawn as a step across
    # each section. Micro_Jitter_Inches is the RAT roughness proxy at each
    # vertex: a height in inches (filtered difference between the repaired
    # DEM profile and the smoothed profile), not a slope statistic like IRI.
    # The two have different units, so each gets its own axis.
    chart_iri_jitter = os.path.join(out_dir, "chart_iri_jitter.png")
    try:
        if df_vtx is not None and not df_vtx.empty:
            has_iri     = "IRI_Reported"      in df_vtx.columns
            has_jitter  = "Micro_Jitter_Inches" in df_vtx.columns
            has_mp      = "Milepost"           in df_vtx.columns

            if has_mp and (has_iri or has_jitter):
                fig, ax = plt.subplots(figsize=(12, 5))
                handles = []

                if has_iri:
                    iri_vals = pd.to_numeric(df_vtx["IRI_Reported"], errors="coerce")
                    handles += ax.step(
                        df_vtx["Milepost"], iri_vals,
                        color="darkorange", linewidth=1.4, alpha=0.85, where="post",
                        label="IRI Reported (HPMS section value, in/mi)",
                    )
                    ax.set_ylabel("IRI Reported (in/mi)", color="darkorange")
                    ax.tick_params(axis="y", colors="darkorange")

                if has_jitter:
                    ax_j = ax.twinx() if has_iri else ax
                    jitter_vals = pd.to_numeric(df_vtx["Micro_Jitter_Inches"], errors="coerce")
                    handles += ax_j.plot(
                        df_vtx["Milepost"], jitter_vals,
                        color="steelblue", linewidth=0.9, alpha=0.75,
                        label="Micro Jitter (RAT roughness proxy, in)",
                    )
                    ax_j.set_ylabel("Micro Jitter (in)", color="steelblue")
                    ax_j.tick_params(axis="y", colors="steelblue")

                ax.set_title("Ride Quality: HPMS IRI and RAT Micro Jitter by Milepost")
                ax.set_xlabel("Milepost (mi)")
                # Legend on the top axis so the second line is not drawn over it.
                (ax_j if has_jitter else ax).legend(handles=handles, loc="upper right")
                ax.grid(True, linestyle="--", alpha=0.4)
                _save(fig, chart_iri_jitter)
    except Exception:
        chart_iri_jitter = None

    # --- Chart 8: Curve density per 100 route-miles ---
    chart_density = os.path.join(out_dir, "chart_curve_density.png")
    try:
        # Route-miles come from the grade segments, which cover every
        # processed mile once.
        if (not df_h.empty and "FSystem" in df_h.columns
                and not df_v.empty and "FSystem" in df_v.columns
                and df_g is not None and not df_g.empty and "FSystem" in df_g.columns):
            route_miles    = df_g.groupby("FSystem")["Length_ft"].sum() / 5280.0
            h_count        = df_h.groupby("FSystem").size()
            v_count        = df_v.groupby("FSystem").size()
            density_h      = (h_count / route_miles * 100).fillna(0)
            density_v      = (v_count / route_miles * 100).fillna(0)
            fs_vals        = sorted(set(density_h.index) | set(density_v.index))
            x = np.arange(len(fs_vals))
            fig, ax = plt.subplots(figsize=(8, 5))
            ax.bar(x - 0.2, [density_h.get(f, 0) for f in fs_vals], 0.4,
                   label="Horizontal", color="darkorange", alpha=0.85)
            ax.bar(x + 0.2, [density_v.get(f, 0) for f in fs_vals], 0.4,
                   label="Vertical",   color="steelblue",  alpha=0.85)
            ax.set_title("Curve Density by Functional System\n(Curves per 100 Route-Miles)")
            ax.set_ylabel("Curves per 100 Route-Miles"); ax.set_xlabel(FS_LABEL)
            ax.set_xticks(x); ax.set_xticklabels(fs_vals); ax.legend()
            _save(fig, chart_density)
    except Exception:
        chart_density = None

    # --- Chart 9: Cumulative severity CDF ---
    chart_cdf = os.path.join(out_dir, "chart_severity_cdf.png")
    try:
        fig, axes = plt.subplots(1, 2, figsize=(12, 5))
        bin_to_num = {b: i + 1 for i, b in enumerate("ABCDEF")}
        if not df_h.empty and "Bin" in df_h.columns:
            h_num  = df_h["Bin"].map(bin_to_num).dropna()
            counts = [((h_num <= v).sum() / len(h_num)) * 100 for v in range(1, 7)]
            axes[0].step(list("ABCDEF"), counts, where="post", color="darkorange", linewidth=2)
            axes[0].set_ylim(0, 105)
            axes[0].yaxis.set_major_formatter(mticker.PercentFormatter())
            axes[0].set_title("Cumulative Horizontal Severity Distribution")
            axes[0].set_xlabel("Severity Class (A = Mildest)")
            axes[0].set_ylabel("Cumulative % of Curves")
            axes[0].grid(True, linestyle="--", alpha=0.5)
        if not df_v.empty and "VC_Class" in df_v.columns:
            v_num  = df_v["VC_Class"].map(bin_to_num).dropna()
            counts = [((v_num <= vv).sum() / len(v_num)) * 100 for vv in range(1, 7)]
            axes[1].step(list("ABCDEF"), counts, where="post", color="steelblue", linewidth=2)
            axes[1].set_ylim(0, 105)
            axes[1].yaxis.set_major_formatter(mticker.PercentFormatter())
            axes[1].set_title("Cumulative Vertical Curve Class Distribution")
            axes[1].set_xlabel("Vertical Curve Class (A = Mildest)")
            axes[1].set_ylabel("Cumulative % of Curves")
            axes[1].grid(True, linestyle="--", alpha=0.5)
        _save(fig, chart_cdf)
    except Exception:
        chart_cdf = None

    # --- Chart 10: CREST vs. SAG by functional system ---
    chart_crest_sag = os.path.join(out_dir, "chart_crest_sag.png")
    try:
        if not df_v.empty and "Type" in df_v.columns and "FSystem" in df_v.columns:
            ct = pd.crosstab(df_v["FSystem"], df_v["Type"])
            for col in ["CREST", "SAG"]:
                if col not in ct.columns:
                    ct[col] = 0
            ct = ct[["CREST", "SAG"]]
            fig, ax = plt.subplots(figsize=(8, 5))
            ct.plot(kind="bar", color=["orange", "mediumpurple"], ax=ax)
            ax.set_title("Vertical Curve Type by Functional System (CREST vs. SAG)")
            ax.set_ylabel("Count"); ax.set_xlabel(FS_LABEL)
            ax.tick_params(axis="x", rotation=0); ax.legend(title="Type")
            _save(fig, chart_crest_sag)
    except Exception:
        chart_crest_sag = None

    # --- Chart 11: Compound curve percentage by functional system ---
    chart_compound = os.path.join(out_dir, "chart_compound_pct.png")
    try:
        if not df_h.empty and "Merge_Status" in df_h.columns and "FSystem" in df_h.columns:
            grp = df_h.groupby("FSystem")
            pct = (grp["Merge_Status"].apply(lambda s: (s == "Compound").sum()) /
                   grp.size() * 100).fillna(0)
            fs_v = sorted(pct.index)
            fig, ax = plt.subplots(figsize=(8, 5))
            # Numeric positions with FS labels: matplotlib logs a message for
            # every axis of text labels that look like numbers.
            ax.bar(np.arange(len(fs_v)), [pct.get(f, 0) for f in fs_v],
                   color="slategray", alpha=0.85)
            ax.set_xticks(np.arange(len(fs_v)))
            ax.set_xticklabels([str(f) for f in fs_v])
            ax.yaxis.set_major_formatter(mticker.PercentFormatter())
            ax.set_title("Compound Horizontal Curve Percentage by Functional System")
            ax.set_ylabel("% of Curves Classified as Compound")
            ax.set_xlabel(FS_LABEL)
            ax.grid(True, linestyle="--", alpha=0.4, axis="y")
            _save(fig, chart_compound)
    except Exception:
        chart_compound = None

    # --- Chart 12: Raw DEM vs. Smoothed Elevation by Milepost ---
    # Plots both the smoothed elevation profile and the raw DEM sample at each
    # vertex. The raw DEM line uses a warm coral red at reduced weight so it
    # reads clearly as reference data beneath the smoothed profile.
    chart_elev = os.path.join(out_dir, "chart_elevation_profile.png")
    try:
        if df_vtx is not None and not df_vtx.empty:
            has_elev     = "Elev_Ft"     in df_vtx.columns
            has_elev_raw = "Elev_Raw_Ft" in df_vtx.columns
            has_mp       = "Milepost"    in df_vtx.columns

            if has_mp and (has_elev or has_elev_raw):
                fig, ax = plt.subplots(figsize=(14, 5))

                if has_elev_raw:
                    ax.plot(
                        df_vtx["Milepost"],
                        pd.to_numeric(df_vtx["Elev_Raw_Ft"], errors="coerce"),
                        color="#e05050", linewidth=0.8, alpha=0.50,
                        label="Raw DEM Elevation (ft)",
                        zorder=2,
                    )

                if has_elev:
                    ax.plot(
                        df_vtx["Milepost"],
                        pd.to_numeric(df_vtx["Elev_Ft"], errors="coerce"),
                        color="steelblue", linewidth=1.5, alpha=0.90,
                        label="Smoothed Elevation (ft)",
                        zorder=3,
                    )

                ax.set_title("Elevation Profile: Smoothed vs. Raw DEM")
                ax.set_xlabel("Milepost (mi)")
                ax.set_ylabel("Elevation (ft)")
                ax.legend(loc="upper right")
                ax.grid(True, linestyle="--", alpha=0.4)
                _save(fig, chart_elev)
    except Exception:
        chart_elev = None
    def _img(fname, max_w="500px"):
        path = os.path.join(out_dir, fname)
        return (f"<img src='{fname}' style='max-width:{max_w}; border:1px solid #ccc;'>"
                if os.path.exists(path) else "")

    html = f"""
<html><head><title>RAT Summary Dashboard</title></head>
<body style="font-family:Arial; margin:20px; background-color:#f8f9fa;">
<div style="background-color:white; padding:20px; border-radius:8px; box-shadow:0 4px 6px rgba(0,0,0,0.1);">
  <h2>Statewide Alignment Summary — State FIPS {state_fips}</h2>
  <p><strong>Horizontal curves detected:</strong> {len(df_h):,}</p>
  <p><strong>Vertical curves detected:</strong> {len(df_v):,}</p>
  <p><strong>Route-miles in grade segments:</strong> {(df_g["Length_ft"].sum() / 5280.0 if df_g is not None and not df_g.empty else 0):,.1f}</p>
</div>

<h3 style="margin-top:40px;">System Health</h3>
<p style="color:#6c757d; max-width:800px;">Average spline deviation (RMSE) by functional system.
Bars show the median deviation; error bars extend from the 80th to the 95th percentile.</p>
{_img("chart_health_rmse.png", "700px")}

<h3 style="margin-top:40px;">Curve Density</h3>
<p style="color:#6c757d; max-width:800px;">Curves per 100 route-miles by functional system,
normalizing for differences in network size across functional classes.</p>
{_img("chart_curve_density.png", "600px")}

<h3 style="margin-top:40px;">Cumulative Severity Distribution</h3>
<p style="color:#6c757d; max-width:800px;">Percentage of curves at or below each class.
Vertical curves are classed by the highest design speed their stopping sight distance supports
(A = 70 mph or more, F = 25 mph or less).</p>
{_img("chart_severity_cdf.png", "900px")}

<h3 style="margin-top:40px;">Severity by Functional System</h3>
<div style="display:flex; flex-wrap:wrap; gap:20px;">
  {_img("chart_fsystem_horizontal.png")} {_img("chart_fsystem_vertical.png")}
</div>

<h3 style="margin-top:40px;">Grades</h3>
<p style="color:#6c757d; max-width:800px;">Route-miles in each HPMS grade class. Grades are
measured between vertical points of intersection.</p>
<div style="display:flex; flex-wrap:wrap; gap:20px;">
  {_img("chart_grade_miles.png")} {_img("chart_fsystem_grades.png")}
</div>

<h3 style="margin-top:40px;">Vertical Curve Type Distribution</h3>
<p style="color:#6c757d; max-width:800px;">CREST and SAG curve counts by functional system.</p>
{_img("chart_crest_sag.png", "600px")}

<h3 style="margin-top:40px;">Compound Horizontal Curve Percentage</h3>
<p style="color:#6c757d; max-width:800px;">Percentage of horizontal curves classified as compound by functional system.</p>
{_img("chart_compound_pct.png", "600px")}

<h3 style="margin-top:40px;">Statewide Totals</h3>
<div style="display:flex; flex-wrap:wrap; gap:20px;">
  {_img("chart_horizontal_bins.png")} {_img("chart_vertical_bins.png")}
</div>

<h3 style="margin-top:40px;">Ride Quality: IRI and Micro Jitter</h3>
<p style="color:#6c757d; max-width:800px;">Orange step line (left axis) shows the HPMS-reported IRI value
per section, in inches per mile. Blue line (right axis) shows Micro Jitter, the RAT roughness proxy:
the high-pass filtered difference between the repaired DEM profile and the smoothed profile, as a
moving RMS height in inches. The two have different units and are not directly comparable; Micro
Jitter is for spotting relative changes along the route. Where IRI data is absent the orange line
will not appear.</p>
{_img("chart_iri_jitter.png", "900px")}

<h3 style="margin-top:40px;">Elevation Profile</h3>
<p style="color:#6c757d; max-width:800px;">Blue line is the smoothed elevation profile used
for all curve and grade analysis. Coral red line is the raw USGS DEM sample at each original
vertex, shown for reference. Divergence between the two indicates bridge structures, noise,
or sections where the smoother significantly modified the input geometry.</p>
{_img("chart_elevation_profile.png", "900px")}

<h3 style="margin-top:40px;">Advanced Diagnostics</h3>
<div style="display:flex; flex-wrap:wrap; gap:20px;">
  {_img("chart_scatter_horizontal.png")} {_img("chart_hist_vertical.png")}
</div>

</body></html>"""

    if params is not None:
        # Run-parameters corner panel (core.rat_param_summary), as on the maps.
        try:
            param_summary = build_run_param_summary(params, route_id=None)
            html = html.replace("</body></html>", render_param_panel_html(param_summary) + "\n</body></html>")
        except Exception as e:
            logging.warning(f"Could not render run-parameters panel on dashboard: {e}")

    with open(out_html, "w", encoding="utf-8") as f:
        f.write(html)
    logging.info(f"Saved Dashboard to: {out_html}")

def _fiona_type(dtype):
    """Map a numpy/pandas dtype to a fiona field type string."""
    if pd.api.types.is_integer_dtype(dtype):
        return "int"
    if pd.api.types.is_float_dtype(dtype):
        return "float"
    return "str"


class VerticesGpkgWriter:
    """The vertices GeoPackage written one group of the vertex table at a time
    (VertexStore), 50,000 rows at a time within each, as export_vertices_gpkg_batched
    does for a whole table. dtypes: the column types of the whole table, so the
    fields are the same as for a table written at once."""

    def __init__(self, out_path: str, dtypes: dict, batch_size: int = 50_000):
        self.out_path, self.batch_size = out_path, batch_size
        self.prop_cols = [c for c in dtypes if c not in ("Lon", "Lat")]
        self.schema = {"geometry": "Point",
                       "properties": {col: _fiona_type(dtypes[col]) for col in self.prop_cols}}
        self.n_written = 0
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=".*removed in version 2.0.*")
            crs = fiona.crs.CRS.from_epsg(4326)
        # Retries if OneDrive, antivirus or an indexer briefly locks the file
        # (as write_gdf_with_retry does in rat_core.py).
        max_attempts = 5
        for attempt in range(max_attempts):
            try:
                with warnings.catch_warnings():
                    warnings.filterwarnings("ignore", message=".*removed in version 2.0.*")
                    self.dst = fiona.open(out_path, mode="w", driver="GPKG", schema=self.schema, crs=crs)
                break
            except (PermissionError, OSError) as e:
                if attempt == max_attempts - 1:
                    raise
                logging.warning(f"Could not write {out_path} (attempt {attempt + 1}/{max_attempts}): {e}. Retrying in 3s...")
                time.sleep(3)
        logging.info(f"Writing vertices to GPKG in batches of {batch_size:,}: {out_path}")

    def write(self, df_vtx: pd.DataFrame):
        n_total = len(df_vtx)
        for start in range(0, n_total, self.batch_size):
            end = min(start + self.batch_size, n_total)
            batch = df_vtx.iloc[start:end]
            lons = batch["Lon"].to_numpy(); lats = batch["Lat"].to_numpy()
            prop_arrays = {col: batch[col].to_numpy() for col in self.prop_cols}
            records = []
            for i in range(len(batch)):
                geom = {"type": "Point", "coordinates": (float(lons[i]), float(lats[i]))}
                props = {}
                for col in self.prop_cols:
                    val = prop_arrays[col][i]
                    if val is None or (isinstance(val, float) and np.isnan(val)):
                        props[col] = None
                    elif self.schema["properties"][col] == "int":
                        props[col] = int(val)
                    elif self.schema["properties"][col] == "float":
                        props[col] = float(val)
                    else:
                        props[col] = str(val) if val is not None else None
                records.append({"geometry": geom, "properties": props})
            self.dst.writerecords(records)
            before = self.n_written
            self.n_written += (end - start)
            if self.n_written // 500_000 > before // 500_000:
                logging.info(f"  ...wrote {self.n_written:,} vertices")

    def close(self):
        self.dst.close()
        logging.info(f"Saved Vertices GPKG ({self.n_written:,} vertices) to: {self.out_path}")


def export_vertices_gpkg_batched(df_vtx: pd.DataFrame, out_path: str, batch_size: int = 50_000) -> None:
    """
    Write the vertices DataFrame to a GPKG file in row batches without ever
    building a full GeoDataFrame from the entire table. (The alignment run
    itself writes its vertices GeoPackage with VerticesGpkgWriter, one group
    of its vertex table at a time.)

    The normal geopandas path (gpd.GeoDataFrame -> .to_file) internally
    consolidates every numeric column into one contiguous array before
    writing anything. At 141M rows x 14 float64 columns that requires
    ~15GB of contiguous RAM and crashes even on well-provisioned machines.

    This function opens the GPKG file once with fiona, then feeds rows
    through batch_size at a time -- creating Point objects and writing
    only for the current slice, then discarding it before loading the next.
    Peak memory is bounded to one batch (~50k rows) regardless of the
    total vertex count.

    Parameters
    ----------
    df_vtx : pd.DataFrame
        The full vertices dataframe. Must contain 'Lon' and 'Lat' columns.
        Must NOT already have a 'geometry' column (this function manages
        geometry creation internally).
    out_path : str
        Full path to the output .gpkg file (including extension).
    batch_size : int
        Number of rows to process at a time. Default 50,000 is a safe
        balance between memory use and write overhead.
    """
    if df_vtx.empty or "Lon" not in df_vtx.columns or "Lat" not in df_vtx.columns:
        logging.warning("export_vertices_gpkg_batched: df_vtx is empty or missing Lon/Lat columns -- skipping.")
        return

    # Build the fiona schema from the dataframe columns.
    # Every column except Lon/Lat gets included as a property;
    # Lon and Lat are captured in the geometry instead.
    prop_cols = [c for c in df_vtx.columns if c not in ("Lon", "Lat")]

    schema = {
        "geometry": "Point",
        "properties": {col: _fiona_type(df_vtx[col].dtype) for col in prop_cols},
    }

    with warnings.catch_warnings():
        # Some fiona 1.9 releases warn here ("removed in version 2.0");
        # the file is written correctly either way.
        warnings.filterwarnings("ignore", message=".*removed in version 2.0.*")
        crs = fiona.crs.CRS.from_epsg(4326)
    n_total = len(df_vtx)

    logging.info(
        f"Writing {n_total:,} vertices to GPKG in batches of {batch_size:,}: {out_path}"
    )

    # Retries if OneDrive, antivirus or an indexer briefly locks the file
    # (as write_gdf_with_retry does in rat_core.py). mode="w" starts a new
    # file each time, so the whole batch loop can safely be repeated.
    max_attempts = 5
    for attempt in range(max_attempts):
        try:
            with warnings.catch_warnings():
                # As above, for the CRS handling inside fiona.open.
                warnings.filterwarnings("ignore", message=".*removed in version 2.0.*")
                dst = fiona.open(out_path, mode="w", driver="GPKG", schema=schema, crs=crs)
            with dst:
                n_written = 0
                for start in range(0, n_total, batch_size):
                    end = min(start + batch_size, n_total)
                    batch = df_vtx.iloc[start:end]

                    lons = batch["Lon"].to_numpy()
                    lats = batch["Lat"].to_numpy()

                    # Build property arrays once per column rather than once per row
                    prop_arrays = {}
                    for col in prop_cols:
                        arr = batch[col].to_numpy()
                        prop_arrays[col] = arr

                    records = []
                    for i in range(len(batch)):
                        geom = {"type": "Point", "coordinates": (float(lons[i]), float(lats[i]))}
                        props = {}
                        for col in prop_cols:
                            val = prop_arrays[col][i]
                            if val is None or (isinstance(val, float) and np.isnan(val)):
                                props[col] = None
                            elif schema["properties"][col] == "int":
                                props[col] = int(val)
                            elif schema["properties"][col] == "float":
                                props[col] = float(val)
                            else:
                                props[col] = str(val) if val is not None else None
                        records.append({"geometry": geom, "properties": props})

                    dst.writerecords(records)
                    n_written += (end - start)

                    if n_written % 500_000 == 0 or n_written == n_total:
                        logging.info(f"  ...wrote {n_written:,}/{n_total:,} vertices")
            break
        except (PermissionError, OSError) as e:
            if attempt == max_attempts - 1:
                raise
            logging.warning(
                f"Could not write {out_path} (attempt {attempt + 1}/{max_attempts}): "
                f"{e}. Retrying in 3s..."
            )
            time.sleep(3)

    logging.info(f"Saved Vertices GPKG to: {out_path}")


def export_geo(df, out_base, params):
    if df.empty or "geometry" not in df.columns: return
    gdf = gpd.GeoDataFrame(df, geometry="geometry", crs="EPSG:4326")
    if params.get("OUT_GEOJSON"):
        write_gdf_with_retry(gdf, out_base + ".geojson", driver="GeoJSON")
        logging.info(f"Saved GeoJSON to: {out_base}.geojson")
    if params.get("OUT_GPKG"):
        write_gdf_with_retry(gdf, out_base + ".gpkg", driver="GPKG")
        logging.info(f"Saved GPKG to: {out_base}.gpkg")
    # No shapefile export, whatever OUT_SHP says: shapefiles cut field
    # names to 10 characters (Calibrated_Start_MP and Calibrated_End_MP
    # collide) and limit the .dbf to 2 GB. GPKG has neither limit. The
    # Blender shapefile from hpms_4d_enricher_cli.py is separate.

# ---------------------------------------------------------------------------
# Parallel worker
# ---------------------------------------------------------------------------
def process_chunk_worker(route_id: str, item: dict, route_subset: pd.DataFrame, base_dem_dir: str, params: dict):
    """
    Runs one work item (a continuity chunk, or one padded piece of a long
    chunk) in a worker process.

    Makes sure the 1 m DEM cells the item touches are in the shared cache;
    normally run_state_alignment() has already downloaded them.

    NBI/NTI structures come from core.rat_core.WORKER_NBI_NTI_GDF, set once
    per process by init_worker_nbi(), so the structures table is not sent
    with every task.
    """
    import os
    import logging
    from core.rat_core import download_dem_cell, get_line_dem_cells, WORKER_NBI_NTI_GDF
    from apps.rat_alignment_cli import process_chunk

    h_curves, v_curves, segments, health_stats, vtx_dfs = [], [], [], [], []
    shared_cache_dir = os.path.join(base_dem_dir, "align_1m_cache")

    try:
        require_dem_cache(shared_cache_dir)
        for lon_deg, lat_deg in get_line_dem_cells([item["geom"]]):
            download_dem_cell(lon_deg, lat_deg, shared_cache_dir)

        h, v, g, health, vtx = process_chunk(
            route_id, item, shared_cache_dir, params, route_subset,
            nbi_nti_gdf=WORKER_NBI_NTI_GDF,
        )
        h_curves.extend(h)
        v_curves.extend(v)
        segments.extend(g)
        health_stats.extend(health)
        vtx_dfs.extend(vtx)
    except Exception as e:
        # A lost DEM folder stops the run (DemCacheUnavailable reaches the
        # main process) rather than failing every remaining task.
        raise_if_dem_cache_lost(shared_cache_dir, e)
        logging.error(f"Worker failed on route {route_id} Part {item.get('part_id')}: {e}")

    if not h_curves and not v_curves and not vtx_dfs:
        # Nothing produced: check the folder is still there (a missing
        # folder makes elevation reads fail quietly).
        raise_if_dem_cache_lost(shared_cache_dir)

    return h_curves, v_curves, segments, health_stats, vtx_dfs

# ---------------------------------------------------------------------------
# State run
# ---------------------------------------------------------------------------
def run_state_alignment(state_fips: str, out_dir: str, dem_dir: str, user_params: dict, local_df: pd.DataFrame = None):
    """
    Processes one state (or a local file). The output version is claimed
    when the run starts (core.rat_core.claim_output_version, on the
    horizontal CSV name), so two runs can never write to the same files;
    the placeholder is removed if the run ends without writing it.
    A county run (COUNTY_FIPS) writes to Output_State_<State>_County_<county>,
    with the same label in its file names (run_label).
    """
    label = run_label(state_fips, record_filter_args(user_params)["county_fips"])
    state_out_dir = os.path.join(out_dir, f"Output_State_{label}")
    stamp = datetime.now().strftime("%Y%m%d")
    version, claimed = claim_output_version(
        state_out_dir, f"alignment_horizontal_{label}_{stamp}_v{{v}}.csv")
    try:
        _run_state_alignment(state_fips, out_dir, dem_dir, user_params, local_df, stamp, version)
    finally:
        # the run's vertex work folder (see VertexStore), finished or not
        work = vertex_work_dir(dem_dir, user_params, label, stamp, version)
        if os.path.isdir(work):
            shutil.rmtree(work, ignore_errors=True)
        others = [f for f in glob.glob(os.path.join(state_out_dir, f"alignment_*_{label}_{stamp}_v{version}.*"))
                  if os.path.abspath(f) != os.path.abspath(claimed)]
        if others and os.path.exists(claimed) and os.path.getsize(claimed) == 0:
            # The run wrote its other files but found no horizontal curves:
            # keep the version taken, as an empty table.
            with open(claimed, "w", encoding="utf-8") as f:
                f.write("RouteId,Start_Dist,End_Dist,Length_m\n")
        else:
            release_output_version(claimed)


def _run_state_alignment(state_fips: str, out_dir: str, dem_dir: str, user_params: dict,
                         local_df: pd.DataFrame, stamp: str, version: int):
    from shapely.wkt import loads
    from concurrent.futures import ProcessPoolExecutor

    filters = record_filter_args(user_params)
    label = run_label(state_fips, filters["county_fips"])
    state_out_dir = os.path.join(out_dir, f"Output_State_{label}")

    h_csv     = os.path.join(state_out_dir, f"alignment_horizontal_{label}_{stamp}_v{version}.csv")
    v_csv     = os.path.join(state_out_dir, f"alignment_vertical_{label}_{stamp}_v{version}.csv")
    g_csv     = os.path.join(state_out_dir, f"alignment_grades_{label}_{stamp}_v{version}.csv")
    vtx_csv   = os.path.join(state_out_dir, f"alignment_vertices_{label}_{stamp}_v{version}.csv")
    score_csv = os.path.join(state_out_dir, f"alignment_section_scores_{label}_{stamp}_v{version}.csv")
    spans_csv = os.path.join(state_out_dir, f"alignment_structure_spans_{label}_{stamp}_v{version}.csv")
    order_audit_csv = os.path.join(state_out_dir, f"alignment_order_audit_{label}_{stamp}_v{version}.csv")
    logging.info(f"Output version: v{version}")

    area = f"STATE {state_fips}" + (f", COUNTY {filters['county_fips']}" if filters["county_fips"] else "")
    logging.info(f"\n{'='*60}\n=== ALIGNMENT PROCESSING: {area} ===\n{'='*60}")
    logging.info("Records processed: " + "; ".join(f"{name}: {value}" for name, value in record_filter_rows(user_params)))

    user_params_local = user_params.copy()
    user_params_local["STATE_FIPS"] = state_fips
    params = build_params(user_params_local)
    logging.info(describe_smoothing_factors(params))

    try:
        if local_df is not None:
            df = local_df.copy()
            # The same State, facility type, functional system, county and
            # ownership filters a Socrata query applies.
            df = filter_local_df_to_state(df, state_fips)
            df = apply_facility_fsystem_filters(
                df,
                facility_filter=user_params.get("FACILITY_TYPE_FILTER"),
                fsystem_filter=user_params.get("FSYSTEM_FILTER"),
                include_missing_facility=bool(user_params.get("FACILITY_TYPE_INCLUDE_MISSING", False)),
                include_missing_fsystem=bool(user_params.get("FSYSTEM_INCLUDE_MISSING", False)),
                **filters,
            )
        else:
            df = fetch_socrata_state(
                state_fips,
                user_params.get("SOCRATA_TOKEN") or ENV_SOCRATA_TOKEN,
                facility_type_filter=user_params.get("FACILITY_TYPE_FILTER"),
                fsystem_filter=user_params.get("FSYSTEM_FILTER"),
                include_missing_facility=bool(user_params.get("FACILITY_TYPE_INCLUDE_MISSING", False)),
                include_missing_fsystem=bool(user_params.get("FSYSTEM_INCLUDE_MISSING", False)),
                **filters,
            )
    except Exception as e:
        logging.error(f"Failed to fetch dataset coordinates: {e}")
        return

    routes = df["RouteId"].dropna().unique().tolist()
    logging.info(f"Loaded {len(df):,} segments across {len(routes):,} routes.")

    if len(df) == 0:
        logging.error(
            f"No rows loaded for State FIPS {state_fips}; stopping. If a cached "
            f"Socrata extract is being reused, it may be for a different "
            f"state. Turn off 'Reuse Socrata Cache' or delete the cached "
            f"extract to download State FIPS {state_fips} again."
        )
        return

    # ------------------------------------------------------------------
    # SHAPEID ORDERING AUDIT
    # ------------------------------------------------------------------
    # Lists the routes whose ShapeId order could not be used, up front.
    # Those routes are still processed, in ShapeId order, with a new chunk
    # at each gap larger than the join tolerance. Only routes with a missing
    # ShapeId or unreadable geometry are joined by location instead
    # (stitch_linestrings_by_shapeid logs each). The table is for review only.
    try:
        order_audit = audit_route_ordering(df)
        n_flagged = int(order_audit["Any_Violation"].sum())
        order_audit.to_csv(order_audit_csv, index=False)
        if n_flagged > 0:
            logging.warning(
                f"ShapeId ordering audit: {n_flagged} of {len(order_audit)} routes "
                f"in state {state_fips} have reference point breaks, gaps between records, or "
                f"records that do not join end to start (still processed, in ShapeId order). "
                f"See {order_audit_csv} for details."
            )
        else:
            logging.info(
                f"ShapeId ordering audit: all {len(order_audit)} routes in state "
                f"{state_fips} passed cleanly. See {order_audit_csv}."
            )
    except Exception as e:
        logging.warning(f"ShapeId ordering audit failed to run: {e}")

    # ------------------------------------------------------------------
    # NBI/NTI structures and DEM tiles
    # ------------------------------------------------------------------
    logging.info("Reading the state's geometry...")
    df['geom_obj'] = df['WKT'].apply(loads)

    # The national NBI/NTI tables are cut down to the state's padded
    # bounding box (see core.rat_core.compute_padded_bbox).
    state_bbox = compute_padded_bbox(df['geom_obj'])
    nbi_nti_gdf = fetch_nbi_nti_state(state_fips, bbox=state_bbox)

    # Every DEM tile the run needs is downloaded here, several at a time
    # (ensure_dem_cells_cached, as in the 4D enrichment), before the workers
    # start. The tiles are the ones the roads pass through
    # (get_line_dem_cells), not those in a bounding box, which for a long
    # diagonal road takes in many tiles it never enters, would break across
    # the antimeridian (western Aleutians) and would pull in open-ocean
    # tiles around Hawaii and Puerto Rico.
    shared_cache_dir = os.path.join(dem_dir, "align_1m_cache")
    ensure_dem_cells_cached(df['geom_obj'], shared_cache_dir,
                            log_label=f"state {state_fips}", along_lines=True)
    logging.info("DEM download complete.")

    # ------------------------------------------------------------------
    # Continuity chunks, built once per route from all of its records.
    # A chunk (a "Part") ends only where the route itself breaks, or where
    # a very long chunk is split for parallel processing
    # (split_chunks_for_parallelism); the curves at the cuts are settled
    # after the run (resolve_split_curves).
    # ------------------------------------------------------------------
    logging.info(f"  Building route continuity chunks for {df['RouteId'].nunique():,} routes...")
    work_items = []      # list of (route_id, work_item_dict, item_subset)
    has_mp_cols = "Start_MP" in df.columns and "End_MP" in df.columns
    pad_mi = float(params.get("CHUNK_SPLIT_PADDING_FT", 20000.0)) / 5280.0

    if not has_mp_cols:
        # Without Start_MP/End_MP each work item gets all of its route's
        # records (see the trimming below), which can run out of memory.
        logging.warning(
            "Start_MP/End_MP columns not found -- per-item subset trimming is "
            "disabled and every work item will receive its FULL route subset. "
            "This can reintroduce OOM risk on states with long, heavily-split "
            "routes (e.g. California)."
        )

    n_routes, n_mixed = 0, 0
    for route_id, route_subset in df.groupby("RouteId"):
        all_chunks = build_route_continuity_chunks(route_id, route_subset, params)
        if not all_chunks:
            continue
        n_routes += 1
        n_mixed += route_spans_several_fsystems(all_chunks)
        for item in split_chunks_for_parallelism(route_id, all_chunks, params):
            # Each item gets only the route records within its milepost
            # window plus padding. The structure checks
            # (repair_structure_spans) use only records overlapping the
            # item, so the result is the same, but sending every piece of
            # a long route all of the route's records runs out of memory
            # on states like California.
            if has_mp_cols:
                lo = item["calib_start_mp"] - pad_mi
                hi = item["calib_end_mp"] + pad_mi
                item_subset = route_subset[
                    (route_subset["End_MP"] > lo) & (route_subset["Start_MP"] < hi)
                ]
            else:
                item_subset = route_subset
            work_items.append((route_id, item, item_subset))

    log_fsystem_summary(n_mixed, n_routes)
    logging.info(f"Network partitioned into {len(work_items):,} chunk-based parallel tasks.")

    all_h, all_v, all_g, all_health = [], [], [], []
    # The vertices go to a work folder as they arrive (VertexStore), in groups of
    # whole routes, so the State's vertex table is never held in memory at once.
    if has_mp_cols:
        route_miles = (pd.to_numeric(df["End_MP"], errors="coerce") - pd.to_numeric(df["Start_MP"], errors="coerce")) \
            .abs().groupby(df["RouteId"]).sum().to_dict()
    else:
        route_miles = (df["geom_obj"].apply(lambda g: g.length if g is not None else 0.0) * 69.0).groupby(df["RouteId"]).sum().to_dict()
    work_dir = vertex_work_dir(dem_dir, user_params, label, stamp, version)
    store = VertexStore(work_dir, sorted({w[0] for w in work_items}), route_miles, params)
    logging.info(f"Vertices are kept in {work_dir} while the run works on them "
                 f"({store.n_groups:,} group(s) of routes); the folder is removed when the run ends.")
    max_workers = user_params.get("MAX_WORKERS", max(1, os.cpu_count() - 2))

    from core.rat_core import GridProgressWindow
    progress_ui = GridProgressWindow(f"RAT v3.3 Engine: State {state_fips}", len(work_items))

    # init_worker_nbi (core.rat_core) gives each worker process the
    # state's NBI/NTI structures once, not once per task.
    with ProcessPoolExecutor(
        max_workers=max_workers,
        initializer=init_worker_nbi,
        initargs=(nbi_nti_gdf,)
    ) as executor:
        # Tasks are submitted a few at a time (core.rat_core.run_bounded_parallel),
        # which keeps memory in check on large states like California.
        MAX_IN_FLIGHT = max_workers * 4
        completed = 0

        def _submit(work_item):
            route_id, item, item_subset = work_item
            return executor.submit(process_chunk_worker, route_id, item, item_subset, dem_dir, params)

        def _on_done(work_item, fut):
            nonlocal completed
            route_id, item, item_subset = work_item
            completed += 1
            progress_ui.update(completed)

            if completed % 50 == 0:
                logging.info(f"  ...Processed {completed}/{len(work_items)} route chunks")
            try:
                h, v, g, health, vtx_dfs = fut.result()
                all_h.extend(h); all_v.extend(v); all_g.extend(g); all_health.extend(health)
                store.add(vtx_dfs)
            except DemCacheUnavailable:
                raise
            except Exception as e:
                logging.error(f"Chunk task {(route_id, item.get('part_id'))} failed: {e}")

        run_bounded_parallel(work_items, _submit, _on_done, max_in_flight=MAX_IN_FLIGHT)

    progress_ui.close()

    # Curves at the cuts between split pieces: one piece's curves for each
    # stretch of road (resolve_split_curves).
    df_h = resolve_split_curves(pd.DataFrame(all_h), "horizontal", state_fips)
    df_v = resolve_split_curves(pd.DataFrame(all_v), "vertical", state_fips)
    df_g = pd.DataFrame(all_g)
    df_health = pd.DataFrame(all_health)

    # Results arrive in any order, so they are sorted. The vertices are sorted
    # one group of routes at a time (VertexStore.sort_groups); work items do not
    # overlap (see process_chunk), so their duplicate check is only a safeguard.
    band_edges = latitude_band_edges(df, params)
    slim = store.sort_groups(band_edges, CROSSING_SEARCH_DEG * (1.0 + 1e-6) + 1e-12)
    n_vtx = store.total
    has_vtx = n_vtx > 0
    if has_vtx:
        logging.info(f"[{state_fips}] {n_vtx:,} vertices sorted in {store.n_groups:,} group(s) of routes "
                     f"({store.size_gb():.1f} GB in the work folder).")

    if not df_h.empty:
        df_h.drop_duplicates(subset=["RouteId", "Calibrated_Start_MP", "Calibrated_End_MP"], keep="first", inplace=True)
        df_h.sort_values(by=["RouteId", "Calibrated_Start_MP"], inplace=True)

    if not df_v.empty:
        df_v.drop_duplicates(subset=["RouteId", "Calibrated_Start_MP", "Calibrated_End_MP"], keep="first", inplace=True)
        df_v.sort_values(by=["RouteId", "Calibrated_Start_MP"], inplace=True)

    if not df_g.empty:
        df_g.sort_values(by=["RouteId", "Part", "Calibrated_Start_MP"], inplace=True)
        df_g["Length_ft"] = df_g["Length_ft"].round(2)
        df_g["Grade_Pct"] = df_g["Grade_Pct"].round(3)

    # ==================================================================
    # INTERCHANGE TOPOLOGY MAPPER (Network-Level KDTree)
    # ==================================================================
    # One latitude band at a time (map_crossings_by_band), each with the points
    # just beyond its edges; the same crossings as a search over the whole table.
    crossings = None
    if has_vtx:
        logging.info(f"[{state_fips}] Building KDTree to map interchange topology for {n_vtx:,} vertices"
                     + (f", in {slim.n} latitude bands" if slim.n > 1 else "") + "...")
        crossings, topo_counts = map_crossings_by_band(slim, n_vtx, state_fips)
        logging.info(
            f"[{state_fips}] Topology mapped: {topo_counts['Grade-Separated']} grade-separated nodes, "
            f"{topo_counts['At-Grade']} at-grade nodes, {topo_counts['Unknown Clearance']} unknown-clearance nodes."
        )

    # ==================================================================
    # Outputs written from the vertex table, one group of routes at a time
    # ==================================================================
    want_vtx_csv = params.get("OUT_CSV", True) and has_vtx
    want_spans = params.get("OUT_STRUCTURE_REPORT", False) and has_vtx
    want_vtx_gpkg = params.get("OUT_VTX_SPATIAL", False) and has_vtx
    dtypes_out = dict(store.dtypes)
    if has_vtx:
        dtypes_out.update(Topology_Node=np.dtype(object), Intersecting_Route=np.dtype(object), Elev_Diff_Ft=np.dtype(float))
    gpkg_writer = None
    if want_vtx_gpkg and "Lon" in dtypes_out and "Lat" in dtypes_out:
        # Vertices GPKG (OUT_VTX_SPATIAL), written 50,000 rows at a time with fiona.
        try:
            gpkg_writer = VerticesGpkgWriter(
                os.path.join(state_out_dir, f"alignment_vertices_{label}_{stamp}_v{version}.gpkg"), dtypes_out)
        except Exception as e:
            logging.error(f"Could not start the vertices GPKG: {e}")
    span_tables, crossing_rows, dash_rows = [], [], []
    point_counts = {c: 0 for c in TOPOLOGY_CLASSES}
    blind_pts = 0
    span_counts = {}
    prev_kind, prev_tier = None, None
    dash_cols = [c for c in ("Milepost", "IRI_Reported", "Micro_Jitter_Inches", "Elev_Raw_Ft", "Elev_Ft") if c in dtypes_out]
    dash_step = max(1, int(math.ceil(n_vtx / float(params.get("DASHBOARD_MAX_VERTICES", DASHBOARD_MAX_VERTICES))))) if has_vtx else 1
    if dash_step > 1:
        logging.info(f"[{state_fips}] The dashboard's vertex charts use every {dash_step:,}th vertex "
                     f"({n_vtx:,} vertices; DASHBOARD_MAX_VERTICES {int(params.get('DASHBOARD_MAX_VERTICES', DASHBOARD_MAX_VERTICES)):,}).")
    first_csv = True
    for offset, part in store.groups():
        n = len(part)
        # the crossings found for this group's vertices
        topology = np.full(n, np.nan, dtype=object)
        intersecting = np.full(n, np.nan, dtype=object)
        elev_diff = np.full(n, np.nan, dtype=float)
        if crossings is not None and len(crossings[0]):
            lo, hi = np.searchsorted(crossings[0], [offset, offset + n])
            if hi > lo:
                rows = crossings[0][lo:hi] - offset
                topology[rows] = np.array(TOPOLOGY_CLASSES, dtype=object)[crossings[1][lo:hi]]
                intersecting[rows] = np.array(store.routes, dtype=object)[crossings[2][lo:hi]]
                elev_diff[rows] = crossings[3][lo:hi]
        part["Topology_Node"] = topology
        part["Intersecting_Route"] = intersecting
        part["Elev_Diff_Ft"] = elev_diff

        # Vertices CSV
        if want_vtx_csv:
            part.to_csv(vtx_csv, index=False, mode="w" if first_csv else "a", header=first_csv)
            first_csv = False
        # Optional structure span list (CSV only for statewide runs; the PDF
        # version is produced by plan/profile runs). Spans end at a route's end,
        # and a route is all in one group.
        if want_spans:
            try:
                span_tables.append(build_structure_span_table(part))
            except Exception as e:
                logging.warning(f"Could not build structure span list: {e}")
                want_spans = False
                span_tables = None
        if gpkg_writer is not None:
            try:
                gpkg_writer.write(part)
            except Exception as e:
                logging.error(f"Vertices GPKG not finished: {e}")
                try:
                    gpkg_writer.dst.close()
                except Exception:
                    pass
                gpkg_writer = None
        # The crossing points for the crossings GPKG and map: one point per pair
        # of routes, the first in the table (a route is all in one group).
        on_cross = part["Topology_Node"].isin(list(TOPOLOGY_CLASSES))
        if on_cross.any():
            vc = part.loc[on_cross, "Topology_Node"].value_counts()
            for k in point_counts:
                point_counts[k] += int(vc.get(k, 0))
            cols = [c for c in ("Topology_Node", "RouteId", "Intersecting_Route", "Milepost", "Lon", "Lat", "Elev_Ft", "Elev_Diff_Ft") if c in part.columns]
            crossing_rows.append(part.loc[on_cross, cols].drop_duplicates(subset=["RouteId", "Intersecting_Route"]))
        if "Available_Sight_Dist_Ft" in part.columns:
            blind_pts += int(sight_warning_mask(part, SIGHT_WARNING_FT).sum())
        # Structure span report (spans counted as in the whole table: a span
        # continues across a group boundary only where the kind and tier do)
        if "Structure_Kind" in part.columns:
            kinds = part["Structure_Kind"].to_numpy()
            tiers = part["Structure_Tier"].to_numpy()
            first_new = True if prev_kind is None else (kinds[0] != prev_kind or tiers[0] != prev_tier)
            new_span = np.r_[first_new, (kinds[1:] != kinds[:-1]) | (tiers[1:] != tiers[:-1])] if n else np.array([], bool)
            for i in np.flatnonzero((kinds != "None") & new_span):
                key = f"{kinds[i]} ({tiers[i]})"
                span_counts[key] = span_counts.get(key, 0) + 1
            if n:
                prev_kind, prev_tier = kinds[-1], tiers[-1]
        if dash_cols:
            take = ((offset + np.arange(n)) % dash_step) == 0
            dash_rows.append(part.loc[take, dash_cols])
        del part

    if want_vtx_csv:
        logging.info(f"Saved Vertices CSV ({n_vtx:,} vertices) to: {vtx_csv}")
    if want_spans and span_tables is not None:
        spans_df = pd.concat(span_tables, ignore_index=True) if span_tables else build_structure_span_table(pd.DataFrame())
        spans_df.to_csv(spans_csv, index=False)
        logging.info(f"Saved structure span list ({len(spans_df):,} span(s)) to: {spans_csv}")
    if gpkg_writer is not None:
        gpkg_writer.close()
    df_cross = pd.concat(crossing_rows, ignore_index=True) if crossing_rows else pd.DataFrame()
    df_dash = pd.concat(dash_rows, ignore_index=True) if dash_rows else pd.DataFrame()

    if params.get("OUT_CSV", True):
        score_cols = ["RouteId", "FSystem", "Start_MP", "End_MP"]
        available  = [c for c in score_cols if c in df.columns]
        df_scores  = assign_section_scores(df[available].copy(), df_h, df_g)
        df_scores.to_csv(score_csv, index=False)
        logging.info(f"Saved Section Scores CSV to: {score_csv}")

    if params.get("OUT_CSV", True):
        if not df_h.empty:
            df_h.to_csv(h_csv, index=False)
            logging.info(f"Saved Horizontal CSV to: {h_csv}")
        if not df_v.empty:
            df_v.to_csv(v_csv, index=False)
            logging.info(f"Saved Vertical CSV to: {v_csv}")
        if not df_g.empty:
            df_g.drop(columns=["geometry"], errors="ignore").to_csv(g_csv, index=False)
            logging.info(f"Saved Grades CSV to: {g_csv}")

    export_geo(df_h, os.path.join(state_out_dir, f"alignment_horizontal_{label}_{stamp}_v{version}"), params)
    export_geo(df_v, os.path.join(state_out_dir, f"alignment_vertical_{label}_{stamp}_v{version}"), params)
    export_geo(df_g, os.path.join(state_out_dir, f"alignment_grades_{label}_{stamp}_v{version}"), params)

    # Intersections GPKG (the crossing points, one per pair of routes)
    if params.get("OUT_GPKG", True) and not df_cross.empty:
        intersections_gpkg_path = os.path.join(
            state_out_dir, f"alignment_intersections_{label}_{stamp}_v{version}.gpkg"
        )
        export_intersections_gpkg(df_cross, intersections_gpkg_path)

    if params.get("OUT_HTML_MAP", True) and not df_h.empty:
        generate_html_map(df_h, df_v, df_g, df_cross, os.path.join(state_out_dir, f"alignment_map_{label}_{stamp}_v{version}.html"), params)
    if params.get("OUT_DASHBOARD", True) and not df_h.empty:
        generate_dashboard(df_h, df_v, df_g, df_health, os.path.join(state_out_dir, f"alignment_dashboard_{label}_{stamp}_v{version}.html"), state_out_dir, state_fips=state_fips, df_vtx=df_dash, params=params)

    # Structure span report (counted group by group above)
    if has_vtx and "Structure_Kind" in dtypes_out:
        span_counts = pd.Series(span_counts, dtype=int).sort_values(ascending=False, kind="stable")
        logging.info("========================================")
        logging.info("=== STRUCTURE SPAN REPORT ===")
        logging.info("========================================")
        if span_counts.empty:
            logging.info("No bridge or tunnel spans detected.")
        for label, count in span_counts.items():
            logging.info(f"{label}: {count}")

    if not df_v.empty and 'False_Valley_Warning' in df_v.columns:
        false_valleys = int(df_v['False_Valley_Warning'].sum())
        if false_valleys > 0:
            logging.warning(f"QA/QC FLAG: {false_valleys} SAG curve(s) overlap a bridge span.")
        else:
            logging.info("QA/QC: No SAG curves overlap a bridge span.")

    # ==========================================
    # SUMMARY
    # ==========================================
    logging.info("========================================")
    logging.info("=== SUMMARY ===")
    logging.info("========================================")

    if has_vtx:
        grade_sep = point_counts['Grade-Separated']
        at_grade = point_counts['At-Grade']
        unknown = point_counts['Unknown Clearance']
        logging.info(
            f"Network Topology: {grade_sep:,} Grade-Separated points, {at_grade:,} At-Grade points, "
            f"{unknown:,} Unknown Clearance points (needs review)."
        )

    if has_vtx and 'Available_Sight_Dist_Ft' in dtypes_out:
        total_pts = n_vtx
        pct_blind = (blind_pts / total_pts * 100) if total_pts > 0 else 0
        logging.info(f"Safety Profile:   {pct_blind:.1f}% of the network has an Available Sight Distance "
                     f"under {SIGHT_WARNING_FT:.0f} ft.")

    logging.info("========================================")
    logging.info(f"Finished State {state_fips}.")


def main():
    parser = argparse.ArgumentParser(description="RAT Bulk Alignment Engine CLI")
    parser.add_argument("--input", default=None, help="Local HPMS file")
    parser.add_argument("--outdir", required=True, help="Output Directory")
    parser.add_argument("--demdir", required=True, help="DEM Directory")
    parser.add_argument("--state", default=None, help="State FIPS")
    parser.add_argument("--params_json", default=None, help="JSON overrides")
    parser.add_argument("--debug", action="store_true",
                        help="Enable debug-level logging for troubleshooting")
    args = parser.parse_args()

    if args.debug:
        logging.basicConfig(level=logging.DEBUG,
                           format="%(asctime)s - %(levelname)s - %(funcName)s: %(message)s")
        logging.debug("Debug logging enabled - verbose output mode")
    else:
        logging.basicConfig(level=logging.INFO,
                           format="%(asctime)s - %(levelname)s: %(message)s")

    user_params = {}
    if args.params_json and os.path.exists(args.params_json):
        with open(args.params_json, 'r') as f: user_params = json.load(f)

    user_params.update({"OUTPUT_DIR": args.outdir, "DEM_DIR": args.demdir})
    if args.state: user_params["STATE_FIPS"] = args.state

    # A county run needs one State, and a valid county code.
    try:
        county = record_filter_args(user_params)["county_fips"]
    except ValueError as e:
        logging.error(str(e))
        raise SystemExit(1)
    state_given = str(user_params.get("STATE_FIPS", "")).strip().upper()
    if county and (not state_given.isdigit() or state_given.zfill(2) == "00"):
        logging.error(f"County {county} was selected without a State FIPS; enter the State as well.")
        raise SystemExit(1)

    try:
        if args.input:
            logging.info(f"Processing local file: {args.input}")
            df = load_local_hpms(args.input)

            # State FIPS from the GUI settings, or "LOCAL"
            state_id = str(user_params.get("STATE_FIPS", "")).strip()
            if state_id == "00" or not state_id:
                state_id = "LOCAL"

            run_state_alignment(state_id, args.outdir, args.demdir, user_params, local_df=df)
        elif args.state:
            states = ALL_FIPS if args.state.upper() == "ALL" else [args.state.zfill(2)]
            for s in states: run_state_alignment(s, args.outdir, args.demdir, user_params)
        else:
            logging.error("No input specified. Give --input or --state.")
    except DemCacheUnavailable as e:
        # One message instead of one per task. Nothing is written for the
        # state that was running; states already finished keep their files.
        logging.error(
            f"{e} The run was stopped and no outputs were written for the state in progress. "
            f"Check the connection to the DEM folder (or use a folder on a local drive) and run it again."
        )
        raise SystemExit(1)


if __name__ == "__main__":
    main()