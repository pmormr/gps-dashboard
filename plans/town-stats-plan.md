# Town stats plan — income + home value on the Drive HUD

**Status:** shaped 2026-12-06 → 12-10 (on the road); source spikes done, no
code yet. The Drive HUD's current-town readout (`currentTown`, frontend.md
"Drive view") gains a *vibe* of the area beside the population: **household
income**, **typical home value**, and (last) a **crime** indicator.
Town-keyed (user's call) — no polygons, no position lookup. US only; CA/MX
towns simply show no stats.

## Decisions

- **T1 — Keyed by town, not by position.** Stats attach to the GeoNames
  settlement rows the compass already reads. A tract-under-the-van lookup
  (finer inside cities, needs ~85k polygons) is deferred, not rejected.
- **T2 — Income = ACS 5-year median household income (B19013), Census
  place level.** Fetched as the keyless *table-based summary files*
  (`www2.census.gov/.../table-based-SF/data/5YRData/acsdt5y<year>-<table>.dat`,
  ~18 MB per table, pipe-delimited, every geography in one file; place rows
  are `1600000US<GEOID>`). **Eliminated:** the Census JSON API — it now
  answers "Missing Key" without a registered key (checked 2026-12-06), and a
  key would be one more hand-maintained secret.
- **T3 — Home value = Zillow ZHVI all-homes, city level** ("typical home
  value", monthly, `files.zillowstatic.com/research/public_csvs/zhvi/City_zhvi_*`).
  Bathrooms are in no free source; the user accepted a typical-house figure.
  The 3-bedroom cut is dropped (38% coverage at 100–999 residents vs 62%).
- **T4 — Fallback chain (settled 2026-12-10).** Home value: Zillow city →
  ACS place median home value (B25077; lagged, owner-estimated) → county.
  Income: ACS place → county. The HUD marks a fallback value.
- **T5 — Stats belong to regions, not towns (settled 2026-12-10).** A
  region is a Census unit (place, county, state, US) with a **parent
  link**, not a fixed rung order; each town links to its starting region
  once at import. Every stat is a `(region, metric)` row; a lookup walks
  the parent chain and reports the region it resolved at — T4's chain as a
  general rule, and a new metric is rows, not schema. Parent links (not
  fixed levels) because the order inverts: Brooklyn is a county *inside*
  New York City, consolidated city-counties are both at once.
- **T6 — Crime reads as a multiple of the national rate** (`1.4×`), violent
  and property separate (settled 2026-12-10). The goal for all of these
  numbers is a *vibe* of the area, not a precise figure.
- **T7 — Metro is a region kind from the start (settled 2026-12-10)** —
  data only (ACS metro rows, Zillow's metro file, the Census CBSA
  delineation file for county → metro). Never a fallback (see the metro
  measurement below); it exists for the layer card, item 9. The HUD line
  stays the town's own numbers.

## Spike findings (2026-12-06, laptop, 30,943 US GeoNames towns)

Crude matcher: normalised name + state, nearest Census place within 15 km
(Census Gazetteer place file for names + internal points); Zillow by name +
state.

| Population | Towns | ACS income | ACS home value | Zillow all-homes | Zillow 3BR |
|---|---|---|---|---|---|
| under 100 | 2,145 | 45% | 42% | 16% | 4% |
| 100–999 | 12,531 | 82% | 83% | 62% | 38% |
| 1k–10k | 11,915 | 90% | 90% | 75% | 70% |
| 10k–100k | 4,024 | 88% | 88% | 83% | 82% |
| 100k+ | 328 | 90% | 90% | 94% | 94% |

- The large-city misses are matcher faults, not missing data: the fixed
  15 km cut rejects sprawling cities whose internal point sits far from the
  GeoNames point (Los Angeles, San Francisco, Anchorage), and consolidated
  governments carry odd Census names (Nashville-Davidson, Lexington-Fayette,
  Boise City, Urban Honolulu). NYC boroughs are counties, not places.
- Zillow name + state ambiguity is small (43 towns).
- Latest vintages seen: ACS 2020–2024 5-year; Zillow through 2026-10.

**Metro layer (2026-12-10, Census CBSA delineation file, county-keyed):**
53.5% of the towns sit in a metropolitan area, 20.0% in a micropolitan
area, 26.5% in neither; 47.6% are in a metro spanning more than one county
(where the metro figure differs from the county's). As a *fallback* a metro
rung never fires — the town's county has ACS income for all but 24 towns
(0.08%). Its only use is context.

## Work breakdown

1. [x] **Sources + fallback chain** — decided 2026-12-10 (T3/T4). The join
   rules (area-scaled distance cut from the Gazetteer's `ALAND`, a short
   alias list for consolidated governments) are importer work, item 3.
2. [x] **Storage** — built 2026-12-10 (T5): `regions`, `region_stats`
   (one value per region × metric × source) and `town_regions` (GeoNames id
   → starting region) in the places sidecar; `region_id()` + `region_chain()`
   in `api/db.py` (chain walk is depth-capped against a bad import). Small
   new tables — no column or index on the 7 GB `places` table.
3. [x] **Importer** — built 2026-12-10: `tools/import_town_stats.py` (nine
   local source files → full-replace of the three tables in one sidecar
   transaction, sanity floor on the town links, `--dry-run` report). The
   GeoNames import now keeps `admin1Code`/`admin2Code` in details — **the
   `geonames` chunk must be re-run on the Pi before this importer finds any
   towns.** Metro became a side link (`regions.metro_id`), not a parent: a
   metro spans states, so it cannot sit in a chain that must reach each
   town's own state. Real-data run on the laptop (30,933 US towns): 91.4%
   start at a Census place, the rest at their county; a value at the town's
   own starting region for income 91.8%, home value 93.9% (Zillow 71.1%,
   else ACS); 857 of 935 metros joined to Zillow. The far matches (47 beyond
   12 km) were read by hand — all the same real place.
4. [x] **Updater chunk** — built 2026-12-10: `townstats` (`pi_run`, deps
   `geonames`, 180 d stale), `fetch.download_townstats` (nine files into
   `staging/townstats/`, ~150 MB), `probes.town_stats`. The ACS vintage is
   probed newest-first, not pinned. **Trap:** the Census site answers a
   missing file with a *200* HTML "Request Rejected" page, so the probe
   reads the first bytes for the `GEO_ID|` header, and the importer refuses
   to write when any source parses to nothing (the first live run saved
   that page as the 2025 table and silently dropped every ACS stat). Real
   end-to-end run on the laptop: 83,305 stat rows, 30,933 town links.
5. [x] **API** — built 2026-12-10: `GET /api/places/<id>/stats`, a
   dedicated read for one settlement (the nearby payload stays lean; the HUD
   asks only when the current town changes). `stats` = the headline per
   metric with the `kind`/`name` of the region it resolved at; `layers` =
   the chain nearest-first with the metro inserted ahead of the state.
   Source preference lives in `api.db.REGION_METRIC_SOURCES`. Non-GeoNames
   and unlinked places answer empty, not 404.
6. [x] **HUD readout** — built 2026-12-10: `INC $87k · HOME $942k` beside
   the population (`lib/townStats.ts`, one `/stats` read per town change);
   a wider region's figure reads dim with a `~` (`~$112k`, title names the
   county). Toggle in the Drive HUD panel (`townStats` pref). **Narrow-HUD
   fix:** on a 393 px phone the readout cell had *zero* width (speed + ALT +
   TODAY + fullscreen already fill the row — true before this work), so the
   readout now renders on its own line above the row when the HUD is under
   520 px wide (a container query on `.drive-hud`), in the row otherwise.
   Verified headless against the real laptop data: Boulder (own figures),
   Edison NJ (county fallback), phone + tablet widths, no effect-loop
   errors. **Not yet seen on the dash.**
7. [x] **Docs + deploy** — pushed + live on the Pi 2026-12-10; durable bits
   folded into places.md "Area statistics" + frontend.md Drive view + the
   CLAUDE.md data-model line. `geonames` then `townstats` run on the Pi the
   same day (157,138 GeoNames rows; 30,933 town links, 83,305 stats — the
   laptop's numbers exactly). Live read at the van's position: Ranson WV
   $90k income / $316k home, Charles Town $89k / $407k, both at their own
   place level, Washington metro in the layers. **Open:** the on-dash look
   (readout legibility, the own-line layout on a phone). This file stays
   until items 8–9 land.
8. [ ] **Crime indicator** — added 2026-12-10 (user); display settled (T6).
   - [x] **Key** (2026-12-13): the user's api.data.gov key is in the laptop
     keychain and on the Pi at `/etc/default/gps-datagov` (`DATA_GOV_API_KEY`,
     `root:pmorgan 640`, the `gps-attractions` shape). Hook-skipped, like
     every secret file.
   - [x] **Fetch tool** (2026-12-13): `tools/fetch_fbi_crime.py` — lists
     city + county agencies per state, pulls `violent-crime` +
     `property-crime` per agency, pools the last three *complete* calendar
     years (a year counts only with all twelve months reported and a
     population), resumes from `progress.jsonl`, writes `fbi-crime.json`
     (per agency: count + person-years per offense; national rates ride in
     every response). **Rate limit measured:** the `x-ratelimit-limit: 10`
     header is a ~10 calls/second burst bucket, not the 1,000/hour first
     assumed — the pull paces at 5/s, ~35k calls ≈ 2 h, not a day and a
     half. Wyoming check: 54 of 65 agencies usable; Cheyenne violent 0.89×,
     property 1.8× national.
   - [x] **Importer step** (2026-12-13, decisions approved): `tools/
     import_fbi_crime.py` → `violent_crime` / `property_crime` rows (source
     `fbi`, offenses per 100k a year). City agency → the place of the town it
     is named for (name + state, confirmed by county, else by distance);
     county = every city + county agency in it pooled; metro + state pool
     their counties; `us` = the FBI's national rate. Regions serving under
     2,500 residents (`MIN_POPULATION`) get no row and read their parent's.
     Replaces only the `fbi` rows; the town-stats importer now leaves them.
     Wyoming check: 33/33 city agencies matched; Cheyenne 0.9× violent /
     1.8× property at place level, Afton → Lincoln County pooled, Lusk →
     state. **National validation (2026-12-13, laptop pull: 29,590 calls
     in ~100 min, 3.7 MB transfer file):** 12,802 of 14,795 agencies have a
     complete year; 88.0% of city agencies map to a place (the rest are
     almost all township / town-government departments — the county-
     subdivision gap flagged below); 19.9k rows. Towns with a place-level
     figure: 92% at 100k+, 64% at 10k–100k, 27% at 1k–10k, ~0 under 1k —
     the rest read their county's pooled figure. Place multiples: violent
     median 0.53×, p95 2.2×, max 7.1× (Highland Park MI, Oakland, Memphis);
     property median 0.71×, p95 2.2×, max 11× — the top of the property
     list is small-resident retail towns (West Milwaukee, Tukwila,
     Emeryville, Lone Tree), the rate-per-resident distortion. The 2,500
     floor holds: without it Colma CA read 31× and Oriskany NY 44×.
     **Trap:** the transfer file's per-offense `years` drives the floor's
     mean population; a file compiled before that field existed makes the
     floor three times too lenient.
   - [x] **Updater chunk** (2026-12-13): `crime` (`pi_run`, deps
     `townstats`, 400 d stale, ~100 MB gzip'd API walk); progress lives in
     `staging/crime/cache`, so a cancelled run resumes. Reads the Pi's key
     from `/etc/default/gps-datagov`.
   - [x] **API + HUD** (2026-12-13): the two metrics joined
     `REGION_METRIC_SOURCES`; the HUD shows `VIOL 0.9×  PROP 1.8×` on a
     second stats line (value ÷ the `us` layer's), `~` + dim for a
     wider-region figure. Headless check at Cheyenne, tablet + phone widths.
   - [x] **Deploy** (on the Pi 2026-12-14): push, then on the Pi run `townstats` (townships, per
     diem, colleges) and then `crime` (needs WAN; the first crime run pulls
     the full history, ≈30k calls / ~100 min / several hundred MB — or
     copy the laptop's `~/.cache/gps-dashboard/fbi-cde/calls.jsonl` (52
     MB, the version-2 cache) + `agencies/` into the Pi's
     `staging/crime/cache/` first and the run makes no calls).
   - [x] **History since 2000** (2026-12-13, user): the pull keeps every
     complete year per agency (`calls.jsonl`, one merged record per agency ×
     offense) and on a later run asks only for years it has not fetched
     (plus the newest fetched year again); the importer pools the newest
     three years into the current figure and writes one row per region per
     year to `region_series`; `/stats` returns it as `history` (headline
     region + national). One call returns any range, so history costs bytes
     (≈23 KB a call for 26 years vs 3 KB for three), not calls. **National
     history pull finished 2026-12-13** and its check found the gap
     problem below. No UI for the history yet: it belongs on the layer
     card (item 9).
   - [x] **Reporting gaps** (2026-12-14, found by the history check): the
     API has no "did not report" marker — an unreported month is a zero
     with the full population still listed, so New York and Modesto read
     ~0 for 2021 (the NIBRS switch) and Hidalgo County NM read 34,800 per
     100k for 2015 (a mis-keyed count). Year totals cannot tell a
     department that stopped filing in August from a quiet year, so the
     cache keeps the twelve monthly counts (`RECORD_VERSION` 2 — the first
     history cache was year totals and was pulled once more, 29,590 calls,
     52 MB cache, 12.5 MB transfer file). `agency_totals` drops a year for
     both offenses when either one is
     - **partial** — it has months under a tenth of its typical month *and*
       its rate is under 0.75× the median of the years within three of it
       (no such years: more than two such months). **Eliminated:** judging
       by the months alone — New York filed quarterly 2002–2012 and lost
       eleven sound years; and scaling a year up from its filed months,
       for the same reason;
     - **off** — 4× under or over the years around it (it or they at ≥ 40
       offenses; a stranded year is compared with all the others), or
       under 1/40 of the national rate where that expects ≥ 40 offenses.

     The importer's `believable_years` handles the region-level half: a
     year in which the department that carries a region is missing
     (Elmira NY without its city department, Otsego County NY on its
     sheriff alone) covers under half the residents of the years around
     it, or reads 4× off them, and is dropped from the series and the
     pooled figure.
     **National check (2026-12-14):** 2.5% of agency-years dropped, spread
     evenly over the years; 14,255 of 14,795 agencies usable; 92.6% of
     city agencies map to a town (88.0% before townships); 20.3k current
     + 481k yearly rows. Towns with their own figure: 91% at 100k+, 68%
     at 10k–100k, 28% at 1k–10k. Place multiples unchanged (violent median
     0.54×, max 7.1× Highland Park MI; property median 0.72×, max 12×
     West Milwaukee). Year-to-year changes over 3×: property 1.19% →
     0.53% of year pairs, zero-crime property years 488 → 3; what is left
     is towns of a few thousand whose counts are single digits. New York
     keeps 25 of 26 years (2021 dropped).
     **Known limits:** Chicago reads 2.5× in 2020 and 1.3× in 2025 — that
     is what the FBI holds since its NIBRS switch, twelve months filed.
     County figures run low where State Police patrol (rural NY/PA/New
     England): only city + county agencies are pulled, and state-police
     agencies are not listed per county. A small town's yearly series is
     noisy — the layer card should draw a rolling three-year figure.
10. [x] **Townships + New England towns** (2026-12-13, user: "fix the
    gap"): a `cousub` region kind — a town that is no Census place is
    matched to the *active* county subdivision of its own county
    (Gazetteer cousub file, `FUNCSTAT` A; ACS summary level 060 rows).
    ~900 more towns read their own income / home value (Edison NJ $125k /
    $632k, Amherst NY, Canton MI, Hamden CT); what is left at county level
    is boroughs of New York, neighbourhoods and GeoNames oddities. Crime's
    township police departments map to them too.
11. [x] **Per diem lodging** (2026-12-13, user): GSA CONUS lodging table,
    one keyed call (345 rate areas, FY turns over in October), twelve
    `lodging_mNN` metrics per county (296 of 297 areas placed — prose
    "County" cells fall back to named counties, then to the city at town
    level; DC is its one county); the standard rate ($113) sits on `us`.
    HUD: `STAY $125` = this month's rate, `~` only when it is the standard
    rate. Aspen reads $419 in January, $217 in July.
12. [x] **College-town flag** (2026-12-13, user): College Scorecard, 62
    keyed calls (6,196 operating institutions), enrolment pooled onto the
    town each is in (`students`); a campus-only mailing city (fewer
    residents than students — Penn State's "University Park") hands its
    students to the biggest town within 5 km (State College). HUD: a cap
    beside the name when students ≥ 20% of residents and ≥ 1,000 (590
    towns of 2k+). **Known limit:** mostly-online schools with a campus
    count in full — Manchester NH (SNHU), Lynchburg VA (Liberty) and
    Williamsburg KY flag falsely.
    Both 11 and 12 ride the `townstats` chunk and need the api.data.gov
    key (`common/datagov.py`); without one they are skipped and their rows
    left alone.
9. [x] **Layer card** (2026-12-14, user approved the proposal): tapping the
   readout opens `DriveLayerCard` above the HUD — one row per layer of the
   town's chain (town / county / metro / state / US), columns INC / HOME /
   VIOL / PROP / STAY holding only the figure set at that layer, the US row
   showing the national crime rate per 100k. Under it, each crime figure's
   2000–2025 trail as a multiple of the national rate. Closes on a tap of
   the card, a second tap of the readout, or after 20 s.
   - The trail is a trailing 3-year average for **every** region, not only
     small towns as first proposed: one rule reads the same everywhere and
     costs a city's line little. Flagged to the user.
   - No hover/scrub on the trail: a dash glance card; the end value is
     labelled.
   - Found while checking it: New York's metro read 0.5× violent with the
     city at 1.9× — the FBI lists NYPD (and DC's and Baltimore's
     departments) with no county, so they never reached the metro. Fixed
     in the importer (`wider_regions`); NY metro now 1.2×, DC gets a
     county figure.
   - Known limits: long metro names ellipsise at phone width; standard-rate
     counties hold no lodging row, so STAY shows only at the US row there.

## Crime source spike (2026-12-10)

The FBI Crime Data Explorer API (`api.usa.gov/crime/fbi/cde/`, api.data.gov
key) covers it without the stale crosswalk:

- `agency/byStateAbbr/<ST>` lists every agency with ORI, county, **type**
  (`City` / `County` / state police / campus / tribal) and **lat/lon** —
  51 calls. City agencies map to a place by name + state + coordinates,
  County agencies to the county; the other types are ignored. This replaces
  the LEAIC crosswalk (latest edition 2012, ICPSR login).
- `summarized/agency/<ORI>/<offense>?from=MM-YYYY&to=MM-YYYY` (`violent-crime`,
  `property-crime`) returns monthly actual counts, the agency's population,
  and the **state + national rates and populations in the same response** —
  the T6 baseline needs no second source. National population coverage
  read 94–97% for 2022–2024.
- **Cost:** one call per agency per offense, ~18k agencies → ~36k calls.
  The 1,000/hour limit first assumed was wrong — see item 8 (≈2 h at 5/s).
  Bulk table downloads from the CDE site were not found scriptable.

## Flagged (not scoped)

- **More from the same api.data.gov key** (survey 2026-12-13, each probed
  and answering): energy-lab alt-fuel stations incl. propane with nozzle
  types (`developer.nlr.gov` — a places-tier source / map layer), PVWatts
  expected solar by month for a location, residential electricity price by
  location, NPS alerts, GSA per-diem lodging by month (a seasonal
  cost-of-visiting figure), College Scorecard enrolment (a college-town
  flag), FEC donations by ZIP, NASA space weather + near-earth objects.
- **FBI extras** (probed 2026-12-13): one call returns monthly counts +
  population back to 1985 (same call count, ~12× the bytes); per-offense
  slugs work on the summarized endpoint (homicide, robbery, burglary,
  larceny, motor-vehicle-theft…); data runs to last month. Theft-from-
  vehicle and police staffing paths not found yet.

- ~~Townships are not Census places~~ — done, item 10.
- County-level fallback for unmatched towns and GNIS hamlets (the same ACS
  files carry county rows; GeoNames `admin2_code` is the county FIPS).
- Stats on the compass ring labels, not only the current-town readout.
- Canada (2021 census profile has income + dwelling value).
- Tract-level "right here" readout (T1's deferred half).
- Zillow terms of use not yet read — attribution is expected.
- CLAUDE.md's `plans/` list omits `drive-hud`, `data-update`,
  `voice-memos` and this file.
