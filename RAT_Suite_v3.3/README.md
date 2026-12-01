# Roadway Alignment Tool (RAT) Suite v3.3

## Overview
The Roadway Alignment Tool (RAT) Suite is a collection of Python geospatial applications developed by the Federal Highway Administration (FHWA). It takes 2D Highway Performance Monitoring System (HPMS) linework, drapes it over USGS 3D Elevation Program (3DEP) 1-meter Digital Elevation Models (DEMs), and uses spline smoothing to detect, measure, and visualize horizontal and vertical curves.

Highlights of version 3.3:
* **1-meter elevation.** Profiles are sampled from USGS 3DEP 1 m DEM tiles, downloaded on demand and cached for reuse.
* **Bridge and tunnel repair.** Bare-earth DEMs remove bridge decks and show the ground over tunnels. RAT finds these spans directly in the elevation data and replaces each with a straight line between its observed ends. HPMS and National Bridge/Tunnel Inventory (NBI/NTI) records label the spans, but the DEM decides where they are. The exception is a long bridge whose approaches run over a sloping shore, which leaves no clear edge in the DEM: where an HPMS bridge record covers ground well below the road, the span follows the record's limits (up to 30,000 ft, `BRIDGE_RECORD_MAX_LEN_FT` in `core/rat_core.py`).
* **Bridge decks from lidar.** On bridges 300 ft or longer (`LIDAR_MIN_SPAN_FT`), RAT reads the USGS 3DEP lidar points around the span and replaces the straight line with the measured deck (`core/rat_lidar.py`; the GUI's **Bridge decks from lidar** box, on by default). The points come from the copy of 3DEP in Amazon's public cloud, read for the bridge only, or from whole USGS tiles when a project is not in that copy. Projects are read newest first, and an older one only where the newer ones leave part of the deck without points. Where the lidar has no deck points (often over open water), the deck is a straight line between the last measured points, raised where needed so it is no lower than the water plus the NBI navigation clearance. Vertical curves where measured deck meets such a stretch are left out of the curve tables, and the vertices table's `Elev_Source` column says where each elevation came from. Needs the `laspy` package with LAZ support (`pip install "laspy[lazrs]"`); without it, or without network access to the lidar sources, bridges keep the straight line and the Run Log says why.
* **National smoothing factors.** One horizontal and one vertical smoothing factor apply to every State and functional class (see *Smoothing factors* below).
* **Curve ends at the PC and PT.** Horizontal curves begin and end where the smoothed curvature reaches half the curvature of the curve's main arc, which matches the PC and PT of the circular curve on design plans. Spirals are not reported separately.
* **Decoupled design.** The Unified GUI runs each processing script as a separate process, which keeps memory in check during statewide and national runs.

## Repository structure

```
RAT_Suite_v3.3/
├── apps/
│   ├── rat_unified_gui.py              Central GUI
│   ├── rat_alignment_cli.py            Statewide curve extraction
│   ├── rat_plan_profile_cli.py         Single-route plan & profile data
│   ├── rat_plan_profile_report_pdf.py  Plan & profile PDF sheets
│   └── hpms_4d_enricher_cli.py         3D/4D (XYZM) HPMS linework
├── core/
│   ├── rat_core.py                     Math and geospatial engine
│   ├── rat_cross_section.py            Cross sections and superelevation from the 1 m DEM
│   ├── rat_param_summary.py            Run-parameter panels for maps, dashboards, PDFs
│   ├── rat_lidar.py                    3DEP lidar download and bridge deck elevations
│   ├── rat_structure_report.py         Bridge/tunnel span report
│   └── rat_dem_relief.py               Shaded relief from cached 1 m DEM tiles
├── tools/
│   ├── rat_structure_span_check.py     Re-check bridge/tunnel spans in existing outputs
│   └── rat_results_validator.py        QA/QC checks on outputs
├── NBI/
│   ├── download_nbi.bat                Downloads the NBI and NTI files from FHWA
│   └── README.md
├── docs/
│   ├── RAT_Suite_v3_3_Technical_Manual.md
│   └── RAT_Suite_v3_3_User_Manual.md
├── LICENSE
├── README.md
├── DISCLAIMER.md
├── Roadmap.md
├── Run_RAT_Suite.bat
├── pyproject.toml
└── .gitignore
```

## Suite components
1. **Unified GUI (`apps/rat_unified_gui.py`):** Collects inputs and settings, saves them to `run_params.json`, and runs the selected processing scripts.
2. **Core engine (`core/rat_core.py`):** UTM projection, DEM download and sampling, bridge/tunnel span repair, spline smoothing, curve detection, and spatial indexing. Logic shared by two or more scripts lives here.
3. **Alignment (`apps/rat_alignment_cli.py`):** Processes a State's network and writes horizontal curve, vertical curve and grade segment tables, per-vertex tables, section scores, interactive maps (curves, grades, intersections), and a summary dashboard.
4. **Plan & Profile (`apps/rat_plan_profile_cli.py`, `apps/rat_plan_profile_report_pdf.py`):** Processes one route (optionally a reference point range) and writes vertex, curve and grade segment tables, an interactive analytics dashboard, and multi-page PDF sheets with USGS topographic and aerial basemaps.
5. **4D Enricher (`apps/hpms_4d_enricher_cli.py`):** Converts 2D HPMS linework into 3D/4D linestrings (longitude, latitude, elevation, reference point) for GIS and 3D applications.
6. **Validator (`tools/rat_results_validator.py`):** Checks outputs for required fields, invalid geometry, and anomalous values. The GUI runs it after each alignment run and saves its report as `qa_validation_report_<state>_<date>_v<n>.txt` beside the files it checked.
7. **Span check (`tools/rat_structure_span_check.py`):** Re-runs the bridge and tunnel detection on existing plan/profile vertex files, for example to try different settings without downloading anything.

The tools are run from the suite folder (for example `python tools/rat_results_validator.py`) after editing the CONFIGURATION block at the top of each script.

## Installation

The suite is packaged with `pyproject.toml` and requires **Python 3.10 or later**.

1. **Get the code.** Clone the repository, or download it as a ZIP and extract it:
   ```bash
   git clone <repository_url>
   cd <repository_directory>
   ```
2. **Create an environment (recommended).** With conda, which installs the geospatial libraries most reliably on Windows:
   ```bash
   conda create -n rat_suite_env -c conda-forge python=3.12 geopandas rasterio fiona pyproj scipy matplotlib plotly folium requests pillow laspy lazrs-python
   conda activate rat_suite_env
   ```
   Or with `venv` and pip:
   ```bash
   python -m venv venv
   venv\Scripts\activate        # Windows
   source venv/bin/activate     # macOS / Linux
   pip install .
   ```
3. **Optional: bridge and tunnel inventories.** Run `NBI/download_nbi.bat` (Windows) to download the National Bridge Inventory delimited file and the National Tunnel Inventory file from FHWA into the `NBI/` folder, or download them yourself (see `NBI/README.md`). RAT finds bridges and tunnels from the elevation data on its own; these files only label the spans. The first run after the files are added saves the bridge and tunnel locations in `NBI/_rat_cache`, and later runs read that copy in under a second.

## Quick start

### 1. Launch the suite
* Double-click `Run_RAT_Suite.bat` (Windows). If you use a conda environment, run it from a prompt where that environment is active, or
* From a terminal in the suite folder: `python apps/rat_unified_gui.py`

### 2. Input source
* **Socrata URL (default):** the 2025 HPMS dataset on the U.S. DOT data portal, `https://data.transportation.gov/resource/6uzi-vq42.json` (use this `/resource/<id>.json` form, not the portal's `api/v3` address). Enter a two-digit **State FIPS** code, or leave it blank (or enter ALL) to run every State. A free Socrata app token is optional but reduces throttling on large downloads. Scripts run outside the GUI read the token from the `RAT_SOCRATA_TOKEN` environment variable.
* **Local file:** a `.csv`, `.shp`, or `.geojson` with a `RouteId` column and line geometry (WKT for CSV).
* **Functional System / Facility Type filters** limit which roads are processed.
* **County FIPS** (optional, e.g. `033`) limits a one-State run to one county; results go to `Output_State_XX_County_CCC`, with the same label in the file names. Routes that cross the county line are cut at the line.
* **Ownership** opens a list of HPMS ownership codes with check boxes (for example, 2: County Highway Agency) to process only roads with those owners; **Missing** adds records with no ownership. Default: all owners.

### 3. Directories
* **Output Directory:** where results are written.
* **DEM Directory:** where elevation tiles are cached. Keep this folder between runs; re-downloading tiles is the slowest part of a large run. A tile where USGS has no elevation data (open water, or outside 3DEP coverage) is marked with a `.missing` file in `align_1m_cache` and not requested again; delete those files to have the tiles requested again (for example, after USGS adds new lidar). A tile that can't be downloaded because the network or the USGS service is down is logged as an error and tried again on the next run. Lidar points read for bridge decks (see below) are kept in a `lidar` folder inside the DEM Directory. Whole USGS lidar tiles (used where a project is not in Amazon's copy of 3DEP) are kept in `lidar/_raw`, so other bridges on the same tile, and later runs, read them from disk; they can be large (up to 600 MB each, `LIDAR_MAX_TILE_MB`), and the folder can be emptied between runs to free space (`LIDAR_KEEP_RAW_TILES` in `core/rat_lidar.py` deletes each tile once it is used). The worker processes of a run share the cache: a file being downloaded by one is waited for by the others, and requests to USGS are spaced across all of them. Files ending in `.lock` or `.part` are left there only while a run is downloading; any left after a run was stopped are cleared or ignored by the next run.

### 4. Modes
* **Run Alignment:** statewide curve tables, map, and dashboard.
* **Run Plan/Profile:** one route, chosen with **Plan/Profile Route ID** and optional **Begin/End RP**. Click **Load Routes** for the State's route list, then type any part of the Route ID; the matching routes are listed below the field and narrow as you type. Click one (or press Enter for the first, or the down arrow to move into the list). **Speed Limit (mph)** is optional; see the speed comparison below.
* **Run 4D Enrichment:** 3D/4D HPMS linework.

### 5. Output formats
* **CSV:** always produced.
* **GeoJSON / GeoPackage / Shapefile:** spatial copies of the outputs (the Shapefile is the 4D Enricher's projected export for 3D tools such as Blender).
* **Interactive HTML Map** and **Summary Dashboard HTML:** alignment results. Three maps are written: curves (`alignment_map_*.html`), grades (`*_grades.html`, colored by signed percent grade), and intersections (`*_intersections.html`).
* **Plan/Profile PDF:** engineering sheets, 1,500 ft of road per page, with a cover page listing the records processed (county, facility types, owners) and the run parameters. When the 1 m DEM tiles are cached, the PDF also includes a shaded-relief terrain overview of the whole section (plus section pages for longer routes) and relief behind each sheet's plan view. These options are set in the configuration block at the top of `apps/rat_plan_profile_report_pdf.py`. Basemap tiles from USGS The National Map are saved in `basemap_cache/` and reused; the tiles for all sheets are downloaded together before the sheets are drawn, and the Run Log shows the PDF's progress and how long its parts took. Check **Profile Elevations every … ft** to print profile and ground elevations under each profile view (default every 100 ft). Cross-section sheets follow the plan/profile sheets. For the cross sections, plan/profile also downloads the other HPMS lines within about 400 ft of the section (the other direction of travel, ramps, frontage roads), of any facility type or functional class, and uses the other direction's line to place the opposing roadway where the DEM median does not agree with it within 25 ft (set `NEARBY_LINES_FROM_SOCRATA` at the top of `apps/rat_plan_profile_cli.py`). Opposing lane slopes that may be side slope rather than pavement are shown in gray with a "?" (`Opp_Note` = Doubtful in the cross-sections CSV). Where two or more cross sections in a row find no lanes at the HPMS line and a centerline far from it, and the ground along the line there is rough rather than pavement-smooth, the line is probably off the roadway (an old alignment where the DEM shows new construction). Those stations, and the curves, grade segments and vertices around them, carry `Line_Off_Road` = True; the run log gives the reference point range, and the sheets mark them "LINE OFF ROAD?". Their geometry describes the ground beside the road and should be checked against current imagery. The same lines are drawn on each plan view and labeled with their Route ID and, where they cross the route, "over" or "under" (from the route's bridge spans, the NBI/NTI structure points, and the DEM) (`PLAN_SHOW_OTHER_ROUTES` in the PDF configuration block).
* **Structure Span Report:** every bridge and tunnel span RAT repaired. Alignment runs write a CSV; Plan/Profile runs also write a PDF with each span's profile and a shaded-relief map of the 1 m DEM around it.
* **Vertices Spatial File (large):** per-vertex points as a spatial file.

### 6. Run
Click **Run Selected**. Closing the GUI while a run is in progress asks first and then stops the run, including its worker processes. Each run's output files get their own version number (`_v1`, `_v2`, …), taken when the run starts. Progress appears in the Run Log, which is also saved as `Run_Log_<state>_<date>_v<n>.txt` in the State's output folder (the output folder for a national run). If any errors were logged, the GUI says so at the end of the run; search the Run Log for "ERROR". Each State's section of the Run Log begins by listing the smoothing factors used for each functional class, marked state (calibrated), national, or custom. Settings are saved to `run_params.json` in the output folder and restored the next time the GUI opens. **Note:** `run_params.json` contains your Socrata token and local paths, so don't share or commit it.

## Curve and grade classes
Every A–F scale in the suite runs from A (mildest) to F (most severe).

* **Horizontal curves** (`Bin`) are classed by degree of curve, using the HPMS curve class thresholds. Each curve runs from its PC to its PT (`Calibrated_Start_MP`, `Calibrated_End_MP`): the points where the smoothed curvature reaches half the curvature of the main arc (`H_END_CURVATURE_FRACTION` in `core/rat_core.py`). Curves are found on the line before it is cut to the PC and PT (at least 100 ft long and turning at least 3.5°, `H_MIN_CURVE_LENGTH_FT` and `H_MIN_DELTA`); a curve whose PC-PT length is under 25 ft (`H_MIN_PCPT_LENGTH_FT`) is left out. Where a spiral leads into the arc, this point falls near the middle of the spiral, the end of the circular curve that would replace the spiral and arc; HPMS reports the curve and gives no instruction on spirals.
* **Grade segments** (`alignment_grades_*.csv`, `{base}_grades.csv`) are the pieces of road between the vertical points of intersection (VPIs) of the detected vertical curves, plus the chunk ends. Each has a signed grade (`Grade_Pct`, positive rising in the direction of increasing reference point) and an HPMS Item 45 class (`Grade_Bin`: A under 0.5%, B 0.5–2.4, C 2.5–4.4, D 4.5–6.4, E 6.5–8.4, F 8.5 or more). The segments cover each chunk with no gaps or overlaps.
* **Vertical curves** (`VC_Class`) are classed by the highest design speed their stopping sight distance supports (AASHTO, *A Policy on Geometric Design of Highways and Streets*, 7th Edition, 2018, Table 3-1; 3.5 ft eye and 2.0 ft object over crests, 2.0 ft headlights with a 1° beam on sags): A 70 mph or more, B 60–65, C 50–55, D 40–45, E 30–35, F 25 or less. The table also gives `SSD_Provided_Ft` (blank where the curve does not limit sight distance), `Design_Speed_Supported_Mph`, and `K_Value` in feet per percent of grade change.
* **Speed comparison.** `Speed_Ref_Mph` is the HPMS speed limit of the section containing the curve's midpoint, or a default by functional class where none is reported (FS1 75, FS2 65, FS3 55, FS4 45, FS5 35, FS6 30, FS7 25 mph; `DEFAULT_SPEED_BY_FS_MPH` in `core/rat_core.py`). `Meets_Speed_Ref` is True when the supported design speed is at least that speed. The comparison never changes the class. For a Plan/Profile run, a speed limit can be entered in the GUI (**Speed Limit (mph)**, 15–80 mph, optional); every curve in the run is then compared with it (`Speed_Ref_Source` = User entry), and the sheets and dashboard mark points where the available sight distance is under the AASHTO stopping sight distance for that speed instead of the fixed 400 ft. The alignment and 4D Enrichment runs always use the HPMS speed limit or the default.
* **Vertices** carry `V_Grade_Bin` and `Seg_Grade_Pct` (the grade segment containing the point) and `V_Curve_Class` (A on tangents).
* **Section scores** give each HPMS section the class covering most of its length (`H_Curve_Bin`, `V_Grade_Bin`). With **Replace HPMS curve/grade classifications** checked, the 4D Enricher replaces the HPMS CURVES_A–F values with lengths from the horizontal curve table and GRADES_A–F with lengths from the grades table, in the same fields; each set adds up to the section length.

## Smoothing factors
**Horizontal.** One horizontal smoothing factor (30, set in `core/rat_core.py` as `NATIONAL_H_SMOOTH_FACTOR`) applies to every State and functional class. It was chosen against as-built plan sets (OR 140, WFL Idaho NF 17, and four Iowa Interstate projects): with curve ends at the half-height points, RAT curve lengths came closest to the plans' PC–PT lengths at 30 among factors from 10 to 150. It replaces the factors calibrated by State and functional class in October 2026, which were set for the stability of the curve classification rather than for curve ends. On winding forest and mountain roads, 30 splits more curves into short pieces than the earlier, higher factors did; check the curve tables there. The GUI's H Smooth Factor field can override it for a single run, and the Run Log marks each factor national or custom.

**Vertical.** All elevations come from one source, the USGS 3DEP 1 m DEM, so a single vertical smoothing factor (10, set in `core/rat_core.py` as `NATIONAL_V_SMOOTH_FACTOR`) applies to every State and functional class. It allows the profile an RMS departure of about 0.45 ft from the DEM. It was chosen by re-smoothing the raw DEM profiles of test routes over a range of factors: the number of detected vertical curves falls as the factor rises (DEM undulations otherwise read as short curves) and holds steady from about 8.5–10 to 20–25, after which real curves begin to merge. 10 is the start of that stable range. The GUI's V Smooth Factor field can override it for a single run.

## Known limitations
* **HPMS line off the roadway.** Where the HPMS line follows an old alignment, curves and grades there describe the ground beside the road. Plan/profile runs flag these stretches (`Line_Off_Road`); alignment runs do not.
* **Bridges at the end of the data.** A bridge that runs off the end of the route's data (at a State line, for example) is held level at the one abutment in the data.
* **Bridge ends on steep approaches.** Each bridge deck without lidar is drawn as a straight line between its abutments. Where a steep approach meets a much flatter deck, the smoothing can dip a foot or two below the ground just before the bridge, giving a grade one class steeper than the road and a sharp sag or crest at the bridge end. Check class D–F vertical curves and steep grades at bridge ends (especially sags flagged `False_Valley_Warning`) against the raw elevation line on the profile sheets.

See `Roadmap.md` for planned work.

## Documentation
See `docs/RAT_Suite_v3_3_User_Manual.md` for running the suite and reading its outputs, and `docs/RAT_Suite_v3_3_Technical_Manual.md` for methods, formulas, and the full parameter reference.

## License and disclaimer
This software is dedicated to the public domain under the CC0 1.0 Universal Public Domain Dedication (see `LICENSE`). Please read `DISCLAIMER.md` regarding use and limitations.

*RAT Suite v3.3 — Federal Highway Administration, Office of Highway Policy Information*