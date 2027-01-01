// ============ State ============
let allRows = [];
let filterStatus = localStorage.getItem('stockpatterns-filter-status') || 'all';
let filterScan = localStorage.getItem('stockpatterns-filter-scan') || 'all';
let filterMarket = localStorage.getItem('stockpatterns-filter-market') || 'all';
let selectedTicker = localStorage.getItem('stockpatterns-selected-ticker') || null;
let selectedScan = localStorage.getItem('stockpatterns-selected-scan') || null;
let timeframe = localStorage.getItem('stockpatterns-timeframe') || '3Yr';
let interval = localStorage.getItem('stockpatterns-interval') || 'Weekly';
let industryMap = new Map();
let marketConfig = {};
let downloadStatusTimer = null;
let downloadBannerDismissed = false;
let dataFreshness = null;  // { ok, markets: { <name>: { candle_date, scan_date, stale, ... } } }

// ============ CSRF protection ============
// Fetch the CSRF token once and attach it as the X-CSRF-Token header on all
// POST requests so the server rejects cross-site forged requests.
let csrfToken = null;
async function getCsrfToken() {
  if (csrfToken) return csrfToken;
  try {
    const res = await fetch('/csrf-token');
    if (res.ok) {
      const data = await res.json();
      csrfToken = data.csrf_token;
      return csrfToken;
    }
  } catch (e) {
    console.warn('Could not fetch CSRF token:', e.message);
  }
  return null;
}

const _origFetch = window.fetch;
window.fetch = async function(input, init) {
  init = init || {};
  const method = (init.method || 'GET').toUpperCase();
  if (method === 'POST') {
    const token = await getCsrfToken();
    if (token) {
      init.headers = init.headers || {};
      init.headers['X-CSRF-Token'] = token;
    }
  }
  return _origFetch(input, init);
};

// ============ Scan Criteria Tuning ============
// Factory defaults per scan (keyed by scan name -> param -> {default, type, hint})
const SCAN_CRITERIA_DEFAULTS = {
  "VCP": {
    atr_ratio_max: { default: 1.5, type: "float", hint: "Recent ATR% / 50-day ATR%. Lower = calmer." },
    vol_dryup_max: { default: 0.9, type: "float", hint: "Recent avg vol / prior avg vol. Lower = drier." },
    range_tight_max: { default: 0.9, type: "float", hint: "Recent range / prior median range. Lower = tighter." },
    rs_min: { default: -5.0, type: "float", hint: "RS vs Nifty500 (%). Higher = stronger relative strength." },
    min_criteria: { default: 4, type: "int", hint: "How many of 5 conditions must pass." },
  },
  "Blue sky": {
    ath_pct_max: { default: 10.0, type: "float", hint: "Max % below all-time high. Lower = closer to ATH." },
    ath_lookback_days: { default: 500, type: "int", hint: "Lookback window for ATH (days)." },
    rs_min: { default: -5.0, type: "float", hint: "RS vs Nifty500 (%)." },
    vol_multiple: { default: 1.2, type: "float", hint: "Latest vol / 20-day avg vol. Higher = stronger." },
    min_criteria: { default: 3, type: "int", hint: "How many of 4 conditions must pass." },
  },
  "CAR + Darvas": {
    car_days: { default: 10, type: "int", hint: "CAR must rise this many days in a row." },
    buffer_days: { default: 5, type: "int", hint: "Fresh window: the run on the week's last day must be car_days to car_days + buffer − 1." },
    car_lookback: { default: 250, type: "int", hint: "Days to look back for the year high (CAR anchor)." },
  },
  "Follow The Leaders": {
    lead_anchor: { default: 0, type: "int", hint: "Lead Days anchor: 0 = fixed lead_days, 1 = start at the index's lowest close of the last 252 bars (falls back to lead_days when the low is under 20 bars old)." },
    lead_days: { default: 126, type: "int", hint: "Lookback for the prior run and the RS rank (bars, 126 ≈ 6 months). With anchor 1, used only as the fallback." },
    min_runup_pct: { default: 100, type: "float", hint: "Leader: box high at least this % above the lowest low of the lookback." },
    rs_rank_min: { default: 90, type: "float", hint: "Or leader by RS: lookback return in this percentile of the universe or higher (90 = top 10%, 0 = off)." },
    near_high_pct: { default: 15, type: "float", hint: "Box high within this % of the 52-week high." },
    box_min: { default: 10, type: "int", hint: "Shortest box (bars)." },
    box_max: { default: 25, type: "int", hint: "Longest box (bars). The longest tight window is used." },
    max_depth_pct: { default: 15, type: "float", hint: "Max box depth, high to low (%)." },
    vol_dryup_max: { default: 1.0, type: "float", hint: "Box avg volume / 50-day avg volume. Lower = drier." },
    rs_div_drop: { default: 0, type: "float", hint: "RS divergence: index fell at least this % during the box while the stock held and its RS line is within 2% of its 52-week high (0 = off)." },
  },
  "Composite pullback": {
    adx_min: { default: 22, type: "float", hint: "Trend gate: ADX(14) at least this, with +DI above -DI." },
    rvol_min: { default: 1.0, type: "float", hint: "Relative volume (volume / 20-day average) at least this." },
    atr_stop: { default: 2.0, type: "float", hint: "Initial stop = entry - this x ATR(14)." },
    exit_low_n: { default: 20, type: "int", hint: "Exit on the lowest low of the last N days (the stop only moves up)." },
    regime_ma: { default: 100, type: "int", hint: "Market filter: buy only while NIFTY 50 is above its N-day average." },
  },
  "Donchian breakout": {
    donchian_period: { default: 20, type: "int", hint: "Lookback for Donchian upper band (bars)." },
    vol_multiple: { default: 1.0, type: "float", hint: "RVol threshold. Higher = more volume support." },
    rs_min: { default: -5.0, type: "float", hint: "RS vs Nifty500 (%)." },
    min_criteria: { default: 2, type: "int", hint: "How many of 4 conditions must pass." },
  },
  "IPO base": {
    max_years_since_ipo: { default: 10, type: "int", hint: "Max years since listing (proxy: first candle date)." },
    band_pct: { default: 40.0, type: "float", hint: "Base band width (%). Lower = tighter base." },
    position_min: { default: 0.5, type: "float", hint: "Min position in band (0-1). Higher = near top." },
    rs_min: { default: -5.0, type: "float", hint: "RS vs Nifty500 (%)." },
    min_criteria: { default: 4, type: "int", hint: "How many of 4 conditions must pass." },
  },
  "Multi-year base": {
    min_years: { default: 1, type: "int", hint: "Minimum years of consolidation." },
    band_pct: { default: 40.0, type: "float", hint: "Base band width (%). Lower = tighter base." },
    position_min: { default: 0.5, type: "float", hint: "Min position in band (0-1). Higher = near top." },
    rs_min: { default: -5.0, type: "float", hint: "RS vs Nifty500 (%)." },
    min_criteria: { default: 3, type: "int", hint: "How many of 4 conditions must pass." },
  },
  "Cycle-high breakout": {
    peak_min_years: { default: 4, type: "float", hint: "Old cycle peak must be at least this many years old." },
    drawdown_min_pct: { default: 50, type: "float", hint: "Min crash from the old peak to the base low (%)." },
    base_min_years: { default: 3, type: "float", hint: "Min years from the crash low to now." },
    ceiling_gap_months: { default: 12, type: "int", hint: "Ceiling = highest high of the base, ignoring the last N months." },
    watch_pct: { default: 10, type: "float", hint: "Watch when close is within this % under the ceiling." },
    fresh_months: { default: 12, type: "int", hint: "Breakout counts if the first monthly close above the ceiling was within N months." },
    max_above_peak_pct: { default: 25, type: "float", hint: "Drop once close is this % above the old peak (run away)." },
    near_peak_pct: { default: 30, type: "float", hint: "Confirmation: close within this % of the old peak." },
    vol_multiple: { default: 1.5, type: "float", hint: "Confirmation: max vol of last 3 months / prior 12-month avg." },
    rs_min: { default: -100, type: "float", hint: "Confirmation: RS vs benchmark (%). -100 = ignore." },
    min_confirm: { default: 0, type: "int", hint: "How many of the 3 confirmations must pass (0 = none required)." },
  },
};

let scanCriteria = {};  // { market: { scan: { param: value } } } — keyed by configured market names
let criteriaSaved = {};  // { market: boolean } — keyed by configured market names
let criteriaSidebarOpen = false;
// Markets list (country + name + universe) from GET /markets. Declared here
// (before defaultMarket() is called below) so it's not in the temporal dead zone
// when defaultMarket() reads marketsLists at module load time.
let marketsLists = [];  // [{country, name, universe}, ...] from GET /markets
let activeCriteriaMarket = defaultMarket("India");

// ============ Action Dropdown ============
const actionsBtn = document.getElementById('btn-actions');
const actionsMenu = document.getElementById('actions-menu');
if (actionsBtn && actionsMenu) {
  actionsBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    actionsBtn.parentElement.classList.toggle('open');
  });
  // Close dropdown when clicking outside
  document.addEventListener('click', (e) => {
    if (!actionsBtn.parentElement.contains(e.target)) {
      actionsBtn.parentElement.classList.remove('open');
    }
  });
  // Close dropdown when pressing Escape
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') actionsBtn.parentElement.classList.remove('open');
  });
}

// ============ Watchlist Dropdown ============
function setupWatchlistDropdown() {
  const watchlistBtn = document.getElementById('btn-watchlist-dropdown');
  const watchlistMenu = document.getElementById('watchlist-dropdown-menu');
  if (!watchlistBtn || !watchlistMenu) return;
  // Remove any previous listeners by re-cloning? Simpler: just add if not already set.
  if (!watchlistBtn.dataset.wlDropdownSetup) {
    watchlistBtn.dataset.wlDropdownSetup = '1';
    watchlistBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      watchlistBtn.parentElement.classList.toggle('open');
    });
    document.addEventListener('click', (e) => {
      if (!watchlistBtn.parentElement.contains(e.target)) {
        watchlistBtn.parentElement.classList.remove('open');
      }
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') watchlistBtn.parentElement.classList.remove('open');
    });
  }
}

let STATE_DIR = 'data/scanner/screen_state';
let CANDLES_DIR = 'data/candles';
let SYMBOLS_DIR = 'data/symbols';
let dataDirsInitialized = false;

async function initDataDirs() {
  if (dataDirsInitialized) return;
  try {
    const res = await fetch('/data-dir');
    const data = await res.json();
    if (data.ok && data.data_dir) {
      // Serve all data files via the /data/ URL prefix (mapped to DATA_DIR
      // by serve.py), not absolute filesystem paths which the server rejects.
      STATE_DIR = '/data/scanner/screen_state';
      CANDLES_DIR = '/data/candles';
      SYMBOLS_DIR = '/data/symbols';
    }
  } catch (e) {
    console.warn('Could not fetch data dir, using defaults:', e.message);
  }
  dataDirsInitialized = true;
}

// Calendar days per timeframe button (Fit, YTD and Max are handled apart).
const TIMEFRAME_DAYS = {
  Fit: null, '1W': 7, '1M': 30, '3M': 91, '6M': 182,
  YTD: null, '12M': 365, '18M': 547, '3Yr': 1095, '5Yr': 1826, Max: null,
};

// Candle dates are calendar dates: parse them as UTC midnight and use UTC
// getters only, so the browser's timezone can never shift a bar's day or year.
function _utcDate(s) {
  return new Date(String(s).substring(0, 10) + 'T00:00:00Z');
}

function getISOWeekKey(d) {
  // ISO week and its week-year: 2024-12-30 is 2025-W01, not 2024-W01.
  const t = new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate()));
  const dayNum = t.getUTCDay() || 7;
  t.setUTCDate(t.getUTCDate() + 4 - dayNum);
  const yearStart = new Date(Date.UTC(t.getUTCFullYear(), 0, 1));
  const w = Math.ceil((((t - yearStart) / 86400000) + 1) / 7);
  return `${t.getUTCFullYear()}-W${String(w).padStart(2, '0')}`;
}

function filterByTimeframe(candles, tf) {
  if (candles.length === 0) return candles;
  const days = TIMEFRAME_DAYS[tf];
  if (days == null && tf !== 'YTD') return candles;
  // Sort ascending defensively (some CSVs may not be ordered)
  const sorted = [...candles].sort((a, b) => _utcDate(a.date) - _utcDate(b.date));
  const last = _utcDate(sorted[sorted.length - 1].date);
  const cutoff = tf === 'YTD'
    ? new Date(Date.UTC(last.getUTCFullYear(), 0, 1))
    : new Date(last.getTime() - days * 86400000);
  return sorted.filter(c => _utcDate(c.date) >= cutoff);
}

function aggregateCandles(candles, iv) {
  if (iv === 'Daily') return candles;
  const groups = new Map();
  const order = [];
  for (const c of candles) {
    const d = _utcDate(c.date);
    const key = iv === 'Weekly'
      ? getISOWeekKey(d)
      : `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, '0')}`;
    if (!groups.has(key)) { groups.set(key, []); order.push(key); }
    groups.get(key).push(c);
  }
  const out = [];
  for (const key of order) {
    const g = groups.get(key);
    out.push({
      date: g[g.length - 1].date,
      o: g[0].o,
      h: Math.max(...g.map(x => x.h)),
      l: Math.min(...g.map(x => x.l)),
      c: g[g.length - 1].c,
      v: g.reduce((a, b) => a + b.v, 0),
    });
  }
  return out;
}

const SCAN_LABELS = {
  'VCP': 'VCP',
  'Blue sky': 'Blue Sky',
  'IPO base': 'IPO Base',
  'Multi-year base': 'Multi Year Base',
  'Donchian breakout': 'Donchian',
  'Cycle-high breakout': 'Cycle High',
  'CAR + Darvas': 'CAR Darvas',
  'Follow The Leaders': 'Leaders',
  'Composite pullback': 'Composite',
};
const CYCLE_STAGE_LABELS = {
  watch: 'Watch', breakout: 'Breakout', ath_test: 'ATH Test', ath_breakout: 'ATH Breakout',
};
const STATUS_LABELS = {
  'forming': 'Forming',
  'fresh_breakout': 'Fresh Breakout',
  'played_out': 'Played Out',
};

function cleanTicker(t) { return t ? t.replace('.NS', '').replace('.BO', '') : ''; }

// Escape HTML special chars so user-controlled strings (e.g. watchlist names)
// cannot inject markup when inserted via innerHTML.
function escapeHtml(text) {
  return String(text == null ? '' : text)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');
}

// Escape a string for safe inclusion inside a single-quoted JS string literal
// that is itself inside an HTML attribute value. Escapes both JS string
// metacharacters (\, ', ", newlines) and HTML metacharacters (&, <, >, ").
function jsAttrString(s) {
  return String(s == null ? '' : s)
    .replace(/\\/g, '\\\\')
    .replace(/'/g, "\\'")
    .replace(/"/g, '\\"')
    .replace(/\n/g, '\\n')
    .replace(/\r/g, '\\r')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

// Replace all in-memory rows for a given market with fresh scan results,
// then re-render. Avoids reloading everything from disk after a scan.
function replaceMarketRows(market, marketData) {
  // Remove existing rows for this market (rows carry their market tag).
  allRows = allRows.filter(r => (r.market || '') !== market);

  // Add new rows from all three categories
  const newRows = [
    ...(marketData.forming || []),
    ...(marketData.fresh_breakouts || []),
    ...(marketData.played_out || [])
  ];
  // Dedup new rows by (ticker, scan) before pushing
  const seen2 = new Map();
  newRows.forEach(r => {
    const key = (r.ticker || '') + '|' + (r.scan || '');
    if (!seen2.has(key)) seen2.set(key, r);
  });
  allRows.push(...Array.from(seen2.values()));

  // If the previously selected ticker is no longer in the results (e.g. after a
  // scan refreshes the rows), auto-select the first symbol so the chart doesn't
  // stay empty. This runs synchronously before render() so renderChart() always
  // has a valid selectedTicker when it runs.
  if (selectedTicker) {
    const stillPresent = allRows.some(
      r => cleanTicker(r.ticker) === selectedTicker && r.scan === selectedScan
    );
    if (!stillPresent) {
      const filtered = getFilteredRows();
      if (filtered.length > 0) {
        const sorted = [...filtered].sort((a, b) => {
          if (a.status === b.status) return 0;
          if (a.status === 'fresh_breakout') return -1;
          if (b.status === 'fresh_breakout') return 1;
          return 0;
        });
        const first = sorted[0];
        if (first) {
          selectedTicker = cleanTicker(first.ticker);
          selectedScan = first.scan;
          localStorage.setItem('stockpatterns-selected-ticker', selectedTicker);
          localStorage.setItem('stockpatterns-selected-scan', selectedScan);
        } else {
          selectedTicker = null;
          selectedScan = null;
          localStorage.removeItem('stockpatterns-selected-ticker');
          localStorage.removeItem('stockpatterns-selected-scan');
        }
      } else {
        selectedTicker = null;
        selectedScan = null;
        localStorage.removeItem('stockpatterns-selected-ticker');
        localStorage.removeItem('stockpatterns-selected-scan');
      }
    }
  }

  render();
}

function getSymbolDisplay(ticker) {
  const clean = cleanTicker(ticker);
  // industryMap keys are clean symbols; try the raw ticker first (defensive,
  // in case a suffixed ticker is passed), then fall back to the cleaned symbol.
  let info = industryMap.get(ticker) || industryMap.get(clean) || {};
  const name = info.name || '';
  return name ? clean + ' — ' + name : clean;
}

// ============ Load CSVs ============
async function loadCSV(path) {
  const res = await fetch(path);
  if (!res.ok) return [];
  const text = await res.text();
  return parseCSV(text);
}

function parseCSV(text) {
  const lines = text.trim().split('\n');
  if (lines.length < 2) return [];
  const headers = lines[0].split(',').map(h => h.trim());
  const rows = [];
  for (let i = 1; i < lines.length; i++) {
    const vals = lines[i].split(',');
    if (vals.length !== headers.length) continue;
    const obj = {};
    headers.forEach((h, j) => { obj[h] = vals[j].trim(); });
    rows.push(obj);
  }
  return rows;
}

async function loadIndustryMap() {
  try {
    // Load Indian Stocks (Nifty 500) industry data
    const rows = await loadCSV(`${SYMBOLS_DIR}/nifty500.csv`);
    for (const r of rows) {
      if (r.Symbol) industryMap.set(r.Symbol, { name: r['Company Name'] || '', industry: r.Industry || '' });
    }
    // Load US Stocks (S&P 500) industry data
    try {
      const usRows = await loadCSV(`${SYMBOLS_DIR}/sp500.csv`);
      for (const r of usRows) {
        if (r.Symbol) industryMap.set(r.Symbol, { name: r['Company Name'] || '', industry: r.Industry || '' });
      }
    } catch (e) {
      // sp500.csv may not exist yet - that's ok
    }
    // Load US ETFs industry data
    try {
      const usEtfRows = await loadCSV(`${SYMBOLS_DIR}/us_etfs.csv`);
      for (const r of usEtfRows) {
        if (r.Symbol) industryMap.set(r.Symbol, { name: r['Company Name'] || '', industry: r.Industry || '' });
      }
    } catch (e) {
      // us_etfs.csv may not exist yet - that's ok
    }
    // Load Indian ETFs industry data (NSE ETF list)
    try {
      const inEtfRows = await loadCSV(`${SYMBOLS_DIR}/indian_etfs.csv`);
      for (const r of inEtfRows) {
        if (r.Symbol) {
          const name = r.SecurityName && r.SecurityName !== r.Symbol ? r.SecurityName : r.Symbol;
          industryMap.set(r.Symbol, { name: name || '', industry: 'ETF' });
        }
      }
    } catch (e) {
      // indian_etfs.csv may not exist yet - that's ok
    }
  } catch (e) {
    console.warn('Could not load industry map:', e.message);
  }
}

async function loadData(market = null) {
  // Ensure DATA_DIR-relative paths (CANDLES_DIR / SYMBOLS_DIR / STATE_DIR) are
  // resolved against the absolute /data/ prefix before fetching anything.
  // initDataDirs() is fire-and-forget at module load; awaiting it here avoids a
  // race where a relative CANDLES_DIR (e.g. 'data/candles') resolves against the
  // page URL (e.g. /dashboard/data/candles/...) and 404s, producing "No candle data".
  await initDataDirs();
  try {
    // Load market config for the super filter
    try {
      const cfgRes = await fetch('/config');
      marketConfig = await cfgRes.json();
    } catch (e) {
      console.warn('Could not load market config:', e.message);
      marketConfig = {};
    }

    // Load universe count for display
    let universeTotal = 0;
    let universeBreakdown = {};
    try {
      const ucRes = await fetch('/universe-count');
      const uc = await ucRes.json();
      if (uc.ok) {
        universeTotal = uc.total;
        universeBreakdown = uc.breakdown || {};
      }
    } catch (e) {
      console.warn('Could not load universe count:', e.message);
    }

    // Callers that pass no market (e.g. showPage('scanners') after switching
    // tabs) must still honour the saved market filter, otherwise the rows
    // loaded don't match filterMarket and the list + chart come up empty.
    if (!market && filterMarket && filterMarket !== 'all') market = filterMarket;

    // Determine which state directory(ies) to load from
    const stateDirs = [];
    if (!(marketsLists || []).length) await loadMarkets();
    if (market && market !== 'all') {
      stateDirs.push(`${STATE_DIR}/${market}`);
    } else {
      // Load every configured market's subdir. Market names come from the
      // Universe config (/markets, e.g. "NSE Stocks"); data/config.json still
      // carries legacy names ("Indian Stocks"), so use both, de-duplicated.
      // "All" covers only the markets shown as Scanners buttons
      // (showInScanners); old folders of removed or hidden markets are skipped.
      const names = new Set();
      for (const m of (marketsLists || [])) {
        if (m && m.name && m.showInScanners !== false) names.add(m.name);
      }
      if (!(marketsLists || []).length) {
        for (const m of Object.keys(marketConfig || {})) names.add(m);
      }
      for (const m of names) stateDirs.push(`${STATE_DIR}/${m}`);
      if (!(marketsLists || []).length) stateDirs.push(STATE_DIR);  // legacy flat dir
    }

    // Load all CSVs from all relevant dirs
    const allForming = [];
    const allBreakouts = [];
    const allPlayed = [];
    for (const dir of stateDirs) {
      // Derive market name from dir path (e.g. ".../screen_state/Indian Stocks")
      const dirParts = dir.split('/');
      const dirMarket = dirParts[dirParts.length - 1] || '';
      const isLegacyFlat = dir === STATE_DIR;

      try {
        const [f, b, p] = await Promise.all([
          loadCSV(`${dir}/forming.csv`),
          loadCSV(`${dir}/fresh_breakouts.csv`),
          loadCSV(`${dir}/played_out.csv`),
        ]);
        // Tag each row with its market so we can filter by market even
        // though tickers are stored clean (no .NS / .BO).
        for (const r of [...f, ...b, ...p]) {
          if (!r.market && !isLegacyFlat) r.market = dirMarket;
        }
        allForming.push(...f);
        allBreakouts.push(...b);
        allPlayed.push(...p);
      } catch (e) {
        // dir may not exist yet - skip
      }
    }
    allRows = [...allForming, ...allBreakouts, ...allPlayed];
    // Deduplicate by (ticker, scan) — a stock can legitimately appear under
    // different scans with different statuses simultaneously (see
    // run_daily_screens.py: "keyed by (ticker, scan)"). Deduping by ticker
    // alone wrongly drops a stock's row under one scan when it appears under
    // another scan earlier in the combined list.
    const seen = new Map();
    allRows.forEach(r => {
      const key = (r.ticker || '') + '|' + (r.scan || '');
      if (!seen.has(key)) seen.set(key, r);
    });
    allRows = Array.from(seen.values());
    await loadIndustryMap();
    const loadMsgEl = document.getElementById('load-msg');
    if (loadMsgEl) {
      loadMsgEl.textContent = '';
    }

    // Auto-select the first symbol so the chart renders on page load
    // Use the same sort as renderStockList (fresh breakouts first) so the
    // chart matches the first symbol shown in the list.
    if (!selectedTicker && allRows.length > 0) {
      const sorted = [...getFilteredRows()].sort((a, b) => {
        if (a.status === b.status) return 0;
        if (a.status === 'fresh_breakout') return -1;
        if (b.status === 'fresh_breakout') return 1;
        return 0;
      });
      const first = sorted[0];
      // Guard against a market filter that matches no rows (e.g. a market whose
      // screen_state data is missing/empty). Without this, first.ticker throws
      // "Cannot read properties of undefined (reading 'ticker')".
      if (first) {
        selectedTicker = cleanTicker(first.ticker);
        selectedScan = first.scan;
      }
    }

    render();
  } catch (e) {
    const loadMsgEl = document.getElementById('load-msg');
    if (loadMsgEl) loadMsgEl.textContent = 'Error loading data: ' + e.message;
  }
}

// ============ Render ============
function render() {
  renderStatBoxes();
  renderStockList();
  renderChart();
  syncResearchPanel();
}

function renderStatBoxes() {
  // Count within current market/scan filters (but across all statuses) so
  // stat counts match what the user sees in the filtered list below.
  const statRows = allRows.filter(r => {
    const scOk = filterScan === 'all' || r.scan === filterScan;
    let mOk = true;
    if (filterMarket !== 'all') {
      // Rows carry their market (tagged at load time); tickers are clean.
      mOk = (r.market || '') === filterMarket;
    }
    return scOk && mOk;
  });
  const f = statRows.filter(r => r.status === 'forming').length;
  const b = statRows.filter(r => r.status === 'fresh_breakout').length;
  const p = statRows.filter(r => r.status === 'played_out').length;

  setStatBox('stat-forming', 'val-forming', null, f, 'stocks setting up');
  setStatBox('stat-breakout', 'val-breakout', null, b, 'stocks broke out');
  setStatBox('stat-played', 'val-played', null, p, 'breakouts moved out');

  ['stat-forming', 'stat-breakout', 'stat-played'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.classList.remove('active');
  });
  const activeId = filterStatus === 'forming' ? 'stat-forming'
    : filterStatus === 'fresh_breakout' ? 'stat-breakout'
    : filterStatus === 'played_out' ? 'stat-played' : null;
  const activeEl = activeId ? document.getElementById(activeId) : null;
  if (activeEl) activeEl.classList.add('active');

  ['filt-all','filt-vcp','filt-blue','filt-ipo','filt-myb','filt-donchian','filt-cycle','filt-car','filt-ftl','filt-comp'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.classList.remove('active');
  });
  const activeBtn = filterScan === 'all' ? 'filt-all'
    : filterScan === 'VCP' ? 'filt-vcp'
    : filterScan === 'Blue sky' ? 'filt-blue'
    : filterScan === 'IPO base' ? 'filt-ipo'
    : filterScan === 'Multi-year base' ? 'filt-myb'
    : filterScan === 'Cycle-high breakout' ? 'filt-cycle'
    : filterScan === 'CAR + Darvas' ? 'filt-car'
    : filterScan === 'Follow The Leaders' ? 'filt-ftl'
    : filterScan === 'Composite pullback' ? 'filt-comp'
    : 'filt-donchian';
  const activeBtnEl = document.getElementById(activeBtn);
  if (activeBtnEl) activeBtnEl.classList.add('active');

  // Deactivate all market filter buttons (ids are mkt-<slug>).
  document.querySelectorAll('[id^="mkt-"]').forEach(el => el.classList.remove('active'));
  const activeMkt = filterMarket === 'all' ? 'mkt-all' : 'mkt-' + marketSlug(filterMarket);
  const activeMktEl = document.getElementById(activeMkt);
  if (activeMktEl) activeMktEl.classList.add('active');
}

function setStatBox(cardId, valId, subId, value, sub) {
  const valEl = document.getElementById(valId);
  if (valEl) valEl.textContent = value;
  if (subId) {
    const subEl = document.getElementById(subId);
    if (subEl) subEl.textContent = sub;
  }
}

function getFilteredRows() {
  return allRows.filter(r => {
    const sOk = filterStatus === 'all' || r.status === filterStatus;
    const scOk = filterScan === 'all' || r.scan === filterScan;
    // Market filter: rows carry their market tag (set at load time); tickers are clean.
    let mOk = true;
    if (filterMarket !== 'all') {
      // Rows carry their market (tagged at load time); tickers are clean.
      mOk = (r.market || '') === filterMarket;
    }
    return sOk && scOk && mOk;
  });
}

function cycleHighDetail(row) {
  if (!row || row.scan !== 'Cycle-high breakout') return '';
  const parts = [];
  if (row.stage && CYCLE_STAGE_LABELS[row.stage]) parts.push(CYCLE_STAGE_LABELS[row.stage]);
  if (row.resistance) parts.push('Ceiling ' + Number(row.resistance).toFixed(2));
  if (row.ath_high) parts.push('Peak ' + Number(row.ath_high).toFixed(2) + (row.peak_date ? ' (' + row.peak_date + ')' : ''));
  if (row.drawdown_pct) parts.push('Crash ' + Number(row.drawdown_pct).toFixed(0) + '%');
  return parts.length ? ' • ' + parts.join(' • ') : '';
}

/* NSE event markers in the Scanners list: a small filled square, coloured like
   the Markets → Events types, for India stocks with an event in the next 30 days. */
const EVENT_COLORS = { results: '#e0882c', dividend: '#1baf7a', fund_raising: '#2a78d6', other: '#8a8f98' };
const EVENT_LABELS = { results: 'Results', dividend: 'Dividend', fund_raising: 'Fund raising', other: 'Other' };
const EVENT_MARK_DAYS = 30;
let scanEventsMap = null;   // SYMBOL -> nearest upcoming event
let scanEventsLoading = false;

async function loadScanEvents() {
  if (scanEventsLoading) return;
  scanEventsLoading = true;
  try {
    const res = await fetch('/events');
    const r = await res.json();
    const map = new Map();
    if (r.ok) {
      for (const e of (r.events || [])) {
        const k = String(e.symbol || '').toUpperCase();
        if (k && !map.has(k)) map.set(k, e);   // events arrive sorted by date
      }
    }
    scanEventsMap = map;
  } catch (_) {
    scanEventsMap = new Map();
  } finally {
    scanEventsLoading = false;
  }
  renderStockList();
}

function eventMarkerHtml(row) {
  if (!scanEventsMap || marketCountry(row.market) !== 'India') return '';
  const e = scanEventsMap.get(cleanTicker(row.ticker).toUpperCase());
  if (!e) return '';
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const days = Math.round((new Date(e.date + 'T00:00:00') - today) / 86400000);
  if (days < 0 || days > EVENT_MARK_DAYS) return '';
  const tip = (EVENT_LABELS[e.category] || 'Event') + ' ' + e.date + ' (' + (days === 0 ? 'today' : 'in ' + days + 'd') + ')' + (e.purpose ? ': ' + e.purpose : '');
  return ' <span title="' + escapeHtml(tip) + '" style="display:inline-block;width:8px;height:8px;border-radius:1px;margin-left:5px;vertical-align:1px;background:' + (EVENT_COLORS[e.category] || EVENT_COLORS.other) + ';"></span>';
}

function renderStockList() {
  if (scanEventsMap === null && !scanEventsLoading) loadScanEvents();
  const rows = getFilteredRows();
  const container = document.getElementById('stock-list');
  if (!container) return;
  container.innerHTML = '';

  if (rows.length === 0) {
    container.innerHTML = '<div class="empty-state">No stocks match the current filters.</div>';
    updateListHeader(0);
    return;
  }

  // Column titles
  let html = '<table class="sp-table"><thead><tr style="background:var(--panel-bg);">';
  html += '<th class="text-left">Symbol</th>';
  html += '<th class="text-left">Scan</th>';
  // One status picked: the heading already names it, so drop the column
  // (Cycle High rows still show their stage).
  const showStatus = filterStatus === 'all';
  const grid = container.closest('.main-grid');
  if (grid) grid.classList.toggle('list-narrow', !showStatus);
  if (showStatus) html += '<th class="text-left">Status</th>';
  html += '<th class="text-right">Close</th>';
  html += '<th class="text-center" title="Info">i</th>';
  html += '<th class="text-center">Watch</th>';
  html += '</tr></thead><tbody>';

  rows.sort((a, b) => {
    if (a.status === b.status) return 0;
    if (a.status === 'fresh_breakout') return -1;
    if (b.status === 'fresh_breakout') return 1;
    return 0;
  });

  rows.forEach(r => {
    const isSel = selectedTicker === cleanTicker(r.ticker) && selectedScan === r.scan;
    const close = r.close ? Number(r.close).toLocaleString(undefined, {minimumFractionDigits:2, maximumFractionDigits:2}) : '-';
    const rs = r.rs_vs_nifty_pct ? Number(r.rs_vs_nifty_pct).toFixed(1) + '%' : '-';
    const statusClass = `status-${r.status}`;
    const statusText = STATUS_LABELS[r.status] || r.status;
    // Same label as every other scan; the Cycle High stage shows in the chart header.
    const scanLabel = SCAN_LABELS[r.scan] || r.scan;
    const clean = cleanTicker(r.ticker);

    const rowClass = isSel ? 'stock-row-selected' : '';
    html += '<tr class="' + rowClass + '" onclick="selectStock(\'' + clean.replace(/'/g, "\\'") + '\', \'' + (r.scan || '').replace(/'/g, "\\'") + '\')">';
    html += '<td class="text-left" style="color:var(--text);font-weight:600;white-space:nowrap;">' + clean + eventMarkerHtml(r) + '</td>';
    html += '<td class="text-left" style="font-size:0.75rem;color:var(--muted);text-transform:uppercase;letter-spacing:0.4px;">' + scanLabel + '</td>';
    if (showStatus) html += '<td class="text-left">' + (statusText ? '<span class="stock-status ' + statusClass + '">' + statusText + '</span>' : '') + '</td>';
    html += '<td class="text-right" style="color:var(--text);font-variant-numeric:tabular-nums;">' + close + '</td>';
    html += '<td class="text-center"><div class="stock-info-btn" title="View detailed metrics" onclick="event.stopPropagation(); openStockResearchPanel(\'' + r.ticker.replace(/'/g, "\\'") + '\')">i</div></td>';
    html += '<td class="text-center"><div class="stock-watch-btn" title="Add to watchlist" onclick="event.stopPropagation(); addToWatchlist(\'' + clean.replace(/'/g, "\\'") + '\')">+ Watch</div></td>';
    html += '</tr>';
  });

  html += '</tbody></table>';
  container.innerHTML = html;

  updateListHeader(rows.length);
}

// Title and sub line of the Stocks list; runs for an empty list too.
function updateListHeader(count) {
  const titleEl = document.getElementById('list-title');
  if (titleEl) titleEl.textContent = `Stocks (${count})`;
  const scanTxt = filterScan === 'all' ? 'All scans' : SCAN_LABELS[filterScan];
  const statusTxt = filterStatus === 'all' ? 'All statuses' : STATUS_LABELS[filterStatus];
  const subEl = document.getElementById('list-sub');
  if (subEl) {
    subEl.textContent = '';
    subEl.append(scanTxt + ' • ');
    const st = document.createElement('span');
    st.className = 'list-sub-status' + (filterStatus === 'all' ? '' : ' status-' + filterStatus);
    st.textContent = statusTxt;
    subEl.append(st);
  }
}

// Cycle-high rows are monthly setups: show them on a Max / Monthly chart,
// and put the user's own timeframe back when they pick another scan.
let _preCycleView = null;
function applyScanChartView(scan) {
  if (scan === 'Cycle-high breakout') {
    if (!_preCycleView) _preCycleView = { timeframe, interval };
    timeframe = 'Max';
    interval = 'Monthly';
  } else if (_preCycleView) {
    timeframe = _preCycleView.timeframe;
    interval = _preCycleView.interval;
    _preCycleView = null;
  } else {
    return;
  }
  document.querySelectorAll('.tf-btn').forEach(b => {
    b.classList.toggle('tf-active', b.getAttribute('data-tf') === timeframe);
  });
  const ivEl = document.getElementById('chart-interval');
  if (ivEl) ivEl.value = interval;
}

function selectStock(ticker, scan) {
  applyScanChartView(scan);
  selectedTicker = ticker;
  selectedScan = scan;
  localStorage.setItem('stockpatterns-selected-ticker', ticker);
  localStorage.setItem('stockpatterns-selected-scan', scan);
  renderStockList();
  renderChart();
  syncResearchPanel();
}

// Research side panel. Once opened it stays docked as a third column of the
// scanner grid (window height, own scroll) and follows the selected stock.
// × closes it and stops the auto-follow; the i icon brings it back.
const _researchCache = new Map();     // ticker -> {t, result}; 10 min
let _researchShown = null, _researchSeq = 0, _researchTimer = null;
function researchPinned() { return localStorage.getItem('stockpatterns-research-pinned') !== '0'; }
function _dockResearch(on) {
  const panel = document.getElementById('stock-research-panel');
  const grid = document.querySelector('#page-scanners .main-grid');
  if (!panel) return;
  const was = panel.style.display !== 'none' && panel.classList.contains('docked');
  if (on) {
    if (grid && panel.parentElement !== grid) grid.appendChild(panel);
    if (grid) grid.classList.add('with-research');
    panel.classList.add('docked');
    panel.style.display = 'flex';
  } else {
    if (grid) grid.classList.remove('with-research');
    panel.style.display = 'none';
  }
  if (was !== on) window.dispatchEvent(new Event('resize'));  // chart re-fits its column
}
function syncResearchPanel() {
  if (!researchPinned() || !selectedTicker) return;
  const panel = document.getElementById('stock-research-panel');
  if (!panel) return;
  if (_researchShown === selectedTicker && panel.style.display !== 'none') return;
  clearTimeout(_researchTimer);
  // Small delay so arrowing/clicking quickly through the list fetches only the stock you stop on.
  _researchTimer = setTimeout(() => openStockResearchPanel(selectedTicker), 150);
}

function researchMarketFor(ticker) {
  const clean = cleanTicker(ticker);
  const same = r => cleanTicker(r.ticker) === clean;
  const row = allRows.find(r => same(r) && r.scan === selectedScan && r.market)
    || allRows.find(r => same(r) && r.market);
  if (row) return row.market;
  if (/\.(NS|BO)$/i.test(ticker || '')) return defaultMarket('India');
  if (filterMarket && filterMarket !== 'all') return filterMarket;
  return defaultMarket(industryMap.has(clean) ? 'India' : 'US');
}

async function openStockResearchPanel(ticker) {
  const panel = document.getElementById('stock-research-panel');
  const body = document.getElementById('research-body');
  const title = document.getElementById('research-title');
  if (!panel || !body) return;
  localStorage.setItem('stockpatterns-research-pinned', '1');
  _dockResearch(true);
  _researchShown = ticker;
  const seq = ++_researchSeq;

  // Market comes from the scan row itself. industryMap holds both the Nifty
  // 500 and S&P 500 lists, so it can't tell an Indian stock from a US one.
  const market = researchMarketFor(ticker);
  const displayTicker = cleanTicker(ticker);
  const cacheKey = market + '|' + ticker;

  const hit = _researchCache.get(cacheKey);
  if (hit && Date.now() - hit.t < 600000) {
    renderResearchPanel(hit.result, title, body);
    return;
  }
  title.textContent = 'Loading ' + displayTicker + '…';
  body.style.opacity = '0.5';  // keep the previous stock visible while loading

  try {
    const res = await fetch('/stock-metrics?ticker=' + encodeURIComponent(ticker) + '&market=' + encodeURIComponent(market));
    const result = await res.json();
    if (seq !== _researchSeq) return;  // a newer stock was selected meanwhile
    body.style.opacity = '';
    if (!result.ok) {
      body.innerHTML = '<div class="research-empty">No data for ' + displayTicker + ': ' + (result.error || 'unknown') + '</div>';
      title.textContent = displayTicker;
      return;
    }
    _researchCache.set(cacheKey, { t: Date.now(), result });
    if (_researchCache.size > 200) _researchCache.delete(_researchCache.keys().next().value);
    renderResearchPanel(result, title, body);
  } catch (e) {
    if (seq !== _researchSeq) return;
    body.style.opacity = '';
    body.innerHTML = '<div class="research-empty">Error loading metrics: ' + e.message + '</div>';
    title.textContent = displayTicker;
  }
}

function hideStockResearchPanel() {
  localStorage.setItem('stockpatterns-research-pinned', '0');
  _researchShown = null;
  _researchSeq++;
  clearTimeout(_researchTimer);
  _dockResearch(false);
}

// Six-section report card (Performance, Valuation, Growth, Profitability,
// Entry point, Red flags) built server-side in stock_report.py.
const REPORT_VERDICT_COLOR = { 'Good': '#1baf7a', 'OK': '#d6a01d', 'Weak': '#e34948', 'No data': 'var(--muted)' };
function _esc(t) {
  return String(t == null ? '' : t).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
}
function renderReportCard(report) {
  if (!report || !report.sections) {
    return report && report.error
      ? '<div class="research-section"><div class="research-section-title">Report card</div><div style="font-size:0.72rem;color:var(--muted);">Could not build: ' + _esc(report.error) + '</div></div>'
      : '';
  }
  const names = Object.keys(report.sections);
  let chips = '<div style="display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-bottom:8px;">';
  names.forEach(n => {
    const v = report.sections[n].verdict;
    const col = REPORT_VERDICT_COLOR[v] || 'var(--muted)';
    chips += '<div class="research-card" style="padding:6px 8px;border-left:3px solid ' + col + ';">'
      + '<div class="research-label">' + _esc(n) + '</div>'
      + '<div style="font-weight:700;font-size:0.85rem;color:' + col + ';">' + _esc(v) + '</div></div>';
  });
  chips += '</div>';
  let details = '';
  names.forEach(n => {
    const sec = report.sections[n];
    const col = REPORT_VERDICT_COLOR[sec.verdict] || 'var(--muted)';
    let rows = '';
    (sec.rows || []).forEach(r => {
      const warn = r[0] === '⚠';
      rows += '<tr><td style="padding:2px 6px 2px 0;color:' + (warn ? '#e34948' : 'var(--muted)') + ';white-space:nowrap;vertical-align:top;">' + _esc(r[0]) + '</td>'
        + '<td style="padding:2px 0;color:var(--text);font-variant-numeric:tabular-nums;">' + _esc(r[1]) + '</td></tr>';
    });
    details += '<details style="margin:4px 0;border-bottom:1px solid var(--border, rgba(127,127,127,0.2));padding-bottom:4px;">'
      + '<summary style="cursor:pointer;font-size:0.75rem;font-weight:600;color:var(--text);">' + _esc(n)
      + ' <span style="color:' + col + ';">· ' + _esc(sec.verdict) + '</span>'
      + ' <span style="font-weight:400;color:var(--muted);">— ' + _esc(sec.why) + '</span></summary>'
      + (rows ? '<table style="font-size:0.72rem;margin:4px 0 0 4px;border-collapse:collapse;">' + rows + '</table>' : '')
      + '</details>';
  });
  const note = report.has_fundamentals ? '' : '<div style="font-size:0.68rem;color:var(--muted);margin-top:4px;">Valuation, growth and profitability need fundamentals: Actions → Download Fundemental Data.</div>';
  return '<div class="research-section"><div class="research-section-title">Report card</div>' + chips + details + note + '</div>';
}

// NSE delivery read-out (India): today's delivery vs the stock's own last 20 sessions.
const DELIV_SIGNAL_COLOR = { 'Strong': '#1baf7a', 'Normal': 'var(--muted)', 'Churn': '#d6a01d', 'Distribution?': '#e34948' };
function renderDeliveryCard(d) {
  if (!d) return '';
  if (d.error) return '<div class="research-section"><div class="research-section-title">Delivery</div><div style="font-size:0.72rem;color:var(--muted);">Could not read: ' + _esc(d.error) + '</div></div>';
  const n = (v, dp) => v == null ? '-' : Number(v).toFixed(dp == null ? 1 : dp);
  const qty = v => v == null ? '-' : (v >= 1e7 ? (v / 1e7).toFixed(2) + ' Cr' : v >= 1e5 ? (v / 1e5).toFixed(2) + ' L' : Number(v).toLocaleString('en-IN'));
  const col = DELIV_SIGNAL_COLOR[d.signal] || 'var(--muted)';
  const ratioCol = d.qty_ratio_20 == null ? '' : (d.qty_ratio_20 >= 1.5 ? 'color:#1baf7a;' : (d.qty_ratio_20 < 0.7 ? 'color:#e34948;' : ''));
  const trendCol = d.pct_trend_10 == null ? '' : (d.pct_trend_10 >= 0 ? 'color:#1baf7a;' : 'color:#e34948;');
  const h = d.history || [];
  let bars = '';
  if (h.length) {
    const max = Math.max(100, ...h.map(x => x.pct || 0));
    const last = h[h.length - 1];
    const tip = x => _esc(x.date) + ': ' + n(x.pct) + '%' + (x.signal ? ' · ' + _esc(x.signal) : '');
    const lastTxt = tip(last);
    // Hover readout: native title tooltips are unreliable on thin bars, so
    // the line under the bars shows the hovered session instead.
    bars = '<div class="dlv-bars" onmouseleave="var r=this.nextElementSibling.querySelector(\'.dlv-read\');r.textContent=r.dataset.def;">'
      + h.map((x, i) => '<div class="dlv-bar" data-t="' + tip(x) + '"'
        + ' onmouseenter="this.parentNode.nextElementSibling.querySelector(\'.dlv-read\').textContent=this.dataset.t;"'
        + ' style="height:' + Math.max(2, (x.pct || 0) / max * 100) + '%;background:'
        // Each session coloured by its own signal (older data without one stays light grey).
        + (x.signal ? (DELIV_SIGNAL_COLOR[x.signal] || 'var(--muted)') : (i === h.length - 1 ? col : 'var(--border-light)'))
        + ';"></div>').join('')
      + '</div>'
      + '<div class="dlv-legend"><span class="dlv-read" data-def="' + lastTxt + '">' + lastTxt + '</span>'
      + '<span class="dlv-keys">'
      + Object.entries(DELIV_SIGNAL_COLOR).map(([k, c]) => '<i style="background:' + c + ';"></i>' + _esc(k)).join(' ')
      + '</span></div>';
  }
  return `
    <div class="research-section">
      <div class="research-section-title">Delivery <span style="font-weight:400;color:var(--muted);">· ${_esc(d.date)}</span>
        <span style="float:right;font-weight:700;color:${col};">${_esc(d.signal)}</span></div>
      <div class="research-grid">
        <div class="research-card">
          <div class="research-label">Delivery %</div>
          <div class="research-value">${n(d.deliv_pct)}%</div>
          <div class="research-sub">20d avg ${n(d.avg_pct_20)}%</div>
        </div>
        <div class="research-card">
          <div class="research-label">Delivery qty</div>
          <div class="research-value">${qty(d.deliv_qty)}</div>
          <div class="research-sub" style="${ratioCol}">${d.qty_ratio_20 == null ? '-' : n(d.qty_ratio_20, 2) + '× 20d avg'}</div>
        </div>
        <div class="research-card">
          <div class="research-label">Volume</div>
          <div class="research-value">${qty(d.traded_qty)}</div>
          <div class="research-sub">${d.vol_ratio_20 == null ? '-' : n(d.vol_ratio_20, 2) + '× 20d avg'}</div>
        </div>
        <div class="research-card">
          <div class="research-label">Delivery trend</div>
          <div class="research-value" style="${trendCol}">${d.pct_trend_10 == null ? '-' : (d.pct_trend_10 >= 0 ? '+' : '') + n(d.pct_trend_10) + ' pts'}</div>
          <div class="research-sub">Last 10 vs earlier</div>
        </div>
      </div>
      ${bars}
      <div style="font-size:0.62rem;color:var(--muted);margin-top:4px;">${_esc(d.why)}</div>
    </div>`;
}

function renderResearchPanel(m, titleEl, body) {
  const fmt = (v, suffix) => v == null ? '-' : Number(v).toFixed(2) + (suffix || '');
  const pct = v => v == null ? '-' : (Number(v) * 100).toFixed(2) + '%';
  const color = v => v == null ? '' : (v >= 0 ? 'color:#1baf7a;' : 'color:#e34948;');

  titleEl.textContent = m.ticker + ' • ' + m.market;

  const up = m.day_change_pct != null && m.day_change_pct >= 0;
  const near52wHigh = m.high_52w != null && m.close != null && m.close >= m.high_52w * 0.95;
  const near52wLow = m.low_52w != null && m.close != null && m.close <= m.low_52w * 1.05;

  body.innerHTML = `
    <div class="research-grid">
      <div class="research-card">
        <div class="research-label">Price</div>
        <div class="research-value">${fmt(m.close)}</div>
        <div class="research-sub" style="${color(m.day_change_pct)}">${up ? '+' : ''}${fmt(m.day_change)} (${pct(m.day_change_pct)})</div>
        <div class="research-sub" style="font-size:0.62rem;color:var(--muted);margin-top:2px;">52W: ${fmt(m.low_52w)} – ${fmt(m.high_52w)} ${near52wHigh ? '· Near high' : (near52wLow ? '· Near low' : '')}</div>
      </div>
      <div class="research-card">
        <div class="research-label">RSI (14)</div>
        <div class="research-value">${fmt(m.rsi)}</div>
        <div class="research-sub">${m.rsi != null && m.rsi > 70 ? 'Overbought' : (m.rsi != null && m.rsi < 30 ? 'Oversold' : 'Neutral')}</div>
      </div>
      <div class="research-card">
        <div class="research-label">ADX (14)</div>
        <div class="research-value">${fmt(m.adx)}</div>
        <div class="research-sub">${m.adx != null && m.adx > 25 ? 'Strong trend' : 'Weak trend'}</div>
      </div>
      <div class="research-card">
        <div class="research-label">ATR %</div>
        <div class="research-value">${pct(m.atr_pct)}</div>
        <div class="research-sub">Volatility regime</div>
      </div>
    </div>

    ${renderDeliveryCard(m.delivery)}

    ${renderReportCard(m.report)}

    <div class="research-section">
      <div class="research-section-title">Returns</div>
      <div class="research-grid">
        <div class="research-card">
          <div class="research-label">1W</div>
          <div class="research-value">${pct(m.return_1w)}</div>
          <div class="research-sub" style="${color(m.return_1w)}">${upColor(m.return_1w)}</div>
        </div>
        <div class="research-card">
          <div class="research-label">2W</div>
          <div class="research-value">${pct(m.return_2w)}</div>
          <div class="research-sub" style="${color(m.return_2w)}">${upColor(m.return_2w)}</div>
        </div>
        <div class="research-card">
          <div class="research-label">1M</div>
          <div class="research-value">${pct(m.return_1m)}</div>
          <div class="research-sub" style="${color(m.excess_1m)}">RS: ${fmt(m.rs_1m)}</div>
        </div>
        <div class="research-card">
          <div class="research-label">3M</div>
          <div class="research-value">${pct(m.return_3m)}</div>
          <div class="research-sub" style="${color(m.excess_3m)}">RS: ${fmt(m.rs_3m)}</div>
        </div>
        <div class="research-card">
          <div class="research-label">6M</div>
          <div class="research-value">${pct(m.return_6m)}</div>
          <div class="research-sub" style="${color(m.excess_6m)}">RS: ${fmt(m.rs_6m)}</div>
        </div>
        <div class="research-card">
          <div class="research-label">12M</div>
          <div class="research-value">${pct(m.return_12m)}</div>
          <div class="research-sub" style="${color(m.excess_12m)}">RS: ${fmt(m.rs_12m)}</div>
        </div>
      </div>
    </div>

    <div class="research-section">
      <div class="research-section-title">Trend (EMA)</div>
      <div class="research-grid">
        <div class="research-card">
          <div class="research-label">EMA 20</div>
          <div class="research-value">${fmt(m.ema20)}</div>
          <div class="research-sub" style="${color(m.ema20_distance)}">${pct(m.ema20_distance)} vs price</div>
        </div>
        <div class="research-card">
          <div class="research-label">EMA 50</div>
          <div class="research-value">${fmt(m.ema50)}</div>
          <div class="research-sub" style="${color(m.ema50_distance)}">${pct(m.ema50_distance)} vs price</div>
        </div>
        <div class="research-card">
          <div class="research-label">EMA 200</div>
          <div class="research-value">${fmt(m.ema200)}</div>
          <div class="research-sub" style="${color(m.ema200_distance)}">${pct(m.ema200_distance)} vs price</div>
        </div>
        <div class="research-card">
          <div class="research-label">Trend structure</div>
          <div class="research-value">${m.ema20_above_50 === 1 && m.ema50_above_200 === 1 ? 'Bullish' : (m.ema20_above_50 === 1 ? 'Mixed' : 'Bearish')}</div>
          <div class="research-sub">Price vs EMAs</div>
        </div>
      </div>
    </div>

    <div class="research-section">
      <div class="research-section-title">Technicals</div>
      <div class="research-grid">
        <div class="research-card">
          <div class="research-label">Beta</div>
          <div class="research-value">${fmt(m.beta)}</div>
          <div class="research-sub">vs benchmark</div>
        </div>
        <div class="research-card">
          <div class="research-label">Trend score</div>
          <div class="research-value">${fmt(m.trend_score)}</div>
          <div class="research-sub">Slope × R²</div>
        </div>
        <div class="research-card">
          <div class="research-label">Rel Volume</div>
          <div class="research-value">${fmt(m.relative_volume)}</div>
          <div class="research-sub">5d vs 20d avg</div>
        </div>
        <div class="research-card">
          <div class="research-label">Volume trend</div>
          <div class="research-value" style="${color(m.volume_trend)}">${pct(m.volume_trend)}</div>
          <div class="research-sub">10d vs prev 10d</div>
        </div>
      </div>
    </div>

    <div class="research-section">
      <div class="research-section-title">Risk</div>
      <div class="research-grid">
        <div class="research-card">
          <div class="research-label">Volatility</div>
          <div class="research-value">${pct(m.volatility)}</div>
          <div class="research-sub">Annualized</div>
        </div>
        <div class="research-card">
          <div class="research-label">Max Drawdown</div>
          <div class="research-value" style="color:#e34948;">${pct(m.max_drawdown)}</div>
          <div class="research-sub">Peak-to-trough</div>
        </div>
        <div class="research-card">
          <div class="research-label">Sharpe</div>
          <div class="research-value">${fmt(m.sharpe)}</div>
          <div class="research-sub">Risk-adjusted return</div>
        </div>
        <div class="research-card">
          <div class="research-label">Sortino</div>
          <div class="research-value">${fmt(m.sortino)}</div>
          <div class="research-sub">Downside-adjusted</div>
        </div>
      </div>
    </div>

    <div style="font-size:0.68rem;color:var(--muted);margin-top:12px;border-top:1px solid var(--border-dark);padding-top:8px;">
      Data date: ${m.date || '-'} • Local candles only (no external API)
    </div>
  `;
}

function upColor(v) {
  return v != null && v >= 0 ? '▲' : (v != null ? '▼' : '–');
}

function setTimeframe(tf, btn) {
  timeframe = tf;
  _preCycleView = null;  // user's own choice wins
  localStorage.setItem('stockpatterns-timeframe', tf);
  // Update active state on all tf buttons
  document.querySelectorAll('.tf-btn').forEach(b => {
    b.classList.toggle('tf-active', b.getAttribute('data-tf') === tf);
  });
  renderChart();
}

function setChartInterval(iv) {
  interval = iv;
  _preCycleView = null;  // user's own choice wins
  localStorage.setItem('stockpatterns-interval', iv);
  document.getElementById('chart-interval').value = iv;
  renderChart();
}

// ============ Canvas Candlestick Chart ============
let svg = null;      // set in initChart() when scanners page loads
let wrapper = null;  // set in initChart() when scanners page loads

let chartData = null;   // array of {date, o,h,l,c,v}
let chartRow = null;    // pattern row
let chartTicker = '';
let hoveredIndex = -1;

// Chart geometry (recomputed on each draw, used by crosshair)
let geo = null;

function initChart() {
  svg = document.getElementById('chart');
  wrapper = document.querySelector('.chart-wrapper');
  if (!svg || !wrapper) return;

  // Defer to next frame so the flex layout has settled before measuring dimensions
  requestAnimationFrame(() => {
    sizeSvg();
  });

  window.addEventListener('resize', sizeSvg);

  wrapper.addEventListener('mousemove', e => {
    if (!chartData || !geo) return;
    const rect = svg.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    const idx = Math.round((mx - geo.plotLeft) / geo.pxPerBar);
    if (idx >= 0 && idx < chartData.length) {
      hoveredIndex = idx;
      drawChart(hoveredIndex);
    }
  });
  wrapper.addEventListener('mouseleave', () => {
    hoveredIndex = -1;
    drawChart(hoveredIndex);
  });
}

// ---------- Theme ----------
const THEME_KEY = 'stockpatterns-theme';

function getSavedTheme() {
  const saved = localStorage.getItem(THEME_KEY);
  if (saved) return saved;
  return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

const THEMES = ['light', 'slate', 'dark', 'navy'];

function applyTheme(theme) {
  if (!THEMES.includes(theme)) theme = 'light';
  const isDarkTheme = theme === 'dark' || theme === 'navy';
  for (const el of [document.body, document.documentElement]) {
    el.classList.toggle('dark', isDarkTheme);       // shared dark rules
    el.classList.toggle('navy', theme === 'navy');  // dark-blue overrides
    el.classList.toggle('slate', theme === 'slate');// bluish-gray light
  }
  const picker = document.getElementById('theme-toggle');
  if (picker) {
    picker.querySelectorAll('.theme-swatch').forEach(btn => {
      const on = btn.dataset.theme === theme;
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-checked', on ? 'true' : 'false');
      btn.setAttribute('role', 'radio');
    });
  }
  if (chartData) drawChart(hoveredIndex);
  // Re-render RRG chart & sector list when theme toggles, since their colors
  // are computed from isDark at render time (hardcoded hex per theme).
  if (window.rrgData) {
    loadRRGSectors();
    renderRRG(rrgSelectedTrails(), window.rrgDates || []);
  }
}

function setTheme(theme) {
  localStorage.setItem(THEME_KEY, theme);
  applyTheme(theme);
}

// Kept for any old callers: cycles Light -> Slate -> Dark -> Navy.
function toggleTheme() {
  const current = localStorage.getItem(THEME_KEY) || 'light';
  const next = THEMES[(THEMES.indexOf(current) + 1) % THEMES.length];
  setTheme(next);
}

function sizeSvg() {
  if (!wrapper || !svg) return;
  const rect = wrapper.getBoundingClientRect();
  svg.style.width = rect.width + 'px';
  svg.style.height = rect.height + 'px';
  if (chartData) drawChart(hoveredIndex);
}
window.addEventListener('resize', sizeSvg);

async function renderChart() {
  // Chart DOM elements (stock-info, chart-placeholder, chart, ...) only exist
  // on the Scanners page. When called from other pages — e.g. post-scan via
  // the Action menu's "Run Scanner" — bail out early instead of throwing.
  if (!document.getElementById('stock-info')) return;

  // Ensure DATA_DIR-relative paths (CANDLES_DIR / SYMBOLS_DIR / STATE_DIR) are
  // resolved against the absolute /data/ prefix before fetching any CSV.
  // initDataDirs() fires at module load without await, so callers other than
  // loadData() (selectStock, setTimeframe, post-scan render()) must await it
  // here to avoid building a relative candle URL that 404s against the page
  // URL — which surfaces as "No candle data for <ticker>".
  await initDataDirs();

  // Keep the timeframe buttons and Interval list in step with what is drawn
  // (the Scanners page HTML loads with Fit / Daily selected).
  document.querySelectorAll('.tf-btn').forEach(b => {
    b.classList.toggle('tf-active', b.getAttribute('data-tf') === timeframe);
  });
  const _ivSel = document.getElementById('chart-interval');
  if (_ivSel && _ivSel.value !== interval) _ivSel.value = interval;

  const info = document.getElementById('stock-info');
  const placeholder = document.getElementById('chart-placeholder');
  if (!selectedTicker) {
    info.style.display = 'none';
    placeholder.style.display = 'flex';
    svg.style.display = 'none';
    return;
  }
  info.style.display = 'block';
  placeholder.style.display = 'none';
  svg.style.display = 'block';

  const row = allRows.find(r => cleanTicker(r.ticker) === selectedTicker && r.scan === selectedScan);
  chartRow = row;
  chartTicker = selectedTicker;

  // If the saved ticker isn't in the current data (e.g. market changed), clear it
  if (!row) {
    selectedTicker = null;
    selectedScan = null;
    localStorage.removeItem('stockpatterns-selected-ticker');
    localStorage.removeItem('stockpatterns-selected-scan');
    info.style.display = 'none';
    placeholder.style.display = 'flex';
    svg.style.display = 'none';
    return;
  }

  const tickerInfo = industryMap.get(selectedTicker) || {};
  const name = tickerInfo.name || '';
  const industry = tickerInfo.industry || '';
  const parts = [selectedTicker, name, industry].filter(Boolean);
  document.getElementById('chart-ticker').textContent = parts.join(' • ');
  document.getElementById('chart-details').textContent =
    `${SCAN_LABELS[row.scan] || row.scan} • ${STATUS_LABELS[row.status] || row.status} • Close: ${row.close || '-'}${cycleHighDetail(row)}`;

  // Pattern legend
  const legend = document.getElementById('pattern-legend');
  legend.innerHTML = '';
  if (row) {
    addLegendItem(legend, 'Close', 'close');
    // Moving average lines (always drawn) — color identified in legend.
    addLegendItem(legend, 'MA 20', 'sma20');
    addLegendItem(legend, 'MA 50', 'sma50');
    addLegendItem(legend, 'MA 200', 'ma200');
    if (row.scan === 'Blue sky' || row.scan === 'IPO base' || row.scan === 'Multi-year base' || row.scan === 'Cycle-high breakout') {
      if (row.resistance) addLegendItem(legend, 'Resistance', 'resistance', 'dashed');
      if (row.ath_high) addLegendItem(legend, 'ATH High', 'ath', 'dashed');
    }
    if (row.scan === 'VCP') {
      // MA 20 / MA 50 already listed above — no extra entries needed.
    }
    if (row.scan === 'CAR + Darvas' && row.resistance) {
      addLegendItem(legend, 'Trigger (last week high)', 'resistance', 'dashed');
    }
    if (row.scan === 'Follow The Leaders' && row.resistance) {
      addLegendItem(legend, 'Pivot (box high)', 'resistance', 'dashed');
    }
    if (row.scan === 'Composite pullback') {
      if (row.stop_2atr) addLegendItem(legend, 'Stop (close − 2×ATR)', 'resistance', 'dashed');
      if (row.low20) addLegendItem(legend, '20-day low (exit)', 'donchian_low', 'dashed');
    }
    if (row.scan === 'Donchian breakout') {
      if (row.donchian_high) addLegendItem(legend, 'Donchian High', 'donchian_high', 'dashed');
      if (row.donchian_low) addLegendItem(legend, 'Donchian Low', 'donchian_low', 'dashed');
    }
    if (row.base_low || row.base_high) {
      addLegendItem(legend, 'Base Zone', 'base', 'shaded');
    }
  }

  try {
    // Candles come from the server (/candles), which reads
    // data/candles/<country>/<TICKER>.parquet (CSV only as a fallback for
    // files not yet converted). The server picks the subfolder from the
    // market's configured country and tries the other one if missing.
    const rowMarket = (row && row.market) || '';
    const qs = new URLSearchParams({ ticker: selectedTicker });
    if (rowMarket) qs.set('market', rowMarket);
    const resp = await fetch('/candles?' + qs.toString());
    const payload = await resp.json().catch(() => ({}));
    if (!resp.ok || !payload.ok) throw new Error(payload.error || 'no candles');
    const candles = (payload.candles || []).map(r => ({
      date: r[0], o: r[1], h: r[2], l: r[3], c: r[4], v: r[5],
    }));
    // Apply timeframe window, then interval aggregation, then a display cap
    const windowed = filterByTimeframe(candles, timeframe);
    const agg = aggregateCandles(windowed, interval);
    chartData = agg.slice(-1500);
    if (chartData.length === 0) throw new Error('empty');
    hoveredIndex = chartData.length - 1;
    document.getElementById('chart-details').textContent =
      `${SCAN_LABELS[row.scan] || row.scan} • ${STATUS_LABELS[row.status] || row.status} • Close: ${row.close || '-'}${cycleHighDetail(row)} • ${timeframe} ${interval} (${chartData.length} candles)`;
    drawChart(hoveredIndex);
    // The chart lives inside a flex panel whose size may not have settled yet
    // (especially right after showPage() injects the page HTML). If drawChart()
    // bailed because the wrapper reported 0 size, retry several times so the
    // chart actually renders instead of staying blank. This is why a refresh
    // appears to "fix" a missing chart. Bounded retry loop checks both width
    // AND height so slow layouts still recover.
    (function retryChart(attempt) {
      const wrapper = document.querySelector('.chart-wrapper');
      if (wrapper && wrapper.clientWidth > 0 && wrapper.clientHeight > 0 && chartData && chartData.length > 0) {
        sizeSvg();
        return;
      }
      if (attempt >= 5) return;
      const delays = [100, 200, 400, 800, 1600];
      setTimeout(() => retryChart(attempt + 1), delays[attempt]);
    })(0);
  } catch (e) {
    svg.style.display = 'none';
    const ph = document.getElementById('chart-placeholder');
    ph.innerHTML = `<div class="no-data">No candle data for ${selectedTicker}</div>`;
    ph.style.display = 'flex';
  }
}

function addLegendItem(container, label, colorKey, style) {
  const cs = getComputedStyle(document.body);
  const themeColors = {
    close: cs.getPropertyValue('--accent').trim() || '#2a78d6',
    resistance: cs.getPropertyValue('--chart-resistance').trim() || '#e34948',
    ath: cs.getPropertyValue('--chart-ath').trim() || '#6250d6',
    sma20: cs.getPropertyValue('--chart-ma20').trim() || '#6366f1',
    sma50: cs.getPropertyValue('--chart-ma50').trim() || '#42a5f5',
    ma200: cs.getPropertyValue('--chart-ma200').trim() || '#fb8c00',
    base: cs.getPropertyValue('--chart-base-zone').trim() || '#d55181',
  };
  const color = themeColors[colorKey] || colorKey;
  const borderDark = cs.getPropertyValue('--chart-crosshair').trim() || '#000';
  const div = document.createElement('div');
  div.className = 'pattern-item';
  const swatch = document.createElement('div');
  swatch.className = 'pattern-swatch';
  swatch.style.backgroundColor = color;
  if (style === 'dashed') swatch.style.borderBottom = `1px solid ${borderDark}`;
  if (style === 'shaded') {
    swatch.style.background = color;
    swatch.style.opacity = '0.12';
    swatch.style.border = `1px solid ${color}`;
    swatch.style.width = '14px';
    swatch.style.height = '14px';
  }
  div.appendChild(swatch);
  const span = document.createElement('span');
  span.textContent = label;
  div.appendChild(span);
  container.appendChild(div);
}

function sma(arr, period) {
  const out = new Array(arr.length).fill(NaN);
  for (let i = period - 1; i < arr.length; i++) {
    let sum = 0;
    for (let j = 0; j < period; j++) sum += arr[i - j];
    out[i] = sum / period;
  }
  return out;
}

function drawChart(hoverIdx) {
  if (!chartData) return;
  svg.innerHTML = '';
  const oldVol = document.getElementById('volume-group');
  if (oldVol) oldVol.remove();

  // Read theme colors from CSS custom properties
  const cs = getComputedStyle(document.body);
  const t = {
    bg: cs.getPropertyValue('--chart-bg').trim() || '#0f1115',
    gridline: cs.getPropertyValue('--chart-gridline').trim() || '#33363e',
    axisText: cs.getPropertyValue('--chart-axis-text').trim() || '#8a8a8a',
    crosshair: cs.getPropertyValue('--chart-crosshair').trim() || '#8a8a8a',
    up: cs.getPropertyValue('--chart-up').trim() || '#1baf7a',
    down: cs.getPropertyValue('--chart-down').trim() || '#e34948',
    ma20: cs.getPropertyValue('--chart-ma20').trim() || '#8b5cf6',
    ma50: cs.getPropertyValue('--chart-ma50').trim() || '#42a5f5',
    ma200: cs.getPropertyValue('--chart-ma200').trim() || '#fb8c00',
    resistance: cs.getPropertyValue('--chart-resistance').trim() || '#e34948',
    ath: cs.getPropertyValue('--chart-ath').trim() || '#6250d6',
    baseZone: cs.getPropertyValue('--chart-base-zone').trim() || '#d55181',
    donchianHigh: cs.getPropertyValue('--chart-donchian-high').trim() || '#10b981',
    donchianLow: cs.getPropertyValue('--chart-donchian-low').trim() || '#ef4444',
  };

  const rect = wrapper.getBoundingClientRect();
  const width = rect.width;
  const height = rect.height;

  // Bail out if the chart container has no size yet (e.g. not laid out)
  if (width <= 0 || height <= 0) return;

  const n = chartData.length;
  const margin = { top: 20, right: 72, bottom: 28, left: 42 };
  const priceHeight = height * 0.60;
  const volHeight = height * 0.20;
  const volTop = height - margin.bottom - volHeight;

  const plotLeft = margin.left;
  const plotRight = width - margin.right;
  const plotTop = margin.top;
  const plotBottom = margin.top + priceHeight;

  // Price range
  const highs = chartData.map(d => d.h);
  const lows = chartData.map(d => d.l);
  let minPrice = Math.min(...lows);
  let maxPrice = Math.max(...highs);
  const pad = (maxPrice - minPrice) * 0.08 || maxPrice * 0.01;
  minPrice -= pad;
  maxPrice += pad;

  const yOf = (p) => plotTop + (maxPrice - p) / (maxPrice - minPrice) * (plotBottom - plotTop);
  const pxPerBar = (plotRight - plotLeft) / Math.max(n + 1, 1);

  const baseLow = chartRow && chartRow.base_low ? parseFloat(chartRow.base_low) : null;
  const baseHigh = chartRow && chartRow.base_high ? parseFloat(chartRow.base_high) : null;
  const resistance = chartRow && chartRow.resistance ? parseFloat(chartRow.resistance) : null;
  const athHigh = chartRow && chartRow.ath_high ? parseFloat(chartRow.ath_high) : null;

  let yHigh = null;
  let yLow = null;
  if (baseLow !== null && baseHigh !== null && baseLow < baseHigh) {
    yHigh = yOf(baseHigh);
    yLow = yOf(baseLow);
  }

  const closes = chartData.map(d => d.c);
  const sma20 = sma(closes, 20);
  const sma50 = sma(closes, 50);
  const sma200 = sma(closes, 200);

  let parts = [];

  // Background
  parts.push(`<rect x="${plotLeft}" y="${plotTop}" width="${plotRight - plotLeft}" height="${plotBottom - plotTop}" fill="${t.bg}"/>`);

  // Horizontal gridlines + right-side price labels
  const yGridCount = 6;
  for (let i = 0; i <= yGridCount; i++) {
    const y = plotTop + (priceHeight * i) / yGridCount;
    const val = maxPrice - (maxPrice - minPrice) * i / yGridCount;
    parts.push(`<line x1="${plotLeft}" y1="${y}" x2="${plotRight}" y2="${y}" stroke="${t.gridline}" stroke-width="1" stroke-dasharray="2 2" vector-effect="non-scaling-stroke"/>`);
    parts.push(`<text x="${(plotRight + 6).toFixed(1)}" y="${(y + 3).toFixed(1)}" fill="${t.axisText}" font-size="11" font-family="system-ui" text-anchor="start">${val.toFixed(2)}</text>`);
  }

  // Base zone shading
  if (baseLow !== null && baseHigh !== null && baseLow < baseHigh) {
    parts.push(`<rect x="${plotLeft}" y="${yHigh}" width="${plotRight - plotLeft}" height="${yLow - yHigh}" fill="${t.baseZone}" fill-opacity="0.12"/>`);
    parts.push(`<text x="${(plotLeft + 6).toFixed(1)}" y="${(yHigh + 15).toFixed(1)}" fill="${t.baseZone}" font-size="11" font-weight="700" font-family="system-ui">Base Zone</text>`);
  }

  // MA20 line (violet)
  parts.push(smaPath(sma20, t.ma20, n, plotLeft, pxPerBar, yOf));
  // MA50 line (blue)
  parts.push(smaPath(sma50, t.ma50, n, plotLeft, pxPerBar, yOf));
  // MA200 line (orange dashed)
  parts.push(smaPath(sma200, t.ma200, n, plotLeft, pxPerBar, yOf, true));

  // Resistance line
  if (resistance !== null) {
    const y = yOf(resistance);
    parts.push(`<line x1="${plotLeft}" y1="${y}" x2="${plotRight}" y2="${y}" stroke="${t.resistance}" stroke-width="1.5" stroke-dasharray="5 4" vector-effect="non-scaling-stroke"/>`);
    parts.push(`<text x="${(plotRight + 6).toFixed(1)}" y="${(y - 5).toFixed(1)}" fill="${t.resistance}" font-size="11" font-weight="700" font-family="system-ui" text-anchor="start">${resistance.toFixed(2)}</text>`);
  }
  // ATH line
  if (athHigh !== null && athHigh !== resistance) {
    const y = yOf(athHigh);
    parts.push(`<line x1="${plotLeft}" y1="${y}" x2="${plotRight}" y2="${y}" stroke="${t.ath}" stroke-width="1.5" stroke-dasharray="4 4" vector-effect="non-scaling-stroke"/>`);
    parts.push(`<text x="${(plotRight + 6).toFixed(1)}" y="${(y - 5).toFixed(1)}" fill="${t.ath}" font-size="11" font-weight="700" font-family="system-ui" text-anchor="start">${athHigh.toFixed(2)}</text>`);
  }

  // Donchian channel levels (last 20-bar high / low) — context for breakout scans
  if (chartRow && chartRow.scan === 'Donchian breakout') {
    const dcHigh = chartRow.donchian_high ? parseFloat(chartRow.donchian_high) : null;
    const dcLow = chartRow.donchian_low ? parseFloat(chartRow.donchian_low) : null;
    if (dcHigh) {
      const y = yOf(dcHigh);
      parts.push(`<line x1="${plotLeft}" y1="${y}" x2="${plotRight}" y2="${y}" stroke="${t.donchianHigh}" stroke-width="1.5" stroke-dasharray="6 3" vector-effect="non-scaling-stroke"/>`);
      parts.push(`<rect x="${(plotLeft + 2).toFixed(1)}" y="${((y - 5) - 11).toFixed(1)}" width="${(('DC-H'.length + 1 + dcHigh.toFixed(2).length) * 6.8 + 4).toFixed(1)}" height="14" rx="2" fill="${t.bg}" fill-opacity="0.85"/>`);
      parts.push(`<text x="${(plotLeft + 4).toFixed(1)}" y="${(y - 5).toFixed(1)}" fill="${t.donchianHigh}" font-size="11" font-weight="700" font-family="system-ui" text-anchor="start">DC-H ${dcHigh.toFixed(2)}</text>`);
    }
    if (dcLow) {
      const y = yOf(dcLow);
      parts.push(`<line x1="${plotLeft}" y1="${y}" x2="${plotRight}" y2="${y}" stroke="${t.donchianLow}" stroke-width="1.5" stroke-dasharray="6 3" vector-effect="non-scaling-stroke"/>`);
      parts.push(`<rect x="${(plotLeft + 2).toFixed(1)}" y="${((y + 16) - 11).toFixed(1)}" width="${(('DC-L'.length + 1 + dcLow.toFixed(2).length) * 6.8 + 4).toFixed(1)}" height="14" rx="2" fill="${t.bg}" fill-opacity="0.85"/>`);
      parts.push(`<text x="${(plotLeft + 4).toFixed(1)}" y="${(y + 16).toFixed(1)}" fill="${t.donchianLow}" font-size="11" font-weight="700" font-family="system-ui" text-anchor="start">DC-L ${dcLow.toFixed(2)}</text>`);
    }
  }

  // Composite pullback: initial stop (close - 2 x ATR) and the 20-day-low exit
  if (chartRow && chartRow.scan === 'Composite pullback') {
    const lv = [
      [chartRow.stop_2atr ? parseFloat(chartRow.stop_2atr) : null, 'STOP', t.resistance, -5],
      [chartRow.low20 ? parseFloat(chartRow.low20) : null, '20D-L', t.donchianLow, 16],
    ];
    for (const [v, lab, col, dy] of lv) {
      if (!v || !isFinite(v)) continue;
      const y = yOf(v);
      parts.push(`<line x1="${plotLeft}" y1="${y}" x2="${plotRight}" y2="${y}" stroke="${col}" stroke-width="1.5" stroke-dasharray="6 3" vector-effect="non-scaling-stroke"/>`);
      parts.push(`<rect x="${(plotLeft + 2).toFixed(1)}" y="${((y + dy) - 11).toFixed(1)}" width="${((lab.length + 1 + v.toFixed(2).length) * 6.8 + 4).toFixed(1)}" height="14" rx="2" fill="${t.bg}" fill-opacity="0.85"/>`);
      parts.push(`<text x="${(plotLeft + 4).toFixed(1)}" y="${(y + dy).toFixed(1)}" fill="${col}" font-size="11" font-weight="700" font-family="system-ui" text-anchor="start">${lab} ${v.toFixed(2)}</text>`);
    }
  }

  // Candles (filled bodies like TradingView)
  const barW = Math.max(1, pxPerBar * 0.75);
  for (let i = 0; i < n; i++) {
    const d = chartData[i];
    const x = plotLeft + i * pxPerBar;
    const yo = yOf(d.o);
    const yc = yOf(d.c);
    const yh = yOf(d.h);
    const yl = yOf(d.l);
    const col = d.c >= d.o ? t.up : t.down;
    // wick
    parts.push(`<line x1="${(x + 0.5).toFixed(1)}" y1="${yh.toFixed(1)}" x2="${(x + 0.5).toFixed(1)}" y2="${yl.toFixed(1)}" stroke="${col}" stroke-width="1" vector-effect="non-scaling-stroke"/>`);
    // body (filled)
    const bodyTop = Math.min(yo, yc);
    const bodyBot = Math.max(yo, yc);
    const bodyH = Math.max(1, bodyBot - bodyTop);
    parts.push(`<rect x="${(x - barW / 2 + 0.5).toFixed(1)}" y="${(bodyTop + 0.5).toFixed(1)}" width="${(barW - 1).toFixed(1)}" height="${bodyH.toFixed(1)}" fill="${col}" stroke="none" vector-effect="non-scaling-stroke"/>`);
  }

  // ---------- Annotations (matching reference chart style) ----------

  // OHLC at top-left — show hovered candle's data when cursor is on chart,
  // otherwise show the last candle's data
  const ohlcIdx = hoverIdx >= 0 && hoverIdx < n ? hoverIdx : n - 1;
  const ohlcD = chartData[ohlcIdx];
  let ohlcParts = `${String(ohlcD.date || '').substring(0, 10)} &nbsp; O ${ohlcD.o.toFixed(2)} &nbsp; H ${ohlcD.h.toFixed(2)} &nbsp; L ${ohlcD.l.toFixed(2)} &nbsp; C ${ohlcD.c.toFixed(2)}`;
  if (ohlcIdx > 0) {
    const prevC = chartData[ohlcIdx - 1].c;
    const change = ((ohlcD.c / prevC - 1) * 100).toFixed(2);
    const sign = change >= 0 ? '+' : '';
    const pctColor = ohlcD.c >= prevC ? t.up : t.down;
    ohlcParts += ` &nbsp; <tspan fill="${pctColor}">${sign}${change}%</tspan>`;
  }
  parts.push(`<text x="${(plotLeft + 6).toFixed(1)}" y="${(plotTop + 18).toFixed(1)}" fill="${t.axisText}" font-size="13" font-weight="600" font-family="system-ui" text-anchor="start">${ohlcParts}</text>`);

  // Base zone outline box + B label
  if (baseLow !== null && baseHigh !== null && baseLow < baseHigh) {
    parts.push(`<rect x="${plotLeft}" y="${yHigh}" width="${plotRight - plotLeft}" height="${yLow - yHigh}" fill="none" stroke="${t.baseZone}" stroke-width="1" stroke-dasharray="5 4" vector-effect="non-scaling-stroke"/>`);
    parts.push(`<text x="${(plotRight - 6).toFixed(1)}" y="${(yHigh + 16).toFixed(1)}" fill="${t.baseZone}" font-size="11" font-weight="700" font-family="system-ui" text-anchor="end">B</text>`);
  }

  // Pattern tag based on scan type (drawn near the base zone)
  if (baseLow !== null && baseHigh !== null && baseLow < baseHigh) {
    let tag = '';
    if (chartRow && chartRow.scan === 'Multi-year base') tag = 'Sky-MYB';
    else if (chartRow && chartRow.scan === 'VCP') tag = 'Sky-BB';
    else if (chartRow && chartRow.scan === 'Blue sky') tag = 'Sky-B5';
    else if (chartRow && chartRow.scan === 'IPO base') tag = 'Sky-IB';
    else if (chartRow && chartRow.scan === 'Donchian breakout') tag = 'Sky-DC';
    else if (chartRow && chartRow.scan === 'Cycle-high breakout') tag = 'Sky-CH';
    if (tag) {
      const yMid = yOf((baseHigh + baseLow) / 2);
      parts.push(`<text x="${(plotLeft + 6).toFixed(1)}" y="${(yMid + 14).toFixed(1)}" fill="${t.baseZone}" font-size="10" font-weight="700" font-family="system-ui" text-anchor="start">${tag}</text>`);
    }
  }

  svg.innerHTML = parts.join('');

  // Volume bars
  const volBottom = height - margin.bottom;
  const volumes = chartData.map(d => d.v);
  const maxVol = Math.max(...volumes);
  const volParts = [];
  const vbarW = Math.max(1, pxPerBar * 0.75);
  for (let i = 0; i < chartData.length; i++) {
    const v = chartData[i].v;
    const h = (v / maxVol) * (volBottom - volTop);
    const x = plotLeft + i * pxPerBar;
    const d = chartData[i];
    const col = d.c >= d.o ? t.up : t.down;
    volParts.push(`<rect x="${(x - vbarW / 2 + 0.5).toFixed(1)}" y="${(volBottom - h + 0.5).toFixed(1)}" width="${(vbarW - 1).toFixed(1)}" height="${h.toFixed(1)}" fill="${col}" fill-opacity="0.7"/>`);
  }
  volParts.push(`<text x="${(plotRight + 6).toFixed(1)}" y="${(volTop + 12).toFixed(1)}" fill="${t.axisText}" font-size="10" font-family="system-ui" text-anchor="start">${(maxVol / 1e6).toFixed(2)}M</text>`);
  const volGroup = document.createElementNS('http://www.w3.org/2000/svg', 'g');
  volGroup.setAttribute('id', 'volume-group');
  volGroup.innerHTML = volParts.join('');
  svg.appendChild(volGroup);

  // X axis labels (dates) below volume
  const dateParts = [];
  const xStep = Math.max(1, Math.floor(n / 7));
  for (let i = 0; i < n; i += xStep) {
    const x = plotLeft + i * pxPerBar;
    const label = chartData[i].date.substring(0, 7);
    dateParts.push(`<text x="${x}" y="${(height - 6).toFixed(1)}" fill="${t.axisText}" font-size="9" font-family="system-ui" text-anchor="middle">${label}</text>`);
  }
  const lastX = plotLeft + (n - 1) * pxPerBar;
  dateParts.push(`<text x="${lastX}" y="${(height - 6).toFixed(1)}" fill="${t.axisText}" font-size="9" font-family="system-ui" text-anchor="middle">${chartData[n - 1].date.substring(0, 7)}</text>`);
  const dateGroup = document.createElementNS('http://www.w3.org/2000/svg', 'g');
  dateGroup.setAttribute('id', 'date-group');
  dateGroup.innerHTML = dateParts.join('');
  svg.appendChild(dateGroup);

  geo = { plotLeft, plotRight, plotTop, plotBottom, pxPerBar, yOf, minPrice, maxPrice };

  // Crosshair lines only (no HTML tooltip — OHLC area shows the data)
  drawCrosshair(hoverIdx);
}

function smaPath(values, color, n, plotLeft, pxPerBar, yOf, dashed = false) {
  let d = '';
  let started = false;
  let firstX = plotLeft;
  let firstY = 0;
  let lastX = plotLeft;
  let lastY = 0;
  for (let i = 0; i < values.length; i++) {
    const v = values[i];
    if (!isFinite(v)) continue;
    const x = plotLeft + i * pxPerBar;
    const y = yOf(v);
    if (!started) {
      // Flat extension from left edge to first valid value
      d += `M${plotLeft.toFixed(1)} ${y.toFixed(1)} L${x.toFixed(1)} ${y.toFixed(1)}`;
      firstX = x;
      firstY = y;
      started = true;
    } else {
      d += `L${x.toFixed(1)} ${y.toFixed(1)}`;
      lastX = x;
      lastY = y;
    }
  }
  if (!started) return '';
  // Flat extension from last valid value to right edge
  d += `L${(plotLeft + (n - 1) * pxPerBar).toFixed(1)} ${lastY.toFixed(1)}`;
  const dash = dashed ? ' stroke-dasharray="5 4"' : '';
  return `<path d="${d}" fill="none" stroke="${color}" stroke-width="1.5"${dash} vector-effect="non-scaling-stroke"/>`;
}

function drawCrosshair(index) {
  if (!geo) return;
  if (!chartData || index < 0 || index >= chartData.length) return;
  const d = chartData[index];
  const { plotLeft, plotRight, plotTop, plotBottom, pxPerBar, yOf } = geo;
  const x = plotLeft + index * pxPerBar;

  // Read theme colors
  const cs = getComputedStyle(document.body);
  const crossColor = cs.getPropertyValue('--chart-crosshair').trim() || '#898781';

  // Remove previous crosshair
  const old = document.getElementById('crosshair-group');
  if (old) old.remove();

  const cross = document.createElementNS('http://www.w3.org/2000/svg', 'g');
  cross.setAttribute('id', 'crosshair-group');
  // vertical line
  cross.innerHTML += `<line x1="${(x + 0.5).toFixed(1)}" y1="${plotTop}" x2="${(x + 0.5).toFixed(1)}" y2="${plotBottom}" stroke="${crossColor}" stroke-width="1" stroke-dasharray="4 4" vector-effect="non-scaling-stroke"/>`;
  // horizontal line at close
  const yc = yOf(d.c);
  cross.innerHTML += `<line x1="${plotLeft}" y1="${(yc + 0.5).toFixed(1)}" x2="${plotRight}" y2="${(yc + 0.5).toFixed(1)}" stroke="${crossColor}" stroke-width="1" stroke-dasharray="4 4" vector-effect="non-scaling-stroke"/>`;
  svg.appendChild(cross);

  hoveredIndex = index;

  // Hide HTML tooltip (we use the OHLC area instead)

}

// ============ Filter handlers ============
function setFilter(kind, value) {
  if (kind === 'status') {
    filterStatus = value;
    localStorage.setItem('stockpatterns-filter-status', value);
  } else if (kind === 'scan') {
    filterScan = value;
    localStorage.setItem('stockpatterns-filter-scan', value);
  } else if (kind === 'market') {
    filterMarket = value;
    localStorage.setItem('stockpatterns-filter-market', value);
    // New market: clear the saved selection so the first stock of the new
    // market gets auto-selected and its chart rendered. Otherwise selectedTicker
    // still holds a ticker from the previous market, loadData skips auto-select,
    // and renderChart finds no matching row → no chart shown.
    selectedTicker = null;
    selectedScan = null;
    localStorage.removeItem('stockpatterns-selected-ticker');
    localStorage.removeItem('stockpatterns-selected-scan');
    // Reload data for the newly selected market
    loadData(value);
    return;
  }

  // Always show the chart of the first stock in the newly filtered list
  const rows = getFilteredRows();
  if (rows.length > 0) {
    const sorted = [...rows].sort((a, b) => {
      if (a.status === b.status) return 0;
      if (a.status === 'fresh_breakout') return -1;
      if (b.status === 'fresh_breakout') return 1;
      return 0;
    });
    const first = sorted[0];
    selectedTicker = cleanTicker(first.ticker);
    selectedScan = first.scan;
  } else {
    selectedTicker = null;
    selectedScan = null;
  }

  render();
}

function openHowScans() {
  document.getElementById('howScansModal').classList.add('open');
}

function closeHowScans() {
  document.getElementById('howScansModal').classList.remove('open');
}

// Close modal when clicking outside the content
document.getElementById('howScansModal').addEventListener('click', e => {
  if (e.target === document.getElementById('howScansModal')) {
    closeHowScans();
  }
});

// Close modal with Escape key
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') {
    closeHowScans();
  }
});

async function downloadNseIndexes() {
  const btn = document.getElementById('btn-download-nse');
  const status = document.getElementById('nse-download-status');
  if (!btn || !status) return;

  btn.disabled = true;
  btn.textContent = '⏳ Downloading…';
  status.textContent = 'Downloading NSE index symbols…';
  status.style.color = '#2a78d6';

  try {
    const res = await fetch('/download-nse-indexes', { method: 'POST' });
    const result = await res.json();
    if (result.ok) {
      status.textContent = `NSE: ${result.downloaded}/${result.total} indexes downloaded.`;
      status.style.color = '#1baf7a';
      await loadSymbolLists();
    } else {
      status.textContent = 'NSE download failed. See console.';
      status.style.color = '#e34948';
      console.error('NSE download output:', result);
    }
  } catch (e) {
    status.textContent = 'NSE download error: ' + e.message;
    status.style.color = '#e34948';
    console.error(e);
  } finally {
    btn.disabled = false;
    btn.textContent = '⬇ Download NSE Index Symbols';
    setTimeout(() => { status.textContent = ''; }, 4000);
  }
}

async function downloadNseSectorIndexes() {
  const btn = document.getElementById('btn-download-sector');
  const status = document.getElementById('sector-download-status');
  if (!btn || !status) return;

  let keepStatus = false;
  btn.disabled = true;
  btn.textContent = '⏳ Downloading…';
  status.textContent = 'Refreshing sector list from NSE and downloading…';
  status.style.color = '#2a78d6';

  try {
    const res = await fetch('/download-sector-symbols', { method: 'POST' });
    const result = await res.json();
    const d = result.details || {};
    const r = d.refresh || {};
    const notes = [];
    if (r.ok) {
      if (r.updated) notes.push(`${r.updated} link(s) updated from NSE`);
      if (r.added && r.added.length) notes.push(`added ${r.added.join(', ')}`);
      if (r.missing && r.missing.length) notes.push(`no CSV yet: ${r.missing.join(', ')}`);
    } else if (r.error) {
      notes.push(`sectors.csv not refreshed (${r.error}), used existing list`);
    }
    if (d.failed && d.failed.length) notes.push(`failed: ${d.failed.join(', ')}`);
    if (notes.length) keepStatus = true;
    if (result.ok) {
      status.textContent = `NSE sectors: ${result.sector_count} sectors → data/sectors/combined.csv`
        + (notes.length ? ` · ${notes.join(' · ')}` : '');
      status.style.color = (d.failed && d.failed.length) ? '#d68a00' : '#1baf7a';
    } else {
      status.textContent = 'Sector download failed' + (notes.length ? `: ${notes.join(' · ')}` : '. See console.');
      status.style.color = '#e34948';
      console.error('Sector download output:', result);
    }
  } catch (e) {
    status.textContent = 'Sector download error: ' + e.message;
    status.style.color = '#e34948';
    console.error(e);
  } finally {
    btn.disabled = false;
    btn.textContent = '⬇ Download NSE Sector Symbols';
    setTimeout(() => { status.textContent = ''; }, keepStatus ? 20000 : 4000);
  }
}

async function downloadUsSectorIndexes() {
  const btn = document.getElementById('btn-download-us-sector');
  const status = document.getElementById('us-sector-download-status');
  if (!btn || !status) return;

  btn.disabled = true;
  btn.textContent = '⏳ Downloading…';
  status.textContent = 'Downloading US sector symbols…';
  status.style.color = '#2a78d6';

  try {
    const res = await fetch('/download-us-sector-symbols', { method: 'POST' });
    const result = await res.json();
    if (result.ok) {
      status.textContent = `US industries: ${result.industry_count} industries → data/sectors/us_industries.csv`;
      status.style.color = '#1baf7a';
    } else {
      status.textContent = 'US sector download failed. See console.';
      status.style.color = '#e34948';
      console.error('US sector download output:', result);
    }
  } catch (e) {
    status.textContent = 'US sector download error: ' + e.message;
    status.style.color = '#e34948';
    console.error(e);
  } finally {
    btn.disabled = false;
    btn.textContent = '⬇ Download US Sector Symbols';
    setTimeout(() => { status.textContent = ''; }, 4000);
  }
}

async function downloadUsIndexes() {
  const btn = document.getElementById('btn-download-us');
  const status = document.getElementById('us-download-status');
  if (!btn || !status) return;

  btn.disabled = true;
  btn.textContent = '⏳ Downloading…';
  status.textContent = 'Downloading US index symbols…';
  status.style.color = '#2a78d6';

  try {
    const res = await fetch('/download-us-indexes', { method: 'POST' });
    const result = await res.json();
    if (result.ok) {
      const details = Object.entries(result.results || {})
        .map(([name, r]) => `${name}: ${r.ok ? r.count : ('ERR: ' + (r.error || '?'))}`)
        .join(' • ');
      status.textContent = `US: ${result.downloaded}/${result.total} indexes downloaded — ${details}.`;
      status.style.color = '#1baf7a';
      await loadSymbolLists();
    } else {
      status.textContent = 'US download failed. See console.';
      status.style.color = '#e34948';
      console.error('US download output:', result);
    }
  } catch (e) {
    status.textContent = 'US download error: ' + e.message;
    status.style.color = '#e34948';
    console.error(e);
  } finally {
    btn.disabled = false;
    btn.textContent = '⬇ Download US Index Symbols';
    setTimeout(() => { status.textContent = ''; }, 4000);
  }
}

// ============ Fundamentals downloads (async, polled via /group-status) ============

async function downloadIndianFundamentals() {
  setFooterStatus('Starting Indian fundamentals download…', '#2a78d6');

  try {
    const res = await fetch('/download-indian-fundamentals', { method: 'POST' });
    const result = await res.json();
    if (!result.ok || !result.job_id) {
      setFooterStatus('Indian fundamentals download failed: ' + (result.error || 'unknown'), '#e34948');
      return;
    }
    pollFundamentalsJob(result.job_id, 'Indian Fundamentals (screener.in)', '#2a78d6');
  } catch (e) {
    setFooterStatus('Indian fundamentals download error: ' + e.message, '#e34948');
    console.error(e);
  }
}

async function downloadUsFundamentals() {
  setFooterStatus('Starting US fundamentals download…', '#2a78d6');

  try {
    const res = await fetch('/download-us-fundamentals', { method: 'POST' });
    const result = await res.json();
    if (!result.ok || !result.job_id) {
      setFooterStatus('US fundamentals download failed: ' + (result.error || 'unknown'), '#e34948');
      return;
    }
    pollFundamentalsJob(result.job_id, 'US Fundamentals (yfinance)', '#2a78d6');
  } catch (e) {
    setFooterStatus('US fundamentals download error: ' + e.message, '#e34948');
    console.error(e);
  }
}


// One timer per job: with Indian + US selected, a shared timer variable left
// the first job's interval running and onDone firing every 3 s.
function pollFundamentalsJob(jobId, label, color, onDone) {
  let lastPercent = -1;
  let lastStep = '';
  let timer = null;
  let misses = 0;

  const poll = async () => {
    try {
      const res = await fetch(`/group-status/${jobId}`);
      const data = await res.json();
      if (!data.ok) {
        // serve.py restarted (jobs live in memory): stop instead of polling forever
        if (++misses >= 3) {
          clearInterval(timer);
          setFooterStatus(label + ': job not found (server restarted?)', '#e34948');
          if (onDone) onDone({ status: 'failed', error: 'job not found (server restarted?)' });
        }
        return;
      }
      misses = 0;

      const job = data;
      const pct = job.percent || 0;
      const step = job.step || '';

      if (pct !== lastPercent || step !== lastStep) {
        lastPercent = pct;
        lastStep = step;
        setFooterStatus(`${label}: ${step} (${pct}%)`, color);
      }

      if (job.finished || job.status === 'done' || job.status === 'failed') {
        clearInterval(timer);
        if (job.status === 'done') {
          const r = job.result || {};
          if (job.operation === 'fundamentals_analysis') {
            setFooterStatus(`${label}: ${step}`, '#1baf7a');
          } else {
            const a = job.analysis;
            const extra = a ? (a.ok ? `; analysis built for ${a.built || 0} stocks` : `; analysis failed: ${a.error || 'unknown'}`) : '';
            setFooterStatus(
              `${label} complete: ${r.scraped || 0} scraped, ${r.skipped || 0} skipped, ${r.failed || 0} failed${extra}`,
              '#1baf7a'
            );
          }
        } else {
          setFooterStatus(`${label} failed: ${job.error || 'unknown error'}`, '#e34948');
        }
        // Clear the finished message after a while, unless something else
        // has written to the status bar since.
        const el = document.getElementById('footer-status');
        const shown = el ? el.textContent : '';
        setTimeout(() => {
          const now = document.getElementById('footer-status');
          if (now && now.textContent === shown) clearFooterStatus();
        }, job.status === 'done' ? 8000 : 20000);
        if (onDone) onDone(job);
        return;
      }
    } catch (e) {
      console.error('Fundamentals poll error:', e);
    }
  };

  timer = setInterval(poll, 3000); // every 3s
  poll(); // immediate first poll
}

async function downloadCandles() {
  const btn = document.getElementById('btn-download');
  const status = document.getElementById('scan-status');

  // Only meaningful on the scanners page (scan-status only exists there).
  if (!status) return;

  btn.disabled = true;
  btn.classList.add('running');
  btn.textContent = '⏳ Downloading…';
  status.textContent = 'Updating candles (NSE bhavcopy / S&P 500 history; yfinance only for US ETFs and indices)…';
  status.style.color = '#2a78d6';

  const markets = filterMarket === 'all' ? null : [filterMarket];

  try {
    const result = await postDownloadCandles(markets);

    if (result.ok) {
      status.textContent = candleDownloadSummary(result);
      status.style.color = '#1baf7a';
      setTimeout(() => { status.textContent = ''; }, 10000);
    } else {
      status.textContent = 'Download failed: ' + (result.error || 'see console');
      status.style.color = '#e34948';
      console.error('Download output:', result.output);
    }
  } catch (e) {
    status.textContent = 'Download error: ' + e.message;
    status.style.color = '#e34948';
    console.error(e);
  } finally {
    btn.disabled = false;
    btn.classList.remove('running');
    btn.textContent = '⇇ Download Candles';
  }
}

// ============ Scan Criteria Tuning ============

async function fetchScanCriteria(market) {
  try {
    const res = await fetch(`/scan-criteria?market=${encodeURIComponent(market)}`);
    const result = await res.json();
    if (result.ok && result.criteria) {
      scanCriteria[market] = result.criteria;
      criteriaSaved[market] = true;
    } else {
      scanCriteria[market] = {};
      criteriaSaved[market] = false;
    }
  } catch (e) {
    console.error('Failed to fetch scan criteria:', e);
    scanCriteria[market] = {};
    criteriaSaved[market] = false;
  }
}

function getCriteriaValue(market, scan, param) {
  const saved = scanCriteria[market]?.[scan]?.[param];
  if (saved !== undefined) return saved;
  const def = SCAN_CRITERIA_DEFAULTS[scan]?.[param];
  return def ? def.default : undefined;
}

function setCriteriaValue(market, scan, param, value) {
  if (!scanCriteria[market]) scanCriteria[market] = {};
  if (!scanCriteria[market][scan]) scanCriteria[market][scan] = {};
  scanCriteria[market][scan][param] = value;
  criteriaSaved[market] = false; // mark as unsaved
}

function resetDial(market, scan, param) {
  const def = SCAN_CRITERIA_DEFAULTS[scan]?.[param];
  if (def) {
    setCriteriaValue(market, scan, param, def.default);
    renderCriteria(market);
  }
}

function resetAllCriteria() {
  for (const market of Object.keys(SCAN_CRITERIA_DEFAULTS && {})) { /* no-op, keep types happy */ }
  for (const scan of Object.keys(SCAN_CRITERIA_DEFAULTS)) {
    for (const param of Object.keys(SCAN_CRITERIA_DEFAULTS[scan])) {
      setCriteriaValue(activeCriteriaMarket, scan, param, SCAN_CRITERIA_DEFAULTS[scan][param].default);
    }
  }
  criteriaSaved[activeCriteriaMarket] = false;
  renderCriteria(activeCriteriaMarket);
}

function hasUnsavedChanges(market) {
  const saved = scanCriteria[market] || {};
  for (const scan of Object.keys(SCAN_CRITERIA_DEFAULTS)) {
    const defaults = SCAN_CRITERIA_DEFAULTS[scan];
    for (const param of Object.keys(defaults)) {
      const cur = saved[scan]?.[param];
      const def = defaults[param].default;
      if (cur !== undefined && cur !== def) return true;
    }
  }
  return false;
}

async function saveCriteria() {
  const market = activeCriteriaMarket;
  if (!hasUnsavedChanges(market) && criteriaSaved[market]) {
    // Nothing to save
    return;
  }
  if (criteriaSaved[market]) {
    const ok = confirm('You already have saved scan criteria for ' + market + '. Overwrite?');
    if (!ok) return;
  }
  try {
    const res = await fetch('/scan-criteria', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ market, criteria: scanCriteria[market] || {} }),
    });
    const result = await res.json();
    if (result.ok) {
      criteriaSaved[market] = true;
      renderCriteria(market);
    } else {
      alert('Save failed: ' + (result.error || 'unknown error'));
    }
  } catch (e) {
    alert('Save error: ' + e.message);
  }
}

async function rerunScans() {
  const market = activeCriteriaMarket;
  const rerunBtn = document.querySelector('#criteria-sidebar button[onclick="rerunScans()"]');
  const status = document.getElementById('scan-status');
  if (!status) return;

  setFooterStatus('Running scan with tuned criteria…', '#2a78d6');

  // Visual feedback on the Rerun button itself
  if (rerunBtn) {
    rerunBtn.disabled = true;
    rerunBtn.textContent = '⏳ Scanning...';
  }
  status.textContent = 'Running scan with tuned criteria…';
  status.style.color = '#2a78d6';

  const markets = filterMarket === 'all' ? null : [market];
  const criteriaPayload = {};
  if (markets) criteriaPayload[markets[0]] = scanCriteria[markets[0]] || {};

  try {
    const res = await fetch('/run-scan', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ markets, criteria: criteriaPayload }),
    });
    const result = await res.json();

    if (result.ok) {
      status.textContent = 'Scan complete — updating results…';
      status.style.color = '#1baf7a';
      if (result.markets) {
        for (const market of Object.keys(result.markets)) {
          replaceMarketRows(market, result.markets[market]);
        }
        render();
      } else {
        await loadData(markets ? markets[0] : null);
      }
      status.textContent = 'Scan complete. Data refreshed.';
      setFooterStatus('Scan complete. Data refreshed.', '#1baf7a');
      setTimeout(() => { status.textContent = ''; clearFooterStatus(); }, 3000);
    } else {
      status.textContent = 'Scan failed. See console for details.';
      status.style.color = '#e34948';
      setFooterStatus('Scan failed.', '#e34948');
      console.error('Scan output:', result.output);
    }
  } catch (e) {
    status.textContent = 'Scan error: ' + e.message;
    status.style.color = '#e34948';
    setFooterStatus('Scan error.', '#e34948');
    console.error(e);
  } finally {
    if (rerunBtn) {
      rerunBtn.disabled = false;
      rerunBtn.textContent = 'Rerun Scans';
    }
  }
}

function toggleCriteriaSidebar() {
  const el = document.getElementById('criteria-sidebar');
  if (!el) return;
  if (criteriaSidebarOpen) {
    closeCriteriaSidebar();
  } else {
    criteriaSidebarOpen = true;
    el.style.display = 'flex';
    loadCriteriaForMarket(activeCriteriaMarket);
  }
}

function closeCriteriaSidebar() {
  const el = document.getElementById('criteria-sidebar');
  if (!el) return;
  criteriaSidebarOpen = false;
  el.style.display = 'none';
}

async function loadCriteriaForMarket(market) {
  activeCriteriaMarket = market;
  const sel = document.getElementById('criteria-market');
  if (sel) sel.value = market;
  await fetchScanCriteria(market);
  renderCriteria(market);
}

function renderCriteria(market) {
  const body = document.getElementById('criteria-body');
  if (!body) return;

  const savedBadge = criteriaSaved[market]
    ? '<span class="criteria-saved-badge">● saved</span>'
    : '<span class="criteria-saved-badge" style="color:var(--muted-dark);">○ unsaved</span>';

  let html = '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">' +
    '<span style="font-size:0.72rem;font-weight:700;color:var(--muted-dark);text-transform:uppercase;letter-spacing:0.4px;">Market: ' + market + '</span>' +
    savedBadge +
    '</div>';

  for (const scan of Object.keys(SCAN_CRITERIA_DEFAULTS)) {
    const defaults = SCAN_CRITERIA_DEFAULTS[scan];
    html += '<div class="criteria-section">';
    html += '<div class="criteria-section-title">' + scan + '</div>';
    for (const param of Object.keys(defaults)) {
      const def = defaults[param];
      const val = getCriteriaValue(market, scan, param);
      const isDefault = val === def.default;
      html += '<div class="criteria-dial">';
      html += '<div class="criteria-dial-label">' + param + '</div>';
      html += '<input type="number" step="' + (def.type === 'int' ? '1' : '0.1') + '" value="' + val + '" onchange="setCriteriaValue(\'' + market + '\',\'' + scan + '\',\'' + param + '\',this.value);">';
      if (!isDefault) {
        html += '<button class="criteria-dial-reset" onclick="resetDial(\'' + market + '\',\'' + scan + '\',\'' + param + '\')">↺</button>';
      }
      html += '<span class="criteria-dial-default">default: ' + def.default + '</span>';
      html += '</div>';
      html += '<div class="criteria-hint">' + def.hint + '</div>';
    }
    html += '</div>';
  }
  body.innerHTML = html;
}

// Modify runScan to also persist criteria before running (best effort)
async function runScan() {
  const market = filterMarket === 'all' ? defaultMarket("India") : filterMarket;
  // Persist tuned criteria before scanning (best effort). Only save if criteria
  // have been loaded/touched for this market, so we don't wipe existing saved
  // criteria with an empty object when the sidebar was never opened.
  const crit = scanCriteria[market];
  if (crit && Object.keys(crit).length > 0) {
    try {
      const res = await fetch('/scan-criteria', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ market, criteria: crit }),
      });
      await res.json();
    } catch (e) { /* ignore */ }
  }

  const btn = document.getElementById('btn-run-scan');
  const status = document.getElementById('scan-status');
  const loadMsg = document.getElementById('load-msg');

  // Only meaningful on the scanners page (scan-status/load-msg only exist there).
  if (!status || !loadMsg) return;

  setFooterStatus('Running scan — this may take a minute…', '#2a78d6');

  if (btn) {
    btn.disabled = true;
    btn.classList.add('running');
    btn.textContent = '⏳ Scanning...';
  }
  status.textContent = 'Running scan — this may take a minute…';
  status.style.color = '#2a78d6';

  const markets = filterMarket === 'all' ? null : [filterMarket];

  try {
    const res = await fetch('/run-scan', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ markets }),
    });
    const result = await res.json();

    if (result.ok) {
      status.textContent = 'Scan complete — updating results…';
      status.style.color = '#1baf7a';
      const scanMarkets = filterMarket === 'all' ? null : [filterMarket];
      if (result.markets) {
        for (const market of Object.keys(result.markets)) {
          replaceMarketRows(market, result.markets[market]);
        }
        render();
      } else {
        await loadData(scanMarkets ? scanMarkets[0] : null);
      }
      status.textContent = 'Scan complete. Data refreshed.';
      setFooterStatus('Scan complete. Data refreshed.', '#1baf7a');
      setTimeout(() => { status.textContent = ''; clearFooterStatus(); }, 3000);
    } else {
      status.textContent = 'Scan failed. See console for details.';
      status.style.color = '#e34948';
      setFooterStatus('Scan failed.', '#e34948');
      console.error('Scan output:', result.output);
    }
  } catch (e) {
    status.textContent = 'Scan error: ' + e.message;
    status.style.color = '#e34948';
    setFooterStatus('Scan error.', '#e34948');
    console.error(e);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.classList.remove('running');
      btn.textContent = '▶ Run Scan';
    }
  }
}

async function downloadCandlesMarket(markets) {
  const marketList = markets.split(',').map(m => m.trim());
  const statusEl = document.getElementById('market-status') || document.getElementById('scan-status');
  if (statusEl) {
    statusEl.textContent = 'Downloading candles for ' + markets + '…';
    statusEl.style.color = '#2a78d6';
  }
  setFooterStatus('Downloading candles for ' + markets + '…', '#2a78d6');
  console.log('[download] markets:', marketList);

  try {
    const result = await postDownloadCandles(marketList);
    const summary = result.ok ? candleDownloadSummary(result) : '';

    if (statusEl) {
      if (result.ok) {
        statusEl.textContent = summary;
        statusEl.style.color = '#1baf7a';
      } else {
        statusEl.textContent = 'Candle download failed for ' + markets + '.';
        statusEl.style.color = '#e34948';
        console.error('Download output:', result.output);
      }
      setTimeout(() => { if (statusEl) statusEl.textContent = ''; }, 5000);
    }
    if (result.ok) {
      setFooterStatus(summary, '#1baf7a');
    } else {
      setFooterStatus('Candle download failed: ' + (result.error || 'see console'), '#e34948');
    }
    setTimeout(() => { clearFooterStatus(); }, 5000);
  } catch (e) {
    if (statusEl) {
      statusEl.textContent = 'Download error: ' + e.message;
      statusEl.style.color = '#e34948';
    }
    setFooterStatus('Download error.', '#e34948');
    console.error(e);
    setTimeout(() => { clearFooterStatus(); }, 5000);
  }
}

// ============ Download Candle Data Modal (from Universe Config) ============

function openDownloadCandleModal() {
  const listEl = document.getElementById('download-candle-list');
  const emptyEl = document.getElementById('download-candle-empty');
  const statusEl = document.getElementById('download-candle-status');
  if (listEl) listEl.innerHTML = '';
  if (emptyEl) emptyEl.style.display = 'none';
  if (statusEl) statusEl.textContent = '';

  if (!marketsLists || marketsLists.length === 0) {
    if (emptyEl) emptyEl.style.display = 'block';
  } else {
    // Candles come from a source, not a tab: every India market is built from
    // NSE bhavcopy (all stocks and ETFs), so India is one row. US S&P 500 comes
    // from sp500-data; any other US list is downloaded from Yahoo per list.
    const rows = [];
    const india = marketsLists.filter(m => String(m.country || '').toLowerCase() === 'india');
    if (india.length) {
      rows.push({ id: 'india', names: india.map(m => m.name), title: 'India: all NSE stocks and ETFs',
                  sub: 'NSE bhavcopy + India benchmarks · used by ' + india.map(m => m.name).join(', ') });
    }
    for (const m of marketsLists) {
      if (india.includes(m)) continue;
      const pit = String(m.universe || '').toLowerCase() === 'sp500.csv';
      rows.push({ id: m.name, names: [m.name], title: m.name,
                  sub: (m.country || '') + ' · ' + (pit ? 'S&P 500 history (sp500-data)' : 'Yahoo · ' + (m.universe || '')) });
    }
    for (const r of rows) {
      const row = document.createElement('div');
      row.style.display = 'flex';
      row.style.alignItems = 'center';
      row.style.gap = '12px';
      row.style.padding = '10px 12px';
      row.style.borderBottom = '1px solid var(--border-light)';
      const id = 'dcb-' + escapeJsString(r.id);
      row.innerHTML =
        '<input type="checkbox" id="' + id + '" value="' + escapeHtml(JSON.stringify(r.names)) + '" style="width:18px;height:18px;cursor:pointer;">' +
        '<label for="' + id + '" style="cursor:pointer;user-select:none;display:flex;flex-direction:column;flex:1;">' +
        '<span style="font-weight:500;color:var(--text);font-size:0.9rem;">' + escapeHtml(r.title) + '</span>' +
        '<span style="font-size:0.75rem;color:var(--muted-dark);letter-spacing:0.2px;">' + escapeHtml(r.sub) + '</span>' +
        '</label>';
      listEl.appendChild(row);
    }
  }

  const modal = document.getElementById('downloadCandleModal');
  if (modal) { modal.style.display = 'flex'; modal.classList.add('open'); }
}

function closeDownloadCandleModal() {
  const modal = document.getElementById('downloadCandleModal');
  if (modal) { modal.style.display = 'none'; modal.classList.remove('open'); }
  const statusEl = document.getElementById('download-candle-status');
  if (statusEl) statusEl.textContent = '';
}

async function downloadSelectedCandles() {
  const listEl = document.getElementById('download-candle-list');
  const statusEl = document.getElementById('download-candle-status');
  const downloadBtn = document.querySelector('#downloadCandleModal .scan-btn');
  if (!listEl) return;

  const checked = [];
  for (const cb of listEl.querySelectorAll('input[type="checkbox"]:checked')) {
    try { checked.push(...JSON.parse(cb.value)); } catch (_) { checked.push(cb.value); }
  }

  if (checked.length === 0) {
    if (statusEl) { statusEl.textContent = 'Please select at least one market.'; statusEl.style.color = '#e34948'; }
    return;
  }

  // Disable download button while download is in progress
  if (downloadBtn) {
    downloadBtn.disabled = true;
    downloadBtn.textContent = 'Downloading…';
  }

  if (statusEl) { statusEl.textContent = 'Downloading candle data for ' + checked.length + ' market(s)…'; statusEl.style.color = '#2a78d6'; }

  try {
    const result = await postDownloadCandles(checked);
    if (result.ok) {
      const summary = candleDownloadSummary(result);
      if (statusEl) { statusEl.textContent = summary; statusEl.style.color = '#1baf7a'; }
      setFooterStatus(summary, '#1baf7a');
      setTimeout(() => { closeDownloadCandleModal(); }, 1500);
      setTimeout(clearFooterStatus, 15000);
    } else {
      if (statusEl) { statusEl.textContent = 'Download failed: ' + (result.error || 'unknown'); statusEl.style.color = '#e34948'; }
    }
  } catch (e) {
    if (statusEl) { statusEl.textContent = 'Download error: ' + e.message; statusEl.style.color = '#e34948'; }
    console.error(e);
  } finally {
    // Re-enable download button
    if (downloadBtn) {
      downloadBtn.disabled = false;
      downloadBtn.textContent = 'Download';
    }
  }
}

// ============ Download Fundemental Data Modal (from Universe Config) ============

function openDownloadFundamentalsModal() {
  const listEl = document.getElementById('download-fundamentals-list');
  const emptyEl = document.getElementById('download-fundamentals-empty');
  const statusEl = document.getElementById('download-fundamentals-status');
  if (listEl) listEl.innerHTML = '';
  if (emptyEl) emptyEl.style.display = 'none';
  if (statusEl) statusEl.textContent = '';

  if (!marketsLists || marketsLists.length === 0) {
    if (emptyEl) emptyEl.style.display = 'block';
  } else {
    for (const m of marketsLists) {
      const isEtf = (m.name || '').toUpperCase().includes('ETF');
      const row = document.createElement('div');
      row.style.display = 'flex';
      row.style.alignItems = 'center';
      row.style.gap = '12px';
      row.style.padding = '10px 12px';
      row.style.borderBottom = '1px solid var(--border-light)';
      row.innerHTML =
        '<input type="checkbox" id="dfb-' + escapeJsString(m.name) + '" value="' + escapeJsString(m.name) + '" style="width:18px;height:18px;cursor:pointer;' + (isEtf ? 'opacity:0.6;cursor:not-allowed;' : '') + '"' + (isEtf ? ' disabled' : '') + '>' +
        '<label for="dfb-' + escapeJsString(m.name) + '" style="cursor:pointer;user-select:none;display:flex;flex-direction:column;flex:1;' + (isEtf ? 'color:var(--muted-dark);' : '') + '">' +
        '<span style="font-weight:500;color:var(--text);font-size:0.9rem;">' + escapeHtml(m.name || '') + '</span>' +
        '<span style="font-size:0.75rem;color:var(--muted-dark);text-transform:uppercase;letter-spacing:0.4px;">' + escapeHtml(m.country || '') + '  ·  ' + escapeHtml(m.universe || '') + (isEtf ? '  ·  (ETF — skipped)' : '') + '</span>' +
        '</label>';
      listEl.appendChild(row);
    }
  }

  const modal = document.getElementById('downloadFundamentalsModal');
  if (modal) { modal.style.display = 'flex'; modal.classList.add('open'); }
}

function closeDownloadFundamentalsModal() {
  const modal = document.getElementById('downloadFundamentalsModal');
  if (modal) { modal.style.display = 'none'; modal.classList.remove('open'); }
  const statusEl = document.getElementById('download-fundamentals-status');
  if (statusEl) statusEl.textContent = '';
}

async function downloadSelectedFundamentals() {
  const listEl = document.getElementById('download-fundamentals-list');
  const statusEl = document.getElementById('download-fundamentals-status');
  const downloadBtn = document.querySelector('#downloadFundamentalsModal .scan-btn');
  if (!listEl) return;

  const checked = [];
  for (const cb of listEl.querySelectorAll('input[type="checkbox"]:checked')) {
    checked.push(cb.value);
  }

  if (checked.length === 0) {
    if (statusEl) { statusEl.textContent = 'Please select at least one market.'; statusEl.style.color = '#e34948'; }
    return;
  }

  // Disable download button while download is in progress
  if (downloadBtn) {
    downloadBtn.disabled = true;
    downloadBtn.textContent = 'Downloading…';
  }

  try {
    // For each selected market, look up its universe CSV and country from marketsLists.
    // Load symbols from each universe CSV, group by country, then POST to the
    // appropriate fundamentals endpoint.
    const indianSymbols = [];
    const usSymbols = [];
    const ageEl = document.getElementById('download-fundamentals-age');
    const maxAgeDays = ageEl ? Number(ageEl.value) : 7;

    for (const marketName of checked) {
      const m = marketsLists.find(x => x.name === marketName);
      if (!m) continue;
      // Skip ETF markets
      if ((m.name || '').toUpperCase().includes('ETF')) continue;

      const universeFile = m.universe || '';
      if (!universeFile) continue;

      // Fetch symbols for this market's universe CSV.
      let symbols = [];
      try {
        const res = await fetch('/symbols/universe?file=' + encodeURIComponent(universeFile));
        const data = await res.json();
        if (data.ok && Array.isArray(data.symbols)) {
          symbols = data.symbols;
        }
      } catch (e) {
        console.warn('Could not load symbols for ' + universeFile + ':', e.message);
      }

      const country = (m.country || '').toLowerCase();
      if (country.startsWith('indian') || country.startsWith('india') || country.startsWith('nse')) {
        indianSymbols.push(...symbols);
      } else if (country.startsWith('us')) {
        usSymbols.push(...symbols);
      } else {
        // Default: treat unknown countries as US (yfinance)
        usSymbols.push(...symbols);
      }
    }

    // Deduplicate symbols within each country group.
    const dedupe = (arr) => [...new Set(arr.map(s => s.toUpperCase().trim()).filter(Boolean))];
    const indianUnique = dedupe(indianSymbols);
    const usUnique = dedupe(usSymbols);

    let jobsStarted = 0;
    let jobsDone = 0;
    const totalJobs = (indianUnique.length ? 1 : 0) + (usUnique.length ? 1 : 0);

    if (totalJobs === 0) {
      if (statusEl) { statusEl.textContent = 'No symbols found for selected markets.'; statusEl.style.color = '#e34948'; }
      return;
    }

    // Collect each job's outcome; never hide a failure behind a generic
    // "complete" message, and keep the modal open when anything failed.
    const outcomes = [];
    const onJobDone = (job, label) => {
      jobsDone++;
      job = job || {};
      const r = job.result || {};
      if (job.status === 'done') {
        outcomes.push(`${label}: ${r.scraped || 0} scraped, ${r.skipped || 0} skipped, ${r.failed || 0} failed of ${r.total || 0}`);
      } else {
        outcomes.push(`${label} FAILED: ${job.error || 'unknown error'}`);
      }
      const anyFail = outcomes.some(o => o.includes('FAILED'));
      if (statusEl) {
        statusEl.textContent = outcomes.join(' | ');
        statusEl.style.color = anyFail ? '#e34948' : '#1baf7a';
      }
      if (jobsDone >= totalJobs) {
        setFooterStatus(outcomes.join(' | '), anyFail ? '#e34948' : '#1baf7a');
      }
    };

    if (indianUnique.length > 0) {
      const res = await fetch('/download-indian-fundamentals', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ symbols: indianUnique, max_age_days: maxAgeDays }),
      });
      const result = await res.json();
      if (result.ok && result.job_id) {
        jobsStarted++;
        pollFundamentalsJob(result.job_id, 'Indian Fundamentals', '#2a78d6', (job) => onJobDone(job, 'Indian Fundamentals'));
      } else {
        onJobDone({ status: 'failed', error: result.error || ('HTTP ' + res.status) }, 'Indian Fundamentals');
      }
    }

    if (usUnique.length > 0) {
      const res = await fetch('/download-us-fundamentals', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ symbols: usUnique, max_age_days: maxAgeDays }),
      });
      const result = await res.json();
      if (result.ok && result.job_id) {
        jobsStarted++;
        pollFundamentalsJob(result.job_id, 'US Fundamentals', '#2a78d6', (job) => onJobDone(job, 'US Fundamentals'));
      } else {
        onJobDone({ status: 'failed', error: result.error || ('HTTP ' + res.status) }, 'US Fundamentals');
      }
    }

    // Jobs run in the background; progress shows in the status bar.
    if (jobsStarted > 0 && jobsDone === 0) closeDownloadFundamentalsModal();
  } catch (e) {
    if (statusEl) { statusEl.textContent = 'Download error: ' + e.message; statusEl.style.color = '#e34948'; }
    console.error(e);
  } finally {
    // Re-enable download button
    if (downloadBtn) {
      downloadBtn.disabled = false;
      downloadBtn.textContent = 'Download';
    }
  }
}

async function runScanMarket(market) {
  setFooterStatus('Running scan for ' + market + '…', '#2a78d6');
  console.log('[scan] market:', market);

  try {
    const res = await fetch('/run-scan', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ markets: [market] }),
    });
    const result = await res.json();

    if (result.ok) {
      setFooterStatus('Scan complete for ' + market + '.', '#1baf7a');
      if (result.markets && result.markets[market]) {
        replaceMarketRows(market, result.markets[market]);
        render();
      }
    } else {
      setFooterStatus('Scan failed for ' + market + '.', '#e34948');
    }
    setTimeout(() => { clearFooterStatus(); }, 5000);
  } catch (e) {
    setFooterStatus('Scan error.', '#e34948');
    console.error(e);
    setTimeout(() => { clearFooterStatus(); }, 5000);
  }
}

/* ============ Footer Status Bar ============ */

function setFooterStatus(msg, color) {
  const el = document.getElementById('footer-status');
  if (!el) return;
  if (!el) return;
  el.textContent = msg;
  el.className = 'footer-status-running';
  if (color) el.style.color = color;
}

function clearFooterStatus() {
  const el = document.getElementById('footer-status');
  if (!el) return;
  el.textContent = '';
  el.className = '';
  el.style.color = '';
}

async function fetchDataFreshness() {
  try {
    const res = await fetch('/data-freshness');
    dataFreshness = await res.json();
    refreshFreshnessBadges();
    renderMarketStatus();
  } catch (e) {
    console.warn('Could not fetch data freshness:', e.message);
    dataFreshness = null;
    renderMarketStatus();
  }
}

function refreshFreshnessBadges() {
  const activePage = document.querySelector('.page.active');
  if (!activePage) return;
  const pageId = activePage.id.replace('page-', '');
  let footerMarket = defaultMarket("India");
  if (pageId === 'market') {
    footerMarket = localStorage.getItem('stockpatterns-market') || defaultMarket("India");
  } else if (pageId === 'scanners') {
    footerMarket = filterMarket && filterMarket !== 'all' ? filterMarket : defaultMarket("India");
  }
  // Permanent footer badge (bottom right, all pages)
  renderFreshnessBadge(footerMarket, 'footer-freshness-badge');
  renderMarketStatus();
}

function renderMarketStatus() {
  const elIndian = document.getElementById('market-status-indian');
  const elUs = document.getElementById('market-status-us');
  const tickIndian = document.getElementById('market-tick-indian');
  const tickUs = document.getElementById('market-tick-us');
  if (!elIndian || !elUs) return;

  const indianOpen = isMarketOpen('Asia/Kolkata', 9, 15, 15, 30);
  const usOpen = isMarketOpen('America/New_York', 9, 30, 16, 0);

  elIndian.textContent = 'Indian Market';
  elIndian.className = 'market-value ' + (indianOpen ? 'open' : 'closed');
  elUs.textContent = 'US Market';
  elUs.className = 'market-value ' + (usOpen ? 'open' : 'closed');

  // Freshness ticks next to each market status (keyed by configured market name).
  const indianMarket = defaultMarket("India");
  const usMarket = defaultMarket("US");
  const indianInfo = dataFreshness && dataFreshness.markets && dataFreshness.markets[indianMarket];
  const usInfo = dataFreshness && dataFreshness.markets && dataFreshness.markets[usMarket];

  const indianOk = indianInfo
    && indianInfo.candle_trading_days_old != null && indianInfo.candle_trading_days_old <= 2
    && indianInfo.scan_trading_days_old != null && indianInfo.scan_trading_days_old <= 2;
  const usOk = usInfo
    && usInfo.candle_trading_days_old != null && usInfo.candle_trading_days_old <= 1
    && usInfo.scan_trading_days_old != null && usInfo.scan_trading_days_old <= 1;

  if (tickIndian) {
    tickIndian.textContent = indianOk ? '✓' : indianInfo ? '✗' : '—';
    tickIndian.className = 'market-tick ' + (indianOk ? 'ok' : indianInfo ? 'stale' : 'unknown');
  }
  if (tickUs) {
    tickUs.textContent = usOk ? '✓' : usInfo ? '✗' : '—';
    tickUs.className = 'market-tick ' + (usOk ? 'ok' : usInfo ? 'stale' : 'unknown');
  }
}

function isMarketOpen(timeZone, openH, openM, closeH, closeM) {
  try {
    const now = new Date();
    const fmt = new Intl.DateTimeFormat('en-US', {
      timeZone, weekday: 'long', hour: '2-digit', minute: '2-digit',
      hour12: false
    });
    const parts = {};
    for (const part of fmt.formatToParts(now)) {
      parts[part.type] = part.value;
    }
    const weekday = parts.weekday;
    const hour = parseInt(parts.hour, 10);
    const minute = parseInt(parts.minute, 10);

    if (weekday === 'Saturday' || weekday === 'Sunday') return false;

    const nowMin = hour * 60 + minute;
    const openMin = openH * 60 + openM;
    const closeMin = closeH * 60 + closeM;
    return nowMin >= openMin && nowMin < closeMin;
  } catch (e) {
    return false;
  }
}

function renderFreshnessBadge(market, elId) {
  const el = document.getElementById(elId);
  if (!el || !dataFreshness || !dataFreshness.ok) return;

  const info = dataFreshness.markets && dataFreshness.markets[market];
  if (!info) {
    el.className = 'freshness-badge unknown';
    el.textContent = 'Data: n/a';
    return;
  }

  const isIndian = marketCountry(market) === "India";
  const staleThreshold = isIndian ? 2 : 1;

  const candleAge = info.candle_trading_days_old;
  const scanAge = info.scan_trading_days_old;

  const candleOk = candleAge != null && candleAge <= staleThreshold;
  const scanOk = scanAge != null && scanAge <= staleThreshold;

  const badgeShort = isIndian ? 'IN' : 'US';
  const shortLabel = badgeShort + ' ' + (candleOk && scanOk ? 'ok' : 'stale');
  el.textContent = shortLabel;
  el.className = 'freshness-badge ' + (candleOk && scanOk ? 'fresh' : 'stale');

  const dayLabel = (n) => n + ' day' + (n !== 1 ? 's' : '');
  el.title = badgeShort + ' — candles: ' + (candleAge != null ? dayLabel(candleAge) + ' old (' + info.candle_date + ')' : 'n/a')
    + ' • scan: ' + (scanAge != null ? dayLabel(scanAge) + ' old (' + info.scan_date + ')' : 'n/a');
}

function exportScannerCSV() {
  const rows = getFilteredRows();
  if (rows.length === 0) {
    const statusEl = document.getElementById('scan-status');
    if (statusEl) {
      statusEl.textContent = 'No rows to export with current filters.';
      statusEl.style.color = '#e34948';
      setTimeout(() => { statusEl.textContent = ''; }, 3000);
    }
    return;
  }

  // Collect every column present across all filtered rows (stable header order).
  const allKeys = new Set();
  rows.forEach(r => Object.keys(r).forEach(k => allKeys.add(k)));
  // Put the most useful columns first.
  const preferred = ['ticker', 'scan', 'status', 'close', 'rs_vs_nifty_pct',
    'date_entered', 'date_last_seen', 'date_breakout', 'date_played_out'];
  const headers = preferred.filter(h => allKeys.has(h));
  allKeys.forEach(k => { if (!headers.includes(k)) headers.push(k); });

  function esc(v) {
    if (v == null) return '';
    const s = String(v);
    return '"' + s.replace(/"/g, '""') + '"';
  }

  const lines = [];
  lines.push(headers.map(esc).join(','));
  rows.forEach(r => {
    lines.push(headers.map(h => esc(r[h])).join(','));
  });

  const csv = lines.join('\n');
  const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
  const url = URL.createObjectURL(blob);

  const market = filterMarket === 'all' ? 'all' : filterMarket.replace(/[^a-z0-9]/gi, '_');
  const scan = filterScan === 'all' ? 'all' : filterScan.replace(/[^a-z0-9]/gi, '_');
  const status = filterStatus === 'all' ? 'all' : filterStatus;
  const today = new Date().toISOString().slice(0, 10);
  const filename = `scanner_${market}_${scan}_${status}_${today}.csv`;

  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);

  const statusEl = document.getElementById('scan-status');
  if (statusEl) {
    statusEl.textContent = 'Exported ' + rows.length + ' rows to ' + filename;
    statusEl.style.color = '#1baf7a';
    setTimeout(() => { statusEl.textContent = ''; }, 4000);
  }
}

const PAGE_ROUTES = {
  market: '/page/market',
  watchlist: '/page/watchlist',
  sectors: '/page/sectors',
  scanners: '/page/scanner',
  momentum: '/page/momentum',
  portfolio: '/page/portfolio',
  settings: '/page/settings',
  setup: '/page/setup',
  backtest: '/page/backtest',
  recommendations: '/page/recommendations',
};

async function loadPage(pageId) {
  const content = document.getElementById('page-content');
  const route = PAGE_ROUTES[pageId] || ('/' + pageId);
  try {
    const res = await fetch(route, { cache: 'no-store' });  // page fragments aren't versioned: never use a stale copy
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const html = await res.text();
    content.innerHTML = html;
  } catch (e) {
    console.error('Failed to load page ' + pageId + ':', e);
    content.innerHTML = '<div class="empty-state">Failed to load page: ' + pageId + '</div>';
  }
}

async function showPage(pageId) {
  // Stop download-status polling when leaving the market page
  if (downloadStatusTimer) {
    clearInterval(downloadStatusTimer);
    downloadStatusTimer = null;
  }

  // Load page HTML into #page-content first
  await loadPage(pageId);

  // Hide all pages
  document.querySelectorAll('.page').forEach(p => p.classList.remove('active'));
  // Show the selected page
  const pageEl = document.getElementById('page-' + pageId);
  if (pageEl) pageEl.classList.add('active');
  // Deactivate all tabs
  document.querySelectorAll('.page-tab').forEach(t => t.classList.remove('active'));
  // Activate selected tab
  const tab = document.getElementById('tab-' + pageId);
  if (tab) tab.classList.add('active');
  // Remember last active page
  if (pageId !== 'setup') localStorage.setItem('stockpatterns-page', pageId);
  applySetupVisibility();

  // Page-specific initialization (after HTML is injected)
  if (pageId === 'market') {
    try {
      downloadBannerDismissed = localStorage.getItem('stockpatterns-download-banner-dismissed') === 'true';
      await loadIndustryMap();
      await loadMarkets();
      renderMarketFilterTabs();
      const savedMarket = localStorage.getItem('stockpatterns-market');
      const savedTab = localStorage.getItem('stockpatterns-market-tab');
      const savedSectorPeriod = localStorage.getItem('stockpatterns-sector-period');
      const savedRotationPeriod = localStorage.getItem('stockpatterns-rotation-period');
      if (savedMarket) marketTabMarket = savedMarket;
      // Reconcile with the Universe config: if the saved/default market name
      // isn't a configured market, fall back to the first configured market so
      // a tab is always highlighted.
      if (marketsLists && marketsLists.length > 0 && !marketsLists.some(m => m.name === marketTabMarket)) {
        marketTabMarket = marketsLists[0].name;
      }
      // Markets opens on Indices (its first tab) on a fresh launch; within the
      // same browser session (another page and back, or a refresh) it keeps
      // the tab you were on.
      // Pages switch in place (showPage), so a return visit in the same page
      // load must keep the current tab rather than reset to Indices.
      let _sessTab = null;
      try { _sessTab = sessionStorage.getItem('stockpatterns-market-tab'); } catch (_) {}
      const _keep = _marketInitDone ? marketTab : ((_sessTab || _isReloadNav()) ? savedTab : null);
      marketTab = (_keep && document.getElementById('tab-market-' + _keep)) ? _keep : 'indices';
      _marketInitDone = true;
      if (savedSectorPeriod) sectorPeriod = savedSectorPeriod;
      if (savedRotationPeriod) rotationPeriod = savedRotationPeriod;
      const savedSearch = localStorage.getItem('stockpatterns-market-search');
      if (savedSearch) {
        marketSearchTicker = savedSearch;
        const msearchInput = document.getElementById('market-search');
        const msearchClear = document.getElementById('market-search-clear');
        if (msearchInput) msearchInput.value = marketSearchTicker;
        if (msearchClear) msearchClear.style.visibility = marketSearchTicker ? 'visible' : 'hidden';
      }

      // Apply market tab visibility.
      // Pass false so the restored per-market search is not wiped on initial load.
      setMarketTab(marketTabMarket, false);


      // Populate US industry dropdown in News tab if US market is active.
      // Uses the same country-derived logic as setMarketTab() so dynamic
      // Universe Config names (e.g. "S&P 500") resolve correctly.
      const mktEntry = (marketsLists || []).find(m => m.name === marketTabMarket);
      const isUs = mktEntry ? mktEntry.country === 'US' : marketCountry(marketTabMarket) === 'US';
      updateNewsIndustryDropdown(isUs);

      // Restore tab button active state + show correct panel
      ['tab-market-indices','tab-market-breadth','tab-market-movers','tab-market-sector','tab-market-sector-movement','tab-market-rrg','tab-market-rotation','tab-market-news','tab-market-sentiment','tab-market-fundamentals','tab-market-insiders','tab-market-events'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.classList.remove('active');
      });
      const tabBtn = document.getElementById('tab-market-' + marketTab);
      if (tabBtn) tabBtn.classList.add('active');
      ['market-panel-indices','market-panel-breadth','market-panel-movers','market-panel-sector','market-panel-sector-movement','market-panel-rrg','market-panel-rotation','market-panel-news','market-panel-sentiment','market-panel-fundamentals','market-panel-insiders','market-panel-events'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.classList.toggle('active', id === 'market-panel-' + marketTab);
      });

      // Restore period button active states
      ['sector-period-1m','sector-period-3m','sector-period-6m','sector-period-12m'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.classList.remove('active');
      });
      const secBtn = document.getElementById('sector-period-' + sectorPeriod);
      if (secBtn) secBtn.classList.add('active');
      ['rotation-period-1m','rotation-period-3m','rotation-period-6m','rotation-period-12m'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.classList.remove('active');
      });
      const rotBtn = document.getElementById('rotation-period-' + rotationPeriod);
      if (rotBtn) rotBtn.classList.add('active');

      await loadMarketTab(marketTab);
    } catch (e) {
      console.error('Market page init error:', e);
      // Fallback: still try to load the default tab
      try { await loadMarketTab('breadth'); } catch (e2) { console.error('Fallback load error:', e2); }
    }
    // Force layout recalculation on hard refresh — flex panels can calculate
    // 0 height on first paint until a resize/reflow event occurs.
    window.dispatchEvent(new Event('resize'));
    requestAnimationFrame(() => { document.body.offsetHeight; });
    // Check download status immediately, then poll every 30 seconds while on this page
    checkDownloadStatus();
    downloadStatusTimer = setInterval(checkDownloadStatus, 30000);
    refreshFreshnessBadges();
  } else if (pageId === 'watchlist') {
    loadWatchlist();
    await loadMarkets();
    refreshFreshnessBadges();
  } else if (pageId === 'scanners') {
    await loadMarkets();
    initChart();
    loadData();
    refreshFreshnessBadges();
  } else if (pageId === 'settings') {
    // Initialize settings page tabs
    initSettingsTabs();
    await loadSymbolLists();
    renderSymbolListsReference();
    await loadDownloadUniverse();
    await loadCountries();
    await loadMarkets();
    await loadBenchmarks();
    renderBenchmarkTable();
    await loadUniverseMappings();
    renderUniverseMappingTable();
  } else if (pageId === 'momentum') {
    await loadMarkets();
    await loadScannerListAssignments();
    await loadIndustryMap();
    await loadMomentumScans();
    refreshFreshnessBadges();
  } else if (pageId === 'portfolio') {
    await loadMarkets();
    initPortfolioTabs();
    await loadIndustryMap();
    // Load all portfolios for the overview tab, one per configured market.
    const portfolioMarkets = (marketsLists || []).map(m => m.name).filter(Boolean);
    for (const m of portfolioMarkets) {
      ensurePortfolioState(m);
      loadPortfolio(m);
    }
    loadClosedTrades();
  } else if (pageId === 'sectors') {
    await loadMarkets();
    // Restore saved market/period for the standalone sectors page
    const savedMarket = localStorage.getItem('stockpatterns-sectors-page-market');
    const savedPeriod = localStorage.getItem('stockpatterns-sectors-page-period');
    if (savedMarket) sectorsPageMarket = savedMarket;
    if (savedPeriod) sectorsPagePeriod = savedPeriod;
    loadSectorsPageData();
    refreshFreshnessBadges();
  } else if (pageId === 'recommendations') {
    await loadMarkets();
    initRecommendationsPage();
    refreshFreshnessBadges();
  } else if (pageId === 'backtest') {
    await loadMarkets();
    initBacktestDefaults();
    refreshFreshnessBadges();
  } else {
    if (pageId === 'setup') initSetupPage();
    // Any other page: still load markets so the Action menu's "Run Scanner" is populated.
    await loadMarkets();
    refreshFreshnessBadges();
  }
}

// Restore last active page on load
// First run (no data yet): open the Setup page instead.
(async () => {
  let startPage = localStorage.getItem('stockpatterns-page') || 'market';
  try {
    const st = await fetchSetupStatus();
    if (st && !st.complete) startPage = 'setup';
    if (st && st.running) startSetupPoll();
  } catch (e) { /* server without /setup-status: carry on */ }
  return showPage(startPage);
})().then(() => {
  // Sync interval dropdown to the persisted/current interval so the selected
  // option matches the chart's actual interval (fixes Weekly-vs-Daily mismatch).
  const intervalEl = document.getElementById('chart-interval');
  if (intervalEl) intervalEl.value = interval;
});

// ============ Settings Page: Symbol Lists & Scanner Assignment ============

const SCANNERS = [
  "VCP",
  "Blue sky",
  "Multi-year base",
  "IPO base",
  "Donchian breakout",
  "Cycle-high breakout",
  "CAR + Darvas",
  "Follow The Leaders",
  "Composite pullback",
];

let symbolLists = [];   // {file, name, count}
let scannerBenchmarks = {  // { indian: {scanner: ticker}, us: {scanner: ticker} }
  indian: {},
  us: {}
};

// Benchmark list (ticker + name) from GET /benchmarks. Used by momentum scan modal
// and other pages that need benchmark dropdowns.
let benchmarkLists = [];  // [{ticker, name}, ...] from GET /benchmarks

// Return the configured country for a market name, e.g. "NSE Stocks" -> "India".
// Falls back to prefix matching when marketsLists is not yet loaded.
function marketCountry(marketName) {
  if (!marketName) return null;
  const m = (marketsLists || []).find(x => x.name === marketName);
  if (m) return m.country;
  const n = String(marketName).toLowerCase();
  if (n.startsWith("indian") || n.startsWith("nse")) return "India";
  if (n.startsWith("us")) return "US";
  return null;
}

// Return all market names whose configured country matches (case-insensitive).
function marketNamesByCountry(country) {
  if (!country) return [];
  const target = String(country).trim().toLowerCase();
  return (marketsLists || [])
    .filter(m => String(m.country || "").trim().toLowerCase() === target)
    .map(m => m.name)
    .filter(Boolean);
}

// Default (first) market name for a country from Universe Config, with fallbacks.
function defaultMarket(country) {
  const names = marketNamesByCountry(country);
  return names[0] || (country === "India" ? "Indian Stocks" : "US Stocks");
}

// URL-friendly id fragment for a market name (used for filter button ids).
function marketSlug(marketName) {
  return String(marketName || "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "all";
}


// Canonical country list from GET /countries. Used for the Country dropdown
// in the Add / Edit Market modals on the Universe Config settings tab.
let countriesLists = [];  // ["India", "US", ...] from GET /countries

let momentumCapital = {};     // { market: capitalString }
let momentumTopN = {};        // { market: number }
let momentumExitRank = {};    // { market: number }

// Portfolio state per market: { market: {holdings: [...] } }
// Populated per market from Universe Config (not hardcoded).
let momentumPortfolios = {};

// Last scan date per market (for last-run / next-run display)
// Populated per market from Universe Config (not hardcoded).
let momentumLastRun = {};

// Closed trades (shared state, rendered on Portfolio page)
let momentumClosedTrades = [];

// Momentum scan definitions (data-driven, stored in data/momentum_scans.json)
let momentumScans = [];            // [{key, name, market, frequency, source_type, symbol_list, watchlist, benchmark, top_n, exit_rank}, ...]
let momentumSelectedScanKey = null; // currently selected scan whose results are shown
let momentumSymbolLists = [];      // [{name, count}, ...] for modal dropdown
let momentumWatchlists = [];       // [watchlist names, ...] for modal dropdown

// Cached list of portfolio names (keys of portfolio.json). null = not yet loaded.
// A portfolio is keyed by the scan name that created it, so a scan's name can be
// renamed only when no portfolio exists under that name.
let portfolioNamesCache = null;

async function loadPortfolioNames() {
  if (portfolioNamesCache != null) return portfolioNamesCache;
  try {
    const res = await fetch('/portfolio-holdings');
    const result = await res.json();
    portfolioNamesCache = result.ok && Array.isArray(result.portfolio_names)
      ? result.portfolio_names
      : [];
  } catch (e) {
    console.warn('Could not load portfolio names:', e.message);
    portfolioNamesCache = [];
  }
  return portfolioNamesCache;
}

// Which market section is currently in edit mode (null = all view mode)
let portfolioEditTicker = null;  // "market|ticker" of the row currently being edited

async function loadSymbolLists() {
  try {
    const res = await fetch('/symbol-lists');
    const data = await res.json();
    if (data.ok) {
      symbolLists = data.lists;
    } else {
      symbolLists = [];
    }
  } catch (e) {
    console.warn('Could not load symbol lists:', e.message);
    symbolLists = [];
  }
}

// Load the download universe config (market -> symbol CSV) from data/config.json
// and populate the universe dropdowns on the settings page.
// Selects are keyed by market slug: universe-<marketSlug>.
async function loadDownloadUniverse() {
  try {
    const res = await fetch('/config');
    const data = await res.json();
    const universe = data || {};
    for (const m of (marketsLists || [])) {
      const name = m.name || '';
      if (!name) continue;
      const sel = document.getElementById('universe-' + marketSlug(name));
      if (!sel) continue;
      const saved = universe[name] || '';
      sel.innerHTML = '<option value="">(none — use fallback)</option>';
      for (const l of symbolLists) {
        sel.innerHTML += '<option value="' + escapeHtml(l.file) + '" ' + (saved === l.file ? 'selected' : '') + '>' + escapeHtml(l.file) + ' (' + l.count + ')</option>';
      }
      if (saved && !symbolLists.some(l => l.file === saved)) {
        // Saved file no longer exists; keep it as a custom option.
        sel.innerHTML += '<option value="' + escapeHtml(saved) + '" selected>' + escapeHtml(saved) + ' (custom)</option>';
      }
    }
  } catch (e) {
    console.warn('Could not load download universe:', e.message);
  }
}

async function loadCountries() {
  try {
    const res = await fetch('/countries');
    const data = await res.json();
    if (data.ok && data.countries) {
      countriesLists = data.countries;
    } else {
      countriesLists = [];
    }
  } catch (e) {
    console.warn('Could not load countries:', e.message);
    countriesLists = [];
  }
}

async function loadMarkets() {
  // Fetch markets — always needed for the Action Menu's "Run Scanner" item.
  try {
    const res = await fetch('/markets');
    const data = await res.json();
    if (data.ok && data.markets) {
      marketsLists = data.markets;
    } else {
      marketsLists = [];
    }
  } catch (e) {
    console.warn('Could not load markets:', e.message);
    marketsLists = [];
  }

  // Always populate the Action Menu's "Run Scanner" item, even if other
  // render functions fail (e.g. page-specific DOM elements are missing).
  try {
    renderActionsScanItems();
  } catch (e) {
    console.warn('renderActionsScanItems failed:', e.message);
  }

  // Other market UI renders — non-critical for the Action Menu.
  try {
    renderScannerMarketButtons();
    renderCriteriaMarketSelect();
    renderSectorsMarketButtons();
    renderPortfolioMarketSelect();
    renderMomentumMarketSelect();
    renderBenchmarkMarketSelect();

    // Now that marketsLists is populated, renderMarketStatus() can resolve
    // the correct market names (e.g. "NSE Stocks" not fallback "Indian Stocks")
    // so the freshness ticks show ✓/— accurately.
    renderMarketStatus();

    // Populate the universe dropdowns in both Add and Edit modals with discovered symbol CSVs.
    for (const selId of ['add-market-universe', 'edit-market-universe']) {
      const sel = document.getElementById(selId);
      if (sel) {
        const currentValue = sel.value;
        sel.innerHTML = '<option value="">(select a symbol list)</option>';
        for (const l of (symbolLists || [])) {
          sel.innerHTML += '<option value="' + escapeHtml(l.file) + '"' + (currentValue === l.file ? ' selected' : '') + '>' + escapeHtml(l.file) + ' (' + l.count + ')</option>';
        }
      }
    }

    // Populate the country dropdowns in both Add and Edit modals from the canonical list.
    for (const selId of ['add-market-country', 'edit-market-country']) {
      const sel = document.getElementById(selId);
      if (sel) {
        const currentValue = sel.value;
        sel.innerHTML = '';
        for (const c of (countriesLists || [])) {
          sel.innerHTML += '<option value="' + escapeHtml(c) + '"' + (currentValue === c ? ' selected' : '') + '>' + escapeHtml(c) + '</option>';
        }
      }
    }

    renderMarketsTable();
  } catch (e) {
    console.warn('Some market UI renders failed:', e.message);
  }
}

function renderMarketsTable() {
  const tbody = document.getElementById('markets-table-body');
  const emptyEl = document.getElementById('markets-table-empty');
  if (!tbody) return;
  tbody.innerHTML = '';
  if (!marketsLists || marketsLists.length === 0) {
    if (emptyEl) emptyEl.style.display = 'block';
    return;
  }
  if (emptyEl) emptyEl.style.display = 'none';
  marketsLists.forEach((m, i) => { m.seq = i + 1; });
  for (const m of marketsLists) {
    const row = document.createElement('tr');
    row.style.borderBottom = '1px solid var(--border-light)';
    const showNewsChecked = m.showNews !== false;
    const showSectorChecked = m.showSectorData !== false;
    const showFundChecked = m.showFundamentals !== false;
    const showInScannersChecked = m.showInScanners !== false;
    row.innerHTML = `
      <td style="padding: 6px 8px; text-align: center;"><input type="number" min="1" max="${marketsLists.length}" step="1" value="${m.seq}" title="Tab order: type a new position" onchange="setMarketSeq('${escapeJsString(m.name)}', this.value)" style="width: 52px; padding: 4px 6px; text-align: center; background: var(--input-bg, transparent); color: var(--text); border: 1px solid var(--border-light); border-radius: 6px;"></td>
      <td style="padding: 10px 12px; color: var(--text);">${escapeHtml(m.country || '')}</td>
      <td style="padding: 10px 12px; color: var(--text); font-weight: 500;">${escapeHtml(m.name || '')}</td>
      <td style="padding: 10px 12px; color: var(--text); font-family: monospace; font-size: 0.875rem;">${escapeHtml(m.mappedBenchmark || m.benchmark || '—')}</td>
      <td style="padding: 10px 12px; color: var(--text); font-family: monospace; font-size: 0.875rem;">${escapeHtml(m.universe || '')}</td>
      <td style="padding: 10px 8px; text-align: center; color: var(--muted); font-size: 0.875rem;">${showNewsChecked ? 'Y' : 'N'}</td>
      <td style="padding: 10px 8px; text-align: center; color: var(--muted); font-size: 0.875rem;">${showSectorChecked ? 'Y' : 'N'}</td>
      <td style="padding: 10px 8px; text-align: center; color: var(--muted); font-size: 0.875rem;">${showFundChecked ? 'Y' : 'N'}</td>
      <td style="padding: 10px 8px; text-align: center; color: var(--muted); font-size: 0.875rem;">${showInScannersChecked ? 'Y' : 'N'}</td>
      <td style="padding: 10px 12px; text-align: right;">
        <button class="icon-btn" onclick="openEditMarketModal('${escapeJsString(m.name)}')" title="Edit" style="background:none;border:none;cursor:pointer;color:var(--accent);padding:2px 6px; font-size: 1.2rem;">✎</button>
        <button class="icon-btn" onclick="deleteMarket('${escapeJsString(m.name)}')" title="Delete" style="background:none;border:none;cursor:pointer;color:#e34948;padding:2px 6px; font-size: 1.2rem;">🗑</button>
      </td>
    `;
    tbody.appendChild(row);
  }
}

// Populate the scanner page's market filter buttons from Universe Config.
function renderScannerMarketButtons() {
  const container = document.getElementById('mkt-buttons');
  if (!container) return;
  container.innerHTML = '';
  for (const m of (marketsLists || [])) {
    if (m.showInScanners === false) continue;
    const name = m.name || '';
    const btn = document.createElement('button');
    btn.className = 'filter-btn';
    btn.id = 'mkt-' + marketSlug(name);
    btn.textContent = name;
    btn.onclick = () => setFilter('market', name);
    container.appendChild(btn);
  }
  updateFilterUI();
}

// Populate the scanner criteria sidebar's market select from Universe Config.
function renderCriteriaMarketSelect() {
  const sel = document.getElementById('criteria-market');
  if (!sel) return;
  const current = sel.value;
  sel.innerHTML = '';
  const defaultName = (marketsLists && marketsLists[0]) ? marketsLists[0].name : '';
  for (const m of (marketsLists || [])) {
    if (m.showInScanners === false) continue;
    const name = m.name || '';
    const opt = document.createElement('option');
    opt.value = name;
    opt.textContent = name;
    if (name === current) opt.selected = true;
    sel.appendChild(opt);
  }
  if (!sel.value && defaultName) sel.value = defaultName;
}

// Populate the sectors page market filter buttons from Universe Config.
function renderSectorsMarketButtons() {
  const container = document.getElementById('sect-mkt-buttons');
  if (!container) return;
  container.innerHTML = '';
  for (const m of (marketsLists || [])) {
    const name = m.name || '';
    const btn = document.createElement('button');
    btn.className = 'filter-btn';
    btn.id = 'sect-mkt-' + marketSlug(name);
    btn.textContent = name;
    btn.onclick = () => setSectorsPageMarket(name);
    container.appendChild(btn);
  }
  // Set active state on the currently selected market button.
  setSectorsPageMarketActive();
}

// Populate the portfolio page market filter from Universe Config.
function renderPortfolioMarketSelect() {
  const sel = document.getElementById('pf-market-filter');
  if (!sel) return;
  const current = sel.value;
  // Keep the "All Markets" option, replace the rest.
  const allOpt = sel.querySelector('option[value="all"]');
  sel.innerHTML = '';
  if (allOpt) sel.appendChild(allOpt);
  for (const m of (marketsLists || [])) {
    const name = m.name || '';
    const opt = document.createElement('option');
    opt.value = name;
    opt.textContent = name;
    if (name === current) opt.selected = true;
    sel.appendChild(opt);
  }
}

// Populate the momentum scan modal's market select from Universe Config.
function renderMomentumMarketSelect() {
  const sel = document.getElementById('momentumScanMarket');
  if (!sel) return;
  const current = sel.value;
  sel.innerHTML = '';
  for (const m of (marketsLists || [])) {
    if (m.showInScanners === false) continue;
    const name = m.name || '';
    const opt = document.createElement('option');
    opt.value = name;
    opt.textContent = name;
    if (name === current) opt.selected = true;
    sel.appendChild(opt);
  }
  if (!sel.value && marketsLists && marketsLists[0]) {
    sel.value = marketsLists[0].name;
  }
}

// Populate the benchmark add form's market select from Universe Config.
function renderBenchmarkMarketSelect() {
  const sel = document.getElementById('bm-new-market');
  if (!sel) return;
  const current = sel.value;
  sel.innerHTML = '';
  for (const m of (marketsLists || [])) {
    const name = m.name || '';
    const opt = document.createElement('option');
    opt.value = name;
    opt.textContent = name;
    if (name === current) opt.selected = true;
    sel.appendChild(opt);
  }
  if (!sel.value && marketsLists && marketsLists[0]) {
    sel.value = marketsLists[0].name;
  }
}

// Populate the dashboard Actions menu's scan items from Universe Config.
// Shows a single "Run Scanner" option that runs all markets with showInScanners enabled.
function renderActionsScanItems() {
  const container = document.getElementById('actions-scan-items');
  if (!container) return;
  container.innerHTML = '';
  const scanners = (marketsLists || []).filter(m => m.showInScanners !== false);
  if (scanners.length === 0) return;
  const a = document.createElement('a');
  a.href = '#';
  a.className = 'dropdown-item';
  a.onclick = () => { runAllScanners(); return false; };
  a.innerHTML = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="margin-right: 6px; vertical-align: -2px;"><polygon points="5 3 19 12 5 21 5 3"/></svg>Run Scanner';
  container.appendChild(a);
  const div = document.createElement('div');
  div.className = 'dropdown-divider';
  container.appendChild(div);
}

// Run a scan for every market that has "Show in Scanners" enabled.
// Self-sufficient: fetches markets if marketsLists hasn't been populated yet
// (e.g. race condition on page load), and re-renders the Action Menu so the
// "Run Scanner" item persists after a scan completes.
async function runAllScanners() {
  // Ensure marketsLists is populated so the Action Menu has markets to scan.
  if (!marketsLists || marketsLists.length === 0) {
    try {
      const res = await fetch('/markets');
      const data = await res.json();
      if (data.ok && data.markets) {
        marketsLists = data.markets;
      }
    } catch (e) {
      console.warn('Could not load markets for scan:', e.message);
    }
    renderActionsScanItems();
  }
  const scanners = (marketsLists || []).filter(m => m.showInScanners !== false);
  const marketNames = scanners.map(m => m.name || '');
  if (marketNames.length === 0) return;
  setFooterStatus('Running scan for ' + marketNames.length + ' market(s)…', '#2a78d6');
  try {
    const token = await getCsrfToken();
    const headers = { 'Content-Type': 'application/json' };
    if (token) headers['X-CSRF-Token'] = token;
    const res = await fetch('/run-scan', {
      method: 'POST',
      headers: headers,
      body: JSON.stringify({ markets: marketNames }),
    });
    const result = await res.json();
    if (result.ok) {
      setFooterStatus('Scan complete for ' + marketNames.length + ' market(s).', '#1baf7a');
      if (result.markets) {
        for (const market of marketNames) {
          if (result.markets[market]) {
            replaceMarketRows(market, result.markets[market]);
          }
        }
        render();
      }
      // Re-populate the Action Menu so "Run Scanner" persists after a scan.
      renderActionsScanItems();
    } else {
      setFooterStatus('Scan failed: ' + (result.error || 'unknown'), '#e34948');
    }
    setTimeout(() => { clearFooterStatus(); }, 5000);
  } catch (e) {
    setFooterStatus('Scan error: ' + e.message, '#e34948');
    console.error(e);
    setTimeout(() => { clearFooterStatus(); }, 5000);
  }
}

// Populate a benchmark <select> with benchmarks filtered by market country.
// When country is empty/falsy, all benchmarks are shown.
function populateBenchmarkOptions(selectEl, country) {
  if (!selectEl) return;
  const currentValue = selectEl.value;
  selectEl.innerHTML = '<option value="">(default benchmark)</option>';
  for (const b of (benchmarkLists || [])) {
    if (country && b.market && marketCountry(b.market) !== country) continue;
    selectEl.innerHTML += '<option value="' + escapeHtml(b.ticker) + '"' + (currentValue === b.ticker ? ' selected' : '') + '>' + escapeHtml(b.ticker) + ' — ' + escapeHtml(b.name) + '</option>';
  }
}

function openAddMarketModal() {
  const countrySel = document.getElementById('add-market-country');
  const nameInput = document.getElementById('add-market-name');
  const universeSel = document.getElementById('add-market-universe');
  const benchmarkSel = document.getElementById('add-market-benchmark');
  const showNews = document.getElementById('add-market-show-news');
  const showSector = document.getElementById('add-market-show-sector');
  const showFund = document.getElementById('add-market-show-fundamentals');
  const showInScanners = document.getElementById('add-market-show-in-scanners');
  const status = document.getElementById('mkt-add-status');
  if (countrySel) countrySel.value = '';
  if (nameInput) nameInput.value = '';
  if (universeSel) universeSel.value = '';
  if (benchmarkSel) { benchmarkSel.value = ''; populateBenchmarkOptions(benchmarkSel, ''); }
  if (countrySel && benchmarkSel) countrySel.onchange = () => populateBenchmarkOptions(benchmarkSel, countrySel.value);
  if (showNews) showNews.checked = true;
  if (showSector) showSector.checked = true;
  if (showFund) showFund.checked = true;
  if (showInScanners) showInScanners.checked = true;
  if (status) status.textContent = '';
  const modal = document.getElementById('addMarketModal');
  if (modal) { modal.style.display = 'flex'; modal.classList.add('open'); }
  if (nameInput) nameInput.focus();
}

function closeAddMarketModal() {
  const modal = document.getElementById('addMarketModal');
  if (modal) { modal.style.display = 'none'; modal.classList.remove('open'); }
}

function saveMarketFromModal() {
  const countryInput = document.getElementById('add-market-country');
  const nameInput = document.getElementById('add-market-name');
  const universeSelect = document.getElementById('add-market-universe');
  const benchmarkSel = document.getElementById('add-market-benchmark');
  const showNews = document.getElementById('add-market-show-news');
  const showSector = document.getElementById('add-market-show-sector');
  const showFund = document.getElementById('add-market-show-fundamentals');
  const showInScanners = document.getElementById('add-market-show-in-scanners');
  const status = document.getElementById('mkt-add-status');
  const country = (countryInput && countryInput.value) ? countryInput.value.trim() : '';
  const name = (nameInput && nameInput.value) ? nameInput.value.trim() : '';
  const universe = (universeSelect && universeSelect.value) ? universeSelect.value : '';
  const benchmark = (benchmarkSel && benchmarkSel.value) ? benchmarkSel.value : '';
  const showNewsChecked = (showNews && showNews.checked) ? true : false;
  const showSectorChecked = (showSector && showSector.checked) ? true : false;
  const showFundChecked = (showFund && showFund.checked) ? true : false;
  const showInScannersChecked = (showInScanners && showInScanners.checked) ? true : false;
  if (!country || !name || !universe) {
    if (status) { status.textContent = 'Country, name, and universe are required.'; status.style.color = '#e34948'; }
    return;
  }
  // Check duplicate name
  for (const m of marketsLists) {
    if (m.name === name) {
      if (status) { status.textContent = 'Market "' + name + '" already exists.'; status.style.color = '#e34948'; }
      return;
    }
  }
  marketsLists.push({ country, name, universe, showNews: showNewsChecked, showSectorData: showSectorChecked, showFundamentals: showFundChecked, showInScanners: showInScannersChecked });
  if (countryInput) countryInput.value = '';
  if (nameInput) nameInput.value = '';
  if (universeSelect) universeSelect.value = '';
  if (status) { status.textContent = 'Market added and saved.'; status.style.color = '#1baf7a'; }
  renderMarketsTable();
  saveMarkets();
  closeAddMarketModal();
}

function openEditMarketModal(name) {
  const m = marketsLists.find(x => x.name === name);
  if (!m) return;
  const origInput = document.getElementById('edit-market-original-name');
  const countrySel = document.getElementById('edit-market-country');
  const nameInput = document.getElementById('edit-market-name');
  const universeSel = document.getElementById('edit-market-universe');
  const showNews = document.getElementById('edit-market-show-news');
  const showSector = document.getElementById('edit-market-show-sector');
  const showFund = document.getElementById('edit-market-show-fundamentals');
  const showInScanners = document.getElementById('edit-market-show-in-scanners');
  const status = document.getElementById('mkt-add-status');
  if (origInput) origInput.value = m.name;
  if (countrySel) countrySel.value = m.country || '';
  if (nameInput) nameInput.value = m.name || '';
  if (universeSel) universeSel.value = m.universe || '';
  const benchmarkSel = document.getElementById('edit-market-benchmark');
  if (benchmarkSel) { benchmarkSel.value = m.benchmark || ''; populateBenchmarkOptions(benchmarkSel, m.country || ''); }
  if (countrySel && benchmarkSel) countrySel.onchange = () => populateBenchmarkOptions(benchmarkSel, countrySel.value);
  if (showNews) showNews.checked = m.showNews !== false;  // default true if absent
  if (showSector) showSector.checked = m.showSectorData !== false;
  if (showFund) showFund.checked = m.showFundamentals !== false;
  if (showInScanners) showInScanners.checked = m.showInScanners !== false;  // default true if absent
  if (status) status.textContent = '';
  const modal = document.getElementById('editMarketModal');
  if (modal) { modal.style.display = 'flex'; modal.classList.add('open'); }
  if (nameInput) nameInput.focus();
}

function closeEditMarketModal() {
  const modal = document.getElementById('editMarketModal');
  if (modal) { modal.style.display = 'none'; modal.classList.remove('open'); }
}

function updateMarketFromModal() {
  const origInput = document.getElementById('edit-market-original-name');
  const countrySel = document.getElementById('edit-market-country');
  const nameInput = document.getElementById('edit-market-name');
  const universeSel = document.getElementById('edit-market-universe');
  const benchmarkSel = document.getElementById('edit-market-benchmark');
  const showNews = document.getElementById('edit-market-show-news');
  const showSector = document.getElementById('edit-market-show-sector');
  const showFund = document.getElementById('edit-market-show-fundamentals');
  const showInScanners = document.getElementById('edit-market-show-in-scanners');
  const status = document.getElementById('mkt-add-status');
  const originalName = (origInput && origInput.value) ? origInput.value : '';
  const m = marketsLists.find(x => x.name === originalName);
  if (!m) return;
  const country = (countrySel && countrySel.value) ? countrySel.value.trim() : '';
  const name = (nameInput && nameInput.value) ? nameInput.value.trim() : '';
  const universe = (universeSel && universeSel.value) ? universeSel.value.trim() : '';
  const benchmark = (benchmarkSel && benchmarkSel.value) ? benchmarkSel.value : '';
  const showNewsChecked = (showNews && showNews.checked) ? true : false;
  const showSectorChecked = (showSector && showSector.checked) ? true : false;
  const showFundChecked = (showFund && showFund.checked) ? true : false;
  const showInScannersChecked = (showInScanners && showInScanners.checked) ? true : false;
  if (!country || !name || !universe) {
    if (status) { status.textContent = 'Country, name, and universe are required.'; status.style.color = '#e34948'; }
    return;
  }
  // Check duplicate name (excluding self)
  for (const mm of marketsLists) {
    if (mm !== m && mm.name === name) {
      if (status) { status.textContent = 'Market "' + name + '" already exists.'; status.style.color = '#e34948'; }
      return;
    }
  }
  m.country = country;
  m.name = name;
  m.universe = universe;
  m.showNews = showNewsChecked;
  m.showSectorData = showSectorChecked;
  m.showFundamentals = showFundChecked;
  m.showInScanners = showInScannersChecked;
  renderMarketsTable();
  if (status) { status.textContent = 'Market updated and saved.'; status.style.color = '#1baf7a'; }
  saveMarkets();
  closeEditMarketModal();
}

// Close market modals when clicking outside
document.getElementById('addMarketModal')?.addEventListener('click', e => {
  if (e.target === document.getElementById('addMarketModal')) closeAddMarketModal();
});
document.getElementById('editMarketModal')?.addEventListener('click', e => {
  if (e.target === document.getElementById('editMarketModal')) closeEditMarketModal();
});
document.getElementById('downloadCandleModal')?.addEventListener('click', e => {
  if (e.target === document.getElementById('downloadCandleModal')) closeDownloadCandleModal();
});
document.getElementById('downloadFundamentalsModal')?.addEventListener('click', e => {
  if (e.target === document.getElementById('downloadFundamentalsModal')) closeDownloadFundamentalsModal();
});

// Close market modals with Escape key (existing Escape handler covers howScansModal;
// this one covers the market modals).
const _marketModalEscapeHandler = e => {
  if (e.key === 'Escape') {
    const addModal = document.getElementById('addMarketModal');
    const editModal = document.getElementById('editMarketModal');
    const downloadModal = document.getElementById('downloadCandleModal');
    const fundamentalsModal = document.getElementById('downloadFundamentalsModal');
    if (addModal && addModal.style.display === 'flex') closeAddMarketModal();
    if (editModal && editModal.style.display === 'flex') closeEditMarketModal();
    if (downloadModal && downloadModal.style.display === 'flex') closeDownloadCandleModal();
    if (fundamentalsModal && fundamentalsModal.style.display === 'flex') closeDownloadFundamentalsModal();
  }
};
document.addEventListener('keydown', _marketModalEscapeHandler);

// Universe Config → Seq: move a market to a new position (1 = first tab),
// renumber the rest, and save. The order drives the Markets tabs.
function setMarketSeq(name, value) {
  const m = marketsLists.find(x => x.name === name);
  const n = parseInt(value, 10);
  if (!m || !Number.isFinite(n)) { renderMarketsTable(); return; }
  const target = Math.max(1, Math.min(marketsLists.length, n));
  const rest = marketsLists.filter(x => x !== m);
  rest.splice(target - 1, 0, m);
  marketsLists = rest;
  renderMarketsTable();
  saveMarkets();
}

async function saveMarkets() {
  const status = document.getElementById('mkt-save-status');
  try {
    const res = await fetch('/save-markets', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ markets: marketsLists }),
    });
    const result = await res.json();
    if (result.ok) {
      if (status) { status.textContent = 'Markets saved to data/markets.json.'; status.style.color = '#1baf7a'; }
      setTimeout(() => { if (status) status.textContent = ''; }, 4000);
    } else {
      if (status) { status.textContent = 'Save failed: ' + (result.error || 'unknown'); status.style.color = '#e34948'; }
    }
  } catch (e) {
    if (status) { status.textContent = 'Save error: ' + e.message; status.style.color = '#e34948'; }
  }
}

function deleteMarket(name) {
  const m = marketsLists.find(x => x.name === name);
  if (!m) return;
  if (!confirm('Delete market "' + escapeHtml(name) + '"?')) return;
  marketsLists = marketsLists.filter(x => x.name !== name);
  renderMarketsTable();
  saveMarkets();
  const status = document.getElementById('mkt-save-status');
  if (status) { status.textContent = 'Market deleted and saved.'; status.style.color = '#1baf7a'; }
}

async function loadBenchmarks() {
  try {
    const bres = await fetch('/benchmarks');
    const bdata = await bres.json();
    if (bdata.ok && bdata.benchmarks) {
      benchmarkLists = bdata.benchmarks;
    } else {
      benchmarkLists = [];
    }
  } catch (e) {
    console.warn('Could not load benchmarks:', e.message);
    benchmarkLists = [];
  }
}

async function loadScannerListAssignments() {
  try {
    const res = await fetch('/scanner-lists');
    const data = await res.json();
    if (data.ok) {
      const a = data.assignments || {};
      if (a.momentum_capital) {
        momentumCapital = { ...momentumCapital, ...a.momentum_capital };
      }
      if (a.momentum_top_n) {
        momentumTopN = { ...momentumTopN, ...a.momentum_top_n };
      }
      if (a.momentum_exit_rank) {
        momentumExitRank = { ...momentumExitRank, ...a.momentum_exit_rank };
      }
    } else {
      scannerBenchmarks = { indian: {}, us: {} };
    }
  } catch (e) {
    // file may not exist yet - start empty
    scannerBenchmarks = { indian: {}, us: {} };
  }

  // Load available benchmarks from benchmark.json
  try {
    const bres = await fetch('/benchmarks');
    const bdata = await bres.json();
    if (bdata.ok && bdata.benchmarks) {
      benchmarkLists = bdata.benchmarks;
    } else {
      benchmarkLists = [];
    }
  } catch (e) {
    console.warn('Could not load benchmarks:', e.message);
    benchmarkLists = [];
  }

  renderBenchmarkTable();
  renderSymbolListsReference();
}

function filterSymbolLists(market) {
  // Indian lists: nifty* indexes + nse_symbols.csv ; US lists: everything else
  return symbolLists.filter(l => {
    const name = l.name.toLowerCase();
    const isIndian = name.startsWith('nifty') || name.startsWith('nse');
    return market === 'indian' ? isIndian : !isIndian;
  });
}

function initSettingsTabs() {
  // Initialize tab state - default to Symbol Sources
  const savedTab = localStorage.getItem('stockpatterns-settings-tab') || 'symbol-sources';
  showSettingsTab(savedTab);
}

function showSettingsTab(tabId) {
  // Update tab buttons
  document.querySelectorAll('.settings-tab').forEach(btn => {
    btn.classList.remove('active');
    btn.setAttribute('aria-selected', 'false');
  });
  const activeBtn = document.getElementById('tab-btn-' + tabId);
  if (activeBtn) {
    activeBtn.classList.add('active');
    activeBtn.setAttribute('aria-selected', 'true');
  }

  // Update tab panels
  document.querySelectorAll('.settings-tab-panel').forEach(panel => {
    panel.style.display = 'none';
  });
  const activePanel = document.getElementById('tab-' + tabId);
  if (activePanel) {
    activePanel.style.display = 'flex';
  }

  // Remember selection
  localStorage.setItem('stockpatterns-settings-tab', tabId);
}

function renderSymbolListsReference() {
  const container = document.getElementById('symbol-lists-reference');
  if (!container) return;
  container.innerHTML = '';
  for (const l of symbolLists) {
    const chip = document.createElement('span');
    chip.className = 'symbol-list-chip';
    chip.innerHTML = `${escapeHtml(l.name)} <span class="count">${l.count}</span>`;
    container.appendChild(chip);
  }
}

// Save the download universe config (market -> symbol CSV) to data/config.json.
async function saveDownloadUniverse() {
  const btn = document.getElementById('btn-save-universe');
  const status = document.getElementById('save-universe-status');
  if (!btn || !status) return;

  const universe = {};
  for (const m of (marketsLists || [])) {
    const name = m.name || '';
    if (!name) continue;
    const sel = document.getElementById('universe-' + marketSlug(name));
    if (sel && sel.value) {
      universe[name] = sel.value;
    }
  }

  btn.disabled = true;
  btn.textContent = '⏳ Saving…';
  status.textContent = 'Saving download universe…';
  status.style.color = '#2a78d6';
  try {
    const res = await fetch('/save-download-universe', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ universe }),
    });
    const result = await res.json();
    if (result.ok) {
      status.textContent = 'Download universe saved to data/config.json.';
      status.style.color = '#1baf7a';
      setTimeout(() => { status.textContent = ''; }, 4000);
    } else {
      status.textContent = 'Save failed: ' + (result.error || 'unknown');
      status.style.color = '#e34948';
    }
  } catch (e) {
    status.textContent = 'Save error: ' + e.message;
    status.style.color = '#e34948';
  } finally {
    btn.disabled = false;
    btn.textContent = 'Save Download Universe';
  }
}

// ============ Universe Mapping (stock list -> benchmark) ============

let universeMappings = [];  // [{universe, benchmark}] from GET /universe-benchmarks

async function loadUniverseMappings() {
  try {
    const res = await fetch('/universe-benchmarks');
    const data = await res.json();
    universeMappings = (data && data.ok && Array.isArray(data.mappings)) ? data.mappings : [];
  } catch (e) {
    console.warn('Could not load universe mappings:', e.message);
    universeMappings = [];
  }
}

function renderUniverseMappingTable() {
  const tbody = document.getElementById('universe-map-body');
  if (!tbody) return;
  const mapOf = {};
  for (const m of universeMappings) mapOf[String(m.universe || '').toLowerCase()] = m.benchmark;
  const lists = (symbolLists || []).slice();
  // Keep mapped lists whose CSV is gone, so they can be cleared.
  for (const m of universeMappings) {
    if (!lists.some(l => l.file.toLowerCase() === String(m.universe).toLowerCase())) lists.push({ file: m.universe, name: m.universe, count: 0 });
  }
  tbody.innerHTML = '';
  for (const l of lists) {
    const cur = mapOf[l.file.toLowerCase()] || '';
    const usedBy = (marketsLists || []).filter(m => String(m.universe || '').toLowerCase() === l.file.toLowerCase()).map(m => m.name);
    let opts = '<option value="">(not mapped: ^NSEI / ^GSPC)</option>';
    let found = !cur;
    for (const b of (benchmarkLists || [])) {
      if (b.ticker === cur) found = true;
      opts += '<option value="' + escapeHtml(b.ticker) + '"' + (b.ticker === cur ? ' selected' : '') + '>' + escapeHtml(b.ticker + ' — ' + (b.name || '')) + '</option>';
    }
    if (!found) opts += '<option value="' + escapeHtml(cur) + '" selected>' + escapeHtml(cur) + ' (not in Benchmark list)</option>';
    const row = document.createElement('tr');
    row.style.borderBottom = '1px solid var(--border-light)';
    row.innerHTML = `
      <td style="padding: 8px 12px; color: var(--text); font-family: monospace; font-size: 0.875rem;">${escapeHtml(l.file)}</td>
      <td style="padding: 8px 12px; text-align: right; color: var(--muted);">${l.count || '—'}</td>
      <td style="padding: 6px 12px;"><select class="settings-select" style="width: 100%;" onchange="setUniverseBenchmark('${escapeJsString(l.file)}', this.value)">${opts}</select></td>
      <td style="padding: 8px 12px; color: var(--muted); font-size: 0.85rem;">${escapeHtml(usedBy.join(', ') || '—')}</td>
    `;
    tbody.appendChild(row);
  }
}

async function setUniverseBenchmark(file, ticker) {
  universeMappings = universeMappings.filter(m => String(m.universe).toLowerCase() !== String(file).toLowerCase());
  if (ticker) universeMappings.push({ universe: file, benchmark: ticker });
  const status = document.getElementById('universe-map-status');
  try {
    const res = await fetch('/save-universe-benchmarks', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mappings: universeMappings }),
    });
    const result = await res.json();
    if (result.ok) {
      universeMappings = result.mappings || universeMappings;
      if (status) { status.textContent = file + (ticker ? ' → ' + ticker : ' unmapped') + '. Saved.'; status.style.color = '#1baf7a'; }
      await loadMarkets();  // refresh the Markets Config benchmark column
    } else if (status) {
      status.textContent = 'Save failed: ' + (result.error || 'unknown'); status.style.color = '#e34948';
    }
  } catch (e) {
    if (status) { status.textContent = 'Save error: ' + e.message; status.style.color = '#e34948'; }
  }
  renderUniverseMappingTable();
}

// ============ Benchmark Config ============

async function renderBenchmarkTable() {
  const tbody = document.getElementById('benchmark-table-body');
  const emptyEl = document.getElementById('benchmark-table-empty');
  if (!tbody) return;
  tbody.innerHTML = '';
  if (!benchmarkLists || benchmarkLists.length === 0) {
    if (emptyEl) emptyEl.style.display = 'block';
    return;
  }
  if (emptyEl) emptyEl.style.display = 'none';
  for (const b of benchmarkLists) {
    const row = document.createElement('tr');
    row.style.borderBottom = '1px solid var(--border-light)';
    row.innerHTML = `
      <td style="padding: 10px 12px; color: var(--text); font-weight: 500; font-family: monospace; font-size: 0.875rem;">${escapeHtml(b.ticker || '')}</td>
      <td style="padding: 10px 12px; color: var(--text);">${escapeHtml(b.name || '')}</td>
      <td style="padding: 10px 12px; text-align: right;">
        <button class="icon-btn" onclick="editBenchmark('${escapeJsString(b.ticker)}')" title="Edit" style="background:none;border:none;cursor:pointer;color:var(--accent);padding:2px 6px; font-size: 1.2rem;">✎</button>
        <button class="icon-btn" onclick="deleteBenchmark('${escapeJsString(b.ticker)}')" title="Delete" style="background:none;border:none;cursor:pointer;color:#e34948;padding:2px 6px; font-size: 1.2rem;">🗑</button>
      </td>
    `;
    tbody.appendChild(row);
  }
}

function addBenchmark() {
  const tickerInput = document.getElementById('bm-new-ticker');
  const nameInput = document.getElementById('bm-new-name');
  const status = document.getElementById('bm-add-status');
  const ticker = (tickerInput && tickerInput.value) ? tickerInput.value.trim() : '';
  const name = (nameInput && nameInput.value) ? nameInput.value.trim() : '';
  if (!ticker || !name) {
    if (status) { status.textContent = 'Ticker and name are required.'; status.style.color = '#e34948'; }
    return;
  }
  // Check duplicate
  for (const b of benchmarkLists) {
    if (b.ticker === ticker) {
      if (status) { status.textContent = 'Benchmark "' + ticker + '" already exists.'; status.style.color = '#e34948'; }
      return;
    }
  }
  benchmarkLists.push({ ticker, name });
  if (tickerInput) tickerInput.value = '';
  if (nameInput) nameInput.value = '';
  renderBenchmarkTable();

  // Persist immediately to server
  fetch('/save-benchmarks', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ benchmarks: benchmarkLists }),
  }).then(async res => {
    const result = await res.json();
    if (result.ok) {
      if (status) { status.textContent = 'Benchmark saved.'; status.style.color = '#1baf7a'; }
    } else {
      if (status) { status.textContent = 'Save failed: ' + (result.error || 'unknown'); status.style.color = '#e34948'; }
    }
  }).catch(e => {
    if (status) { status.textContent = 'Save error: ' + e.message; status.style.color = '#e34948'; }
  });
}

function editBenchmark(ticker) {
  const b = benchmarkLists.find(x => x.ticker === ticker);
  if (!b) return;
  const newName = prompt('Edit benchmark name for ' + ticker + ':', b.name || '');
  if (newName === null) return;
  b.name = newName.trim() || b.name;
  renderBenchmarkTable();

  // Persist immediately to server
  fetch('/save-benchmarks', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ benchmarks: benchmarkLists }),
  }).then(async res => {
    const result = await res.json();
    if (result.ok) {
      const status = document.getElementById('bm-add-status');
      if (status) { status.textContent = 'Benchmark updated.'; status.style.color = '#1baf7a'; }
    } else {
      const status = document.getElementById('bm-add-status');
      if (status) { status.textContent = 'Save failed: ' + (result.error || 'unknown'); status.style.color = '#e34948'; }
    }
  }).catch(e => {
    const status = document.getElementById('bm-add-status');
    if (status) { status.textContent = 'Save error: ' + e.message; status.style.color = '#e34948'; }
  });
}

// Check whether a benchmark ticker is referenced by any momentum scan or
// scanner assignment. Returns { inUse: boolean, reasons: string[] }.
async function isBenchmarkInUse(ticker) {
  const reasons = [];

  // Check momentum scan definitions (Momentum Page - Scan Definitions).
  // momentumScans[] may not be loaded on the Settings page, so fetch fresh.
  try {
    const res = await fetch('/momentum-scans');
    const data = await res.json();
    if (data.ok && data.scans) {
      const scans = typeof data.scans === 'object' && !Array.isArray(data.scans)
        ? Object.values(data.scans)
        : data.scans;
      for (const scan of scans) {
        if (scan && scan.benchmark === ticker) {
          reasons.push('Momentum scan: ' + escapeHtml(scan.name || scan.key || '(unnamed)'));
        }
      }
    }
  } catch (e) {
    console.warn('Could not check momentum scans for benchmark usage:', e.message);
  }

  return { inUse: reasons.length > 0, reasons: reasons };
}

function deleteBenchmark(ticker) {
  (async () => {
    const usage = await isBenchmarkInUse(ticker);
    if (usage.inUse) {
      alert('Cannot delete benchmark "' + escapeHtml(ticker) + '" — it is in use:\n• ' + usage.reasons.join('\n• '));
      return;
    }
    if (!confirm('Delete benchmark "' + escapeHtml(ticker) + '"?')) return;
    benchmarkLists = benchmarkLists.filter(x => x.ticker !== ticker);
    renderBenchmarkTable();

    // Persist immediately to server
    fetch('/save-benchmarks', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ benchmarks: benchmarkLists }),
    }).then(async res => {
      const result = await res.json();
      if (result.ok) {
        const status = document.getElementById('bm-add-status');
        if (status) { status.textContent = 'Benchmark deleted.'; status.style.color = '#1baf7a'; }
      } else {
        const status = document.getElementById('bm-add-status');
        if (status) { status.textContent = 'Save failed: ' + (result.error || 'unknown'); status.style.color = '#e34948'; }
      }
    }).catch(e => {
      const status = document.getElementById('bm-add-status');
      if (status) { status.textContent = 'Save error: ' + e.message; status.style.color = '#e34948'; }
    });
  })();
}

function escapeJsString(s) {
  return String(s).replace(/\\/g, '\\\\').replace(/'/g, '\\\'').replace(/\n/g, '\\n').replace(/\r/g, '\\r');
}

// ============ Momentum Page ============

// Default Top-N / Exit Rank per market, derived from Universe Config country.
// India -> 10/15, US -> 10/15, ETF -> 3/5. Can be overridden per market in
// scanner_lists.json (momentum_top_n / momentum_exit_rank), which is loaded
// into momentumTopN / momentumExitRank at runtime.
function defaultMomentumTopN(market) {
  const key = market && momentumTopN[market] != null ? momentumTopN[market] : null;
  if (key != null) return key;
  const c = marketCountry(market);
  if (c && String(c).toLowerCase() === "india") {
    return /etf/i.test(market || "") ? 3 : 10;
  }
  return 10;
}
function defaultMomentumExitRank(market) {
  const key = market && momentumExitRank[market] != null ? momentumExitRank[market] : null;
  if (key != null) return key;
  const c = marketCountry(market);
  if (c && String(c).toLowerCase() === "india") {
    return /etf/i.test(market || "") ? 5 : 15;
  }
  return 15;
}

function renderMomentumResults(market, result) {
  const listId = 'mom-' + market.toLowerCase().replace(/ /g, '-') + '-list';
  const rebId = 'mom-' + market.toLowerCase().replace(/ /g, '-') + '-rebalance';
  const listEl = document.getElementById(listId);
  const rebEl = document.getElementById(rebId);
  if (!listEl || !rebEl) return;

  const ranked = result.ranked || [];
  const topN = ranked.slice(0, defaultMomentumTopN(market));

  // Render top-N ranked list
  let html = '<table class="sp-table"><thead><tr style="background:var(--panel-bg);"><th class="text-left">#</th><th class="text-left">Symbol</th><th class="text-right">Score</th><th class="text-right">Close</th><th class="text-right">1M</th><th class="text-right">3M</th><th class="text-right">6M</th></tr></thead><tbody>';
  for (const r of topN) {
    const r1m = r.return_1m != null ? ((r.return_1m * 100).toFixed(1) + '%') : '-';
    const r3m = r.return_3m != null ? ((r.return_3m * 100).toFixed(1) + '%') : '-';
    const r6m = r.return_6m != null ? ((r.return_6m * 100).toFixed(1) + '%') : '-';
    html += '<tr>';
    html += '<td class="text-left" style="color:var(--muted-dark);font-weight:600;">' + r.rank + '</td>';
    html += '<td class="text-left" style="color:var(--text);font-weight:600;font-size:0.82rem;">' + r.ticker + '</td>';
    html += '<td class="text-right" style="color:var(--text);">' + (r.momentum_score != null ? r.momentum_score.toFixed(1) : '-') + '</td>';
    html += '<td class="text-right" style="color:var(--text);">' + (r.price != null ? r.price.toFixed(2) : '-') + '</td>';
    html += '<td class="text-right" style="color:var(--muted-dark);">' + r1m + '</td>';
    html += '<td class="text-right" style="color:var(--muted-dark);">' + r3m + '</td>';
    html += '<td class="text-right" style="color:var(--muted-dark);">' + r6m + '</td>';
    html += '</tr>';
  }
  html += '</tbody></table>';
  html += '<div style="margin-top:8px;font-size:0.72rem;color:var(--muted-dark);">Scanned ' + result.total_ranked + ' symbols • ' + result.scan_date + '</div>';
  listEl.innerHTML = html;

  // Rebalance section is only populated by Execute Rebalance (separate operation)
  // Leave it unchanged so Scan does not affect portfolio state.
}

async function runMomentumScan(market) {
  const listId = 'mom-' + market.toLowerCase().replace(/ /g, '-') + '-list';
  const rebId = 'mom-' + market.toLowerCase().replace(/ /g, '-') + '-rebalance';
  const listEl = document.getElementById(listId);
  const rebEl = document.getElementById(rebId);
  if (!listEl || !rebEl) return;

  // Clear rebalance finished/pending state on new scan — new snapshot may have new changes
  const key = market.toLowerCase().replace(/ /g, '-');
  localStorage.removeItem('stockpatterns-mom-finished-' + key);
  localStorage.removeItem('stockpatterns-mom-pending-' + key);
  const finishedBtn = document.getElementById('mom-' + key + '-finished-btn');
  if (finishedBtn) finishedBtn.style.display = 'none';
  const affectedEl = document.getElementById('mom-' + key + '-affected');
  if (affectedEl) affectedEl.innerHTML = '';

  listEl.innerHTML = '<div style="padding: 16px; text-align: center; color: var(--text);">Running momentum scan for ' + market + '...</div>';
  rebEl.innerHTML = '<div style="padding: 16px; text-align: center; color: var(--muted);">—</div>';

  try {
    const res = await fetch('/run-momentum-scan', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ market, top_n: momentumTopN[market], exit_rank: momentumExitRank[market], sector_perf: momentumSectorPerf[market] }),
    });
    const result = await res.json();

    if (!result.ok) {
      listEl.innerHTML = '<div style="padding: 16px; text-align: center; color: #e34948;">Scan failed: ' + (result.error || 'unknown error') + '</div>';
      console.error('Momentum scan output:', result.output);
      return;
    }

    updateMomentumDates(market, result.scan_date || null);
    renderMomentumResults(market, result);

    // Auto-populate Action Required (add/exit) after scan — no refresh needed
    try {
      const rebRes = await fetch('/momentum-rebalance', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ market, top_n: momentumTopN[market], exit_rank: momentumExitRank[market], sector_perf: momentumSectorPerf[market] }),
      });
      const rebResult = await rebRes.json();
      if (rebResult.ok && rebResult.rebalance) {
        const sells = rebResult.rebalance.filter(r => r.action === 'SELL');
        const buys = rebResult.rebalance.filter(r => r.action === 'BUY');

        const finished = localStorage.getItem('stockpatterns-mom-finished-' + key);
        const finishedBtn = document.getElementById('mom-' + key + '-finished-btn');

        if (finished && finishedBtn) {
          finishedBtn.style.display = 'none';
          document.getElementById('mom-' + key + '-rebalance').innerHTML = '';
        } else {
          renderAffectedStocks(market, sells, buys);
        }
      }
    } catch (e) {
      console.warn('Could not compute rebalance-needed for ' + market + ':', e.message);
    }

  } catch (e) {
    listEl.innerHTML = '<div style="padding: 16px; text-align: center; color: #e34948;">Scan error: ' + e.message + '</div>';
    console.error(e);
  }
}

// ---- Momentum scan date helpers (last run / next run) ----
function lastDayOfMonth(date) {
  return new Date(date.getFullYear(), date.getMonth() + 1, 0);
}

function formatDateShort(dateStr) {
  if (!dateStr) return '—';
  const d = new Date(dateStr + 'T00:00:00');
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
}

// Next run = last day of month after the last run; if never run, last day of current month.
function computeNextRunDate(lastRunDateStr) {
  const now = new Date();
  if (lastRunDateStr) {
    const ref = new Date(lastRunDateStr + 'T00:00:00');
    return new Date(ref.getFullYear(), ref.getMonth() + 2, 0);
  }
  return new Date(now.getFullYear(), now.getMonth() + 1, 0);
}

function updateMomentumDates(market, lastRunDateStr) {
  const key = market.toLowerCase().replace(/ /g, '-');
  momentumLastRun[market] = lastRunDateStr || null;
  const last = lastRunDateStr ? formatDateShort(lastRunDateStr) : '—';
  const next = computeNextRunDate(lastRunDateStr);
  const nextStr = formatDateShort(next.toISOString().split('T')[0]);
  const lastEl = document.getElementById('mom-' + key + '-last');
  const nextEl = document.getElementById('mom-' + key + '-next');
  if (lastEl) lastEl.textContent = last;
  if (nextEl) nextEl.textContent = nextStr;
}

// ---- Render affected-stocks list (Exit/Add) for a market ----
function renderAffectedStocks(market, sells, buys) {
  const key = market.toLowerCase().replace(/ /g, '-');
  const rebEl = document.getElementById('mom-' + key + '-rebalance');
  const finishedBtn = document.getElementById('mom-' + key + '-finished-btn');
  if (!rebEl) return;

  let rebHtml = '';
  if (sells.length > 0 || buys.length > 0) {
    rebHtml += '<table class="sp-table"><thead><tr style="background:var(--panel-bg);"><th class="text-left">Symbol</th><th class="text-left">Action</th><th class="text-right">Rank</th><th class="text-right">Exit Price</th></tr></thead><tbody>';
    // Sells first (exit)
    for (const r of sells) {
      rebHtml += '<tr>';
      rebHtml += '<td class="text-left" style="color:var(--text);font-weight:600;">' + r.ticker + '</td>';
      rebHtml += '<td class="text-left" style="color:#e34948;font-weight:600;">Exit</td>';
      rebHtml += '<td class="text-right" style="color:var(--muted-dark);">#' + r.rank + '</td>';
      rebHtml += '<td class="text-right"><input type="number" id="exit-price-' + key + '-' + r.ticker + '" value="' + (r.price || 0) + '" step="any" style="width:70px;padding:2px 4px;font-size:0.72rem;background:var(--surface);color:var(--text);border:1px solid var(--border);border-radius:3px;"></td>';
      rebHtml += '</tr>';
    }
    // Buys (add)
    for (const r of buys) {
      rebHtml += '<tr>';
      rebHtml += '<td class="text-left" style="color:var(--text);font-weight:600;">' + r.ticker + '</td>';
      rebHtml += '<td class="text-left" style="color:#1baf7a;font-weight:600;">Add</td>';
      rebHtml += '<td class="text-right" style="color:var(--muted-dark);">#' + r.rank + '</td>';
      rebHtml += '<td class="text-right" style="color:var(--muted-dark);">—</td>';
      rebHtml += '</tr>';
    }
    rebHtml += '</tbody></table>';
    rebEl.innerHTML = rebHtml;
    if (finishedBtn) finishedBtn.style.display = 'inline-block';
  } else {
    rebEl.innerHTML = '<div style="padding:12px;text-align:center;color:var(--empty-text);">No rebalance needed</div>';
    if (finishedBtn) finishedBtn.style.display = 'none';
  }
}

async function loadSavedMomentumResults(market) {
  const listId = 'mom-' + market.toLowerCase().replace(/ /g, '-') + '-list';
  const rebId = 'mom-' + market.toLowerCase().replace(/ /g, '-') + '-rebalance';
  const listEl = document.getElementById(listId);
  const rebEl = document.getElementById(rebId);
  if (!listEl || !rebEl) return;

  try {
    const res = await fetch('/momentum-snapshot?market=' + encodeURIComponent(market));
    const result = await res.json();
    if (result.ok) {
      updateMomentumDates(market, result.scan_date || null);
      if (result.ranked && result.ranked.length > 0) {
        renderMomentumResults(market, result);
      } else {
        listEl.innerHTML = '<div style="padding: 16px; text-align: center; color: var(--empty-text);">Run scan to load rankings</div>';
        rebEl.innerHTML = '<div style="padding: 16px; text-align: center; color: var(--empty-text);">—</div>';
      }

      // Compute current rebalance-needed (exit/add) from snapshot + current portfolio
      try {
        const rebRes = await fetch('/momentum-rebalance', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ market, top_n: momentumTopN[market], exit_rank: momentumExitRank[market] }),
        });
        const rebResult = await rebRes.json();
        if (rebResult.ok && rebResult.rebalance) {
          const sells = rebResult.rebalance.filter(r => r.action === 'SELL');
          const buys = rebResult.rebalance.filter(r => r.action === 'BUY');

          const key = market.toLowerCase().replace(/ /g, '-');
          const finished = localStorage.getItem('stockpatterns-mom-finished-' + key);
          const finishedBtn = document.getElementById('mom-' + key + '-finished-btn');

          if (finished && finishedBtn) {
            // Already marked finished — hide button and list
            finishedBtn.style.display = 'none';
            document.getElementById('mom-' + key + '-rebalance').innerHTML = '';
          } else {
            renderAffectedStocks(market, sells, buys);
          }
        }
      } catch (e) {
        console.warn('Could not compute rebalance-needed for ' + market + ':', e.message);
      }

      // Restore pending rebalance state from localStorage (survives page reloads until Rebalance Finished is clicked)
      const key = market.toLowerCase().replace(/ /g, '-');
      const finishedBtn2 = document.getElementById('mom-' + key + '-finished-btn');
      const pendingRaw = localStorage.getItem('stockpatterns-mom-pending-' + key);
      const finished2 = localStorage.getItem('stockpatterns-mom-finished-' + key);
      if (!finished2 && pendingRaw && finishedBtn2) {
        try {
          const pending = JSON.parse(pendingRaw);
          renderAffectedStocks(market, pending.sells || [], pending.buys || []);
        } catch (e) {
          console.warn('Could not restore pending rebalance state:', e.message);
        }
      }
    }
  } catch (e) {
    console.warn('Could not load saved momentum results for ' + market + ':', e.message);
  }
}

// ============ Momentum Scan Definitions (data-driven) ============
// Scan definitions live in data/momentum_scans.json and are rendered as a
// table on the Momentum page. Each scan has its own isolated results.

async function loadMomentumScans() {
  try {
    const [scansRes, listsRes, wlRes] = await Promise.all([
      fetch('/momentum-scans'),
      fetch('/symbol-lists'),
      fetch('/watchlist/lists'),
    ]);
    const scansData = await scansRes.json();
    momentumScans = scansData.ok && scansData.scans ? Object.values(scansData.scans) : [];
    // Backfill last_run for scans that have saved snapshot data but no
    // last_run recorded (e.g. scans run before this field was tracked).
    for (const s of momentumScans) {
      if (!s.last_run) {
        try {
          const snapRes = await fetch('/momentum-snapshot?scan_key=' + encodeURIComponent(s.key));
          const snap = await snapRes.json();
          if (snap.ok && Array.isArray(snap.ranked) && snap.ranked.length > 0) {
            s.last_run = snap.scan_date || new Date().toISOString().split('T')[0];
            // Persist back to server so it survives future reloads.
            try {
              await fetch('/momentum-scans', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ scan: s }),
              });
            } catch (e) {
              console.warn('Could not persist backfilled last_run for ' + s.key + ':', e.message);
            }
          }
        } catch (e) {
          console.warn('Could not check saved data for ' + s.key + ':', e.message);
        }
      }
    }
    momentumSymbolLists = [];
    if (listsRes.ok) {
      const listsData = await listsRes.json();
      momentumSymbolLists = listsData.lists || [];
    }
    momentumWatchlists = [];
    if (wlRes.ok) {
      const wlData = await wlRes.json();
      const lists = wlData.lists || {};
      momentumWatchlists = Object.keys(lists);
    }
    renderMomentumScansTable();
    const status = document.getElementById('momentum-scans-status');
    if (status) status.textContent = momentumScans.length + ' scan' + (momentumScans.length !== 1 ? 's' : '') + ' defined';
    // Restore previously selected scan from localStorage, else auto-select first.
    // Only keep it if that scan still exists (it may have been deleted).
    if (!momentumSelectedScanKey) {
      const savedKey = localStorage.getItem('momentum-selected-scan-key');
      if (savedKey && momentumScans.some(s => s.key === savedKey)) {
        momentumSelectedScanKey = savedKey;
      } else if (momentumScans.length > 0) {
        momentumSelectedScanKey = momentumScans[0].key;
      }
    }
    if (momentumSelectedScanKey) {
      renderMomentumScanResults(momentumSelectedScanKey);
    }
  } catch (e) {
    console.error('loadMomentumScans error:', e);
    const status = document.getElementById('momentum-scans-status');
    if (status) status.textContent = 'Error loading scans.';
  }
}

function renderMomentumScansTable() {
  const tbody = document.getElementById('momentum-scans-body');
  const empty = document.getElementById('momentum-scans-empty');
  if (!tbody) return;
  tbody.innerHTML = '';
  if (!momentumScans || momentumScans.length === 0) {
    if (empty) empty.style.display = 'block';
    return;
  }
  if (empty) empty.style.display = 'none';
  for (const s of momentumScans) {
    const sourceLabel = s.source_type === 'watchlist'
      ? 'Watchlist: ' + escapeHtml(s.watchlist || '-')
      : (s.symbol_list ? escapeHtml(s.symbol_list) : 'Default (full market)');
    const keyAttr = jsAttrString(s.key);
    const nameAttr = jsAttrString(s.name || s.key);
    const row = document.createElement('tr');
    row.style.borderBottom = '1px solid var(--border-light)';
    row.innerHTML = `
      <td style="padding: 10px 12px; color: var(--text); font-weight: 500;">${escapeHtml(s.name || s.key)}</td>
      <td style="padding: 10px 12px; color: var(--text);">${escapeHtml(s.market || '-')}</td>
      <td style="padding: 10px 12px; color: var(--text); font-size:0.8rem;">${sourceLabel}</td>
      <td style="padding: 10px 12px; color: var(--text); font-size:0.82rem; font-family: monospace;">${escapeHtml(s.benchmark || '-')}</td>
      <td style="padding: 10px 12px; text-align: right; color: var(--text);">${s.top_n != null ? s.top_n : '-'}</td>
      <td style="padding: 10px 12px; text-align: right; color: var(--text);">${s.exit_rank != null ? s.exit_rank : '-'}</td>
      <td style="padding: 10px 12px; text-align: right; color: var(--text); font-size:0.82rem;">${s.capital != null ? s.capital : '-'}</td>
      <td style="padding: 10px 12px; text-align: right; color: var(--text); font-size:0.82rem;">${s.minQty != null ? s.minQty : '-'}</td>
      <td style="padding: 10px 12px; text-align: center; color: var(--text);">
        ${s.sector_perf ? 'Y' : 'N'}
      </td>
      <td style="padding: 10px 12px; color: var(--muted-dark); font-size:0.8rem;">${escapeHtml(s.frequency || 'Monthly')}</td>
      <td style="padding: 10px 12px; color: var(--muted-dark); font-size:0.8rem;">${s.last_run ? formatDateShort(s.last_run) : '—'}</td>
      <td style="padding: 10px 12px; text-align: center;">
        <input type="checkbox" id="momforce-${s.key}" ${s.force_rerun ? 'checked' : ''} class="sp-checkbox" onchange="setForceRerun('${keyAttr}', this.checked)">
      </td>
      <td style="padding: 10px 12px; text-align: center;">
        <button class="scan-btn" onclick="runMomentumScanDef('${keyAttr}', document.getElementById('momforce-${s.key}').checked)" style="padding:4px 10px;font-size:0.78rem;">${!s.last_run || s.force_rerun === true ? 'Run' : 'View'}</button>
      </td>
      <td style="padding: 10px 12px; text-align: center;">
        <button class="scan-btn" onclick="openEditMomentumScanModal('${keyAttr}')" style="padding:3px 8px;font-size:0.72rem;opacity:0.9;">✎ Edit</button>
        <button class="scan-btn" onclick="deleteMomentumScan('${keyAttr}')" style="padding:3px 8px;font-size:0.72rem;opacity:0.6;color:#e34948;">🗑</button>
      </td>
    `;
    tbody.appendChild(row);
  }
  if (momentumSelectedScanKey) {
    renderMomentumScanResults(momentumSelectedScanKey);
  }
}

function setForceRerun(key, checked) {
  for (const s of momentumScans) {
    if (s.key === key) {
      s.force_rerun = checked === true;
      // Persist force_rerun back to the server so it survives reloads.
      try {
        fetch('/momentum-scans', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ scan: s }),
        }).catch(() => {}); // fire-and-forget; UI already reflects the toggle
      } catch (e) {
        console.warn('Could not persist force_rerun:', e.message);
      }
      break;
    }
  }
  // Re-render so the Run/View button label updates immediately.
  renderMomentumScansTable();
}

async function momentumScanHasSavedData(key) {
  try {
    const res = await fetch('/momentum-snapshot?scan_key=' + encodeURIComponent(key));
    const snap = await res.json();
    return snap.ok && Array.isArray(snap.ranked) && snap.ranked.length > 0;
  } catch (e) {
    console.warn('Could not check saved data for ' + key + ':', e.message);
    return false;
  }
}

async function runMomentumScanDef(key, forceReRun) {
  if (!key) return;
  const scan = momentumScans.find(s => s.key === key);
  if (!scan) return;

  // If force re-run is not checked, show the existing saved result without
  // launching a subprocess. But if no data exists yet, run the scan anyway.
  if (!forceReRun) {
    const hasData = await momentumScanHasSavedData(key);
    if (hasData) {
      momentumSelectedScanKey = key;
      // Persist the selected scan so it survives reloads (matches the force-re-run path below).
      try { localStorage.setItem('momentum-selected-scan-key', key); } catch (e) {}
      renderMomentumScanResults(key);
      return;
    }
    // No saved data — run the scan regardless of the checkbox.
  }

  const listEl = document.getElementById('momentum-results-container');
  if (listEl) {
    listEl.innerHTML = '<div style="padding: 24px; text-align: center; color: var(--text);">Running scan "' + escapeHtml(scan.name || key) + '"…</div>';
  }
  const status = document.getElementById('momentum-scans-status');
  if (status) status.textContent = 'Running ' + escapeHtml(scan.name || key) + '…';

  try {
    const res = await fetch('/run-momentum-scan', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        scan_key: key,
        market: scan.market,
        top_n: scan.top_n,
        exit_rank: scan.exit_rank,
        sector_perf: !!scan.sector_perf,
      }),
    });
    const result = await res.json();
    if (!result.ok) {
      if (listEl) {
        listEl.innerHTML = '<div style="padding: 24px; text-align: center; color: #e34948;">Scan failed: ' + escapeHtml(result.error || 'unknown error') + '</div>';
      }
      console.error('Momentum scan output:', result.output);
      return;
    }
    momentumSelectedScanKey = key;
    // Persist the selected scan so it survives reloads.
    try { localStorage.setItem('momentum-selected-scan-key', key); } catch (e) {}
    // Record last run on the scan definition
    scan.last_run = result.scan_date || new Date().toISOString().split('T')[0];
    scan.force_rerun = false;
    // Persist last_run / force_rerun back to the server so they survive reloads.
    try {
      await fetch('/momentum-scans', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ scan }),
      });
    } catch (e) {
      console.warn('Could not persist scan definition after run:', e.message);
    }
    renderMomentumScansTable();
    renderMomentumScanResults(key, result);
    if (status) status.textContent = 'Scan complete: ' + escapeHtml(scan.name || key);
  } catch (e) {
    console.error('runMomentumScanDef error:', e);
    if (listEl) {
      listEl.innerHTML = '<div style="padding: 24px; text-align: center; color: #e34948;">Scan error: ' + escapeHtml(e.message) + '</div>';
    }
    if (status) status.textContent = 'Scan error.';
  }
}

// Per-scan-key sort state + cached ranked data for the momentum results panel,
// so re-sorting never needs to re-fetch or re-run the scan.
let momentumScanResultsSort = {};   // keyed by scan key -> { column, direction }
let momentumScanLastRanked = {};    // keyed by scan key -> { ranked, scanDate, totalRanked }

async function renderMomentumScanResults(key, freshResult) {
  const container = document.getElementById('momentum-results-container');
  const titleEl = document.getElementById('momentum-results-title');
  if (!container) return;
  const scan = momentumScans.find(s => s.key === key);
  const displayName = scan ? (scan.name || key) : key;
  if (titleEl) titleEl.textContent = 'Results — ' + escapeHtml(displayName);

  // Create Portfolio button beside the results heading
  let createBtn = document.getElementById('momentum-create-portfolio-btn');
  if (!createBtn) {
    createBtn = document.createElement('button');
    createBtn.id = 'momentum-create-portfolio-btn';
    createBtn.className = 'scan-btn';
    createBtn.style.marginLeft = '12px';
    createBtn.style.fontSize = '0.78rem';
    createBtn.style.padding = '4px 10px';
    titleEl.parentElement.appendChild(createBtn);
  }
  // Always rebind so clicking creates a portfolio for the currently-viewed scan
  // (not whichever scan happened to be rendered first).
  createBtn.onclick = function() { createPortfolioFromMomentumScan(key, displayName); };
  createBtn.textContent = 'Create Portfolio';

  // Rebalance button beside the results heading — shown only when a mismatch exists
  let rebalanceBtn = document.getElementById('momentum-rebalance-btn');
  if (!rebalanceBtn) {
    rebalanceBtn = document.createElement('button');
    rebalanceBtn.id = 'momentum-rebalance-btn';
    rebalanceBtn.className = 'scan-btn';
    rebalanceBtn.style.marginLeft = '8px';
    rebalanceBtn.style.fontSize = '0.78rem';
    rebalanceBtn.style.padding = '4px 10px';
    titleEl.parentElement.appendChild(rebalanceBtn);
  }
  rebalanceBtn.onclick = function() { rebalancePortfolioFromMomentumScan(key, displayName); };
  rebalanceBtn.textContent = 'Rebalance';
  rebalanceBtn.style.display = 'none';

  let ranked = [];
  let scanDate = null;
  let totalRanked = 0;

  if (freshResult && freshResult.ok) {
    ranked = freshResult.ranked || [];
    scanDate = freshResult.scan_date;
    totalRanked = freshResult.total_ranked || ranked.length;
    momentumScanLastRanked[key] = { ranked, scanDate, totalRanked };
  } else {
    // Reuse cached ranked data when re-sorting, otherwise load the saved snapshot
    // without re-running the scan.
    const cached = momentumScanLastRanked[key];
    if (cached) {
      ranked = cached.ranked;
      scanDate = cached.scanDate;
      totalRanked = cached.totalRanked;
    } else {
      try {
        const res = await fetch('/momentum-snapshot?scan_key=' + encodeURIComponent(key));
        const snap = await res.json();
        if (snap.ok) {
          ranked = snap.ranked || [];
          scanDate = snap.scan_date;
          totalRanked = snap.total_ranked || ranked.length;
          momentumScanLastRanked[key] = { ranked, scanDate, totalRanked };
        }
      } catch (e) {
        console.warn('Could not load momentum snapshot for ' + key + ':', e.message);
      }
    }
  }

  if (!ranked || ranked.length === 0) {
    container.innerHTML = '<div style="padding: 40px; text-align: center; color: var(--muted-dark);"><div style="font-size:0.9rem;">No results yet</div><div style="font-size:0.72rem;margin-top:6px;">Enable "Force Re-run" and click Run to scan "' + escapeHtml(displayName) + '".</div></div>';
    return;
  }

  const topN = scan && scan.top_n != null ? scan.top_n : ranked.length;

  // Compute mismatch to decide whether to show the Rebalance button.
  // Exit candidates: held stocks not in ranked list or ranked above exit_rank.
  // Add candidates: top-N ranked stocks not currently held.
  (async function() {
    try {
      const res = await fetch('/portfolio-holdings?portfolio=' + encodeURIComponent(displayName));
      const holdingsRes = await res.json();
      const held = (holdingsRes.ok && holdingsRes.holdings) || [];
      const heldTickers = new Set(held.map(h => h.ticker).filter(Boolean));
      const exitRank = scan && scan.exit_rank != null ? scan.exit_rank : 15;
      let hasMismatch = false;
      for (const h of held) {
        const r = ranked.find(x => x.ticker === h.ticker);
        const rank = r ? r.rank : null;
        if (rank === null || rank > exitRank) { hasMismatch = true; break; }
      }
      if (!hasMismatch) {
        for (var i = 0; i < Math.min(topN, ranked.length); i++) {
          if (!heldTickers.has(ranked[i].ticker)) { hasMismatch = true; break; }
        }
      }
      rebalanceBtn.style.display = hasMismatch ? 'inline-block' : 'none';
    } catch (e) {
      console.warn('Could not compute rebalance mismatch for ' + key + ':', e.message);
      rebalanceBtn.style.display = 'none';
    }
  })();

  // Resolve / default the sort state for this scan.
  var sortState = momentumScanResultsSort[key];
  if (!sortState) {
    sortState = { column: 'rank', direction: 'asc' };
    momentumScanResultsSort[key] = sortState;
  }

  // Take Top N first (per settings), then sort within that list only.
  var kid = String(key).replace(/[^a-zA-Z0-9_-]/g, '_');
  var topRanked = ranked.slice(0, topN).sort(function(a, b) {
    var va = getMomentumScanResultSortValue(a, sortState.column);
    var vb = getMomentumScanResultSortValue(b, sortState.column);
    var cmp = va < vb ? -1 : va > vb ? 1 : 0;
    if (sortState.direction === 'desc') cmp = -cmp;
    return cmp;
  });

  let html = '<table class="sp-table"><thead><tr style="background:var(--panel-bg);">' +
    '<th class="text-left sortable" onclick="sortMomentumScanResults(\'' + jsAttrString(key) + '\', \'rank\')" style="cursor:pointer;width:50px;"># <span id="moms-sort-' + kid + '-rank"></span></th>' +
    '<th class="text-left sortable" onclick="sortMomentumScanResults(\'' + jsAttrString(key) + '\', \'symbol\')" style="cursor:pointer;">Symbol <span id="moms-sort-' + kid + '-symbol"></span></th>' +
    '<th class="text-left sortable" onclick="sortMomentumScanResults(\'' + jsAttrString(key) + '\', \'name\')" style="cursor:pointer;">Name <span id="moms-sort-' + kid + '-name"></span></th>' +
    '<th class="text-right sortable" onclick="sortMomentumScanResults(\'' + jsAttrString(key) + '\', \'score\')" style="cursor:pointer;">Score <span id="moms-sort-' + kid + '-score"></span></th>' +
    '<th class="text-right sortable" onclick="sortMomentumScanResults(\'' + jsAttrString(key) + '\', \'close\')" style="cursor:pointer;">Close <span id="moms-sort-' + kid + '-close"></span></th>' +
    '<th class="text-right sortable" onclick="sortMomentumScanResults(\'' + jsAttrString(key) + '\', \'return_1m\')" style="cursor:pointer;">1M <span id="moms-sort-' + kid + '-return_1m"></span></th>' +
    '<th class="text-right sortable" onclick="sortMomentumScanResults(\'' + jsAttrString(key) + '\', \'return_3m\')" style="cursor:pointer;">3M <span id="moms-sort-' + kid + '-return_3m"></span></th>' +
    '<th class="text-right sortable" onclick="sortMomentumScanResults(\'' + jsAttrString(key) + '\', \'return_6m\')" style="cursor:pointer;">6M <span id="moms-sort-' + kid + '-return_6m"></span></th>' +
    '</tr></thead><tbody>';
  for (var i = 0; i < topRanked.length; i++) {
    const r = topRanked[i];
    const r1m = r.return_1m != null ? ((r.return_1m * 100).toFixed(1) + '%') : '-';
    const r3m = r.return_3m != null ? ((r.return_3m * 100).toFixed(1) + '%') : '-';
    const r6m = r.return_6m != null ? ((r.return_6m * 100).toFixed(1) + '%') : '-';
    var info = industryMap ? industryMap.get(r.ticker) : null;
    var name = (info && info.name) ? info.name : '-';
    html += '<tr>';
    html += '<td class="text-left" style="color:var(--muted-dark);font-weight:600;">' + (i + 1) + '</td>';
    html += '<td class="text-left" style="color:var(--text);font-weight:600;">' + escapeHtml(r.ticker) + '</td>';
    html += '<td class="text-left" style="color:var(--text);">' + escapeHtml(name) + '</td>';
    html += '<td class="text-right" style="color:var(--text);">' + (r.momentum_score != null ? r.momentum_score.toFixed(1) : '-') + '</td>';
    html += '<td class="text-right" style="color:var(--text);">' + (r.price != null ? r.price.toFixed(2) : '-') + '</td>';
    html += '<td class="text-right" style="color:var(--muted-dark);">' + r1m + '</td>';
    html += '<td class="text-right" style="color:var(--muted-dark);">' + r3m + '</td>';
    html += '<td class="text-right" style="color:var(--muted-dark);">' + r6m + '</td>';
    html += '</tr>';
  }
  html += '</tbody></table>';
  html += '<div style="margin-top:8px;font-size:0.72rem;color:var(--muted-dark);">Scanned ' + totalRanked + ' symbols • Top ' + topN + ' shown' + (scanDate ? ' • ' + formatDateShort(scanDate) : '') + '</div>';
  container.innerHTML = html;

  renderMomentumScanResultsSortIndicator(key);
}

function renderMomentumScanResultsSortIndicator(key) {
  var kid = String(key).replace(/[^a-zA-Z0-9_-]/g, '_');
  var sortState = momentumScanResultsSort[key];
  if (!sortState) return;
  ['rank', 'symbol', 'name', 'score', 'close', 'return_1m', 'return_3m', 'return_6m'].forEach(function(col) {
    var el = document.getElementById('moms-sort-' + kid + '-' + col);
    if (!el) return;
    if (sortState.column === col) {
      el.textContent = sortState.direction === 'asc' ? ' ▲' : ' ▼';
      el.style.color = 'var(--accent)';
    } else {
      el.textContent = '';
    }
  });
}

function sortMomentumScanResults(key, column) {
  var sortState = momentumScanResultsSort[key];
  if (!sortState) {
    sortState = { column: 'rank', direction: 'asc' };
    momentumScanResultsSort[key] = sortState;
  }
  if (sortState.column === column) {
    sortState.direction = sortState.direction === 'asc' ? 'desc' : 'asc';
  } else {
    sortState.column = column;
    sortState.direction = 'asc';
  }
  renderMomentumScanResultsSortIndicator(key);
  renderMomentumScanResults(key);
}

function getMomentumScanResultSortValue(r, col) {
  switch (col) {
    case 'rank': return r.rank != null ? parseFloat(r.rank) : 0;
    case 'symbol': return (r.ticker || '').toUpperCase();
    case 'name': {
      var info = industryMap ? industryMap.get(r.ticker) : null;
      return (info && info.name) ? info.name.toUpperCase() : (r.ticker || '').toUpperCase();
    }
    case 'score': return r.momentum_score != null ? parseFloat(r.momentum_score) : Infinity;
    case 'close': return r.price != null ? parseFloat(r.price) : Infinity;
    case 'return_1m': return r.return_1m != null ? parseFloat(r.return_1m) : Infinity;
    case 'return_3m': return r.return_3m != null ? parseFloat(r.return_3m) : Infinity;
    case 'return_6m': return r.return_6m != null ? parseFloat(r.return_6m) : Infinity;
    default: return '';
  }
}

// ---- Create Portfolio from Momentum Scan results ----

async function createPortfolioFromMomentumScan(key, scanName) {
  // Look up the scan definition
  const scan = momentumScans.find(s => s.key === key);
  if (!scan) { alert('Scan not found: ' + key); return; }

  // Fetch momentum snapshot (reuse cached ranked data if available)
  let ranked = [];
  const cached = momentumScanLastRanked[key];
  if (cached && cached.ranked) {
    ranked = cached.ranked;
  } else {
    try {
      const res = await fetch('/momentum-snapshot?scan_key=' + encodeURIComponent(key));
      const snap = await res.json();
      if (snap.ok && Array.isArray(snap.ranked)) {
        ranked = snap.ranked;
      }
    } catch (e) {
      alert('Failed to load momentum results: ' + e.message);
      return;
    }
  }

  if (!ranked || ranked.length === 0) {
    alert('No momentum results to create a portfolio from.');
    return;
  }

  const topN = scan.top_n || ranked.length;
  const today = new Date().toISOString().slice(0, 10);
  const capital = momentumCapital[key] || '';

  // Capital/Trade is required to calculate buy quantity
  if (!scan.capital && !capital) {
    alert('Capital/Trade is not defined for this scan. Please set it in the scan definition.');
    return;
  }

  // Build buys array from Top N ranked stocks
  const buys = [];
  for (var i = 0; i < Math.min(topN, ranked.length); i++) {
    const r = ranked[i];
    const price = r.price != null ? parseFloat(r.price) : 0;
    // Use per-scan Capital/Trade (scan.capital) if configured, else global momentumCapital[key].
    const scanCapital = scan.capital != null ? scan.capital : capital;
    const minQty = scan.minQty != null ? parseFloat(scan.minQty) : null;
    let quantity;
    if (minQty != null && minQty > 0) {
      // Whole shares: buy at least the configured minimum qty (e.g. 1).
      quantity = Math.max(minQty, Math.floor(scanCapital / price));
    } else {
      // No minimum (empty or 0): fractional buying — buy whatever the capital affords.
      quantity = scanCapital / price;
    }
    const info = industryMap ? industryMap.get(r.ticker) : null;
    const name = (info && info.name) ? info.name : '-';
    buys.push({
      ticker: r.ticker,
      rank: r.rank,
      price: price,
      quantity: quantity,
      portfolio: scanName,
      name: name,
      score: r.momentum_score != null ? parseFloat(r.momentum_score) : null,
      return_1m: r.return_1m != null ? parseFloat(r.return_1m) : null,
      return_3m: r.return_3m != null ? parseFloat(r.return_3m) : null,
      return_6m: r.return_6m != null ? parseFloat(r.return_6m) : null,
    });
  }

  // Step 1: Create the portfolio entry (keyed by scan name)
  try {
    const res = await fetch('/portfolio-create', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: scanName }),
    });
    const result = await res.json();
    if (!result.ok) {
      if (!(result.error && result.error.includes('already exists'))) {
        alert('Failed to create portfolio: ' + (result.error || 'unknown'));
        return;
      }
      // Portfolio exists: only fill it if it is still empty. Otherwise the
      // new Top N would be added on top of the current holdings.
      let held = 0;
      try {
        const hr = await fetch('/portfolio-holdings?portfolio=' + encodeURIComponent(scanName));
        const hj = await hr.json();
        held = (hj.ok && Array.isArray(hj.holdings)) ? hj.holdings.length : 0;
      } catch (e) {
        alert('Could not check existing portfolio: ' + e.message);
        return;
      }
      if (held > 0) {
        alert('Portfolio "' + scanName + '" already exists with ' + held +
              ' holdings. Use Rebalance to update it, or delete it on the Portfolio page first.');
        return;
      }
    }
  } catch (e) {
    alert('Create portfolio error: ' + e.message);
    return;
  }

  // Step 2: Add holdings under the scan-name key
  try {
    const res = await fetch('/portfolio', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        market: scan.market,
        portfolio_name: scanName,
        buys: buys,
        sells: [],
        date: today,
        capital: capital,
      }),
    });
    const result = await res.json();
    if (!result.ok) {
      alert('Failed to add holdings: ' + (result.error || 'unknown'));
      return;
    }
  } catch (e) {
    alert('Add holdings error: ' + e.message);
    return;
  }

  // Success
  showToast('Portfolio "' + escapeHtml(scanName) + '" created with ' + buys.length + ' holdings', 'success');
  // Refresh portfolio dropdowns so the new portfolio is visible
  try { loadPortfoliosIntoDropdown(); } catch (e) {}
  try { loadPortfolioFilterOptions(); } catch (e) {}
}

// ---- Rebalance Portfolio from Momentum Scan results ----

function _rebalanceTickerId(ticker) {
  return 'reb-exit-price-' + String(ticker).replace(/[^a-zA-Z0-9_-]/g, '_');
}

async function rebalancePortfolioFromMomentumScan(key, scanName) {
  // Look up the scan definition
  const scan = momentumScans.find(s => s.key === key);
  if (!scan) { alert('Scan not found: ' + key); return; }

  // Fetch momentum snapshot (reuse cached ranked data if available)
  let ranked = [];
  const cached = momentumScanLastRanked[key];
  if (cached && cached.ranked) {
    ranked = cached.ranked;
  } else {
    try {
      const res = await fetch('/momentum-snapshot?scan_key=' + encodeURIComponent(key));
      const snap = await res.json();
      if (snap.ok && Array.isArray(snap.ranked)) {
        ranked = snap.ranked;
      }
    } catch (e) {
      alert('Failed to load momentum results: ' + e.message);
      return;
    }
  }

  if (!ranked || ranked.length === 0) {
    alert('No momentum results to rebalance against.');
    return;
  }

  const topN = scan.top_n || ranked.length;
  const exitRank = scan.exit_rank || 15;
  const today = new Date().toISOString().slice(0, 10);
  const capital = momentumCapital[key] || '';
  const isIndian = marketCountry(scan.market) === "India";

  // Get current holdings for this portfolio
  let held = [];
  try {
    const res = await fetch('/portfolio-holdings?portfolio=' + encodeURIComponent(scanName));
    const holdingsRes = await res.json();
    if (holdingsRes.ok && Array.isArray(holdingsRes.holdings)) {
      held = holdingsRes.holdings;
    }
  } catch (e) {
    alert('Failed to load current portfolio holdings: ' + e.message);
    return;
  }

  // Build rank map / price map from ranked list (strip .NS/.BO suffixes)
  const rankMap = {};
  const priceMap = {};
  for (const r of ranked) {
    const tk = String(r.ticker).replace(".NS", "").replace(".BO", "");
    rankMap[tk] = r.rank;
    priceMap[tk] = r.price != null ? r.price : 0;
  }

  // Determine exit candidates: held stocks with rank None or > exit_rank
  const sells = [];
  for (const h of held) {
    const tk = String(h.ticker).replace(".NS", "").replace(".BO", "");
    const rank = rankMap[tk];
    if (rank === null || rank === undefined || rank > exitRank) {
      sells.push({ ticker: h.ticker, rank: rank, price: priceMap[tk] || h.buy_price || 0 });
    }
  }

  // Determine add candidates: same count as sells (1:1 replacement),
  // next-best Top-N ranked stocks not currently held.
  const heldTickers = new Set(held.map(h => h.ticker));
  const buys = [];
  for (var i = 0; i < Math.min(topN, ranked.length) && buys.length < sells.length; i++) {
    const r = ranked[i];
    if (!heldTickers.has(r.ticker)) {
      const price = r.price != null ? parseFloat(r.price) : 0;
      const quantity = Math.max(1, Math.floor(15000 / price));
      buys.push({
        ticker: r.ticker,
        rank: r.rank,
        price: price,
        quantity: quantity,
        portfolio: scanName,
      });
    }
  }

  if (sells.length === 0 && buys.length === 0) {
    showToast('No rebalance needed for "' + escapeHtml(scanName) + '"', 'info');
    return;
  }

  // Build the exit-price modal
  const modalId = 'momentum-rebalance-modal';
  let modal = document.getElementById(modalId);
  if (!modal) {
    modal = document.createElement('div');
    modal.id = modalId;
    modal.className = 'modal-overlay';
    document.body.appendChild(modal);
  }

  let sellHtml = '';
  for (const s of sells) {
    var inputId = _rebalanceTickerId(s.ticker);
    sellHtml += '<div style="display:flex;justify-content:space-between;gap:12px;padding:8px 0;border-bottom:1px solid var(--border-light);">';
    sellHtml += '<div style="flex:1;color:var(--text);font-weight:600;">' + escapeHtml(s.ticker) + '</div>';
    sellHtml += '<div style="color:var(--muted-dark);font-size:0.72rem;">Exit rank: ' + (s.rank != null ? s.rank : '—') + '</div>';
    sellHtml += '<div style="width:120px;"><input type="number" id="' + inputId + '" value="' + (s.price || 0) + '" step="any" min="0" style="width:100%;padding:4px;font-size:0.78rem;" placeholder="Exit price"></div>';
    sellHtml += '</div>';
  }

  let buyHtml = '';
  for (const b of buys) {
    buyHtml += '<div style="display:flex;justify-content:space-between;gap:12px;padding:8px 0;border-bottom:1px solid var(--border-light);color:var(--muted-dark);">';
    buyHtml += '<div style="flex:1;color:#1baf7a;font-weight:600;">+ ' + escapeHtml(b.ticker) + '</div>';
    buyHtml += '<div style="color:var(--muted-dark);font-size:0.72rem;">Rank #' + (b.rank != null ? b.rank : '—') + ' • Qty ' + b.quantity + '</div>';
    buyHtml += '</div>';
  }

  modal.innerHTML = '<div class="modal" style="max-width:720px;width:90vw;">' +
    '<div class="modal-header">' +
    '<div class="modal-title">Rebalance Portfolio — ' + escapeHtml(scanName) + '</div>' +
    '<button class="modal-close" onclick="closeMomentumRebalanceModal()">×</button>' +
    '</div>' +
    '<div class="modal-body" style="padding:24px;">' +
    (sells.length > 0 ? ('<div style="margin-bottom:16px;"><div style="font-size:0.7rem;color:var(--muted-dark);text-transform:uppercase;margin-bottom:8px;">Exit stocks (enter close price)</div>' + sellHtml + '</div>') : '') +
    (buys.length > 0 ? ('<div style="margin-bottom:16px;"><div style="font-size:0.7rem;color:var(--muted-dark);text-transform:uppercase;margin-bottom:8px;">Add stocks (Top ' + topN + ')</div>' + buyHtml + '</div>') : '') +
    '</div>' +
    '<div class="modal-footer">' +
    '<button class="btn btn-secondary" onclick="closeMomentumRebalanceModal()">Cancel</button>' +
    '<button class="scan-btn" onclick="saveMomentumRebalance(\'' + jsAttrString(key) + '\', \'' + jsAttrString(scanName) + '\')" style="background:var(--accent);border-color:var(--accent);color:white;">Save Rebalance</button>' +
    '</div>' +
    '</div>';

  modal.style.display = 'flex';
  modal.onclick = function(e) { if (e.target === modal) closeMomentumRebalanceModal(); };
}

function closeMomentumRebalanceModal() {
  const modal = document.getElementById('momentum-rebalance-modal');
  if (modal) modal.style.display = 'none';
}

async function saveMomentumRebalance(key, scanName) {
  const scan = momentumScans.find(s => s.key === key);
  if (!scan) { alert('Scan not found: ' + key); return; }

  // Re-fetch snapshot + holdings to compute fresh mismatch
  let ranked = [];
  const cached = momentumScanLastRanked[key];
  if (cached && cached.ranked) ranked = cached.ranked;
  else {
    try {
      const res = await fetch('/momentum-snapshot?scan_key=' + encodeURIComponent(key));
      const snap = await res.json();
      if (snap.ok && Array.isArray(snap.ranked)) ranked = snap.ranked;
    } catch (e) { alert('Failed to load momentum results: ' + e.message); return; }
  }

  let held = [];
  try {
    const res = await fetch('/portfolio-holdings?portfolio=' + encodeURIComponent(scanName));
    const holdingsRes = await res.json();
    if (holdingsRes.ok && Array.isArray(holdingsRes.holdings)) held = holdingsRes.holdings;
  } catch (e) { alert('Failed to load holdings: ' + e.message); return; }

  const topN = scan.top_n || ranked.length;
  const exitRank = scan.exit_rank || 15;
  const today = new Date().toISOString().slice(0, 10);

  // Build rank map
  const rankMap = {};
  for (const r of ranked) {
    const tk = String(r.ticker).replace(".NS", "").replace(".BO", "");
    rankMap[tk] = r.rank;
  }

  // Collect exit prices from modal inputs
  const sells = [];
  const heldTickers = new Set(held.map(h => h.ticker));
  for (const h of held) {
    const tk = String(h.ticker).replace(".NS", "").replace(".BO", "");
    const rank = rankMap[tk];
    if (rank === null || rank === undefined || rank > exitRank) {
      var inputId = _rebalanceTickerId(h.ticker);
      const input = document.getElementById(inputId);
      const exitPrice = input ? parseFloat(input.value) : 0;
      sells.push({ ticker: h.ticker, rank: rank, price: exitPrice });
    }
  }

  // Build buys: same count as sells (1:1 replacement),
  // top-N ranked stocks not held, qty = int(15000 / price)
  const buys = [];
  for (var i = 0; i < Math.min(topN, ranked.length) && buys.length < sells.length; i++) {
    const r = ranked[i];
    if (!heldTickers.has(r.ticker)) {
      const price = r.price != null ? parseFloat(r.price) : 0;
      const quantity = Math.max(1, Math.floor(15000 / price));
      buys.push({
        ticker: r.ticker,
        rank: r.rank,
        price: price,
        quantity: quantity,
        portfolio: scanName,
      });
    }
  }

  if (sells.length === 0 && buys.length === 0) {
    closeMomentumRebalanceModal();
    showToast('No rebalance needed for "' + escapeHtml(scanName) + '"', 'info');
    return;
  }

  // Apply rebalance via POST /portfolio
  try {
    const res = await fetch('/portfolio', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        market: scan.market,
        portfolio_name: scanName,
        buys: buys,
        sells: sells,
        date: today,
        capital: capital,
      }),
    });
    const result = await res.json();
    if (!result.ok) {
      alert('Rebalance failed: ' + (result.error || 'unknown'));
      return;
    }
  } catch (e) {
    alert('Rebalance error: ' + e.message);
    return;
  }

  closeMomentumRebalanceModal();
  showToast('Portfolio "' + escapeHtml(scanName) + '" rebalanced: ' + buys.length + ' buys, ' + sells.length + ' sells', 'success');
  try { loadPortfoliosIntoDropdown(); } catch (e) {}
  try { loadPortfolioFilterOptions(); } catch (e) {}
  // Re-render to refresh button visibility
  renderMomentumScanResults(key);
}

// ---- Modal: Define / Edit Scan ----

function openMomentumScanModal() {
  const modal = document.getElementById('momentumScanModal');
  if (modal) {
    modal.classList.add('open');
    modal.style.display = 'flex';
    modal.onclick = function (e) {
      if (e.target === modal) closeMomentumScanModal();
    };
  }
  document.getElementById('momentumScanKey').value = '';
  document.getElementById('momentumScanModalTitle').textContent = 'Define Momentum Scan';
  document.getElementById('momentumScanForm').reset();
  document.getElementById('momentumScanName').value = '';
  document.getElementById('momentumScanName').readOnly = false;
  document.getElementById('momentumScanName').title = '';
  document.getElementById('momentumScanName').style.color = '';
  document.getElementById('momentumScanMarket').value = defaultMarket("India");
  document.getElementById('momentumScanSourceType').value = 'symbol_list';
  document.getElementById('momentumScanTopN').value = 10;
  document.getElementById('momentumScanExitRank').value = 15;
  document.getElementById('momentumScanCapital').value = '';
  document.getElementById('momentumScanMinQty').value = '';
  document.getElementById('momentumScanSectorPerf').checked = false;
  document.getElementById('momentumScanFrequency').value = 'Monthly';
  populateMomentumScanDropdowns();
  toggleMomentumScanSource();
  // Default benchmark for a new scan based on market
  const bmSel = document.getElementById('momentumScanBenchmark');
  if (bmSel && bmSel.options.length > 0) {
    const market = document.getElementById('momentumScanMarket').value;
    const c = marketCountry(market);
    const defaultByCountry = { India: "^NSEI", US: "^GSPC" };
    let target = (c && defaultByCountry[c]) || bmSel.options[0].value;
    if (!benchmarkLists.some(b => b.ticker === target)) target = bmSel.options[0].value;
    bmSel.value = target;
  }
}

function closeMomentumScanModal() {
  const modal = document.getElementById('momentumScanModal');
  if (modal) {
    modal.classList.remove('open');
    modal.style.display = 'none';
    modal.onclick = null;
  }
}

async function openEditMomentumScanModal(key) {
  const scan = momentumScans.find(s => s.key === key);
  if (!scan) return;
  document.getElementById('momentumScanKey').value = scan.key;
  document.getElementById('momentumScanModalTitle').textContent = 'Edit Momentum Scan';
  document.getElementById('momentumScanName').value = scan.name || '';
  document.getElementById('momentumScanMarket').value = scan.market || defaultMarket("India");
  document.getElementById('momentumScanSourceType').value = scan.source_type || 'symbol_list';
  document.getElementById('momentumScanTopN').value = scan.top_n != null ? scan.top_n : 10;
  document.getElementById('momentumScanExitRank').value = scan.exit_rank != null ? scan.exit_rank : 15;
  document.getElementById('momentumScanCapital').value = scan.capital != null ? scan.capital : '';
  document.getElementById('momentumScanMinQty').value = scan.minQty != null ? scan.minQty : '';
  document.getElementById('momentumScanSectorPerf').checked = !!scan.sector_perf;
  document.getElementById('momentumScanFrequency').value = scan.frequency || 'Monthly';
  populateMomentumScanDropdowns();
  // Restore benchmark after dropdowns are populated (populate resets the select)
  document.getElementById('momentumScanBenchmark').value = scan.benchmark || '';
  // Restore watchlist selection after dropdowns are populated
  document.getElementById('momentumScanWatchlist').value = scan.watchlist || '';
  // Restore symbol list after dropdowns are populated
  document.getElementById('momentumScanSymbolList').value = scan.symbol_list || '';
  toggleMomentumScanSource();
  const modalEl = document.getElementById('momentumScanModal');
  if (modalEl) {
    modalEl.classList.add('open');
    modalEl.style.display = 'flex';
  }

  // Lock Scan Name rename when a portfolio already exists under this scan name.
  // Portfolios are keyed by scan name, so renaming would orphan the portfolio.
  const nameInput = document.getElementById('momentumScanName');
  const portfolioNames = await loadPortfolioNames();
  const hasPortfolio = portfolioNames.includes(scan.name || '');
  if (hasPortfolio) {
    nameInput.readOnly = true;
    nameInput.title = 'Cannot rename — a portfolio exists under this scan name.';
    nameInput.style.color = 'var(--muted-dark)';
  } else {
    nameInput.readOnly = false;
    nameInput.title = '';
    nameInput.style.color = '';
  }
}

function populateMomentumScanDropdowns() {
  // Symbol list dropdown
  const slSel = document.getElementById('momentumScanSymbolList');
  if (slSel) {
    let html = '<option value="">Default (full market)</option>';
    for (const l of momentumSymbolLists) {
      html += '<option value="' + jsAttrString(l.name) + '">' + escapeHtml(l.name) + ' (' + l.count + ')</option>';
    }
    slSel.innerHTML = html;
  }
  // Watchlist dropdown
  const wlSel = document.getElementById('momentumScanWatchlist');
  if (wlSel) {
    let html = '';
    for (const w of momentumWatchlists) {
      html += '<option value="' + jsAttrString(w) + '">' + escapeHtml(w) + '</option>';
    }
    wlSel.innerHTML = html || '<option>(none)</option>';
  }
  // Benchmark dropdown (from benchmark.json via GET /benchmarks)
  const bmSel = document.getElementById('momentumScanBenchmark');
  if (bmSel) {
    let html = '';
    for (const b of benchmarkLists) {
      html += '<option value="' + jsAttrString(b.ticker) + '">' + escapeHtml(b.ticker + ' — ' + b.name) + '</option>';
    }
    bmSel.innerHTML = html || '<option>(no benchmarks available)</option>';
  }
}

function toggleMomentumScanSource() {
  const type = document.getElementById('momentumScanSourceType').value;
  const slGroup = document.getElementById('momentumScanSymbolListGroup');
  const wlGroup = document.getElementById('momentumScanWatchlistGroup');
  if (type === 'watchlist') {
    if (slGroup) slGroup.style.display = 'none';
    if (wlGroup) wlGroup.style.display = 'block';
  } else {
    if (slGroup) slGroup.style.display = 'block';
    if (wlGroup) wlGroup.style.display = 'none';
  }
}

async function saveMomentumScan() {
  const keyInput = document.getElementById('momentumScanKey');
  const nameInput = document.getElementById('momentumScanName');
  const marketInput = document.getElementById('momentumScanMarket');
  const typeInput = document.getElementById('momentumScanSourceType');
  const slInput = document.getElementById('momentumScanSymbolList');
  const wlInput = document.getElementById('momentumScanWatchlist');
  const benchInput = document.getElementById('momentumScanBenchmark');
  const topNInput = document.getElementById('momentumScanTopN');
  const exitInput = document.getElementById('momentumScanExitRank');
  const capitalInput = document.getElementById('momentumScanCapital');
  const minQtyInput = document.getElementById('momentumScanMinQty');
  const sectorInput = document.getElementById('momentumScanSectorPerf');
  const freqInput = document.getElementById('momentumScanFrequency');

  let key = keyInput.value.trim();
  let name = nameInput.value.trim();
  const market = marketInput.value;
  const sourceType = typeInput.value;
  const symbolList = slInput ? slInput.value : '';
  const watchlist = wlInput ? wlInput.value : '';
  const benchmark = benchInput.value.trim();
  const topN = parseInt(topNInput.value) || 10;
  const exitRank = parseInt(exitInput.value) || 15;
  const capital = capitalInput ? (capitalInput.value.trim() === '' ? null : parseFloat(capitalInput.value)) : null;
  const minQty = minQtyInput ? (minQtyInput.value.trim() === '' ? null : parseFloat(minQtyInput.value)) : null;
  const frequency = freqInput.value;

  if (!name) {
    alert('Please enter a scan name.');
    return;
  }
  // Defensive: if the name field is locked (portfolio exists under this name),
  // revert to the original scan name so renaming cannot orphan the portfolio.
  if (nameInput.readOnly) {
    const existing = momentumScans.find(s => s.key === key);
    if (existing) {
      name = existing.name || '';
      nameInput.value = name;
    }
  }
  if (!key) {
    // Derive a key from the name: lowercase, spaces -> underscores, alphanumeric only
    key = name.toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '');
    if (!key) key = 'scan_' + Date.now();
    keyInput.value = key;
  }
  if (sourceType === 'symbol_list' && !symbolList) {
    // allow default (empty) -> full market
  }
  if (sourceType === 'watchlist' && !watchlist) {
    alert('Please select a watchlist.');
    return;
  }

  const scan = {
    key: key,
    name: name,
    market: market,
    frequency: frequency,
    source_type: sourceType,
    symbol_list: sourceType === 'symbol_list' ? symbolList || null : null,
    watchlist: sourceType === 'watchlist' ? watchlist : null,
    benchmark: benchmark || '',
    top_n: topN,
    exit_rank: exitRank,
    capital: capital,
    minQty: minQty,
    sector_perf: sectorInput ? sectorInput.checked : false,
  };

  try {
    const res = await fetch('/momentum-scans', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ scan: scan }),
    });
    const result = await res.json();
    if (!result.ok) {
      alert('Save failed: ' + (result.error || 'unknown error'));
      return;
    }
    // Upsert into local state
    const idx = momentumScans.findIndex(s => s.key === key);
    if (idx >= 0) momentumScans[idx] = scan;
    else momentumScans.push(scan);
    closeMomentumScanModal();
    renderMomentumScansTable();
  } catch (e) {
    alert('Save error: ' + e.message);
  }
}

async function deleteMomentumScan(key) {
  if (!confirm('Delete momentum scan "' + key + '"?')) return;
  try {
    const res = await fetch('/momentum-scans/delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key: key }),
    });
    const result = await res.json();
    if (!result.ok) {
      alert('Delete failed: ' + (result.error || 'unknown error'));
      return;
    }
    momentumScans = momentumScans.filter(s => s.key !== key);
    if (momentumSelectedScanKey === key) {
      momentumSelectedScanKey = momentumScans.length > 0 ? momentumScans[0].key : null;
    }
    renderMomentumScansTable();
  } catch (e) {
    alert('Delete error: ' + e.message);
  }
}

// Close modal when clicking outside
const momModal = document.getElementById('momentumScanModal');
if (momModal) {
  momModal.addEventListener('click', function (e) {
    if (e.target === momModal) closeMomentumScanModal();
  });
}

function ensurePortfolioState(market) {
  if (!momentumPortfolios[market]) momentumPortfolios[market] = { holdings: [] };
  if (momentumLastRun[market] == null) momentumLastRun[market] = null;
}

async function loadPortfolio(market) {
  ensurePortfolioState(market);
  try {
    const res = await fetch('/portfolio?market=' + encodeURIComponent(market));
    const result = await res.json();
    if (result.ok) {
      momentumPortfolios[market] = { holdings: result.holdings || [] };
      await fetchCurrentPrices(market);
      renderPortfolio(market);
    } else {
      momentumPortfolios[market] = { holdings: [] };
      renderPortfolio(market);
    }
    // If portfolio page is active and overview tab is showing, refresh overview
    const portfolioPage = document.getElementById('page-portfolio');
    if (portfolioPage && portfolioPage.classList.contains('active') && portfolioTab === 'overview') {
      renderPortfolioOverview();
    }
  } catch (e) {
    console.warn('Could not load portfolio for ' + market + ':', e.message);
    momentumPortfolios[market] = { holdings: [] };
    renderPortfolio(market);
  }
}

async function fetchCurrentPrices(market) {
  try {
    const res = await fetch('/current-prices?market=' + encodeURIComponent(market));
    const result = await res.json();
    if (result.ok && result.prices) {
      const prices = result.prices;
      const holdings = momentumPortfolios[market].holdings;
      for (const h of holdings) {
        h.current_price = prices[h.ticker] != null ? prices[h.ticker] : null;
      }
    }
  } catch (e) {
    console.warn('Could not fetch current prices for ' + market + ':', e.message);
  }
}

function isUsMarket(market) { return marketCountry(market) === "US"; }

// Portfolio price (currency): always 2 decimals.
function fmtPortfolioPrice(value) {
  if (value == null) return '-';
  return Number(value).toFixed(2);
}

// Portfolio quantity: Indian = whole number; US = fractional, up to 5 decimals
// with trailing zeros trimmed so clean values like 3.5 don't show as 3.50000.
function fmtPortfolioQty(value, market) {
  if (value == null) return '-';
  const n = Number(value);
  if (!isUsMarket(market)) return n.toFixed(0);
  return n.toFixed(5).replace(/(\.\d*?[1-9])0+$/, '$1').replace(/\.0+$/, '');
}

function pnlColor(pnl) {
  if (pnl > 0) return '#1baf7a';
  if (pnl < 0) return '#e34948';
  return 'var(--muted-dark)';
}

function renderPortfolio(market) {
  const key = market.toLowerCase().replace(/ /g, '-');
  const el = document.getElementById('port-' + key + '-holdings');
  const countEl = document.getElementById('port-' + key + '-count');
  if (!el) return;
  const holdings = ((momentumPortfolios[market] && momentumPortfolios[market].holdings) || [])
    .slice()
    .sort((a, b) => {
      const ra = a.current_rank != null ? a.current_rank : 999999;
      const rb = b.current_rank != null ? b.current_rank : 999999;
      return ra - rb;
    });
  if (countEl) countEl.textContent = holdings.length;
  if (holdings.length === 0) {
    el.innerHTML = '<div style="padding: 12px; text-align: center; color: var(--empty-text);">No holdings</div>';
    return;
  }

  // ---- Summary stats box ----
  let investedValue = 0, currentValue = 0, positiveCount = 0, negativeCount = 0;
  for (const h of holdings) {
    const bp = h.buy_price != null ? h.buy_price : 0;
    const qty = h.quantity != null ? h.quantity : 0;
    const cp = h.current_price != null ? h.current_price : bp;
    investedValue += bp * qty;
    currentValue += cp * qty;
    if (cp > bp) positiveCount++;
    else if (cp < bp) negativeCount++;
  }
  const profit = currentValue - investedValue;
  const profitPct = investedValue > 0 ? (profit / investedValue) * 100 : 0;
  const profitColor = profit >= 0 ? '#1baf7a' : '#e34948';

  let html = '';

  // Summary box at top of section
  html += '<div style="border:1px solid var(--border); border-radius:8px; background:var(--surface); padding:12px 16px; margin-bottom:14px; display:flex; flex-wrap:wrap; gap:16px; align-items:center; justify-content:space-between;">';
  html += '<div style="display:flex; flex-direction:column; gap:2px; min-width:130px;"><div style="font-size:0.7rem;color:var(--muted-dark);text-transform:uppercase;">Invested Value</div><div style="font-size:0.85rem;font-weight:600;color:var(--text);">' + investedValue.toFixed(0) + '</div></div>';
  html += '<div style="display:flex; flex-direction:column; gap:2px; min-width:130px;"><div style="font-size:0.7rem;color:var(--muted-dark);text-transform:uppercase;">Current Value</div><div style="font-size:0.85rem;font-weight:600;color:var(--text);">' + currentValue.toFixed(0) + '</div></div>';
  html += '<div style="display:flex; flex-direction:column; gap:2px; min-width:130px;"><div style="font-size:0.7rem;color:var(--muted-dark);text-transform:uppercase;">Profit</div><div style="font-size:0.85rem;font-weight:600;color:' + profitColor + ';">' + profit.toFixed(2) + '</div></div>';
  html += '<div style="display:flex; flex-direction:column; gap:2px; min-width:130px;"><div style="font-size:0.7rem;color:var(--muted-dark);text-transform:uppercase;">Profit %</div><div style="font-size:0.85rem;font-weight:600;color:' + profitColor + ';">' + profitPct.toFixed(2) + '%</div></div>';
  html += '<div style="display:flex; flex-direction:column; gap:2px; min-width:130px;"><div style="font-size:0.7rem;color:var(--muted-dark);text-transform:uppercase;">Positive Stocks</div><div style="font-size:0.85rem;font-weight:600;color:#1baf7a;">' + positiveCount + '</div></div>';
  html += '<div style="display:flex; flex-direction:column; gap:2px; min-width:130px;"><div style="font-size:0.7rem;color:var(--muted-dark);text-transform:uppercase;">Negative Stocks</div><div style="font-size:0.85rem;font-weight:600;color:#e34948;">' + negativeCount + '</div></div>';
  html += '</div>';

  // View mode: read-only list with per-row edit
  html += '<table class="sp-table" style="table-layout:fixed;"><colgroup><col style="width:11%;"><col style="width:11%;"><col style="width:14%;"><col style="width:9%;"><col style="width:11%;"><col style="width:13%;"><col style="width:13%;"><col style="width:11%;"><col style="width:18%;"></colgroup><thead><tr style="background:var(--panel-bg);"><th class="text-left">Symbol</th><th class="text-right">Buy Price</th><th class="text-left">Buy Date</th><th class="text-right">Qty</th><th class="text-left">Portfolio</th><th class="text-right">Current Price</th><th class="text-right">PnL</th><th class="text-right">PnL %</th><th class="text-center">Edit</th></tr></thead><tbody>';
  for (const h of holdings) {
    const rowKey = market + '|' + h.ticker;
    const rowIsEditing = portfolioEditTicker === rowKey;
    const bp = h.buy_price != null ? h.buy_price : 0;
    const qty = h.quantity != null ? h.quantity : 0;
    const cp = h.current_price != null ? h.current_price : bp;
    const pnl = (cp - bp) * qty;
    const pct = bp * qty > 0 ? (pnl / (bp * qty)) * 100 : 0;
    const pc = pnlColor(pnl);
    if (rowIsEditing) {
      // Edit mode: input row for this holding
      html += '<tr>';
      html += '<td class="text-left" style="color:var(--text);font-weight:600;"><input type="text" id="edit-symbol-' + key + '-' + h.ticker + '" value="' + h.ticker + '" class="port-edit-input" style="width:100%;box-sizing:border-box;" oninput="this.value=this.value.toUpperCase()"></td>';
      html += '<td class="text-right"><input type="number" id="edit-price-' + key + '-' + h.ticker + '" value="' + (h.buy_price != null ? h.buy_price : '') + '" step="any" class="port-edit-input" style="width:100%;box-sizing:border-box;" autofocus></td>';
      html += '<td class="text-left"><input type="date" id="edit-date-' + key + '-' + h.ticker + '" value="' + (h.buy_date || '') + '" class="port-edit-date" style="width:100%;box-sizing:border-box;"></td>';
      html += '<td class="text-right"><input type="number" id="edit-qty-' + key + '-' + h.ticker + '" value="' + (h.quantity != null ? h.quantity : '') + '" step="any" class="port-edit-input" style="width:100%;box-sizing:border-box;"></td>';
      html += '<td class="text-left"><span class="port-edit-input" style="width:100%;box-sizing:border-box;display:block;color:var(--muted-dark);">' + escapeHtml(h.portfolio || market) + '</span></td>';
      html += '<td class="text-right" style="color:var(--muted-dark);">' + fmtPortfolioPrice(h.current_price) + '</td>';
      html += '<td class="text-right" style="color:' + pc + ';">' + (pnl >= 0 ? '+' : '') + fmtPortfolioPrice(pnl) + '</td>';
      html += '<td class="text-right" style="color:' + pc + ';">' + (pnl >= 0 ? '+' : '') + pct.toFixed(2) + '%</td>';
      html += '<td class="text-center" style="white-space:nowrap;"><button class="scan-btn" onclick="saveEditedHolding(\'' + market.replace(/'/g, "\\'") + '\', \'' + h.ticker.replace(/'/g, "\\'") + '\')" style="padding:4px 10px;font-size:0.8rem;">💾</button> <button class="scan-btn" onclick="togglePortfolioEdit(\'' + market.replace(/'/g, "\\'") + '\', \'' + h.ticker.replace(/'/g, "\\'") + '\')" style="padding:4px 8px;font-size:0.8rem;">✖</button></td>';
      html += '</tr>';
    } else {
      // View mode: read-only row
      html += '<tr>';
      html += '<td class="text-left" style="color:var(--text);">' + h.ticker + '</td>';
      html += '<td class="text-right" style="color:var(--text);">' + fmtPortfolioPrice(h.buy_price) + '</td>';
      html += '<td class="text-left" style="color:var(--muted-dark);">' + (h.buy_date || '-') + '</td>';
      html += '<td class="text-right" style="color:var(--muted-dark);">' + fmtPortfolioQty(h.quantity, market) + '</td>';
      html += '<td class="text-right" style="color:var(--muted-dark);">' + fmtPortfolioPrice(h.current_price) + '</td>';
      html += '<td class="text-right" style="color:' + pc + ';">' + (pnl >= 0 ? '+' : '') + fmtPortfolioPrice(pnl) + '</td>';
      html += '<td class="text-right" style="color:' + pc + ';">' + (pnl >= 0 ? '+' : '') + pct.toFixed(2) + '%</td>';
      html += '<td class="text-center"><button class="scan-btn" onclick="togglePortfolioEdit(\'' + market.replace(/'/g, "\\'") + '\', \'' + h.ticker.replace(/'/g, "\\'") + '\')" style="padding:4px 8px;font-size:0.8rem;min-width:28px;">✎</button></td>';
      html += '</tr>';
    }
  }
  html += '</tbody></table>';
  el.innerHTML = html;
}

async function togglePortfolioEdit(market, ticker) {
  const key = market + '|' + ticker;
  portfolioEditTicker = portfolioEditTicker === key ? null : key;
  loadPortfolio(market);
  // On the Holdings tab, re-render the unified holdings table so the inline
  // edit row (or read-only rows on cancel) appears in place. renderPortfolio
  // writes into port-*-holdings elements that only exist on the Overview tab.
  if (portfolioTab === 'holdings') {
    await renderHoldingsTable();
  }
  // Focus Buy Price input after render (autofocus attr doesn't work on innerHTML)
  if (portfolioEditTicker) {
    const key2 = market.toLowerCase().replace(/ /g, '-');
    const input = document.getElementById('edit-price-' + key2 + '-' + ticker);
    if (input) input.focus();
  }
}

async function loadPortfoliosIntoEditDropdown(market, ticker) {
  try {
    const key = market.toLowerCase().replace(/ /g, '-');
    const select = document.getElementById('edit-portfolio-' + key + '-' + ticker);
    if (!select) return;
    select.innerHTML = '';
    const res = await fetch('/portfolio-holdings');
    const result = await res.json();
    if (result.ok && result.portfolio_names) {
      for (const name of result.portfolio_names) {
        const opt = document.createElement('option');
        opt.value = name;
        opt.textContent = name;
        select.appendChild(opt);
      }
    }
  } catch (e) {
    console.warn('Could not load portfolios for edit:', e.message);
  }
}

async function saveEditedHolding(market, oldTicker) {
  const key = market.toLowerCase().replace(/ /g, '-');
  const symbolEl = document.getElementById('edit-symbol-' + key + '-' + oldTicker);
  const priceEl = document.getElementById('edit-price-' + key + '-' + oldTicker);
  const dateEl = document.getElementById('edit-date-' + key + '-' + oldTicker);
  const qtyEl = document.getElementById('edit-qty-' + key + '-' + oldTicker);
  if (!symbolEl || !priceEl || !dateEl || !qtyEl) return;

  const newTicker = (symbolEl.value || '').trim().toUpperCase();
  if (!newTicker) {
    alert('Symbol cannot be empty');
    return;
  }

  const portfolioVal = market;

  const payload = {
    market: market,
    old_ticker: oldTicker,
    ticker: newTicker,
    buy_price: priceEl.value,
    buy_date: dateEl.value,
    quantity: qtyEl.value,
    portfolio: portfolioVal,
  };

  try {
    const res = await fetch('/save-holding', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const result = await res.json();
    if (result.ok) {
      portfolioEditTicker = null;
      loadPortfolio(market);
      if (portfolioTab === 'holdings') {
        await renderHoldingsTable();
      }
    } else {
      alert('Save failed: ' + (result.error || 'unknown error'));
    }
  } catch (e) {
    alert('Save error: ' + e.message);
  }
}

async function deleteHolding(market, ticker, buyDate, buyPrice, quantity) {
  if (!confirm('Delete holding ' + ticker + ' (bought ' + buyDate + ') from "' + market + '"?')) return;

  try {
    const res = await fetch('/delete-holding', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        market: market,
        ticker: ticker,
        buy_date: buyDate,
        buy_price: buyPrice,
        quantity: quantity,
      }),
    });
    const result = await res.json();
    if (result.ok) {
      // Refresh current tab
      if (portfolioTab === 'overview') renderPortfolioOverview();
      else if (portfolioTab === 'holdings') {
        await renderHoldingsTable();
        loadPortfolioFilterOptions();
      }
      else if (portfolioTab === 'closed') renderClosedTradesTable();
    } else {
      alert('Delete failed: ' + (result.error || 'unknown error'));
    }
  } catch (e) {
    alert('Delete error: ' + e.message);
  }
}

function renderClosedTrades() {
  const el = document.getElementById('port-closed-trades');
  if (!el) return;
  const trades = momentumClosedTrades || [];
  if (trades.length === 0) {
    el.innerHTML = '<div style="padding: 16px; text-align: center; color: var(--empty-text);">No closed trades yet</div>';
    return;
  }
  let html = '<table class="sp-table"><thead><tr style="background:var(--panel-bg);"><th class="text-left">Symbol</th><th class="text-left">Exit Date</th><th class="text-right">Exit Rank</th><th class="text-left">Reason</th><th class="text-right">PnL</th></tr></thead><tbody>';
  for (const t of trades) {
    html += '<tr>';
    html += '<td class="text-left" style="color:var(--text);">' + t.ticker + '</td>';
    html += '<td class="text-left" style="color:var(--muted-dark);">' + (t.date || '-') + '</td>';
    html += '<td class="text-right" style="color:var(--muted-dark);">' + (t.rank || '-') + '</td>';
    html += '<td class="text-left" style="color:var(--muted-dark);">' + (t.reason || '-') + '</td>';
    html += '<td class="text-right" style="color:var(--text);">' + (t.pnl != null ? t.pnl.toFixed(2) : '-') + '</td>';
    html += '</tr>';
  }
  html += '</tbody></table>';
  el.innerHTML = html;
}

async function savePortfolio(market, buys, sells, tradeDate, capital) {
  try {
    const res = await fetch('/portfolio', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ market, buys, sells, date: tradeDate, capital }),
    });
    const result = await res.json();
    if (result.ok) {
      momentumPortfolios[market] = { holdings: result.holdings || [] };
      await fetchCurrentPrices(market);
      renderPortfolio(market);
    } else {
      console.warn('Portfolio save failed:', result.error);
    }
  } catch (e) {
    console.warn('Portfolio save error:', e.message);
  }
}

// ============ Portfolio Page (Tabbed) ============

let portfolioTab = 'overview'; // overview | holdings | closed
let portfolioFilter = localStorage.getItem('stockpatterns-portfolio-filter') || 'all';
let holdingsSort = { column: 'symbol', direction: 'asc' };
let closedSort = { column: 'sell_date', direction: 'desc' };

function initPortfolioTabs() {
  const savedTab = localStorage.getItem('stockpatterns-portfolio-tab') || 'overview';
  showPortfolioTab(savedTab);
}

function showPortfolioTab(tabId) {
  // Update tab buttons
  document.querySelectorAll('.portfolio-tab').forEach(btn => {
    btn.classList.remove('active');
    btn.setAttribute('aria-selected', 'false');
  });
  const activeBtn = document.getElementById('tab-btn-portfolio-' + tabId);
  if (activeBtn) {
    activeBtn.classList.add('active');
    activeBtn.setAttribute('aria-selected', 'true');
  }

  // Update tab panels
  document.querySelectorAll('.portfolio-tab-panel').forEach(panel => {
    panel.style.display = 'none';
  });
  const activePanel = document.getElementById('tab-portfolio-' + tabId);
  if (activePanel) {
    activePanel.style.display = 'flex';
  }

  portfolioTab = tabId;
  localStorage.setItem('stockpatterns-portfolio-tab', tabId);

  // Load data for the active tab
  if (tabId === 'overview') {
    renderPortfolioOverview();
  } else if (tabId === 'holdings') {
    loadPortfolioFilterOptions();
    renderHoldingsTable();
  } else if (tabId === 'closed') {
    renderClosedTradesTable();
  }
}

async function renderPortfolioOverview() {
  // Load all holdings across all markets (with portfolio assignment)
  let allHoldings = [];

  try {
    const res = await fetch('/portfolio-holdings');
    const result = await res.json();
    if (result.ok && result.holdings) {
      allHoldings = result.holdings;
    }
  } catch (e) {
    console.warn('Could not load portfolio holdings:', e.message);
  }

  // Fetch current prices for all holdings
  await fetchCurrentPricesAll(allHoldings);

  // Compute portfolio-level summary (group by portfolio name)
  let totalInvested = 0, totalCurrent = 0, positiveCount = 0, negativeCount = 0, totalStocks = 0;
  const portfolioStats = {};
  let summaryMarket = defaultMarket("India");

  for (const h of allHoldings) {
    const portfolioName = h.portfolio || h._market || 'Unknown';
    if (summaryMarket === defaultMarket("India") && marketCountry(h._market) === "US") summaryMarket = defaultMarket("US");
    const bp = h.buy_price != null ? h.buy_price : 0;
    const qty = h.quantity != null ? h.quantity : 0;
    const cp = h.current_price != null ? h.current_price : bp;

    const invested = bp * qty;
    const current = cp * qty;
    const pnl = current - invested;
    const pnlPct = invested > 0 ? (pnl / invested) * 100 : 0;

    totalInvested += invested;
    totalCurrent += current;
    totalStocks++;
    if (cp > bp) positiveCount++;
    else if (cp < bp) negativeCount++;

    // Portfolio stats
    if (!portfolioStats[portfolioName]) {
      portfolioStats[portfolioName] = { invested: 0, current: 0, stocks: 0, wins: 0, losses: 0 };
    }
    portfolioStats[portfolioName].invested += invested;
    portfolioStats[portfolioName].current += current;
    portfolioStats[portfolioName].stocks++;
    if (cp > bp) portfolioStats[portfolioName].wins++;
    else if (cp < bp) portfolioStats[portfolioName].losses++;
  }

  const totalPnL = totalCurrent - totalInvested;
  const totalPnLPct = totalInvested > 0 ? (totalPnL / totalInvested) * 100 : 0;
  const winRate = totalStocks > 0 ? ((positiveCount / totalStocks) * 100).toFixed(1) : 0;

  // Update summary cards
  setEl('pf-total-invested', fmtCurrency(totalInvested, summaryMarket));
  setEl('pf-total-current', fmtCurrency(totalCurrent, summaryMarket));
  setEl('pf-total-pnl', fmtCurrency(totalPnL, summaryMarket));
  setEl('pf-total-pnl-pct', totalPnLPct.toFixed(2) + '%');
  setEl('pf-win-rate', winRate + '%');
  setEl('pf-total-stocks', totalStocks);

  // Apply positive/negative colors
  const pnlEl = document.getElementById('pf-total-pnl');
  const pnlPctEl = document.getElementById('pf-total-pnl-pct');
  if (pnlEl) pnlEl.className = 'portfolio-summary-value ' + (totalPnL >= 0 ? 'positive' : 'negative');
  if (pnlPctEl) pnlPctEl.className = 'portfolio-summary-value ' + (totalPnLPct >= 0 ? 'positive' : 'negative');

  // Per-portfolio summary cards (below global cards)
  const perPortfolioEl = document.getElementById('pf-per-portfolio-summary');
  if (perPortfolioEl) {
    if (Object.keys(portfolioStats).length === 0) {
      perPortfolioEl.innerHTML = '<div style="color:var(--muted);font-size:0.8rem;">No portfolio data available</div>';
    } else {
      let html = '';
      for (const [name, stats] of Object.entries(portfolioStats)) {
        const pPnL = stats.current - stats.invested;
        const pPnLPct = stats.invested > 0 ? (pPnL / stats.invested) * 100 : 0;
        const pWinRate = stats.stocks > 0 ? ((stats.wins / stats.stocks) * 100).toFixed(1) : 0;
        const pnlColorClass = pPnL >= 0 ? 'positive' : 'negative';
        const pctColorClass = pPnLPct >= 0 ? 'positive' : 'negative';
        html += '<div style="margin-bottom: 20px;">';
        html += '<div style="font-size:0.85rem;color:var(--text);font-weight:600;margin-bottom:12px;padding-bottom:8px;border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;"><span>' + escapeHtml(name) + '</span><button class="scan-btn" onclick="deletePortfolio(\'' + name.replace(/'/g, "\\'") + '\')" style="padding:2px 8px;font-size:0.7rem;color:var(--muted-dark);">🗑️</button></div>';
        html += '<div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 10px;">';
        html += '<div class="portfolio-summary-card"><div class="portfolio-summary-label">Invested</div><div class="portfolio-summary-value">' + fmtCurrency(stats.invested, name) + '</div></div>';
        html += '<div class="portfolio-summary-card"><div class="portfolio-summary-label">Current Value</div><div class="portfolio-summary-value">' + fmtCurrency(stats.current, name) + '</div></div>';
        html += '<div class="portfolio-summary-card"><div class="portfolio-summary-label">Total PnL</div><div class="portfolio-summary-value ' + pnlColorClass + '">' + (pPnL >= 0 ? '+' : '') + fmtCurrency(pPnL, name) + '</div></div>';
        html += '<div class="portfolio-summary-card"><div class="portfolio-summary-label">PnL %</div><div class="portfolio-summary-value ' + pctColorClass + '">' + (pPnLPct >= 0 ? '+' : '') + pPnLPct.toFixed(2) + '%</div></div>';
        html += '<div class="portfolio-summary-card"><div class="portfolio-summary-label">Total Stocks</div><div class="portfolio-summary-value">' + stats.stocks + '</div></div>';
        html += '<div class="portfolio-summary-card"><div class="portfolio-summary-label">Win Rate</div><div class="portfolio-summary-value">' + pWinRate + '%</div></div>';
        html += '</div>';
        html += '</div>';
      }
      perPortfolioEl.innerHTML = html;
    }
  }

  // Portfolio performance table
  const portfolioTbody = document.getElementById('pf-market-performance');
  if (portfolioTbody) {
    let html = '';
    for (const [name, stats] of Object.entries(portfolioStats)) {
      const pPnL = stats.current - stats.invested;
      const pPnLPct = stats.invested > 0 ? (pPnL / stats.invested) * 100 : 0;
      const pWinRate = stats.stocks > 0 ? ((stats.wins / stats.stocks) * 100).toFixed(1) : 0;
      // Determine if this is a US portfolio (country-based, not name-based)
      const isUs = marketCountry(name) === 'US';
      html += '<tr>';
      html += '<td class="text-left" style="color:var(--text);font-weight:600;">' + name + '</td>';
      html += '<td class="text-right" style="color:var(--text);">' + fmtCurrency(stats.invested, name) + '</td>';
      html += '<td class="text-right" style="color:var(--text);">' + fmtCurrency(stats.current, name) + '</td>';
      html += '<td class="text-right" style="color:' + (pPnL >= 0 ? '#1baf7a' : '#e34948') + ';">' + (pPnL >= 0 ? '+' : '') + fmtCurrency(pPnL, name) + '</td>';
      html += '<td class="text-right" style="color:' + (pPnLPct >= 0 ? '#1baf7a' : '#e34948') + ';">' + (pPnLPct >= 0 ? '+' : '') + pPnLPct.toFixed(2) + '%</td>';
      html += '<td class="text-center" style="color:var(--text);">' + stats.stocks + '</td>';
      html += '<td class="text-center" style="color:var(--text);">' + pWinRate + '%</td>';
      html += '</tr>';
    }
  }

  // Sector exposure — build sector chips from holdings
  const sectorEl = document.getElementById('pf-sector-exposure');
  const sectorCache = {};
  async function getSector(market, ticker) {
    const key = market + '|' + ticker;
    if (sectorCache[key] != null) return sectorCache[key];
    try {
      const res = await fetch('/stock-sector?market=' + encodeURIComponent(market) + '&ticker=' + encodeURIComponent(ticker));
      const r = await res.json();
      sectorCache[key] = r.ok ? r.sector : null;
    } catch (e) {
      sectorCache[key] = null;
    }
    return sectorCache[key];
  }

  if (sectorEl) {
    // Aggregate current value by sector
    const sectorValue = {};
    let totalValue = 0;
    await Promise.all(allHoldings.map(async (h) => {
      const sector = await getSector(h._market || defaultMarket("India"), h.ticker);
      const val = (h.current_price || h.buy_price || 0) * (h.quantity || 0);
      totalValue += val;
      if (sector) {
        sectorValue[sector] = (sectorValue[sector] || 0) + val;
      }
    }));

    if (totalValue > 0 && Object.keys(sectorValue).length > 0) {
      const chips = Object.entries(sectorValue)
        .sort((a, b) => b[1] - a[1])
        .map(([sector, val]) => {
          const pct = ((val / totalValue) * 100).toFixed(1);
          return '<span class="sector-chip"><span class="sector-name">' + escapeHtml(sector) + '</span><span class="sector-pct">' + pct + '%</span></span>';
        })
        .join('');
      sectorEl.innerHTML = chips;
    } else {
      sectorEl.innerHTML = '<div style="color:var(--muted);font-size:0.8rem;">Sector data unavailable</div>';
    }
  }

  // Top winners/losers/largest positions
  const sortedByPnL = allHoldings.slice().sort((a, b) => {
    const aPct = a.buy_price && a.buy_price > 0 && a.current_price != null ? ((a.current_price - a.buy_price) / a.buy_price) * 100 : 0;
    const bPct = b.buy_price && b.buy_price > 0 && b.current_price != null ? ((b.current_price - b.buy_price) / b.buy_price) * 100 : 0;
    return bPct - aPct;
  });
  const winners = sortedByPnL.slice(0, 5);
  const losers = sortedByPnL.slice(-5).reverse();
  const byValue = allHoldings.slice().sort((a, b) => {
    const aVal = (a.current_price || a.buy_price || 0) * (a.quantity || 0);
    const bVal = (b.current_price || b.buy_price || 0) * (b.quantity || 0);
    return bVal - aVal;
  });
  const largest = byValue.slice(0, 5);

  const formatMini = (h) => {
    const bp = h.buy_price || 0;
    const cp = h.current_price || bp;
    const pct = bp > 0 ? ((cp - bp) / bp * 100).toFixed(1) : '0.0';
    const color = cp >= bp ? '#1baf7a' : '#e34948';
    return '<div class="portfolio-mini-item"><span>' + h.ticker + '</span><span style="color:' + color + ';font-weight:600;">' + (cp >= bp ? '+' : '') + pct + '%</span></div>';
  };

  setEl('pf-top-winners', winners.map(formatMini).join('') || '<div style="color:var(--muted);">-</div>');
  setEl('pf-top-losers', losers.map(formatMini).join('') || '<div style="color:var(--muted);">-</div>');
  setEl('pf-largest-positions', largest.map(h => {
    const val = (h.current_price || h.buy_price || 0) * (h.quantity || 0);
    return '<div class="portfolio-mini-item"><span>' + h.ticker + '</span><span style="font-weight:600;">' + fmtCurrency(val, h._market) + '</span></div>';
  }).join('') || '<div style="color:var(--muted);">-</div>');

  // Portfolio health (placeholders)
  setEl('pf-avg-holding-days', '-');
  setEl('pf-turnover', '-');
  setEl('pf-max-dd', '-');
  setEl('pf-sharpe', '-');
}

function fmtCurrency(val, market) {
  const isUs = marketCountry(market) === 'US';
  const absVal = Math.abs(val);
  if (absVal >= 10000000) return (isUs ? '$' : '₹') + (val / 10000000).toFixed(2) + ' Cr';
  if (absVal >= 100000) return (isUs ? '$' : '₹') + (val / 100000).toFixed(2) + ' L';
  return (isUs ? '$' : '₹') + val.toFixed(0);
}

async function fetchCurrentPricesAll(holdings) {
  const tickers = [...new Set(holdings.map(h => h.ticker).filter(Boolean))];
  if (tickers.length === 0) return;
  try {
    // Use existing per-market endpoint
    const markets = [...new Set(holdings.map(h => h._market).filter(Boolean))];
    for (const m of markets) {
      const mTickers = holdings.filter(h => h._market === m).map(h => h.ticker);
      const res = await fetch('/current-prices?market=' + encodeURIComponent(m));
      const result = await res.json();
      if (result.ok && result.prices) {
        for (const h of holdings) {
          if (h._market === m && result.prices[h.ticker] != null) {
            h.current_price = result.prices[h.ticker];
          }
        }
      }
    }
  } catch (e) {
    console.warn('Could not fetch all current prices:', e.message);
  }
}

async function loadAllHoldings() {
  // Load all holdings with portfolio assignment from the new unified endpoint
  let allHoldings = [];
  try {
    const res = await fetch('/portfolio-holdings');
    const result = await res.json();
    if (result.ok && result.holdings) {
      allHoldings = result.holdings;
    }
  } catch (e) {
    console.warn('Could not load portfolio holdings:', e.message);
  }
  return allHoldings;
}

function setEl(id, html) {
  const el = document.getElementById(id);
  if (el) el.innerHTML = html;
}

async function renderHoldingsTable() {
  let allHoldings = [];

  try {
    const filter = document.getElementById('pf-market-filter');
    const filterVal = filter ? filter.value : 'all';
    const url = filterVal === 'all' ? '/portfolio-holdings' : '/portfolio-holdings?portfolio=' + encodeURIComponent(filterVal);
    const res = await fetch(url);
    const result = await res.json();
    if (result.ok && result.holdings) {
      allHoldings = result.holdings;
    }
  } catch (e) {
    console.warn('Could not load portfolio holdings:', e.message);
  }

  await fetchCurrentPricesAll(allHoldings);
  const exitData = await fetchExitSignals();
  syncExitCheckControls(exitData.checks);

  // Apply portfolio filter (already done server-side, but keep for fallback)
  const filter = document.getElementById('pf-market-filter');
  const filterVal = filter ? filter.value : 'all';
  let displayHoldings = filterVal === 'all' ? allHoldings : allHoldings.filter(h => h.portfolio === filterVal);

  // Render per-portfolio summary when a specific portfolio is selected
  const summaryEl = document.getElementById('pf-holdings-summary');
  const summaryGrid = summaryEl ? summaryEl.querySelector('.pf-summary-grid') : null;
  if (summaryEl && summaryGrid) {
    if (filterVal === 'all' || displayHoldings.length === 0) {
      summaryEl.style.display = 'none';
    } else {
      let invested = 0, current = 0, positive = 0, negative = 0;
      for (const h of displayHoldings) {
        const bp = h.buy_price != null ? h.buy_price : 0;
        const qty = h.quantity != null ? h.quantity : 0;
        const cp = h.current_price != null ? h.current_price : bp;
        invested += bp * qty;
        current += cp * qty;
        if (cp > bp) positive++;
        else if (cp < bp) negative++;
      }
      const pnl = current - invested;
      const pnlPct = invested > 0 ? (pnl / invested) * 100 : 0;
      const winRate = displayHoldings.length > 0 ? ((positive / displayHoldings.length) * 100).toFixed(1) : 0;
      const isUs = marketCountry(filterVal) === 'US';
      const pnlColorClass = pnl >= 0 ? 'positive' : 'negative';
      const pctColorClass = pnlPct >= 0 ? 'positive' : 'negative';

          // Portfolio name header placed above the summary grid (full width), not beside the cards
          let headerEl = summaryEl.querySelector('.pf-portfolio-header');
          if (!headerEl) {
            headerEl = document.createElement('div');
            headerEl.className = 'pf-portfolio-header';
            summaryEl.insertBefore(headerEl, summaryGrid);
          }
          headerEl.textContent = escapeHtml(filterVal);
          headerEl.style.cssText = 'font-size:0.9rem;color:var(--muted-dark);text-transform:uppercase;margin-bottom:12px;font-weight:700;';

      summaryGrid.innerHTML =
        '<div class="portfolio-summary-card"><div class="portfolio-summary-label">Invested</div><div class="portfolio-summary-value">' + fmtCurrency(invested, filterVal) + '</div></div>' +
        '<div class="portfolio-summary-card"><div class="portfolio-summary-label">Current Value</div><div class="portfolio-summary-value">' + fmtCurrency(current, filterVal) + '</div></div>' +
        '<div class="portfolio-summary-card"><div class="portfolio-summary-label">Total PnL</div><div class="portfolio-summary-value ' + pnlColorClass + '">' + (pnl >= 0 ? '+' : '') + fmtCurrency(pnl, filterVal) + '</div></div>' +
        '<div class="portfolio-summary-card"><div class="portfolio-summary-label">PnL %</div><div class="portfolio-summary-value ' + pctColorClass + '">' + (pnlPct >= 0 ? '+' : '') + pnlPct.toFixed(2) + '%</div></div>' +
        '<div class="portfolio-summary-card"><div class="portfolio-summary-label">Total Stocks</div><div class="portfolio-summary-value">' + displayHoldings.length + '</div></div>' +
        '<div class="portfolio-summary-card"><div class="portfolio-summary-label">Win Rate</div><div class="portfolio-summary-value">' + winRate + '%</div></div>' +
        (exitData.checks[filterVal]
          ? '<div class="portfolio-summary-card" title="Holdings that closed below their ' + exitData.checks[filterVal].lookback + '-day low: exit next session"><div class="portfolio-summary-label">Exit Signals (' + exitData.checks[filterVal].lookback + 'D low)</div><div class="portfolio-summary-value ' + (exitCountFor(exitData, filterVal) > 0 ? 'negative' : '') + '">' + exitCountFor(exitData, filterVal) + '</div></div>'
          : '');
      summaryEl.style.display = 'block';
    }
  }

  // Apply sort state
  displayHoldings.sort((a, b) => {
    const col = holdingsSort.column;
    const va = getHoldingSortValue(a, col);
    const vb = getHoldingSortValue(b, col);
    let cmp = va < vb ? -1 : va > vb ? 1 : 0;
    if (holdingsSort.direction === 'desc') cmp = -cmp;
    return cmp;
  });

  const tbody = document.getElementById('pf-holdings-body');
  const emptyEl = document.getElementById('pf-holdings-empty');
  if (!tbody) return;

  if (displayHoldings.length === 0) {
    tbody.innerHTML = '';
    if (emptyEl) emptyEl.style.display = 'block';
    return;
  }
  if (emptyEl) emptyEl.style.display = 'none';

  let html = '';
  for (const h of displayHoldings) {
    const bp = h.buy_price != null ? h.buy_price : 0;
    const qty = h.quantity != null ? h.quantity : 0;
    const cp = h.current_price != null ? h.current_price : bp;
    const pnl = (cp - bp) * qty;
    const pct = bp * qty > 0 ? (pnl / (bp * qty)) * 100 : 0;
    const pc = pnlColor(pnl);
    const isUs = marketCountry(h._market) === 'US';
    const currency = isUs ? '$' : '₹';
    const portfolioLabel = h.portfolio || h._market || 'Unknown';
    const key = h._market.toLowerCase().replace(/ /g, '-');
    const editing = portfolioEditTicker === h._market + '|' + h.ticker;
    // Resolve company/ETF name from industry map (symbol -> {name, industry})
    const info = industryMap ? industryMap.get(h.ticker) : null;
    const symbolName = (info && info.name) ? info.name : h.ticker;

    if (editing) {
      // Inline edit row for this holding (uses same input ids as renderPortfolio's edit row)
      html += '<tr>';
      html += '<td class="text-left"><input type="text" id="edit-symbol-' + key + '-' + h.ticker + '" value="' + h.ticker + '" class="port-edit-input" style="width:100%;box-sizing:border-box;" oninput="this.value=this.value.toUpperCase()"></td>';
      html += '<td class="text-left" style="color:var(--muted-dark);font-size:0.72rem;">' + escapeHtml(symbolName) + '</td>';
      html += '<td class="text-right"><input type="number" id="edit-price-' + key + '-' + h.ticker + '" value="' + (h.buy_price != null ? h.buy_price : '') + '" step="any" class="port-edit-input" style="width:100%;box-sizing:border-box;" autofocus></td>';
      html += '<td class="text-left"><input type="date" id="edit-date-' + key + '-' + h.ticker + '" value="' + (h.buy_date || '') + '" class="port-edit-date" style="width:100%;box-sizing:border-box;"></td>';
      html += '<td class="text-right"><input type="number" id="edit-qty-' + key + '-' + h.ticker + '" value="' + (h.quantity != null ? h.quantity : '') + '" step="any" class="port-edit-input" style="width:100%;box-sizing:border-box;"></td>';
      html += '<td class="text-right" style="color:var(--muted-dark);">' + currency + cp.toFixed(2) + '</td>';
      html += '<td class="text-right" style="color:' + pc + ';">' + (pnl >= 0 ? '+' : '') + currency + pnl.toFixed(2) + '</td>';
      html += '<td class="text-right" style="color:' + pc + ';">' + (pnl >= 0 ? '+' : '') + pct.toFixed(2) + '%</td>';
      html += exitCheckCell(exitData, h, currency);
      html += '<td class="text-center" style="white-space:nowrap;"><button class="scan-btn" onclick="saveEditedHolding(\'' + h._market.replace(/'/g, "\\'") + '\', \'' + h.ticker.replace(/'/g, "\\'") + '\')" style="padding:4px 10px;font-size:0.8rem;">💾</button> <button class="scan-btn" onclick="togglePortfolioEdit(\'' + h._market.replace(/'/g, "\\'") + '\', \'' + h.ticker.replace(/'/g, "\\'") + '\')" style="padding:4px 8px;font-size:0.8rem;">✖</button></td>';
      html += '</tr>';
    } else {
      // View mode: read-only row
      html += '<tr>';
      html += '<td class="text-left" style="color:var(--text);">' + h.ticker + '</td>';
      html += '<td class="text-left" style="color:var(--muted-dark);font-size:0.72rem;">' + escapeHtml(symbolName) + '</td>';
      html += '<td class="text-right" style="color:var(--text);">' + currency + bp.toFixed(2) + '</td>';
      html += '<td class="text-left" style="color:var(--muted-dark);">' + (h.buy_date || '-') + '</td>';
      html += '<td class="text-right" style="color:var(--muted-dark);">' + (isUs ? qty.toFixed(5).replace(/(\.\d*?[1-9])0+$/, '$1').replace(/\.0+$/, '') : qty.toFixed(0)) + '</td>';
      if (h.current_price == null) {
        html += '<td class="text-right" style="color:var(--muted-dark);" title="No local candle file for this symbol: run Download Candle Data">no data</td><td class="text-right" style="color:var(--muted-dark);">-</td><td class="text-right" style="color:var(--muted-dark);">-</td>';
      } else {
        html += '<td class="text-right" style="color:var(--muted-dark);">' + currency + cp.toFixed(2) + '</td>';
        html += '<td class="text-right" style="color:' + pc + ';">' + (pnl >= 0 ? '+' : '') + currency + pnl.toFixed(2) + '</td>';
        html += '<td class="text-right" style="color:' + pc + ';">' + (pnl >= 0 ? '+' : '') + pct.toFixed(2) + '%</td>';
      }
      html += exitCheckCell(exitData, h, currency);
      html += '<td class="text-center"><button class="scan-btn" onclick="togglePortfolioEdit(\'' + h._market.replace(/'/g, "\\'") + '\', \'' + h.ticker.replace(/'/g, "\\'") + '\')" style="padding:4px 8px;font-size:0.8rem;min-width:28px;">✎</button> <button class="scan-btn" onclick="deleteHolding(\'' + h._market.replace(/'/g, "\\'") + '\', \'' + h.ticker.replace(/'/g, "\\'") + '\', \'' + (h.buy_date || '').replace(/'/g, "\\'") + '\', ' + (h.buy_price != null ? h.buy_price : 0) + ', ' + (h.quantity != null ? h.quantity : 0) + ')" style="padding:3px 8px;font-size:0.72rem;opacity:0.6;color:#e34948;">🗑</button></td>';
      html += '</tr>';
    }
  }
  tbody.innerHTML = html;
  renderHoldingsSortIndicator();
}

// ---- N-day-low exit check (per portfolio, switched on in Holdings toolbar) ----
async function fetchExitSignals() {
  try {
    const res = await fetch('/portfolio-exit-check');
    const r = await res.json();
    if (r.ok) {
      const map = new Map();
      for (const sg of r.signals || []) map.set(sg.portfolio + '|' + sg.ticker, sg);
      return { checks: r.checks || {}, map: map };
    }
  } catch (e) {
    console.warn('Could not load exit signals:', e.message);
  }
  return { checks: {}, map: new Map() };
}

function exitCountFor(exitData, portfolio) {
  let n = 0;
  exitData.map.forEach(function(sg) { if (sg.portfolio === portfolio && sg.status === 'exit') n++; });
  return n;
}

function exitCheckCell(exitData, h, currency) {
  const sg = exitData.map.get(h._market + '|' + h.ticker);
  if (!sg) return '<td class="text-right" style="color:var(--muted-dark);">-</td>';
  if (sg.status === 'no_data') return '<td class="text-right" style="color:var(--muted-dark);" title="No local candles for this symbol">no data</td>';
  const tip = sg.lookback + '-day low ' + currency + sg.level.toFixed(2) + ' · close ' + currency + sg.close.toFixed(2) + ' on ' + sg.date;
  if (sg.status === 'exit') {
    return '<td class="text-right" title="' + escapeHtml(tip + ' · closed below the low: exit next session') + '"><span style="background:#e34948;color:#fff;border-radius:4px;padding:2px 8px;font-weight:700;font-size:0.72rem;">EXIT</span></td>';
  }
  const near = sg.gap_pct != null && sg.gap_pct < 3;
  return '<td class="text-right" title="' + escapeHtml(tip) + '" style="color:' + (near ? '#d98a00' : 'var(--muted-dark)') + ';">' + (sg.gap_pct != null ? sg.gap_pct.toFixed(1) + '% above' : 'hold') + '</td>';
}

function syncExitCheckControls(checks) {
  const wrap = document.getElementById('pf-exit-check-wrap');
  const sel = document.getElementById('pf-market-filter');
  if (!wrap || !sel) return;
  const pf = sel.value;
  if (!pf || pf === 'all') { wrap.style.display = 'none'; return; }
  wrap.style.display = 'flex';
  const cfg = checks[pf];
  const nEl = document.getElementById('pf-exit-check-n');
  document.getElementById('pf-exit-check-on').checked = !!cfg;
  if (cfg) nEl.value = cfg.lookback;
  else if (!nEl.value) nEl.value = 20;
}

async function saveExitCheck() {
  const sel = document.getElementById('pf-market-filter');
  const pf = sel ? sel.value : '';
  if (!pf || pf === 'all') return;
  const enabled = document.getElementById('pf-exit-check-on').checked;
  const n = parseInt(document.getElementById('pf-exit-check-n').value, 10) || 20;
  try {
    const res = await fetch('/portfolio-exit-config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ portfolio: pf, enabled: enabled, lookback: n }),
    });
    const r = await res.json();
    if (!r.ok) { showToast('Exit check: ' + (r.error || 'failed'), 'error'); return; }
  } catch (e) {
    showToast('Exit check: ' + e.message, 'error');
    return;
  }
  renderHoldingsTable();
}

function renderHoldingsSortIndicator() {
  ['portfolio', 'symbol', 'name', 'buy_price', 'buy_date', 'quantity', 'current_price', 'pnl', 'pnl_pct'].forEach(function(col) {
    var el = document.getElementById('pf-sort-' + col);
    if (!el) return;
    if (holdingsSort.column === col) {
      el.textContent = holdingsSort.direction === 'asc' ? ' ▲' : ' ▼';
      el.style.color = 'var(--accent)';
    } else {
      el.textContent = '';
    }
  });
}

function sortHoldingsTable(column) {
  if (holdingsSort.column === column) {
    holdingsSort.direction = holdingsSort.direction === 'asc' ? 'desc' : 'asc';
  } else {
    holdingsSort.column = column;
    holdingsSort.direction = 'asc';
  }
  renderHoldingsSortIndicator();
  renderHoldingsTable();
}

function getHoldingSortValue(h, col) {
  switch (col) {
    case 'portfolio': return (h.portfolio || h._market || '').toUpperCase();
    case 'symbol': return h.ticker ? h.ticker.toUpperCase() : '';
    case 'name': {
      var info = industryMap ? industryMap.get(h.ticker) : null;
      return (info && info.name) ? info.name.toUpperCase() : h.ticker.toUpperCase();
    }
    case 'buy_price': return h.buy_price != null ? parseFloat(h.buy_price) : 0;
    case 'buy_date': return h.buy_date || '';
    case 'quantity': return h.quantity != null ? parseFloat(h.quantity) : 0;
    case 'current_price': return h.current_price != null ? h.current_price : 0;
    case 'pnl': {
      var bp = h.buy_price != null ? h.buy_price : 0;
      var qty = h.quantity != null ? h.quantity : 0;
      var cp = h.current_price != null ? h.current_price : bp;
      return (cp - bp) * qty;
    }
    case 'pnl_pct': {
      var bp = h.buy_price != null ? h.buy_price : 0;
      var qty = h.quantity != null ? h.quantity : 0;
      var cp = h.current_price != null ? h.current_price : bp;
      var pnl = (cp - bp) * qty;
      return bp * qty > 0 ? (pnl / (bp * qty)) * 100 : 0;
    }
    default: return '';
  }
}

function applyHoldingsFilter() {
  const select = document.getElementById('pf-market-filter');
  if (select) {
    localStorage.setItem('stockpatterns-portfolio-filter', select.value);
    portfolioFilter = select.value;
  }
  renderHoldingsTable();
}

async function loadPortfolioFilterOptions() {
  // Populate the holdings table filter dropdown with portfolio names from portfolio.json
  try {
    const res = await fetch('/portfolio-holdings');
    const result = await res.json();
    const select = document.getElementById('pf-market-filter');
    if (!select || !result.ok) return;
    const portfolioNames = result.portfolio_names || [];
    // Keep the "All Portfolios" option, replace the rest
    select.innerHTML = '<option value="all">All Portfolios</option>';
    for (const name of portfolioNames) {
      const opt = document.createElement('option');
      opt.value = name;
      opt.textContent = name;
      select.appendChild(opt);
    }
    // Restore saved filter if it still exists in the list
    const savedFilter = localStorage.getItem('stockpatterns-portfolio-filter') || 'all';
    const found = Array.from(select.options).some(o => o.value === savedFilter);
    if (found) {
      select.value = savedFilter;
    }
    portfolioFilter = select.value;
  } catch (e) {
    console.warn('Could not load portfolio filter options:', e.message);
  }
}

async function renderClosedTradesTable() {
  try {
    const res = await fetch('/closed-trades');
    const result = await res.json();
    const trades = result.ok && result.trades ? result.trades : [];

    const tbody = document.getElementById('pf-closed-body');
    const emptyEl = document.getElementById('pf-closed-empty');
    if (!tbody) return;

    if (trades.length === 0) {
      tbody.innerHTML = '';
      if (emptyEl) emptyEl.style.display = 'block';
      return;
    }
    if (emptyEl) emptyEl.style.display = 'none';

    // Apply sort state
    trades.sort((a, b) => {
      const col = closedSort.column;
      const va = getClosedSortValue(a, col);
      const vb = getClosedSortValue(b, col);
      let cmp = va < vb ? -1 : va > vb ? 1 : 0;
      if (closedSort.direction === 'desc') cmp = -cmp;
      return cmp;
    });

    let html = '';
    for (const t of trades) {
      const bp = t.buy_price != null ? t.buy_price : 0;
      const sp = t.sell_price != null ? t.sell_price : 0;
      const qty = t.quantity != null ? t.quantity : 0;
      const pnl = (sp - bp) * qty;
      const pct = bp * qty > 0 ? (pnl / (bp * qty)) * 100 : 0;
      const pc = pnlColor(pnl);
      const heldDays = t.held_days != null ? t.held_days : '-';
      const info = industryMap ? industryMap.get(t.ticker) : null;
      const symbolName = (info && info.name) ? info.name : t.ticker;

      html += '<tr>';
      html += '<td class="text-left" style="color:var(--text);">' + t.ticker + '</td>';
      html += '<td class="text-left" style="color:var(--muted-dark);font-size:0.72rem;">' + escapeHtml(symbolName) + '</td>';
      html += '<td class="text-left" style="color:var(--muted-dark);">' + (t.buy_date || '-') + '</td>';
      html += '<td class="text-left" style="color:var(--muted-dark);">' + (t.date || '-') + '</td>';
      html += '<td class="text-right" style="color:var(--muted-dark);">' + heldDays + '</td>';
      html += '<td class="text-right" style="color:var(--text);">' + (t.buy_price != null ? t.buy_price.toFixed(2) : '-') + '</td>';
      html += '<td class="text-right" style="color:var(--text);">' + (t.sell_price != null ? t.sell_price.toFixed(2) : '-') + '</td>';
      html += '<td class="text-right" style="color:' + pc + ';">' + (pnl >= 0 ? '+' : '') + pnl.toFixed(2) + '</td>';
      html += '<td class="text-right" style="color:' + pc + ';">' + (pnl >= 0 ? '+' : '') + pct.toFixed(2) + '%</td>';
      html += '<td class="text-left" style="color:var(--muted-dark);">' + (t.reason || 'Rank exit') + '</td>';
      html += '</tr>';
    }
    tbody.innerHTML = html;
    renderClosedSortIndicator();
  } catch (e) {
    console.error('Could not load closed trades:', e.message);
    const tbody = document.getElementById('pf-closed-body');
    if (tbody) tbody.innerHTML = '<tr><td colspan="10" class="text-center" style="color:#e34948;padding:20px;">Error loading closed trades</td></tr>';
  }
}

function renderClosedSortIndicator() {
  ['portfolio', 'symbol', 'name', 'buy_date', 'sell_date', 'held_days', 'buy_price', 'sell_price', 'pnl', 'pnl_pct'].forEach(function(col) {
    var el = document.getElementById('pf-sortc-' + col);
    if (!el) return;
    if (closedSort.column === col) {
      el.textContent = closedSort.direction === 'asc' ? ' ▲' : ' ▼';
      el.style.color = 'var(--accent)';
    } else {
      el.textContent = '';
    }
  });
}

function sortClosedTable(column) {
  if (closedSort.column === column) {
    closedSort.direction = closedSort.direction === 'asc' ? 'desc' : 'asc';
  } else {
    closedSort.column = column;
    closedSort.direction = 'asc';
  }
  renderClosedSortIndicator();
  renderClosedTradesTable();
}

function getClosedSortValue(t, col) {
  switch (col) {
    case 'portfolio': return (t.market || '').toUpperCase();
    case 'symbol': return t.ticker ? t.ticker.toUpperCase() : '';
    case 'name': {
      var info = industryMap ? industryMap.get(t.ticker) : null;
      return (info && info.name) ? info.name.toUpperCase() : t.ticker.toUpperCase();
    }
    case 'buy_date': return t.buy_date || '';
    case 'sell_date': return t.date || '';
    case 'held_days': return t.held_days != null ? parseFloat(t.held_days) : 0;
    case 'buy_price': return t.buy_price != null ? parseFloat(t.buy_price) : 0;
    case 'sell_price': return t.sell_price != null ? parseFloat(t.sell_price) : 0;
    case 'pnl': {
      var bp = t.buy_price != null ? t.buy_price : 0;
      var sp = t.sell_price != null ? t.sell_price : 0;
      var qty = t.quantity != null ? t.quantity : 0;
      return (sp - bp) * qty;
    }
    case 'pnl_pct': {
      var bp = t.buy_price != null ? t.buy_price : 0;
      var sp = t.sell_price != null ? t.sell_price : 0;
      var qty = t.quantity != null ? t.quantity : 0;
      var pnl = (sp - bp) * qty;
      return bp * qty > 0 ? (pnl / (bp * qty)) * 100 : 0;
    }
    default: return '';
  }
}

// Add Holding Dialog
async function openAddHoldingDialog() {
  const modal = document.getElementById('addHoldingModal');
  if (modal) {
    modal.style.display = 'flex';
    // Set default buy date to today
    const dateInput = document.getElementById('add-holding-buy-date');
    if (dateInput) dateInput.value = new Date().toISOString().split('T')[0];
    // Load portfolios into dropdown
    await loadPortfoliosIntoDropdown();
    // Auto-select the currently viewed portfolio (if not "All Portfolios")
    const portfolioSelect = document.getElementById('add-holding-portfolio');
    if (portfolioSelect && portfolioFilter && portfolioFilter !== 'all') {
      const found = Array.from(portfolioSelect.options).some(o => o.value === portfolioFilter);
      if (found) {
        portfolioSelect.value = portfolioFilter;
      }
    }
  }
}

async function loadPortfoliosIntoDropdown() {
  try {
    const res = await fetch('/portfolio-holdings');
    const result = await res.json();
    if (result.ok && result.portfolio_names) {
      const select = document.getElementById('add-holding-portfolio');
      if (select) {
        select.innerHTML = '';
        for (const name of result.portfolio_names) {
          const opt = document.createElement('option');
          opt.value = name;
          opt.textContent = name;
          select.appendChild(opt);
        }
      }
    }
  } catch (e) {
    console.warn('Could not load portfolios:', e.message);
  }
}

function closeAddHoldingDialog() {
  const modal = document.getElementById('addHoldingModal');
  if (modal) modal.style.display = 'none';
  // Clear form
  document.getElementById('add-holding-symbol').value = '';
  document.getElementById('add-holding-buy-price').value = '';
  document.getElementById('add-holding-qty').value = '';
}

// Create Portfolio Modal
function openCreatePortfolioDialog() {
  const modal = document.getElementById('createPortfolioModal');
  if (modal) modal.style.display = 'flex';
}

function closeCreatePortfolioDialog() {
  const modal = document.getElementById('createPortfolioModal');
  if (modal) modal.style.display = 'none';
  document.getElementById('create-portfolio-name').value = '';
  document.getElementById('create-portfolio-desc').value = '';
}

async function saveNewPortfolio() {
  const name = document.getElementById('create-portfolio-name').value.trim();
  const desc = document.getElementById('create-portfolio-desc').value.trim();

  if (!name) { alert('Portfolio name is required'); return; }

  const btn = document.querySelector('#createPortfolioModal .modal-footer .scan-btn');
  const originalText = btn.textContent;
  btn.disabled = true;
  btn.textContent = 'Creating…';

  try {
    const res = await fetch('/portfolio-create', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name }),
    });
    const result = await res.json();
    if (result.ok) {
      closeCreatePortfolioDialog();
      showToast('Portfolio "' + name + '" created', 'success');
      // Refresh portfolio dropdowns so the new portfolio is visible
      loadPortfoliosIntoDropdown();
      loadPortfolioFilterOptions();
      // Refresh overview if on portfolio page
      if (portfolioTab === 'overview') renderPortfolioOverview();
    } else {
      alert('Failed to create portfolio: ' + (result.error || 'unknown'));
    }
  } catch (e) {
    alert('Error: ' + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = originalText;
  }
}

async function deletePortfolio(name) {
  if (!confirm('Delete portfolio "' + name + '" and all its holdings?')) return;
  try {
    const res = await fetch('/portfolio-delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name }),
    });
    const result = await res.json();
    if (result.ok) {
      showToast('Portfolio "' + name + '" deleted', 'success');
      loadPortfolioFilterOptions();
      if (portfolioTab === 'overview') renderPortfolioOverview();
      if (portfolioTab === 'holdings') renderHoldingsTable();
    } else {
      alert('Failed to delete portfolio: ' + (result.error || 'unknown'));
    }
  } catch (e) {
    alert('Error: ' + e.message);
  }
}

async function saveNewHolding() {
  const portfolio = document.getElementById('add-holding-portfolio').value;
  const symbol = document.getElementById('add-holding-symbol').value.trim().toUpperCase();
  const buyPrice = parseFloat(document.getElementById('add-holding-buy-price').value);
  const buyDate = document.getElementById('add-holding-buy-date').value;
  const quantity = parseFloat(document.getElementById('add-holding-qty').value);

  if (!portfolio) { alert('Please select a portfolio'); return; }
  if (!symbol) { alert('Symbol is required'); return; }
  if (isNaN(buyPrice) || buyPrice <= 0) { alert('Valid buy price required'); return; }
  if (!buyDate) { alert('Buy date required'); return; }
  if (isNaN(quantity) || quantity <= 0) { alert('Valid quantity required'); return; }

  const btn = document.querySelector('#addHoldingModal .modal-footer .scan-btn');
  const originalText = btn.textContent;
  btn.disabled = true;
  btn.textContent = 'Adding…';

  try {
    const res = await fetch('/portfolio', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        market: portfolio,
        buys: [{ ticker: symbol, price: buyPrice, rank: 0, date: buyDate, quantity, portfolio }],
        sells: [],
        date: buyDate,
        capital: '',
        allow_duplicate: true
      }),
    });
    const result = await res.json();
    if (result.ok) {
      closeAddHoldingDialog();
      // Refresh current tab
      if (portfolioTab === 'overview') renderPortfolioOverview();
      else if (portfolioTab === 'holdings') renderHoldingsTable();
      else if (portfolioTab === 'closed') renderClosedTradesTable();
      // Also update legacy per-market portfolios if on momentum page
      loadPortfolio(portfolio);
    } else {
      alert('Failed to add holding: ' + (result.error || 'unknown'));
    }
  } catch (e) {
    alert('Error: ' + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = originalText;
  }
}

// ============ Symbol Auto-Fetch ============
let symbolSearchDebounce = null;
let activeSuggestionsId = null;

function hideSuggestions() {
  const ids = ['add-holding-symbol-suggestions', 'watchlist-suggestions'];
  for (const id of ids) {
    const el = document.getElementById(id);
    if (el) { el.style.display = 'none'; el.innerHTML = ''; }
  }
  activeSuggestionsId = null;
}

async function fetchSymbolSuggestions(inputId, suggestionsId) {
  const input = document.getElementById(inputId);
  const suggestions = document.getElementById(suggestionsId);
  if (!input || !suggestions) return;

  const q = input.value.trim().toUpperCase();
  if (!q || q.length < 1) {
    suggestions.style.display = 'none';
    suggestions.innerHTML = '';
    activeSuggestionsId = null;
    return;
  }

  activeSuggestionsId = suggestionsId;

  if (symbolSearchDebounce) clearTimeout(symbolSearchDebounce);
  symbolSearchDebounce = setTimeout(async () => {
    try {
      const res = await fetch('/symbols/search?q=' + encodeURIComponent(q) + '&limit=10');
      const result = await res.json();
      const symbols = result.ok && result.symbols ? result.symbols : [];
      suggestions.innerHTML = '';
      if (symbols.length === 0) {
        suggestions.style.display = 'none';
        return;
      }
      for (const s of symbols) {
        const div = document.createElement('div');
        div.style.padding = '8px 10px';
        div.style.fontSize = '0.85rem';
        div.style.color = 'var(--text)';
        div.style.borderBottom = '1px solid var(--border-light)';
        div.style.cursor = 'pointer';
        div.style.display = 'flex';
        div.style.justifyContent = 'space-between';
        div.style.alignItems = 'center';
        div.innerHTML = '<div><div style="font-weight:600;">' + s.symbol + '</div><div style="font-size:0.7rem;color:var(--muted-dark);">' + (s.name || '') + '</div></div><div style="font-size:0.7rem;color:var(--accent);font-weight:600;">' + s.market + '</div>';
        div.onclick = (e) => {
          e.stopPropagation();
          selectSuggestion(s.symbol, inputId, suggestionsId);
        };
        suggestions.appendChild(div);
      }
      suggestions.style.display = 'block';
    } catch (e) {
      console.warn('Symbol search failed:', e.message);
    }
  }, 150);
}

function selectSuggestion(symbol, inputId, suggestionsId) {
  const input = document.getElementById(inputId);
  const suggestions = document.getElementById(suggestionsId);
  if (input) input.value = symbol;
  if (suggestions) { suggestions.style.display = 'none'; suggestions.innerHTML = ''; }
  activeSuggestionsId = null;
  validateSymbol(symbol, inputId);
  if (inputId === 'watchlist-search') {
    addSearchedSymbol();
  }
}

async function validateSymbol(symbol, inputId) {
  const hintEl = document.getElementById(inputId === 'add-holding-symbol' ? 'add-holding-symbol-hint' : 'watchlist-search-hint');
  if (!hintEl) return;
  if (!symbol || symbol.length < 1) {
    hintEl.textContent = '';
    return;
  }
  try {
    const res = await fetch('/symbols/validate?symbol=' + encodeURIComponent(symbol));
    const result = await res.json();
    if (result.ok && result.valid) {
      hintEl.textContent = '✓ Valid — ' + (result.market || '');
      hintEl.style.color = '#1baf7a';
    } else {
      hintEl.textContent = '⚠ Not found in Nifty 500 / SP500';
      hintEl.style.color = '#e34948';
    }
  } catch (e) {
    hintEl.textContent = '';
  }
}

// Keyboard navigation for suggestions
document.addEventListener('keydown', function(e) {
  if (!activeSuggestionsId) return;
  const suggestions = document.getElementById(activeSuggestionsId);
  if (!suggestions || suggestions.style.display === 'none') return;
  const items = suggestions.querySelectorAll('div');
  if (items.length === 0) return;
  let current = -1;
  for (let i = 0; i < items.length; i++) {
    if (items[i] === document.activeElement) { current = i; break; }
  }
  if (e.key === 'ArrowDown') {
    e.preventDefault();
    current = (current + 1) % items.length;
    items[current].focus();
  } else if (e.key === 'ArrowUp') {
    e.preventDefault();
    current = (current - 1 + items.length) % items.length;
    items[current].focus();
  } else if (e.key === 'Enter') {
    e.preventDefault();
    if (current >= 0) items[current].click();
  } else if (e.key === 'Escape') {
    hideSuggestions();
  }
});

// ============ Custom Themed Date Picker ============
let activeDatePickerId = null;

function openDatePicker(inputId) {
  const input = document.getElementById(inputId);
  const popupId = inputId + '-picker';
  const popup = document.getElementById(popupId);
  if (!input || !popup) return;

  // Close any other open date picker
  if (activeDatePickerId && activeDatePickerId !== popupId) {
    const other = document.getElementById(activeDatePickerId);
    if (other) { other.style.display = 'none'; other.classList.remove('open'); }
  }

  const isOpen = popup.classList.contains('open');
  if (isOpen) {
    popup.style.display = 'none';
    popup.classList.remove('open');
    activeDatePickerId = null;
    return;
  }

  // Position popup below the input using fixed positioning (escapes modal overflow clipping)
  const rect = input.getBoundingClientRect();
  popup.style.left = rect.left + 'px';
  popup.style.top = (rect.top + rect.height + 6) + 'px';
  popup.style.width = Math.max(rect.width, 220) + 'px';

  popup.style.display = 'block';
  popup.classList.add('open');
  activeDatePickerId = popupId;

  // Parse existing value or use today
  let now = new Date();
  if (input.value) {
    const parts = input.value.split('-');
    if (parts.length === 3) {
      now = new Date(parseInt(parts[0], 10), parseInt(parts[1], 10) - 1, parseInt(parts[2], 10));
    }
  }
  renderCalendar(popupId, inputId, now.getFullYear(), now.getMonth());
}

function renderCalendar(popupId, inputId, year, month) {
  const popup = document.getElementById(popupId);
  if (!popup) return;

  const firstDay = new Date(year, month, 1);
  const lastDay = new Date(year, month + 1, 0);
  const today = new Date();
  today.setHours(0, 0, 0, 0);

  const monthNames = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
    'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

  let html = '<div class="date-picker-header">';
  html += '<button class="date-picker-nav" onclick="shiftMonth(\'' + popupId + '\', \'' + inputId + '\', -1);">&#9664;</button>';
  html += '<div class="date-picker-month-year" onclick="shiftMonth(\'' + popupId + '\', \'' + inputId + '\', 0);">' + monthNames[month] + ' ' + year + '</div>';
  html += '<button class="date-picker-nav" onclick="shiftMonth(\'' + popupId + '\', \'' + inputId + '\', 1);">&#9654;</button>';
  html += '</div>';

  html += '<div class="date-picker-grid">';
  ['Sun','Mon','Tue','Wed','Thu','Fri','Sat'].forEach(d => {
    html += '<div class="date-picker-weekday">' + d + '</div>';
  });

  const startOffset = firstDay.getDay();
  const daysInMonth = lastDay.getDate();
  let day = 1;

  // Leading blanks
  for (let i = 0; i < startOffset; i++) {
    html += '<div class="date-picker-day muted"></div>';
  }

  while (day <= daysInMonth) {
    const d = new Date(year, month, day);
    const isToday = d.getTime() === today.getTime();
    const cls = 'date-picker-day' + (isToday ? ' date-picker-today' : '');
    const selected = (input.value === year + '-' + String(month + 1).padStart(2, '0') + '-' + String(day).padStart(2, '0')) ? ' selected' : '';
    html += '<div class="' + cls + selected + '" onclick="selectDate(\'' + popupId + '\', \'' + inputId + '\', ' + year + ', ' + month + ', ' + day + ');">' + day + '</div>';
    day++;
  }

  popup.innerHTML = html;
}

function shiftMonth(popupId, inputId, delta) {
  const popup = document.getElementById(popupId);
  if (!popup) return;
  const header = popup.querySelector('.date-picker-month-year');
  if (!header) return;
  const m = header.textContent.match(/([A-Za-z]+)\s+(\d{4})/);
  if (!m) return;
  const monthNames = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  let month = monthNames.indexOf(m[1]);
  let year = parseInt(m[2], 10);
  if (delta === 0) {
    // Already showing; no-op (header click)
    return;
  }
  month += delta;
  if (month < 0) { month = 11; year--; }
  if (month > 11) { month = 0; year++; }
  renderCalendar(popupId, inputId, year, month);
}

function selectDate(popupId, inputId, year, month, day) {
  const input = document.getElementById(inputId);
  const popup = document.getElementById(popupId);
  if (!input || !popup) return;
  const dateStr = year + '-' + String(month + 1).padStart(2, '0') + '-' + String(day).padStart(2, '0');
  input.value = dateStr;
  input.dispatchEvent(new Event('change', { bubbles: true }));
  popup.style.display = 'none';
  popup.classList.remove('open');
  activeDatePickerId = null;
}

// Close date picker when clicking outside
document.addEventListener('click', (e) => {
  if (activeDatePickerId) {
    const popup = document.getElementById(activeDatePickerId);
    const inputId = activeDatePickerId.replace('-picker', '');
    const input = document.getElementById(inputId);
    if (popup && input && !popup.contains(e.target) && !input.contains(e.target)) {
      popup.style.display = 'none';
      popup.classList.remove('open');
      activeDatePickerId = null;
    }
  }
});

// ============ Import holdings from CSV ============
const HOLDINGS_SAMPLE_CSV =
  'Symbol,Buy Price,Quantity,Buy Date\n' +
  'RELIANCE,1285.50,10,2026-11-03\n' +
  'TCS,3420.00,5,2026-11-17\n' +
  'HDFCBANK,1702.25,12,2026-12-01\n';

function downloadHoldingsSampleCSV() {
  const blob = new Blob([HOLDINGS_SAMPLE_CSV], { type: 'text/csv' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'holdings-sample.csv';
  document.body.appendChild(a);
  a.click();
  setTimeout(function() { URL.revokeObjectURL(a.href); a.remove(); }, 0);
}

async function openImportHoldingsDialog() {
  const modal = document.getElementById('importHoldingsModal');
  if (!modal) return;
  document.getElementById('import-holdings-file').value = '';
  const out = document.getElementById('import-holdings-result');
  out.style.display = 'none';
  out.innerHTML = '';
  const select = document.getElementById('import-holdings-portfolio');
  select.innerHTML = '';
  try {
    const res = await fetch('/portfolio-holdings');
    const r = await res.json();
    const names = (r.all_portfolio_names || r.portfolio_names || []);
    for (const name of names) {
      const opt = document.createElement('option');
      opt.value = name;
      opt.textContent = name;
      select.appendChild(opt);
    }
  } catch (e) {
    console.warn('Could not load portfolios:', e.message);
  }
  if (!select.options.length) {
    alert('Create a portfolio first (New Portfolio).');
    return;
  }
  if (portfolioFilter && portfolioFilter !== 'all' &&
      Array.from(select.options).some(o => o.value === portfolioFilter)) {
    select.value = portfolioFilter;
  }
  modal.style.display = 'flex';
}

function closeImportHoldingsDialog() {
  const modal = document.getElementById('importHoldingsModal');
  if (modal) modal.style.display = 'none';
}

async function submitImportHoldings() {
  const portfolio = document.getElementById('import-holdings-portfolio').value;
  const fileEl = document.getElementById('import-holdings-file');
  const modeEl = document.querySelector('input[name="import-holdings-mode"]:checked');
  const mode = modeEl ? modeEl.value : 'add';
  const out = document.getElementById('import-holdings-result');
  if (!portfolio) { alert('Please select a portfolio'); return; }
  if (!fileEl.files || !fileEl.files[0]) { alert('Choose a CSV file'); return; }
  if (mode === 'replace' && !confirm('Replace ALL holdings in "' + portfolio + '" with this file?')) return;
  const btn = document.getElementById('import-holdings-btn');
  btn.disabled = true;
  btn.textContent = 'Importing…';
  try {
    const text = await fileEl.files[0].text();
    const res = await fetch('/portfolio-import', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ portfolio: portfolio, csv: text, mode: mode }),
    });
    const r = await res.json();
    let html = '';
    if (r.ok) {
      html += '<div style="color:#1baf7a;font-weight:600;">Imported ' + r.imported + ' holding(s) into ' + escapeHtml(portfolio) +
        (r.duplicates_skipped ? ', ' + r.duplicates_skipped + ' duplicate(s) skipped' : '') + '.</div>';
    } else {
      html += '<div style="color:#e34948;font-weight:600;">' + escapeHtml(r.error || 'Import failed') + '</div>';
    }
    if (r.errors && r.errors.length) {
      html += '<div style="color:#e34948;margin-top:6px;">Skipped rows:</div><ul style="margin:4px 0 0 18px;color:var(--muted-dark);">' +
        r.errors.map(e => '<li>' + escapeHtml(e) + '</li>').join('') + '</ul>';
    }
    out.innerHTML = html;
    out.style.display = 'block';
    if (r.ok) {
      const sel = document.getElementById('pf-market-filter');
      if (typeof loadPortfolioFilterOptions === 'function') await loadPortfolioFilterOptions();
      if (sel && Array.from(sel.options).some(o => o.value === portfolio)) {
        sel.value = portfolio;
        applyHoldingsFilter();
      } else {
        renderHoldingsTable();
      }
    }
  } catch (e) {
    out.innerHTML = '<div style="color:#e34948;">Error: ' + escapeHtml(e.message) + '</div>';
    out.style.display = 'block';
  } finally {
    btn.disabled = false;
    btn.textContent = 'Import';
  }
}

function exportHoldingsCSV() {
  // Gather all holdings across markets (from Universe Config, not hardcoded).
  const markets = (marketsLists || []).map(m => m.name).filter(Boolean);
  let allRows = [];
  for (const m of markets) {
    const holdings = momentumPortfolios[m]?.holdings || [];
    for (const h of holdings) {
      const bp = h.buy_price || 0;
      const qty = h.quantity || 0;
      const cp = h.current_price || bp;
      const pnl = (cp - bp) * qty;
      const pct = bp * qty > 0 ? (pnl / (bp * qty)) * 100 : 0;
      allRows.push({
        Market: m,
        Symbol: h.ticker,
        'Buy Price': bp,
        'Buy Date': h.buy_date || '',
        Quantity: qty,
        'Current Price': cp,
        PnL: pnl,
        'PnL %': pct.toFixed(2)
      });
    }
  }
  if (allRows.length === 0) { alert('No holdings to export'); return; }
  downloadCSV(allRows, 'portfolio-holdings-' + new Date().toISOString().split('T')[0] + '.csv');
}

function exportClosedTradesCSV() {
  const trades = momentumClosedTrades || [];
  if (trades.length === 0) { alert('No closed trades to export'); return; }
  let allRows = [];
  for (const t of trades) {
    const bp = t.buy_price || 0;
    const sp = t.sell_price || 0;
    const qty = t.quantity || 0;
    const pnl = (sp - bp) * qty;
    const pct = bp * qty > 0 ? (pnl / (bp * qty)) * 100 : 0;
    allRows.push({
      Market: t.market || '',
      Symbol: t.ticker,
      'Buy Date': t.buy_date || '',
      'Sell Date': t.date || '',
      'Held Days': t.held_days || '',
      'Buy Price': bp,
      'Sell Price': sp,
      Quantity: qty,
      PnL: pnl,
      'PnL %': pct.toFixed(2),
      Reason: t.reason || ''
    });
  }
  downloadCSV(allRows, 'closed-trades-' + new Date().toISOString().split('T')[0] + '.csv');
}

function downloadCSV(rows, filename) {
  if (!rows.length) return;
  const headers = Object.keys(rows[0]);
  const csv = [headers.join(',')].concat(rows.map(r => headers.map(h => '"' + String(r[h] || '').replace(/"/g, '""') + '"').join(','))).join('\n');
  const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob);
  link.download = filename;
  link.click();
  URL.revokeObjectURL(link.href);
}

// loadPortfolio is defined above; the overview refresh is handled inside it.

async function executeMomentumRebalance(market) {
  const rebId = 'mom-' + market.toLowerCase().replace(/ /g, '-') + '-rebalance';
  const el = document.getElementById(rebId);
  if (!el) return;

  // Compute rebalance actions from saved snapshot + current portfolio (no new scan)
  const res = await fetch('/momentum-rebalance', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ market, top_n: momentumTopN[market], exit_rank: momentumExitRank[market] }),
  });
  const result = await res.json();

  if (!result.ok) {
    el.innerHTML = '<div style="padding: 16px; text-align: center; color: #e34948;">Rebalance failed: ' + (result.error || 'unknown error') + '</div>';
    return;
  }

  const rebalance = result.rebalance || [];
  const sells = rebalance.filter(r => r.action === 'SELL');
  const buys = rebalance.filter(r => r.action === 'BUY');

  // Confirm with user
  const sellList = sells.map(r => r.ticker + ' (rank #' + r.rank + ')').join(', ');
  const buyList = buys.map(r => r.ticker + ' (rank #' + r.rank + ')').join(', ');
  let msg = 'Execute rebalance for ' + market + '?\\n';
  if (sellList) msg += '\\nSELL: ' + sellList;
  if (buyList) msg += '\\nBUY: ' + buyList;
  if (!sellList && !buys) msg += '\\nNo changes needed.';
  if (!confirm(msg)) return;

  // Show rebalance actions in the rebalance div
  let rebHtml = '';
  if (sells.length > 0 || buys.length > 0) {
    rebHtml += '<div style="margin-bottom:6px;"><span style="color:#e34948;font-weight:600;">SELL:</span> ' + sells.map(r => r.ticker + '(#' + r.rank + ')').join(', ') + '</div>';
    rebHtml += '<div><span style="color:#1baf7a;font-weight:600;">BUY:</span> ' + buys.map(r => r.ticker + '(#' + r.rank + ')').join(', ') + '</div>';
  } else {
    rebHtml = '<div style="padding:16px;text-align:center;color:var(--empty-text);">No rebalance needed</div>';
  }
  el.innerHTML = '<div style="padding: 16px; text-align: center; color: #1baf7a;">Rebalance executed for ' + market + ' on the next trading day.</div>' + rebHtml;

  // Render affected-stocks list (add/exit) below Execute Rebalance — persists until user clicks Rebalance Finished
  renderAffectedStocks(market, sells, buys);

  // Persist pending state so it survives page reloads until user clicks Rebalance Finished
  const key = market.toLowerCase().replace(/ /g, '-');
  localStorage.setItem('stockpatterns-mom-pending-' + key, JSON.stringify({ sells, buys, scan_date: result.scan_date }));
  localStorage.removeItem('stockpatterns-mom-finished-' + key);

  // Save portfolio: add buys, remove sells, record closed trades with PnL
  const tradeDate = new Date().toISOString().split('T')[0];
  const portfolioKey = momentumKeyByMarket[market] || market.toLowerCase().replace(/ /g, '_');
  const capital = momentumCapital[portfolioKey] || '';
  await savePortfolio(market, buys, sells, tradeDate, capital);

  // Refresh closed trades display
  loadClosedTrades();

  // Refresh portfolio display
  loadPortfolio(market);

  // Re-render momentum results to reflect updated portfolio state
  loadSavedMomentumResults(market);
}

function doRebalance(market) {
  const key = market.toLowerCase().replace(/ /g, '-');
  const rebEl = document.getElementById('mom-' + key + '-rebalance');
  const finishedBtn = document.getElementById('mom-' + key + '-finished-btn');
  if (!rebEl) return;

  // Compute rebalance actions from saved snapshot + current portfolio
  const res = fetch('/momentum-rebalance', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ market, top_n: momentumTopN[market], exit_rank: momentumExitRank[market] }),
  })
  .then(r => r.json())
  .then(result => {
    if (!result.ok) {
      rebEl.innerHTML = '<div style="padding: 16px; text-align: center; color: #e34948;">Rebalance failed: ' + (result.error || 'unknown error') + '</div>';
      return;
    }

    const rebalance = result.rebalance || [];
    const sells = rebalance.filter(r => r.action === 'SELL');
    const buys = rebalance.filter(r => r.action === 'BUY');

    if (!sells.length && !buys.length) {
      rebEl.innerHTML = '<div style="padding:12px;text-align:center;color:var(--empty-text);">No rebalance needed</div>';
      if (finishedBtn) finishedBtn.style.display = 'none';
      return;
    }

    // Collect exit prices from the DOM inputs (pre-filled with current snapshot price)
    const sellPrices = {};
    for (const s of sells) {
      const input = document.getElementById('exit-price-' + key + '-' + s.ticker);
      sellPrices[s.ticker] = input ? parseFloat(input.value) : (s.price || 0);
    }

    // Confirm with user
    const sellList = sells.map(r => r.ticker + ' (exit @ ' + (sellPrices[r.ticker] || 0).toFixed(2) + ')').join(', ');
    const buyList = buys.map(r => r.ticker + ' (rank #' + r.rank + ')').join(', ');
    let msg = 'Execute rebalance for ' + market + '?\n';
    if (sellList) msg += '\nSELL: ' + sellList;
    if (buyList) msg += '\nBUY: ' + buyList;
    if (!confirm(msg)) return;

    // Attach exit prices to sells
    const sellsWithPrices = sells.map(s => ({
      ticker: s.ticker,
      rank: s.rank,
      price: sellPrices[s.ticker] || 0,
    }));
    const buysWithPrices = buys.map(b => ({
      ticker: b.ticker,
      rank: b.rank,
      price: b.price || 0,
    }));

    // Save portfolio: add buys, remove sells, record closed trades with PnL
    const tradeDate = new Date().toISOString().split('T')[0];
    const portfolioKey = momentumKeyByMarket[market] || market.toLowerCase().replace(/ /g, '_');
    const capital = momentumCapital[portfolioKey] || '';
    return savePortfolio(market, buysWithPrices, sellsWithPrices, tradeDate, capital).then(() => {
      // Refresh closed trades display
      return loadClosedTrades();
    }).then(() => {
      // Refresh portfolio display
      return loadPortfolio(market);
    }).then(() => {
      // Clear the affected stocks list and hide button
      if (rebEl) rebEl.innerHTML = '<div style="padding:12px;text-align:center;color:var(--empty-text);">Rebalance executed ✓</div>';
      if (finishedBtn) finishedBtn.style.display = 'none';

      // Mark finished in localStorage
      localStorage.setItem('stockpatterns-mom-finished-' + key, 'true');
      localStorage.removeItem('stockpatterns-mom-pending-' + key);

      // Re-render momentum results to reflect updated portfolio state
      loadSavedMomentumResults(market);
    });
  })
  .catch(e => {
    console.error('doRebalance error:', e);
    rebEl.innerHTML = '<div style="padding: 16px; text-align: center; color: #e34948;">Rebalance error: ' + e.message + '</div>';
  });
}

async function addToClosedTrades(sells) {
  if (!sells || sells.length === 0) return;
  try {
    const res = await fetch('/save-closed-trades', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ sells, date: new Date().toISOString().split('T')[0] }),
    });
    const result = await res.json();
    if (!result.ok) {
      console.warn('Could not save closed trades:', result.error);
    }
  } catch (e) {
    console.warn('Closed trades save error:', e.message);
  }
}

async function loadClosedTrades() {
  try {
    const res = await fetch('/closed-trades');
    const result = await res.json();
    if (!result.ok || !result.trades) {
      momentumClosedTrades = [];
      renderClosedTrades();
      return;
    }
    momentumClosedTrades = result.trades;
    renderClosedTrades();
  } catch (e) {
    momentumClosedTrades = [];
    renderClosedTrades();
    console.error('Could not load closed trades:', e.message);
  }
}

// ============ Market Page ============

let marketTabMarket = defaultMarket("India");
let marketTab = 'indices';
let _marketInitDone = false;   // first Markets render in this page load
function _isReloadNav() {
  try {
    const nav = performance.getEntriesByType('navigation')[0];
    return !!nav && nav.type === 'reload';
  } catch (_) { return false; }
}
let marketSearchTicker = '';
let sectorPeriod = '1m';
let rotationPeriod = '1m';

// RRG sector list sort state
let rrgSort = { key: 'delta', dir: 'desc' }; // delta | sector | quadrant

function toggleRRGSort(key) {
  if (rrgSort.key === key) {
    rrgSort.dir = rrgSort.dir === 'asc' ? 'desc' : 'asc';
  } else {
    rrgSort.key = key;
    rrgSort.dir = 'desc';
  }
  loadRRGSectors();
}


function updateNewsIndustryDropdown(isUs) {
  const newsTitle = document.getElementById('news-title');
  const newsSectorSel = document.getElementById('news-sector');
  const newsIndustrySel = document.getElementById('news-industry');
  if (newsTitle) newsTitle.textContent = isUs ? 'US Stock News (S&P 500 Industries)' : 'Sector & Stock News (India)';
  if (newsSectorSel) newsSectorSel.style.display = isUs ? 'none' : '';
  if (newsIndustrySel) {
    newsIndustrySel.style.display = isUs ? '' : 'none';
    if (isUs) {
      const industries = [
        'Communication Services','Consumer Discretionary','Consumer Staples','Energy',
        'Financials','Health Care','Industrials','Information Technology','Materials',
        'Real Estate','Utilities'
      ];
      let opts = '<option value="">US Industry</option>';
      industries.forEach(ind => { opts += '<option value="' + ind + '">' + ind + '</option>'; });
      newsIndustrySel.innerHTML = opts;
    }
  }
}

function setMarketSearch(ticker) {
  marketSearchTicker = ticker.trim().toUpperCase();
  localStorage.setItem('stockpatterns-market-search', marketSearchTicker);
  addMarketSearchToHistory(marketSearchTicker);
  const input = document.getElementById('market-search');
  const clearBtn = document.getElementById('market-search-clear');
  if (input) input.value = marketSearchTicker;
  if (clearBtn) clearBtn.style.visibility = marketSearchTicker ? 'visible' : 'hidden';
  hideMarketSearchDropdown();
  loadMarketTab(marketTab);
}

function getMarketSearchHistory() {
  try {
    const raw = localStorage.getItem('stockpatterns-market-searches');
    return raw ? JSON.parse(raw) : [];
  } catch (e) { return []; }
}

function addMarketSearchToHistory(ticker) {
  if (!ticker) return;
  const list = getMarketSearchHistory();
  const idx = list.indexOf(ticker);
  if (idx >= 0) list.splice(idx, 1);
  list.unshift(ticker);
  if (list.length > 10) list.length = 10;
  localStorage.setItem('stockpatterns-market-searches', JSON.stringify(list));
}

function showMarketSearchDropdown() {
  const list = getMarketSearchHistory();
  const el = document.getElementById('market-search-dropdown');
  const input = document.getElementById('market-search');
  if (!el || !input || list.length === 0) { el.style.display = 'none'; return; }
  const html = list.map(t => '<div class="market-search-item" onclick="setMarketSearch(\'' + t.replace(/'/g, "\\'") + '\'); return false;">' + t + '</div>').join('');
  el.innerHTML = '<div style="padding: 4px 0; font-size: 0.68rem; color: var(--muted-dark); text-transform: uppercase; letter-spacing: 0.4px; font-weight: 700; padding-left: 6px;">Recent</div>' +
    '<div style="border: 1px solid var(--border); border-top: none; border-radius: 0 0 4px 4px; background: var(--surface); max-height: 200px; overflow-y: auto;">' + html + '</div>';
  el.style.display = 'block';
  el.style.width = input.offsetWidth + 'px';
  el.style.top = (input.offsetTop + input.offsetHeight) + 'px';
  el.style.left = input.offsetLeft + 'px';
  el.style.position = 'absolute';
  el.style.zIndex = '50';
}

function hideMarketSearchDropdown() {
  const el = document.getElementById('market-search-dropdown');
  if (el) el.style.display = 'none';
}

function clearMarketSearch() {
  marketSearchTicker = '';
  localStorage.removeItem('stockpatterns-market-search');
  const input = document.getElementById('market-search');
  const clearBtn = document.getElementById('market-search-clear');
  if (input) input.value = '';
  if (clearBtn) clearBtn.style.visibility = 'hidden';
  loadMarketTab(marketTab);
}

function updateMarketSearchClear() {
  const input = document.getElementById('market-search');
  const clearBtn = document.getElementById('market-search-clear');
  if (input && clearBtn) {
    const hasText = input.value.trim() ? true : false;
    clearBtn.style.visibility = hasText ? 'visible' : 'hidden';
    // If the user cleared the text by typing/deleting (not via the Clear button),
    // reset the search state so the filter is actually removed.
    if (!hasText && marketSearchTicker) {
      marketSearchTicker = '';
      localStorage.removeItem('stockpatterns-market-search');
      loadMarketTab(marketTab);
    }
  }
}

function renderMarketFilterTabs() {
  const container = document.getElementById('market-filter-tabs');
  if (!container) return;
  container.innerHTML = '';
  if (!marketsLists || marketsLists.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'filter-btn';
    empty.textContent = '(no markets configured)';
    empty.style.opacity = '0.5';
    empty.style.pointerEvents = 'none';
    container.appendChild(empty);
    return;
  }
  for (const m of marketsLists) {
    const btn = document.createElement('div');
    btn.className = 'filter-btn';
    btn.id = 'mkt-' + m.name.toLowerCase().replace(/ /g, '-');
    btn.textContent = m.name;
    btn.addEventListener('click', () => setMarketTab(m.name));
    container.appendChild(btn);
  }
}

function setMarketTab(market, clearSearch = true) {
  marketTabMarket = market;
  localStorage.setItem('stockpatterns-market', market);

  // When the user switches markets, reset the single-stock search so the
  // new market starts from a market-wide view (a searched ticker may not
  // exist in the new market's universe).
  if (clearSearch && marketSearchTicker) {
    marketSearchTicker = '';
    localStorage.removeItem('stockpatterns-market-search');
    const msearchInput = document.getElementById('market-search');
    const msearchClear = document.getElementById('market-search-clear');
    if (msearchInput) msearchInput.value = '';
    if (msearchClear) msearchClear.style.visibility = 'hidden';
  }

  document.querySelectorAll('#market-filter-tabs .filter-btn').forEach(el => {
    el.classList.remove('active');
  });
  const btn = document.getElementById('mkt-' + market.toLowerCase().replace(/ /g, '-'));
  if (btn) btn.classList.add('active');

  // Resolve the market's type from the Universe config so that tab visibility
  // (sectors, sentiment, fundamentals) follows the configured market rather
  // than hardcoded name strings.
  const mktEntry = (marketsLists || []).find(m => m.name === market);
  const isUs = mktEntry ? mktEntry.country === 'US' : marketCountry(market) === 'US';
  const isIndian = mktEntry ? mktEntry.country === 'India' : marketCountry(market) === 'India';
  const isEtf = mktEntry ? String(mktEntry.name).toLowerCase().includes('etf') : market.toLowerCase().includes('etf');
  const isStocksMarket = (isIndian || isUs) && !isEtf;

  // Per-market visibility flags from Universe Config. Default to true when
  // absent (backwards compat for entries saved before these fields existed).
  const showNews = mktEntry ? mktEntry.showNews !== false : true;
  const showSectorData = mktEntry ? mktEntry.showSectorData !== false : true;
  const showFundamentals = mktEntry ? mktEntry.showFundamentals !== false : true;

  // Sector Performance, Sector Movement, RRG & Rotation Map are controlled
  // by the per-market showSectorData flag instead of hardcoded stock/ETF logic.
  const isSectorMarket = showSectorData;
  const sectorTab = document.getElementById('tab-market-sector');
  const sectorMovementTab = document.getElementById('tab-market-sector-movement');
  const rrgTab = document.getElementById('tab-market-rrg');
  const rotationTab = document.getElementById('tab-market-rotation');


  // Show/hide US industry dropdown in the News tab based on market.
  updateNewsIndustryDropdown(isUs);


  // Update panel titles for US vs Indian markets.
  const sectorTitle = document.getElementById('sector-panel-title');
  const sectorMovementTitle = document.getElementById('sector-movement-panel-title');
  const rrgTitle = document.getElementById('rrg-panel-title');
  if (sectorTitle) sectorTitle.textContent = isUs ? 'US Industry Performance — equal-weighted constituent returns across periods (click a column to sort)' : 'Sector Performance — equal-weighted constituent returns across periods (click a column to sort)';
  if (sectorMovementTitle) sectorMovementTitle.textContent = isUs ? 'Industry Movement — month-over-month change in industry returns & rank (' + market + ')' : 'Sector Movement — month-over-month change in sector returns & rank (' + market + ')';
  if (rrgTitle) rrgTitle.textContent = isUs ? 'RRG — Relative Rotation Chart (' + market + ')' : 'RRG — Relative Rotation Chart (' + market + ')';

  const sentimentTab = document.getElementById('tab-market-sentiment');
  const sentimentPanel = document.getElementById('market-panel-sentiment');

  // Sentiment (FII/DII) is India-specific (NSE). Hide for US Stocks and Indian ETFs.
  const isSentimentMarket = isIndian && isStocksMarket;
  if (sentimentTab) sentimentTab.style.display = isSentimentMarket ? '' : 'none';
  if (sentimentPanel) sentimentPanel.style.display = isSentimentMarket ? '' : 'none';
  if (!isSentimentMarket && marketTab === 'sentiment') {
    switchMarketTab('breadth');
  }

  const insidersTab = document.getElementById('tab-market-insiders');
  const insidersPanel = document.getElementById('market-panel-insiders');

  // Insiders (SEBI PIT + NSE Bulk/Block/Large Deals) is India-specific.
  // Hide for US Stocks and Indian ETFs.
  const isInsidersMarket = isIndian && isStocksMarket;
  if (insidersTab) insidersTab.style.display = isInsidersMarket ? '' : 'none';
  if (insidersPanel) insidersPanel.style.display = isInsidersMarket ? '' : 'none';
  if (!isInsidersMarket && marketTab === 'insiders') {
    switchMarketTab('breadth');
  }

  // Events (NSE event calendar) is India-specific; hidden for US and ETF tabs.
  const eventsTab = document.getElementById('tab-market-events');
  const eventsPanel = document.getElementById('market-panel-events');
  if (eventsTab) eventsTab.style.display = isInsidersMarket ? '' : 'none';
  if (eventsPanel) eventsPanel.style.display = isInsidersMarket ? '' : 'none';
  if (!isInsidersMarket && marketTab === 'events') {
    switchMarketTab('breadth');
  }

  const fundamentalsTab = document.getElementById('tab-market-fundamentals');
  const fundamentalsPanel = document.getElementById('market-panel-fundamentals');
  // Fundamentals controlled by per-market showFundamentals flag.
  const isFundamentalsMarket = showFundamentals;
  if (fundamentalsTab) fundamentalsTab.style.display = isFundamentalsMarket ? '' : 'none';
  if (fundamentalsPanel) fundamentalsPanel.style.display = isFundamentalsMarket ? '' : 'none';
  if (!isFundamentalsMarket && marketTab === 'fundamentals') {
    switchMarketTab('breadth');
  }

  const newsTab = document.getElementById('tab-market-news');
  const newsPanel = document.getElementById('market-panel-news');
  // News controlled by per-market showNews flag.
  const isNewsMarket = showNews;
  if (newsTab) newsTab.style.display = isNewsMarket ? '' : 'none';
  if (newsPanel) newsPanel.style.display = isNewsMarket ? '' : 'none';
  if (!isNewsMarket && marketTab === 'news') {
    switchMarketTab('breadth');
  }

  if (isSectorMarket) {
    if (sectorTab) sectorTab.style.display = '';
    if (sectorMovementTab) sectorMovementTab.style.display = '';
    if (rrgTab) rrgTab.style.display = '';
    if (rotationTab) rotationTab.style.display = '';
  } else {
    if (sectorTab) sectorTab.style.display = 'none';
    if (sectorMovementTab) sectorMovementTab.style.display = 'none';
    if (rrgTab) rrgTab.style.display = 'none';
    if (rotationTab) rotationTab.style.display = 'none';
    // If currently on a hidden tab, switch to breadth
    if (marketTab === 'sector' || marketTab === 'sector-movement' || marketTab === 'rrg' || marketTab === 'rotation') {
      switchMarketTab('breadth');
    }
  }

  loadMarketTab(marketTab);
}

function switchMarketTab(tab) {
  marketTab = tab;
  localStorage.setItem('stockpatterns-market-tab', tab);
  try { sessionStorage.setItem('stockpatterns-market-tab', tab); } catch (_) {}
  ['tab-market-indices','tab-market-breadth','tab-market-movers','tab-market-sector','tab-market-sector-movement','tab-market-rrg','tab-market-rotation','tab-market-news','tab-market-sentiment','tab-market-fundamentals','tab-market-insiders','tab-market-events'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.classList.remove('active');
  });
  const btn = document.getElementById('tab-market-' + tab);
  if (btn) btn.classList.add('active');
  ['market-panel-indices','market-panel-breadth','market-panel-movers','market-panel-sector','market-panel-sector-movement','market-panel-rrg','market-panel-rotation','market-panel-news','market-panel-sentiment','market-panel-fundamentals','market-panel-insiders','market-panel-events'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.classList.toggle('active', id === 'market-panel-' + tab);
  });
  loadMarketTab(tab);
}

function setSectorPeriod(p) {
  sectorPeriod = p;
  localStorage.setItem('stockpatterns-sector-period', p);
  ['sector-period-1m','sector-period-3m','sector-period-6m','sector-period-12m'].forEach(id => {
    const el = document.getElementById(id); if (el) el.classList.remove('active');
  });
  const el = document.getElementById('sector-period-' + p); if (el) el.classList.add('active');
  if (marketTab === 'sector') loadMarketTab('sector');
}

function setRotationPeriod(p) {
  rotationPeriod = p;
  localStorage.setItem('stockpatterns-rotation-period', p);
  ['rotation-period-1m','rotation-period-3m','rotation-period-6m','rotation-period-12m'].forEach(id => {
    const el = document.getElementById(id); if (el) el.classList.remove('active');
  });
  const el = document.getElementById('rotation-period-' + p); if (el) el.classList.add('active');
  if (marketTab === 'rotation') loadMarketTab('rotation');
}

// ============ Sectors Page (standalone) ============
// Note: page HTML is injected via innerHTML, so init runs from showPage()
// instead of DOMContentLoaded.

let sectorsPageMarket = defaultMarket("India");
let sectorsPagePeriod = '1m';
let sectorsPageData = [];
let sectorsPageSortCol = 'delta_pct';
let sectorsPageSortDir = 'desc';

function setSectorsPageMarket(m) {
  sectorsPageMarket = m;
  localStorage.setItem('stockpatterns-sectors-page-market', m);
  setSectorsPageMarketActive();
  loadSectorsPageData();
}

function setSectorsPageMarketActive() {
  // Deactivate all sector market buttons, then activate the current one.
  const container = document.getElementById('sect-mkt-buttons');
  if (!container) return;
  for (const btn of container.querySelectorAll('.filter-btn')) {
    btn.classList.remove('active');
  }
  const btn = document.getElementById('sect-mkt-' + marketSlug(sectorsPageMarket));
  if (btn) btn.classList.add('active');
}

function setSectorsPagePeriod(p) {
  sectorsPagePeriod = p;
  localStorage.setItem('stockpatterns-sectors-page-period', p);
  ['sect-period-1m','sect-period-3m','sect-period-6m','sect-period-12m'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.classList.remove('active');
  });
  const el = document.getElementById('sect-period-' + p);
  if (el) el.classList.add('active');
  loadSectorsPageData();
}

function sectorsPageDisplayName(name) {
  const map = {
    'AUTO': 'Auto',
    'BANK': 'Bank',
    'CEMENT': 'Cement',
    'CAPITAL_GOODS': 'Capital Goods',
    'CHEMICALS': 'Chemicals',
    'CONSTRUCTION': 'Construction',
    'CONSUMER_SERVICE': 'Consumer Service',
    'FINANCIAL_SERVICE': 'Financial Services',
    'FMCG': 'FMCG',
    'HEALTHCARE': 'Healthcare',
    'HOSPITALS': 'Hospitals',
    'HOUSING_FINANCE': 'Housing Finance',
    'INSURANCE': 'Insurance',
    'IT': 'IT',
    'MEDIA': 'Media',
    'METAL': 'Metal',
    'NBFC': 'NBFC',
    'PHARMA': 'Pharma',
    'POWER': 'Power',
    'PRIVATE_BANK': 'Private Bank',
    'PSU_BANK': 'PSU Bank',
    'REALTY': 'Realty',
    'RETAIL': 'Retail',
    'TELECOMMUNICATION': 'Telecom',
    'CONSUMER_DURABLES': 'Consumer Durables',
    'OIL_AND_GAS': 'Oil & Gas',
  };
  return map[name] || name.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
}

async function loadSectorsPageData() {
  const wrap = document.getElementById('sectors-table-wrap');
  const status = document.getElementById('sector-status');
  if (!wrap || !status) return;
  status.textContent = 'Loading…';
  status.style.color = '#2a78d6';
  wrap.innerHTML = '<div class="empty-state">Loading sector data…</div>';

  try {
    const periods = ['1m', '3m', '6m', '12m'];
    const perfResults = {};
    await Promise.all(periods.map(async (p) => {
      const res = await fetch('/sector-performance?market=' + encodeURIComponent(sectorsPageMarket) + '&period=' + encodeURIComponent(p));
      const r = await res.json();
      perfResults[p] = r.ok ? (r.sectors || []) : [];
    }));

    let movement = [];
    const mvRes = await fetch('/sector-movement?market=' + encodeURIComponent(sectorsPageMarket) + '&period=' + encodeURIComponent(sectorsPagePeriod));
    const mv = await mvRes.json();
    if (mv.ok) {
      movement = mv.movement || [];
      document.getElementById('sector-latest-date').textContent = mv.latest_date || '—';
      document.getElementById('sector-previous-date').textContent = mv.previous_date || '—';
    } else {
      document.getElementById('sector-latest-date').textContent = '—';
      document.getElementById('sector-previous-date').textContent = '—';
    }

    const sectorMap = {};
    periods.forEach(p => {
      perfResults[p].forEach(s => {
        if (!sectorMap[s.sector]) {
          sectorMap[s.sector] = { sector: s.sector, symbol_count: s.symbol_count, total_symbols: s.total_symbols };
        }
        sectorMap[s.sector]['p' + p] = s.return_pct;
        sectorMap[s.sector]['rs' + p] = s.rs_pct;
        sectorMap[s.sector]['rank' + p] = s.rank;
      });
    });

    const moveMap = {};
    movement.forEach(m => { moveMap[m.sector] = m; });

    const merged = Object.values(sectorMap).map(s => {
      const mv = moveMap[s.sector] || {};
      return {
        ...s,
        delta_pct: mv.delta_pct ?? null,
        latest_rank: mv.latest_rank ?? null,
        previous_rank: mv.previous_rank ?? null,
        rank_change: mv.rank_change ?? null,
      };
    });

    sectorsPageData = merged;
    sectorsPageSortCol = 'delta_pct';
    sectorsPageSortDir = 'desc';
    renderSectorsTable(merged);

    status.textContent = 'Loaded ' + merged.length + ' sectors';
    status.style.color = '#1b6b3a';
  } catch (e) {
    console.error('Sector load error:', e);
    wrap.innerHTML = '<div class="empty-state">Error loading sector data: ' + e.message + '</div>';
    status.textContent = 'Error loading data';
    status.style.color = '#e34948';
  }
}

function renderSectorsTable(data) {
  const sortDir = sectorsPageSortDir;
  const sortCol = sectorsPageSortCol;
  const arrow = sortDir === 'desc' ? '▼' : '▲';

  const header = (label, key, cls) => {
    const active = key === sortCol ? (' <span style="color:var(--text);font-weight:700;">' + arrow + '</span>') : '';
    return '<th class="sortable ' + (cls || 'text-left') + '" onclick="sortSectorsPage(\'' + key + '\')">' + label + active + '</th>';
  };

  let html = '<table class="sp-table"><thead><tr style="background:var(--panel-bg);">';
  html += header('#', 'rank1m', 'center');
  html += header('Sector', 'sector', 'left');
  html += header('Δ Move', 'delta_pct', 'right');
  html += header('12M', 'p12m', 'right');
  html += header('12M RS', 'rs12m', 'right');
  html += header('6M', 'p6m', 'right');
  html += header('6M RS', 'rs6m', 'right');
  html += header('3M', 'p3m', 'right');
  html += header('3M RS', 'rs3m', 'right');
  html += header('1M', 'p1m', 'right');
  html += header('1M RS', 'rs1m', 'right');
  html += header('Symbols', 'symbol_count', 'right');
  html += '</tr></thead><tbody>';

  const sorted = data.slice().sort((a, b) => {
    let av = a[sortCol], bv = b[sortCol];
    if (av == null) av = -Infinity;
    if (bv == null) bv = -Infinity;
    if (typeof av === 'string') av = av.toLowerCase();
    if (typeof bv === 'string') bv = bv.toLowerCase();
    if (av < bv) return sortDir === 'desc' ? 1 : -1;
    if (av > bv) return sortDir === 'desc' ? -1 : 1;
    return 0;
  });

  for (let i = 0; i < sorted.length; i++) {
    const s = sorted[i];
    const chartUp = getComputedStyle(document.documentElement).getPropertyValue('--chart-up').trim();
    const chartDown = getComputedStyle(document.documentElement).getPropertyValue('--chart-down').trim();
    const deltaCls = s.delta_pct != null && s.delta_pct > 0 ? 'color:' + chartUp :
                     s.delta_pct != null && s.delta_pct < 0 ? 'color:' + chartDown : 'color:var(--muted)';
    const retCls = (v) => v != null && v > 0 ? 'color:#1b6b3a' : (v != null && v < 0 ? 'color:#b3261e' : 'color:var(--muted)');
    const rsCls = (v) => v != null && v > 0 ? 'color:#1b6b3a' : (v != null && v < 0 ? 'color:#b3261e' : 'color:var(--muted)');
    const pct = (v) => v != null ? (v > 0 ? '+' : '') + v.toFixed(2) + '%' : '—';
    const rankChange = s.rank_change != null ? (s.rank_change > 0 ? '+' + s.rank_change : s.rank_change) : '—';

    html += '<tr>';
    html += '<td class="text-center" style="color:var(--muted-dark);font-weight:600;">' + (i + 1) + '</td>';
    html += '<td class="text-left" style="color:var(--text);font-weight:600;">' + sectorsPageDisplayName(s.sector) + '</td>';
    html += '<td class="text-right" style="' + deltaCls + ';">' + pct(s.delta_pct) + '</td>';
    ['12m', '6m', '3m', '1m'].forEach(per => {
      const val = s['p' + per];
      const rs = s['rs' + per];
      html += '<td class="text-right" style="' + retCls(val) + ';">' + pct(val) + '</td>';
      html += '<td class="text-right" style="' + rsCls(rs) + ';">' + pct(rs) + '</td>';
    });
    html += '<td class="text-right" style="color:var(--muted-dark);">' + s.symbol_count + '</td>';
    html += '</tr>';
  }

  html += '</tbody></table>';
  wrap.innerHTML = html;
}

function sortSectorsPage(key) {
  if (sectorsPageSortCol === key) {
    sectorsPageSortDir = sectorsPageSortDir === 'desc' ? 'asc' : 'desc';
  } else {
    sectorsPageSortCol = key;
    sectorsPageSortDir = 'desc';
  }
  renderSectorsTable(sectorsPageData);
}


function refreshMarketTab() {
  const btn = document.getElementById('btn-market-refresh');
  const status = document.getElementById('market-status');
  btn.disabled = true;
  btn.textContent = '⏳ Refreshing…';
  if (status) {
    status.textContent = 'Refreshing market data…';
    status.style.color = '#2a78d6';
  }
  loadMarketTab(marketTab).then(() => {
    btn.disabled = false;
    btn.textContent = 'Refresh';
    if (status) {
      status.textContent = 'Refreshed.';
      status.style.color = '#1baf7a';
      setTimeout(() => { status.textContent = ''; }, 3000);
    }
  }).catch(e => {
    btn.disabled = false;
    btn.textContent = 'Refresh';
    if (status) {
      status.textContent = 'Refresh error: ' + e.message;
      status.style.color = '#e34948';
      setTimeout(() => { status.textContent = ''; }, 4000);
    }
  });
}


function showDownloadBanner(market, status, started, finished) {
  const banner = document.getElementById('download-status-banner');
  const text = document.getElementById('download-status-text');
  if (!banner || !text) return;
  let msg = '';
  if (status === 'running') {
    msg = `Download for "${market}" is in progress (started ${started}). Data will be ready when it finishes.`;
    banner.style.background = '#d1ecf1';
    banner.style.color = '#0c5460';
    banner.style.borderColor = '#bee5eb';
  } else if (status === 'success') {
    msg = `Download for "${market}" completed at ${finished}. Click Refresh Data to load latest.`;
    banner.style.background = '#d4edda';
    banner.style.color = '#155724';
    banner.style.borderColor = '#c3e6cb';
  } else if (status === 'failed') {
    msg = `Download for "${market}" failed at ${finished}.`;
    banner.style.background = '#f8d7da';
    banner.style.color = '#721c24';
    banner.style.borderColor = '#f5c6cb';
  }
  text.textContent = msg;
  banner.style.display = 'flex';
}

function hideDownloadBanner() {
  const banner = document.getElementById('download-status-banner');
  if (banner) banner.style.display = 'none';
  downloadBannerDismissed = true;
  localStorage.setItem('stockpatterns-download-banner-dismissed', 'true');
  if (downloadStatusTimer) {
    clearInterval(downloadStatusTimer);
    downloadStatusTimer = null;
  }
}

async function checkDownloadStatus() {
  try {
    const res = await fetch('/download-status');
    const data = await res.json();
    if (data.ok && data.status && data.status !== 'never') {
      // If a new download started running, clear the dismissed state so the banner shows.
      if (data.status === 'running') {
        downloadBannerDismissed = false;
        localStorage.removeItem('stockpatterns-download-banner-dismissed');
      }
      if (!downloadBannerDismissed) {
        showDownloadBanner(data.market, data.status, data.started, data.finished);
      }
    }
  } catch (e) {
    // silently ignore - status is a nice-to-have
  }
}

// Download Candle Data: shared call + summary (NSE bhavcopy, S&P 500 history, yfinance).
// Asks for the bhavcopy folder the first time it is needed, saves it, and retries.
async function postDownloadCandles(markets, _retried) {
  const res = await fetch('/download-candles', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ markets }),
  });
  const r = await res.json().catch(() => ({ ok: false, error: 'HTTP ' + res.status }));
  if (r.code === 'no_archive' && !_retried) {
    const guess = '';
    const dir = prompt('Folder with your bhavcopy_YYYYMMDD.csv files:', guess);
    if (!dir) return { ok: false, error: 'No bhavcopy folder chosen.' };
    const cr = await fetch('/bhav-config', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                            body: JSON.stringify({ bhav_dir: dir.trim() }) });
    const cj = await cr.json().catch(() => ({}));
    if (!cr.ok || !cj.ok) return { ok: false, error: 'Could not use that folder: ' + (cj.error || cr.status) };
    setFooterStatus(`Using ${cj.files} bhavcopy files from ${cj.bhav_dir}. Downloading…`, '#2a78d6');
    return postDownloadCandles(markets, true);
  }
  return r;
}

// One-line summary of what changed; first builds also get an alert.
function candleDownloadSummary(r) {
  const parts = [];
  const b = r.bhav;
  if (b && b.ok) {
    if (b.first_build) {
      parts.push(`NSE first build: ${b.symbols} symbols, ${b.sessions} days from ${b.first}`);
      alert(`First bhavcopy build done.\n\n${b.symbols} symbols (delisted included), ${b.sessions} trading days from ${b.first} to ${b.last}.` +
            (b.backup ? `\n\nPrevious India candles were moved to:\n${b.backup}` : ''));
    } else {
      let m = b.new_sessions ? `NSE: ${b.new_sessions} new day(s) to ${b.last}, ${b.symbols_updated} updates`
                             : `NSE up to date (${b.last})`;
      if (b.adjustments && b.adjustments.length) m += `, adjusted ${b.adjustments.map(a => a[0] + ' ×' + a[2]).join(', ')}`;
      if (b.etfs_removed) m += `, universe rebuilt without ${b.etfs_removed} ETFs`;
      parts.push(m);
    }
  }
  const u = r.us_pit;
  if (u && u.ok) {
    if (!u.changed) {
      parts.push(`S&P 500 up to date (${u.last})`);
    } else {
      const m = `S&P 500: ${u.symbols} symbols (${u.past_members} past members) to ${u.last}, ${u.members_last} members now`;
      parts.push(m);
      if (u.first_build) {
        let extra = u.backup ? `\n\nPrevious US candles were copied to:\n${u.backup}` : '';
        if ((u.not_in_sp500_csv || []).length) extra += `\n\nCurrent members missing from sp500.csv: ${u.not_in_sp500_csv.join(', ')}`;
        if ((u.in_sp500_csv_not_member || []).length) extra += `\n\nIn sp500.csv but no longer members: ${u.in_sp500_csv_not_member.join(', ')}`;
        alert('First S&P 500 build done.\n\n' + m + extra);
      }
    }
  }
  if (r.yf_missing) parts.push(`yfinance: ${r.yf_missing} symbol(s) missing (${(r.yf_missing_list || []).slice(0, 5).join(', ')})`);
  return parts.length ? parts.join(' · ') : 'Candle download complete.';
}

async function buildMarketData() {
  const btn = document.getElementById('btn-market-build');
  const refreshBtn = document.getElementById('btn-market-refresh');
  const status = document.getElementById('market-status');
  if (btn) btn.disabled = true;
  if (refreshBtn) refreshBtn.disabled = true;
  if (btn) btn.textContent = '⏳ Building…';
  setFooterStatus('Building market data cache…', '#2a78d6');

  // Build for ALL markets defined in Settings → Markets (Universe config).
  // If marketsLists hasn't been loaded yet, fetch it first.
  let markets = marketsLists.map(m => m.name);
  if (!markets || markets.length === 0) {
    try {
      const res = await fetch('/markets');
      const data = await res.json();
      if (data.ok && data.markets) {
        marketsLists = data.markets;
        markets = marketsLists.map(m => m.name);
      }
    } catch (e) {
      console.warn('Could not load markets for build:', e.message);
    }
  }

  try {
    const res = await fetch('/build-market-data', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ markets: markets }),
    });
    const result = await res.json();

    if (!result.ok && !result.markets) {
      setFooterStatus('Build failed: ' + (result.error || 'unknown error'), '#e34948');
      if (btn) { btn.disabled = false; btn.textContent = 'Build Market Data'; }
      if (refreshBtn) refreshBtn.disabled = false;
      setTimeout(clearFooterStatus, 5000);
      return;
    }

    // Summarize results
    const buildResults = result.markets || {};
    let totalOk = 0, totalFail = 0;
    const failures = [];
    for (const [market, mres] of Object.entries(buildResults)) {
      // "sentiment" is a top-level string ("ok"/"error: ..."), not a per-market dict.
      if (typeof mres === 'string') {
        if (mres === 'ok') totalOk++;
        else { totalFail++; failures.push(`${market}: ${mres}`); }
        continue;
      }
      if (typeof mres !== 'object' || mres === null || Array.isArray(mres)) continue;
      let fails = 0;
      for (const [k, v] of Object.entries(mres)) {
        if (v === 'ok') totalOk++;
        else {
          totalFail++; fails++;
          failures.push(`${market}.${k}: ${v}`);
        }
      }
    }

    // Append NSE insiders summary (bulk/block/large deals + SEBI PIT) which the
    // backend refreshes as part of Build Market Data.
    let insidersNote = '';
    const insiders = result.insiders;
    if (insiders && insiders.bulk_count != null) {
      insidersNote = ` | Insiders: ${insiders.bulk_count} bulk, ${insiders.block_count} block, ${insiders.large_count} large, ${insiders.pit_count} PIT`;
      // Refresh the Insiders tab so it displays the freshly built cache.
      try { await loadInsiders(); } catch (e) { console.warn('Could not reload insiders after build:', e.message); }
    } else if (insiders && insiders.error) {
      insidersNote = ` | Insiders: ${insiders.error}`;
    }

    let failNote = '';
    if (failures.length > 0) {
      failNote = ` | Failures: ${failures.join('; ')}`;
      console.warn('Build failures:', failures);
    }

    setFooterStatus(`Build complete. ${totalOk} ok, ${totalFail} failed.${insidersNote}${failNote}`, totalFail === 0 ? '#1baf7a' : '#e34948');
    if (btn) { btn.disabled = false; btn.textContent = 'Build Market Data'; }
    if (refreshBtn) refreshBtn.disabled = false;
    setTimeout(clearFooterStatus, totalFail === 0 ? 5000 : 30000);
  } catch (e) {
    setFooterStatus('Build error: ' + e.message, '#e34948');
    if (btn) { btn.disabled = false; btn.textContent = 'Build Market Data'; }
    if (refreshBtn) refreshBtn.disabled = false;
    setTimeout(clearFooterStatus, 5000);
  }
}

async function loadMarketTab(tab) {
  try {
    if (tab === 'indices') {
      await loadIndices();
    } else if (tab === 'breadth') {
      await loadBreadth();
    } else if (tab === 'movers') {
      await loadMovers();
    } else if (tab === 'sector') {
      await loadSectorPerformance();
    } else if (tab === 'sector-movement') {
      await loadSectorMovement();
    } else if (tab === 'rrg') {
      await loadRRG();
    } else if (tab === 'rotation') {
      await loadRotation();
    } else if (tab === 'news') {
      await loadNews();
    } else if (tab === 'sentiment') {
      await loadSentiment();
    } else if (tab === 'fundamentals') {
      await loadFundamentals();
    } else if (tab === 'insiders') {
      await loadInsiders();
    } else if (tab === 'events') {
      await loadEvents();
    } else {
      // Unknown tab value — fall back to breadth
      await loadBreadth();
    }
  } catch (e) {
    console.error('Market tab load error:', e);
    const panel = document.getElementById('market-panel-' + tab);
    if (panel) {
      const msgDiv = panel.querySelector('[id$="-detail"], [id$="-gainers"], [id$="-losers"], [id$="-ranking"]');
      if (msgDiv) msgDiv.innerHTML = '<div class="empty-state">Error loading data: ' + e.message + '</div>';
    }
  }
}

/* ============ Indices (Markets first tab): daily candle cards ============ */
let indicesData = null;                 // {country, indices:[{ticker,name,exchange,date,open,high,low,close,change_pct,rsi,bars:[[d,o,h,l,c]]}], stale}
let indicesMonths = parseInt(localStorage.getItem('stockpatterns-indices-range') || '1', 10) || 1;
let indicesAvailable = [];
const indicesAutoUpdated = new Set();   // countries auto-updated this session
let indicesResizeTimer = null;

function indicesCountry() {
  return marketCountry(marketTabMarket) === 'US' ? 'US' : 'India';
}

async function loadIndices() {
  const grid = document.getElementById('indices-grid');
  const sel = document.getElementById('indices-range');
  if (sel) sel.value = String(indicesMonths);
  const country = indicesCountry();
  try {
    const res = await fetch('/indices?country=' + encodeURIComponent(country));
    const r = await res.json();
    if (!r.ok) {
      if (grid) grid.innerHTML = '<div class="empty-state">' + escapeHtml(r.error || 'Could not load indices.') + '</div>';
      return;
    }
    indicesData = r;
    renderIndices();
    // First visit this session with missing or old candles: update once.
    if ((r.stale || []).length && !indicesAutoUpdated.has(country)) {
      indicesAutoUpdated.add(country);
      updateIndices(true);
    }
  } catch (e) {
    if (grid) grid.innerHTML = '<div class="empty-state">Error loading indices: ' + escapeHtml(e.message) + '</div>';
  }
}

function setIndicesRange(v) {
  indicesMonths = parseInt(v, 10) || 1;
  localStorage.setItem('stockpatterns-indices-range', String(indicesMonths));
  renderIndices();
}

function _fmtIdx(v) {
  if (v === null || v === undefined || isNaN(v)) return '-';
  return Number(v).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function renderIndices() {
  const grid = document.getElementById('indices-grid');
  if (!grid || !indicesData) return;
  const items = indicesData.indices || [];
  const status = document.getElementById('indices-status');
  if (status && !status.dataset.busy) {
    const n = (indicesData.stale || []).length;
    status.textContent = n ? n + ' need an update' : '';
  }
  if (!items.length) {
    grid.innerHTML = '<div class="empty-state">No indices. Click + to add one.</div>';
    return;
  }
  let html = '';
  items.forEach((it, i) => {
    const up = (it.change_pct || 0) >= 0;
    const chg = it.change_pct === undefined || it.change_pct === null ? '' :
      '<span style="color:' + (up ? '#1baf7a' : '#e34948') + ';margin-left:6px;">' + (up ? '+' : '') + Number(it.change_pct).toFixed(2) + '%</span>';
    const dt = it.date ? new Date(it.date + 'T00:00:00').toLocaleDateString('en-US', { month: 'short', day: 'numeric' }) : '';
    html += '<div class="index-card">'
      + '<div class="index-card-remove" title="Remove" onclick="removeIndex(' + i + ')">×</div>'
      + '<div class="index-card-head"><div><span class="index-card-name">' + escapeHtml(it.name) + '</span>'
      + (it.exchange ? '<span class="index-card-ex">' + escapeHtml(it.exchange) + '</span>' : '') + '</div>'
      + '<div class="index-card-price">' + (it.close !== undefined ? _fmtIdx(it.close) : '') + chg + '</div></div>'
      + (it.close !== undefined
        ? '<div class="index-card-ohlc">O ' + _fmtIdx(it.open) + ' · H ' + _fmtIdx(it.high) + ' · L ' + _fmtIdx(it.low) + ' · C ' + _fmtIdx(it.close) + '</div>'
          + '<div class="index-card-meta">' + dt + (it.rsi !== null && it.rsi !== undefined ? '<span style="margin-left:8px;">RSI ' + Math.round(it.rsi) + '</span>' : '') + '</div>'
        : '<div class="index-card-meta">No candles yet. Click Update.</div>')
      + '<div class="index-card-chart" data-idx="' + i + '"></div>'
      + '</div>';
  });
  grid.innerHTML = html;
  grid.querySelectorAll('.index-card-chart').forEach(el => drawIndexChart(el, items[+el.dataset.idx]));
}

function drawIndexChart(el, it) {
  const bars0 = (it && it.bars) || [];
  if (!bars0.length) { el.innerHTML = ''; return; }
  const lastD = new Date(bars0[bars0.length - 1][0] + 'T00:00:00');
  const from = new Date(lastD); from.setMonth(from.getMonth() - indicesMonths);
  const fromIso = from.toISOString().slice(0, 10);
  const bars = bars0.filter(b => b[0] > fromIso);
  if (!bars.length) { el.innerHTML = ''; return; }
  const W = Math.max(200, el.clientWidth || 300), H = 160;
  const padL = 6, padR = 52, padT = 8, padB = 20;
  const cw = W - padL - padR, ch = H - padT - padB;
  let lo = Infinity, hi = -Infinity;
  bars.forEach(b => { lo = Math.min(lo, b[3]); hi = Math.max(hi, b[2]); });
  if (hi === lo) { hi += 1; lo -= 1; }
  const pad = (hi - lo) * 0.06; hi += pad; lo -= pad;
  const y = v => padT + (hi - v) / (hi - lo) * ch;
  const step = cw / bars.length;
  const bw = Math.max(1, Math.min(9, step * 0.62));
  let s = '<svg width="' + W + '" height="' + H + '" style="display:block;">';
  // Y-axis: 4 rounded levels on the right
  const raw = (hi - lo) / 4, mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const nice = [1, 2, 2.5, 5, 10].map(m => m * mag).find(m => m >= raw) || raw;
  for (let v = Math.ceil(lo / nice) * nice; v <= hi; v += nice) {
    const yy = y(v);
    s += '<line x1="' + padL + '" x2="' + (padL + cw) + '" y1="' + yy + '" y2="' + yy + '" stroke="var(--border)" stroke-width="0.5" opacity="0.6"/>';
    s += '<text x="' + (W - 4) + '" y="' + (yy + 3) + '" text-anchor="end" font-size="9" fill="var(--muted)">'
      + Number(v).toLocaleString('en-IN', { maximumFractionDigits: nice < 1 ? 2 : 0 }) + '</text>';
  }
  // X-axis: about 4 date labels
  const every = Math.max(1, Math.round(bars.length / 4));
  bars.forEach((b, i) => {
    const cx = padL + step * i + step / 2;
    if (i % every === Math.floor(every / 2)) {
      const d = new Date(b[0] + 'T00:00:00');
      const lbl = indicesMonths >= 12 ? d.toLocaleDateString('en-US', { month: 'short', year: '2-digit' }) : d.toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
      s += '<text x="' + cx + '" y="' + (H - 5) + '" text-anchor="middle" font-size="9" fill="var(--muted)">' + lbl + '</text>';
    }
    const [, o, h, l, c] = b;
    const col = c >= o ? '#1baf7a' : '#e34948';
    s += '<line x1="' + cx + '" x2="' + cx + '" y1="' + y(h) + '" y2="' + y(l) + '" stroke="' + col + '" stroke-width="1"/>';
    const top = y(Math.max(o, c)), bot = y(Math.min(o, c));
    s += '<rect x="' + (cx - bw / 2) + '" y="' + top + '" width="' + bw + '" height="' + Math.max(1, bot - top) + '" fill="' + col + '"><title>'
      + b[0] + '  O ' + o + '  H ' + h + '  L ' + l + '  C ' + c + '</title></rect>';
  });
  s += '</svg>';
  el.innerHTML = s;
}

window.addEventListener('resize', () => {
  if (marketTab !== 'indices') return;
  clearTimeout(indicesResizeTimer);
  indicesResizeTimer = setTimeout(renderIndices, 150);
});

async function updateIndices(auto) {
  const btn = document.getElementById('btn-indices-update');
  const status = document.getElementById('indices-status');
  const country = indicesCountry();
  if (btn) { btn.disabled = true; btn.textContent = 'Updating…'; }
  if (status) { status.dataset.busy = '1'; status.textContent = 'Downloading candles…'; }
  setFooterStatus('Updating ' + country + ' index candles…', '#2a78d6');
  try {
    const res = await fetch('/indices-refresh', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ country }) });
    const r = await res.json();
    if (r.ok) {
      const miss = Object.entries(r.results || {}).filter(([, v]) => v === 'no data').map(([k]) => k);
      setFooterStatus('Index candles updated' + (miss.length ? '. No data for ' + miss.join(', ') : '.'), miss.length ? '#e0882c' : '#1baf7a');
      setTimeout(clearFooterStatus, miss.length ? 15000 : 4000);
    } else {
      setFooterStatus('Index update failed: ' + (r.error || 'unknown'), '#e34948');
    }
  } catch (e) {
    setFooterStatus('Index update error: ' + e.message, '#e34948');
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = 'Update'; }
    if (status) delete status.dataset.busy;
  }
  if (marketTab === 'indices' && indicesCountry() === country) {
    const res = await fetch('/indices?country=' + encodeURIComponent(country));
    const r = await res.json();
    if (r.ok) { indicesData = r; renderIndices(); }
  }
}

async function saveIndicesList(list) {
  const country = indicesCountry();
  const res = await fetch('/indices-config', { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ country, indices: list }) });
  return res.json();
}

function _indicesConfigList() {
  return (indicesData && indicesData.indices || []).map(it => {
    const a = indicesAvailable.find(x => x.ticker === it.ticker);
    const row = { ticker: it.ticker, name: it.name, exchange: it.exchange };
    if (it.nse_name || (a && a.nse_name)) row.nse_name = it.nse_name || a.nse_name;
    if (it.source || (a && a.source)) row.source = it.source || a.source;
    return row;
  });
}

async function removeIndex(i) {
  if (!indicesData) return;
  const list = _indicesConfigList();
  list.splice(i, 1);
  await saveIndicesList(list);
  await loadIndices();
}

async function addIndex(ticker) {
  const a = indicesAvailable.find(x => x.ticker === ticker);
  if (!a) return;
  const list = _indicesConfigList();
  if (list.some(x => x.ticker === ticker)) return;
  const row = { ticker: a.ticker, name: a.name, exchange: a.exchange };
  if (a.nse_name) row.nse_name = a.nse_name;
  if (a.source) row.source = a.source;
  list.push(row);
  await saveIndicesList(list);
  a.shown = true;
  renderIndicesPicker();
  const res = await fetch('/indices?country=' + encodeURIComponent(indicesCountry()));
  const r = await res.json();
  if (r.ok) { indicesData = r; renderIndices(); }
  if ((r.stale || []).includes(ticker)) updateIndices(true);
}

async function toggleIndicesPicker(ev) {
  if (ev) ev.stopPropagation();
  const p = document.getElementById('indices-picker');
  if (!p) return;
  if (p.style.display === 'flex') { p.style.display = 'none'; return; }
  p.style.display = 'flex';
  const list = document.getElementById('indices-picker-list');
  if (list) list.innerHTML = '<div class="empty-state" style="padding:8px;">Loading…</div>';
  try {
    const res = await fetch('/indices-available?country=' + encodeURIComponent(indicesCountry()));
    const r = await res.json();
    indicesAvailable = r.ok ? (r.indices || []) : [];
  } catch (_) { indicesAvailable = []; }
  renderIndicesPicker();
  const inp = document.getElementById('indices-picker-search');
  if (inp) inp.focus();
}

function renderIndicesPicker() {
  const list = document.getElementById('indices-picker-list');
  if (!list) return;
  const q = ((document.getElementById('indices-picker-search') || {}).value || '').trim().toLowerCase();
  const rows = indicesAvailable.filter(x => !q || x.name.toLowerCase().includes(q) || x.ticker.toLowerCase().includes(q));
  if (!rows.length) { list.innerHTML = '<div class="empty-state" style="padding:8px;">No indices found.</div>'; return; }
  list.innerHTML = rows.map(x =>
    '<div class="indices-pick-row' + (x.shown ? ' shown' : '') + '"' + (x.shown ? '' : ' onclick="addIndex(\'' + escapeHtml(escapeJsString(x.ticker)) + '\')"') + '>'
    + '<span>' + escapeHtml(x.name) + ' <span style="color:var(--muted);font-size:0.68rem;">' + escapeHtml(x.exchange || '') + '</span></span>'
    + '<span style="font-size:0.7rem;color:' + (x.shown ? 'var(--muted)' : 'var(--accent)') + ';">' + (x.shown ? 'Added' : '+ Add') + '</span></div>'
  ).join('');
}

document.addEventListener('click', (e) => {
  const p = document.getElementById('indices-picker');
  if (p && p.style.display === 'flex' && !e.composedPath().includes(p) && e.target.id !== 'btn-indices-add') p.style.display = 'none';
});

/* ============ Breadth ============ */
async function loadBreadth() {
  const marketSnapshot = marketTabMarket;
  const res = await fetch('/breadth?market=' + encodeURIComponent(marketTabMarket));
  // Ignore stale responses if the market was switched while the request was in flight
  if (marketTabMarket !== marketSnapshot) return;
  const result = await res.json();
  if (!result.ok) {
    document.getElementById('breadth-detail').innerHTML = '<div class="empty-state">Breadth unavailable: ' + (result.error || 'unknown') + '</div>';
    return;
  }
  const s = result.stats;

  let detail = (result.detail || []).slice();

  if (marketSearchTicker) {
    detail = detail.filter(r => String(r.ticker).toUpperCase().startsWith(marketSearchTicker));
  }

  // Summary cards always show market-wide aggregates.
  setStat('breadth-advancing', s.advancing);
  setStat('breadth-declining', s.declining);
  setStat('breadth-unchanged', s.unchanged);
  setStat('breadth-newhigh-20', s.new_high_20d);
  setStat('breadth-newlow-20', s.new_low_20d);
  setStat('breadth-newhigh-52', s.new_high_52w);
  setStat('breadth-newlow-52', s.new_low_52w);
  setStat('breadth-ema20', s.above_ema20);
  setStat('breadth-ema50', s.above_ema50);
  setStat('breadth-ema200', s.above_ema200);
  setStat('breadth-ad-net', s.adv_decline_net);
  setStat('breadth-ad-ratio', s.adv_decline_ratio);
  setStat('breadth-rsi-over-70', s.rsi_over_70);
  setStat('breadth-rsi-under-30', s.rsi_under_30);
  document.getElementById('breadth-pct-advancing').textContent = s.pct_advancing + '% advancing';
  document.getElementById('breadth-pct-declining').textContent = s.pct_declining + '% declining';
  document.getElementById('breadth-pct-ema20').textContent = s.pct_above_ema20 + '% above EMA20';
  document.getElementById('breadth-pct-ema50').textContent = s.pct_above_ema50 + '% above EMA50';
  document.getElementById('breadth-pct-ema200').textContent = s.pct_above_ema200 + '% above EMA200';
  document.getElementById('breadth-pct-rsi-over-70').textContent = s.pct_rsi_over_70 + '% overbought';
  document.getElementById('breadth-pct-rsi-under-30').textContent = s.pct_rsi_under_30 + '% oversold';

  window.breadthDetailData = detail;
  window.breadthSortCol = 'change_pct';
  window.breadthSortDir = 'desc';
  window.breadthResult = result;
  renderBreadthTable(detail);
}

function renderBreadthTable(data) {
  const sortDir = window.breadthSortDir || 'desc';
  const sortCol = window.breadthSortCol || 'change_pct';
  const arrow = sortDir === 'desc' ? '▼' : '▲';
  const header = (label, key, cls) => {
    const active = key === sortCol ? (' <span style="color:var(--text);font-weight:700;">' + arrow + '</span>') : '';
    return '<th class="sortable ' + cls + '" onclick="sortBreadth(\'' + key + '\')">' + label + active + '</th>';
  };
  let html = '<table class="sp-table"><thead><tr style="background:var(--panel-bg);">';
  html += header('Symbol', 'ticker', 'text-left');
  html += header('', '', 'text-center');
  html += header('Scans', 'breakout_scans', 'text-center');
  html += header('Close', 'close', 'text-right');
  html += header('Change %', 'change_pct', 'text-right');
  html += header('Dir.', 'direction', 'text-center');
  html += header('>EMA20', 'above_ema20', 'text-center');
  html += header('>EMA50', 'above_ema50', 'text-center');
  html += header('>EMA200', 'above_ema200', 'text-center');
  html += header('RSI 14', 'rsi', 'text-right');
  html += header('NH 20d', 'new_high_20d', 'text-center');
  html += header('NL 20d', 'new_low_20d', 'text-center');
  html += '</tr></thead><tbody>';
  const sorted = data.slice().sort((a, b) => {
    let av = a[sortCol], bv = b[sortCol];
    // Arrays (e.g. breakout_scans) → joined abbreviation string for comparison.
    if (Array.isArray(av)) av = av.map(scanAbbr).join('/');
    if (Array.isArray(bv)) bv = bv.map(scanAbbr).join('/');
    if (typeof av === 'string') av = av.toLowerCase();
    if (typeof bv === 'string') bv = bv.toLowerCase();
    if (av < bv) return sortDir === 'desc' ? 1 : -1;
    if (av > bv) return sortDir === 'desc' ? -1 : 1;
    return 0;
  });
  for (const r of sorted) {
    const dirColor = r.direction === 'advancing' ? '#1baf7a' : (r.direction === 'declining' ? '#e34948' : 'var(--muted-dark)');
    html += '<tr>';
    html += '<td class="text-left" style="color:var(--text);font-weight:600;">' + getSymbolDisplay(r.ticker) + '</td>';
    html += '<td class="text-center"><button class="scan-btn" onclick="addToWatchlist(\'' + r.ticker.replace(/'/g, "\\'").replace(".NS", "").replace(".BO", "") + '\')" style="padding:3px 8px;font-size:0.68rem;">+ Watch</button></td>';
    const scans = r.breakout_scans || [];
    const scanLabel = scans.length ? scans.map(scanAbbr).join('/') : '—';
    html += '<td class="text-center" style="font-size:0.72rem;color:var(--muted-dark);">' + scanLabel + '</td>';
    html += '<td class="text-right" style="color:var(--text);">' + r.close + '</td>';
    html += '<td class="text-right" style="color:' + dirColor + ';">' + (r.change_pct >= 0 ? '+' : '') + r.change_pct + '%</td>';
    html += '<td class="text-center" style="color:' + dirColor + ';font-weight:600;">' + (r.direction === 'advancing' ? '▲' : (r.direction === 'declining' ? '▼' : '•')) + '</td>';
    html += '<td class="text-center">' + (r.above_ema20 ? '✓' : '✗') + '</td>';
    html += '<td class="text-center">' + (r.above_ema50 ? '✓' : '✗') + '</td>';
    html += '<td class="text-center">' + (r.above_ema200 ? '✓' : '✗') + '</td>';
    const rsiVal = r.rsi != null ? r.rsi : '-';
    const rsiColor = r.rsi != null ? (r.rsi > 70 ? '#e34948' : (r.rsi < 30 ? '#1baf7a' : 'var(--muted-dark)')) : 'var(--muted-dark)';
    html += '<td class="text-right" style="color:' + rsiColor + ';">' + rsiVal + '</td>';
    html += '<td class="text-center">' + (r.new_high_20d ? '✓' : '✗') + '</td>';
    html += '<td class="text-center">' + (r.new_low_20d ? '✗' : '✗') + '</td>';
    html += '</tr>';
  }
  html += '</tbody></table>';
  const shown = data.length;
  const br = window.breadthResult || {};
  html += '<div style="margin-top:8px;font-size:0.72rem;color:var(--muted-dark);">Showing ' + shown + ' of ' + br.total_ranked + ' symbols • ' + br.date + '</div>';
  document.getElementById('breadth-detail').innerHTML = html;
}

function scanAbbr(name) {
  const map = {
    'VCP': 'VCP',
    'Blue sky': 'BS',
    'Multi-year base': 'MYB',
    'IPO base': 'IPO',
    'Donchian breakout': 'DON',
    'Cycle-high breakout': 'CH',
    'CAR + Darvas': 'CAR',
    'Follow The Leaders': 'FTL',
    'Composite pullback': 'CMP',
  };
  return map[name] || name;
}

function sortBreadth(col) {
  if (window.breadthSortCol === col) {
    window.breadthSortDir = window.breadthSortDir === 'desc' ? 'asc' : 'desc';
  } else {
    window.breadthSortCol = col;
    window.breadthSortDir = 'desc';
  }
  renderBreadthTable(window.breadthDetailData || []);
}

function setStat(id, value) {
  const el = document.getElementById(id);
  if (el) el.textContent = value != null ? value : '-';
}

/* ============ Movers ============ */
async function loadMovers() {
  const res = await fetch('/top-movers?market=' + encodeURIComponent(marketTabMarket) + '&period=1d&top_n=20');
  const result = await res.json();
  if (!result.ok) {
    document.getElementById('movers-gainers').innerHTML = '<div class="empty-state">Movers unavailable: ' + (result.error || 'unknown') + '</div>';
    document.getElementById('movers-losers').innerHTML = '<div class="empty-state">Movers unavailable: ' + (result.error || 'unknown') + '</div>';
    document.getElementById('movers-ranking').innerHTML = '';
    return;
  }

  let gainers = (result.gainers || []).slice();
  let losers = (result.losers || []).slice();
  let ranking = (result.ranking || []).slice();

  if (marketSearchTicker) {
    const needle = marketSearchTicker;
    gainers = gainers.filter(r => String(r.ticker).toUpperCase().startsWith(needle));
    losers = losers.filter(r => String(r.ticker).toUpperCase().startsWith(needle));
    ranking = ranking.filter(r => String(r.ticker).toUpperCase().startsWith(needle));
  }

  document.getElementById('movers-gainers').innerHTML = renderMoverList(gainers, true);
  document.getElementById('movers-losers').innerHTML = renderMoverList(losers, false);

  window.moversRankingData = ranking;
  window.moversSortCol = 'return';
  window.moversSortDir = 'desc';
  renderMoversRanking(ranking, result.total_ranked, result.date);
}

function renderMoversRanking(data, totalRanked, date) {
  const sortDir = window.moversSortDir || 'desc';
  const sortCol = window.moversSortCol || 'return';
  const arrow = sortDir === 'desc' ? '▼' : '▲';
  const header = (label, key, cls) => {
    const active = key === sortCol ? (' <span style="color:var(--text);font-weight:700;">' + arrow + '</span>') : '';
    return '<th class="sortable ' + cls + '" onclick="sortMovers(\'' + key + '\')">' + label + active + '</th>';
  };
  let html = '<table class="sp-table"><thead><tr style="background:var(--panel-bg);">';
  html += header('#', 'rank', 'text-center');
  html += header('Symbol', 'ticker', 'text-left');
  html += header('Close', 'close', 'text-right');
  html += header('1D %', 'return_pct', 'text-right');
  html += '</tr></thead><tbody>';
  const sorted = data.slice().sort((a, b) => {
    let av = a[sortCol], bv = b[sortCol];
    if (typeof av === 'string') av = av.toLowerCase();
    if (typeof bv === 'string') bv = bv.toLowerCase();
    if (av < bv) return sortDir === 'desc' ? 1 : -1;
    if (av > bv) return sortDir === 'desc' ? -1 : 1;
    return 0;
  });
  for (const r of sorted) {
    const col = r.return >= 0 ? '#1baf7a' : '#e34948';
    html += '<tr>';
    html += '<td class="text-right" style="color:var(--muted-dark);font-weight:600;">' + r.rank + '</td>';
    html += '<td class="text-left" style="color:var(--text);font-weight:600;">' + getSymbolDisplay(r.ticker) + '</td>';
    html += '<td class="text-right" style="color:var(--text);">' + r.close + '</td>';
    html += '<td class="text-right" style="color:' + col + ';">' + (r.return >= 0 ? '+' : '') + r.return_pct + '%</td>';
    html += '</tr>';
  }
  html += '</tbody></table>';
  html += '<div style="margin-top:8px;font-size:0.72rem;color:var(--muted-dark);">Showing ' + data.length + ' of ' + totalRanked + ' symbols • 1-day return • ' + date + '</div>';
  document.getElementById('movers-ranking').innerHTML = html;
}

function sortMovers(col) {
  if (window.moversSortCol === col) {
    window.moversSortDir = window.moversSortDir === 'desc' ? 'asc' : 'desc';
  } else {
    window.moversSortCol = col;
    window.moversSortDir = 'desc';
  }
  renderMoversRanking(window.moversRankingData || [], 0, '');
}

function renderMoverList(list, isGainer) {
  if (!list || list.length === 0) return '<div style="padding:16px;text-align:center;color:var(--empty-text);">—</div>';
  let html = '<table class="sp-table"><thead><tr style="background:var(--panel-bg);">';
  html += '<th class="text-center">#</th>';
  html += '<th class="text-left">Symbol</th>';
  html += '<th class="text-right">Close</th>';
  html += '<th class="text-right">1D %</th>';
  html += '</tr></thead><tbody>';
  for (let i = 0; i < list.length; i++) {
    const r = list[i];
    const col = r.return >= 0 ? '#1baf7a' : '#e34948';
    const sign = r.return >= 0 ? '+' : '';
    html += '<tr>';
    html += '<td class="text-right" style="color:var(--muted-dark);font-weight:600;">' + (i + 1) + '</td>';
    html += '<td class="text-left" style="color:var(--text);font-weight:600;">' + getSymbolDisplay(r.ticker) + '</td>';
    html += '<td class="text-right" style="color:var(--text);">' + r.close + '</td>';
    html += '<td class="text-right" style="color:' + col + ';font-weight:600;">' + sign + r.return_pct + '%</td>';
    html += '</tr>';
  }
  html += '</tbody></table>';
  return html;
}

  const SECTOR_NAME_MAP = {
    AUTO: 'Automobile',
    BANK: 'Banking',
    CEMENT: 'Cement',
    CAPITAL_GOODS: 'Capital Goods',
    CHEMICALS: 'Chemicals',
    CONSUMER_DURABLES: 'Consumer Durables',
    FMCG: 'FMCG',
    IT: 'Information Technology',
    INFRA: 'Infrastructure',
    MEDIA: 'Media',
    METALS: 'Metals & Mining',
    PHARMA: 'Healthcare / Pharma',
    POWER: 'Power',
    REALTY: 'Real Estate',
    SERVICES: 'Services',
    TELECOM: 'Telecom',
    TEXTILES: 'Textiles',
  };

  function sectorDisplayName(code) {
    return SECTOR_NAME_MAP[code] || code.replace(/_/g, ' ');
  }

/* ============ Sector Performance ============ */
async function loadSectorPerformance() {
  const periods = ['1m', '3m', '6m', '12m'];
  const container = document.getElementById('sector-table');

  let targetSector = null;

  if (marketSearchTicker) {
    // Look up which sector the searched stock belongs to.
    try {
      const res = await fetch('/stock-sector?market=' + encodeURIComponent(marketTabMarket) + '&ticker=' + encodeURIComponent(marketSearchTicker));
      const r = await res.json();
      if (r.ok && r.sector) {
        targetSector = r.sector;
      }
    } catch (e) {
      console.error('Sector lookup failed:', e);
    }
    if (!targetSector) {
      container.innerHTML = '<div class="empty-state">No sector found for ' + marketSearchTicker + '.</div>';
      return;
    }
  }

  // Fetch all periods in parallel (reads from cache if already built)
  const results = {};
  try {
    await Promise.all(periods.map(async (p) => {
      const res = await fetch('/sector-performance?market=' + encodeURIComponent(marketTabMarket) + '&period=' + encodeURIComponent(p));
      const r = await res.json();
      results[p] = r.ok ? (r.sectors || []) : [];
    }));
  } catch (e) {
    container.innerHTML = '<div class="empty-state">Sector performance unavailable: ' + e.message + '</div>';
    return;
  }

  // Merge by sector name across all periods
  const sectorMap = {};
  periods.forEach(p => {
    results[p].forEach(s => {
      if (!sectorMap[s.sector]) {
        sectorMap[s.sector] = { sector: s.sector, symbol_count: s.symbol_count, total_symbols: s.total_symbols };
      }
      sectorMap[s.sector]['p' + p] = s.return_pct;
      sectorMap[s.sector]['r' + p] = s.return;
      sectorMap[s.sector]['rs' + p] = s.rs_pct;
      sectorMap[s.sector]['rank' + p] = s.rank;
      // Winners/losers over this period (constituents up/down)
      sectorMap[s.sector]['w' + p] = s.winners;
      sectorMap[s.sector]['l' + p] = s.losers;
      // Ret/Vol score (3m period only, normalized 0-100)
      if (p === '3m' && s.ret_vol != null) {
        sectorMap[s.sector]['ret_vol'] = s.ret_vol;
      }
    });
  });

  // Attach daily return + today's winners/losers (same across all periods)
  const dailySource = results['1m'] || results[periods[0]] || [];
  const dailyMap = {};
  dailySource.forEach(s => { dailyMap[s.sector] = s; });
  Object.values(sectorMap).forEach(s => {
    const d = dailyMap[s.sector];
    if (d) {
      s['daily'] = d.daily_return_pct;
      s['w1d'] = d.winners_1d;
      s['l1d'] = d.losers_1d;
    }
  });

  const merged = Object.values(sectorMap);

  if (targetSector) {
    const filtered = merged.filter(s => s.sector === targetSector);
    window.sectorData = filtered;
    window.sectorTargetSector = targetSector;
    renderSectorTable(filtered, null);
    // Fetch and render peer stocks for this sector below the summary.
    fetchSectorPeers(targetSector);
    return;
  }

  window.sectorData = merged;
  window.sectorTargetSector = null;
  window.sectorSortCol = 'p12m';
  window.sectorSortDir = 'desc';
  // Remove any leftover peer table from a previous search.
  const oldPeers = document.getElementById('sector-peers-wrap');
  if (oldPeers) oldPeers.remove();
  renderSectorTable(merged, null);
}

function renderSectorTable(data) {
  const sortDir = window.sectorSortDir || 'desc';
  const sortCol = window.sectorSortCol || 'p1m';
  const arrow = sortDir === 'desc' ? '▼' : '▲';

  const header = (label, key, cls) => {
    const active = key === sortCol ? (' <span style="color:var(--text);font-weight:700;">' + arrow + '</span>') : '';
    return '<th class="sortable ' + cls + '" onclick="sortSector(\'' + key + '\')">' + label + active + '</th>';
  };
  const headerStatic = (label, cls) => {
    return '<th class="' + cls + '">' + label + '</th>';
  };

  let html = '<table class="sp-table"><thead><tr style="background:var(--panel-bg);">';
  html += header('#', 'rank1m', 'text-center');
  html += header('Sector', 'sector', 'text-left');
  html += header('Daily', 'daily', 'text-right');
  html += headerStatic('Cnt', 'text-center');
  ['12m', '6m', '3m', '1m'].forEach(p => {
    const label = p.toUpperCase();
    html += header(label, 'p' + p, 'text-right');
    html += headerStatic('Cnt', 'text-center');
    html += header(label + ' RS', 'rs' + p, 'text-right');
    if (p === '3m') {
      html += header('Ret/Vol', 'ret_vol', 'text-right');
    }
  });
  html += header('Symbols', 'symbol_count', 'text-right');
  html += '</tr></thead><tbody>';

  const sorted = data.slice().sort((a, b) => {
    let av = a[sortCol], bv = b[sortCol];
    if (av == null) av = -Infinity;
    if (bv == null) bv = -Infinity;
    if (typeof av === 'string') av = av.toLowerCase();
    if (typeof bv === 'string') bv = bv.toLowerCase();
    if (av < bv) return sortDir === 'desc' ? 1 : -1;
    if (av > bv) return sortDir === 'desc' ? -1 : 1;
    return 0;
  });

  const pct = (v) => v != null ? (v >= 0 ? '+' : '') + v.toFixed(2) + '%' : '-';
  // Winners/losers count in its own cell: green winners, red losers, slash separated.
  const countCell = (w, l) => {
    const winners = w != null ? w : 0;
    const losers = l != null ? l : 0;
    return '<td class="text-center" style="white-space:nowrap;">' +
      '<span style="color:#1baf7a;font-weight:600;">' + winners + '</span>' +
      ' <span style="color:var(--muted-dark);font-weight:600;">/</span> ' +
      '<span style="color:#e34948;font-weight:600;">' + losers + '</span>' +
      '</td>';
  };

  for (let i = 0; i < sorted.length; i++) {
    const s = sorted[i];
    html += '<tr>';
    html += '<td class="text-center" style="color:var(--muted-dark);font-weight:600;">' + (i + 1) + '</td>';
    html += '<td class="text-left" style="color:var(--text);font-weight:600;">' + sectorDisplayName(s.sector) + '</td>';
    // Daily return + separate count column
    const dailyVal = s['daily'];
    const dailyCol = dailyVal != null && dailyVal >= 0 ? '#1baf7a' : '#e34948';
    html += '<td class="text-right" style="color:' + dailyCol + ';">' + pct(dailyVal) + '</td>';
    html += countCell(s['w1d'], s['l1d']);
    ['12m', '6m', '3m', '1m'].forEach(p => {
      const val = s['p' + p];
      const rsVal = s['rs' + p];
      const col = val >= 0 ? '#1baf7a' : '#e34948';
      html += '<td class="text-right" style="color:' + col + ';">' + pct(val) + '</td>';
      html += countCell(s['w' + p], s['l' + p]);
      const rsCol = rsVal >= 0 ? '#1baf7a' : '#e34948';
      html += '<td class="text-right" style="color:' + rsCol + ';">' + (rsVal != null ? (rsVal >= 0 ? '+' : '') + rsVal + '%' : '-') + '</td>';
      if (p === '3m') {
        const rv = s['ret_vol'];
        const rvCol = (rv != null && rv >= 50) ? '#1baf7a' : '#e34948';
        html += '<td class="text-right" style="color:' + rvCol + ';">' + (rv != null ? rv.toFixed(1) : '-') + '</td>';
      }
    });
    html += '<td class="text-right" style="color:var(--muted-dark);">' + s.symbol_count + '</td>';
    html += '</tr>';
  }
  html += '</tbody></table>';
  html += '<div style="margin-top:8px;font-size:0.72rem;color:var(--muted-dark);">' + data.length + ' sectors • each period has its own winners/losers count column • Ret/Vol = 3M return ÷ 3M volatility (0-100, higher = steadier) • green winners, red losers • click a column header to sort</div>';
  document.getElementById('sector-table').innerHTML = html;
}

/* ============ Sector Peer Comparison ============ */
async function fetchSectorPeers(sector) {
  const container = document.getElementById('sector-table');
  // Append a peer-comparison section below the sector summary table.
  const existing = document.getElementById('sector-peers-wrap');
  if (existing) existing.remove();

  const wrap = document.createElement('div');
  wrap.id = 'sector-peers-wrap';
  wrap.style.marginTop = '16px';
  wrap.innerHTML = '<div style="display:flex;align-items:center;gap:10px;margin-bottom:8px;flex-wrap:wrap;"><div style="font-size:0.72rem;color:var(--muted-dark);text-transform:uppercase;letter-spacing:0.5px;font-weight:600;">Peer stocks in <span id="peers-sector-name" style="color:var(--text);font-weight:700;"></span> — sorted by composite (12M + 6M + 3M + 1M + Daily)</div><button class="scan-btn" id="peers-add-all-btn" onclick="addSectorPeersToWatchlist()" style="padding:6px 10px;font-size:0.72rem;opacity:0.5;pointer-events:none;">Add all to watchlist</button></div><div id="sector-peers-table"><div class="empty-state">Loading peers…</div></div>';
  container.appendChild(wrap);

  document.getElementById('peers-sector-name').textContent = sector;
  const addBtn = document.getElementById('peers-add-all-btn');
  if (addBtn) { addBtn.style.opacity = '0.5'; addBtn.style.pointerEvents = 'none'; }

  try {
    const res = await fetch('/sector-peers?market=' + encodeURIComponent(marketTabMarket) + '&sector=' + encodeURIComponent(sector) + '&period=' + encodeURIComponent(sectorPeriod || '1m'));
    const r = await res.json();
    if (!r.ok || !r.peers) {
      document.getElementById('sector-peers-table').innerHTML = '<div class="empty-state">Peer data unavailable: ' + (r.error || 'unknown error') + '</div>';
      return;
    }
    window.sectorPeersSymbols = (r.peers || []).map(p => p.ticker).filter(Boolean);
    if (addBtn) { addBtn.style.opacity = ''; addBtn.style.pointerEvents = ''; }
    renderSectorPeers(r.peers, marketSearchTicker || '');
  } catch (e) {
    document.getElementById('sector-peers-table').innerHTML = '<div class="empty-state">Peer data unavailable: ' + e.message + '</div>';
  }
}

function addSectorPeersToWatchlist() {
  const symbols = window.sectorPeersSymbols || [];
  if (symbols.length === 0) return showToast('No peers to add.', 'error');
  openWatchlistAddDialog(symbols);
}

function renderSectorPeers(peers, selectedTicker) {
  const pct = (v) => v != null ? (v >= 0 ? '+' : '') + v.toFixed(2) + '%' : '-';
  // Soft tint plus an accent edge: the green/red figures stay readable.
  const highlight = selectedTicker ? 'background: color-mix(in srgb, var(--accent) 18%, transparent); box-shadow: inset 3px 0 0 var(--accent); font-weight: 700;' : '';

  let html = '<table class="sp-table"><thead><tr style="background:var(--panel-bg);"><th class="text-center">#</th><th class="text-left">Ticker</th><th class="text-right">Close</th><th class="text-right">Daily</th><th class="text-right">12M</th><th class="text-right">6M</th><th class="text-right">3M</th><th class="text-right">1M</th><th class="text-right">Composite</th></tr></thead><tbody>';

  for (let i = 0; i < peers.length; i++) {
    const p = peers[i];
    const isSelected = selectedTicker && String(p.ticker).toUpperCase() === selectedTicker.toUpperCase();
    const rowStyle = isSelected ? highlight : '';
    const dailyCol = p.daily_return_pct != null && p.daily_return_pct >= 0 ? '#1baf7a' : '#e34948';
    const c12m = p.return_12m_pct != null && p.return_12m_pct >= 0 ? '#1baf7a' : '#e34948';
    const c6m = p.return_6m_pct != null && p.return_6m_pct >= 0 ? '#1baf7a' : '#e34948';
    const c3m = p.return_3m_pct != null && p.return_3m_pct >= 0 ? '#1baf7a' : '#e34948';
    const c1m = p.return_1m_pct != null && p.return_1m_pct >= 0 ? '#1baf7a' : '#e34948';
    const compCol = p.composite >= 0 ? '#1baf7a' : '#e34948';

    html += '<tr style="' + rowStyle + '">';
    html += '<td class="text-center" style="color:var(--muted-dark);font-weight:600;">' + p.rank + '</td>';
    html += '<td class="text-left" style="color:var(--text);font-weight:600;">' + p.ticker + '</td>';
    html += '<td class="text-right" style="color:var(--muted-dark);">' + p.close.toFixed(2) + '</td>';
    html += '<td class="text-right" style="color:' + dailyCol + ';">' + pct(p.daily_return_pct) + '</td>';
    html += '<td class="text-right" style="color:' + c12m + ';">' + pct(p.return_12m_pct) + '</td>';
    html += '<td class="text-right" style="color:' + c6m + ';">' + pct(p.return_6m_pct) + '</td>';
    html += '<td class="text-right" style="color:' + c3m + ';">' + pct(p.return_3m_pct) + '</td>';
    html += '<td class="text-right" style="color:' + c1m + ';">' + pct(p.return_1m_pct) + '</td>';
    html += '<td class="text-right" style="color:' + compCol + ';font-weight:600;">' + pct(p.composite) + '</td>';
    html += '</tr>';
  }
  html += '</tbody></table>';
  html += '<div style="margin-top:6px;font-size:0.68rem;color:var(--muted-dark);">' + peers.length + ' stocks • composite = 12M + 6M + 3M + 1M + Daily return % • highlighted row = your searched stock</div>';
  document.getElementById('sector-peers-table').innerHTML = html;
}

/* ============ Watchlist ============ */
async function loadWatchlist() {
  try {
    // Clear the per-session price cache so prices are always re-fetched
    // when the watchlist page is shown (navigating away and back re-injects
    // fresh DOM elements that need their price cells populated).
    watchlistPriceFetched.clear();
    // Ensure industryMap is loaded so we can detect each watchlist symbol's
    // market (rows keyed by clean symbol; market from industryMap) for correct price fetching.
    await loadIndustryMap();
    const res = await fetch('/watchlist');
    const r = await res.json();
    if (!r.ok) {
      document.getElementById('watchlist-stocks-list').innerHTML = '<div style="padding: 24px 16px; text-align: center; color: var(--muted-dark);">Watchlist unavailable: ' + (r.error || 'unknown error') + '</div>';
      document.getElementById('watchlist-manager-list').innerHTML = '<div style="padding: 24px 16px; text-align: center; color: var(--muted-dark);">Unable to load watchlists.</div>';
      return;
    }
    const name = r.name || 'My Watchlist';
    const symbols = r.symbols || [];
    // Update dropdown button label (active watchlist name)
    const btn = document.getElementById('btn-watchlist-dropdown');
    if (btn) btn.innerHTML = 'Active: <span id="watchlist-active-name">' + escapeHtml(name) + '</span> <span style="font-size:0.65rem;color:var(--surface);margin-left:6px;">▾</span>';
    document.getElementById('watchlist-count').textContent = symbols.length + ' stocks';
    document.getElementById('watchlist-stocks-count').textContent = symbols.length + ' stocks';
    // Render left panel: stocks in active watchlist
    renderWatchlistStocks(symbols);
    renderWatchlistSortIndicator();
    // Auto-generate alerts for watchlist stocks in fresh_breakout, then load them
    await generateAlerts();
    loadWatchlistAlerts();
    // Populate dropdown + manager panel (all lists)
    populateWatchlistUI();
    // Wire up dropdown toggle (page HTML injected dynamically, listener not present at load time)
    setupWatchlistDropdown();
  } catch (e) {
    document.getElementById('watchlist-stocks-list').innerHTML = '<div style="padding: 24px 16px; text-align: center; color: var(--muted-dark);">Watchlist unavailable: ' + e.message + '</div>';
  }
}

function switchWatchlist(name) {
  // Close dropdown
  const btn = document.getElementById('btn-watchlist-dropdown');
  if (btn && btn.parentElement) btn.parentElement.classList.remove('open');
  fetch('/watchlist/switch', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({name: name}),
  }).then(res => res.json()).then(r => {
    if (r.ok) {
      loadWatchlist();
    } else {
      console.error('Switch failed:', r.error);
    }
  }).catch(e => console.error('Switch error:', e));
}

async function populateWatchlistUI() {
  try {
    const res = await fetch('/watchlist/lists');
    const r = await res.json();
    if (!r.ok) return;
    const lists = r.lists || {};
    const active = r.active_list || 'My Watchlist';
    // Dropdown menu
    const menu = document.getElementById('watchlist-dropdown-menu');
    if (menu) {
      let html = '';
      Object.keys(lists).forEach(name => {
        const isActive = name === active;
        html += '<div style="display:flex;align-items:center;justify-content:space-between;padding:10px 14px;' + (isActive ? 'background:var(--accent);color:var(--surface);' : '') + ';">';
        html += '<a href="#" onclick="switchWatchlist(\'' + jsAttrString(name) + '\'); return false;" style="color:' + (isActive ? 'var(--surface)' : 'var(--text)') + ';text-decoration:none;font-size:0.875rem;font-weight:' + (isActive ? '600' : '500') + ';flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">' + escapeHtml(name) + '</a>';
        html += '</div>';
      });
      html += '<div class="dropdown-divider"></div>';
      menu.innerHTML = html;
    }
    // Right panel: watchlist manager
    const mgr = document.getElementById('watchlist-manager-list');
    if (mgr) {
      let html = '';
      Object.keys(lists).forEach(name => {
        const count = (lists[name] || []).length;
        const isActive = name === active;
        html += '<div class="watchlist-manager-item' + (isActive ? ' active' : '') + '">';
        html += '<div style="display:flex;align-items:center;gap:10px;min-width:0;">';
        html += '<span style="font-weight:600;font-size:0.875rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">' + escapeHtml(name) + '</span>';
        html += '<span style="font-size:0.7rem;color:var(--muted-dark);opacity:0.8;">(' + count + ')</span>';
        html += '</div>';
        html += '<div class="watchlist-manager-actions" style="display:flex;align-items:center;gap:6px;">';
        if (Object.keys(lists).length > 1) {
          html += '<button class="scan-btn" onclick="event.stopPropagation(); renameWatchlist(\'' + jsAttrString(name) + '\'); return false;" title="Rename" style="padding:3px 8px;font-size:0.7rem;">✎</button>';
          html += '<button class="scan-btn" onclick="event.stopPropagation(); deleteWatchlist(\'' + jsAttrString(name) + '\'); return false;" title="Delete" style="padding:3px 8px;font-size:0.72rem;opacity:0.6;color:#e34948;">🗑</button>';
        }
        html += '</div>';
        html += '</div>';
      });
      mgr.innerHTML = html;
    }
  } catch (e) {
    console.error('Watchlist UI populate error:', e);
  }
}

async function createWatchlist() {
  const name = prompt('Enter new watchlist name:');
  if (!name || !name.trim()) return;
  const trimmed = name.trim();
  try {
    const res = await fetch('/watchlist/create', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({name: trimmed}),
    });
    const r = await res.json();
    if (r.ok) {
      loadWatchlist();
    } else {
      alert('Create failed: ' + (r.error || 'unknown error'));
    }
  } catch (e) {
    alert('Create error: ' + e.message);
  }
}

async function renameWatchlist(oldName) {
  const newName = prompt('Rename watchlist "' + oldName + '" to:', oldName);
  if (!newName || !newName.trim() || newName.trim() === oldName) return;
  const trimmed = newName.trim();
  try {
    const res = await fetch('/watchlist/rename', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({old_name: oldName, new_name: trimmed}),
    });
    const r = await res.json();
    if (r.ok) {
      loadWatchlist();
    } else {
      alert('Rename failed: ' + (r.error || 'unknown error'));
    }
  } catch (e) {
    alert('Rename error: ' + e.message);
  }
}

async function deleteWatchlist(name) {
  if (!confirm('Delete watchlist "' + name + '"?')) return;
  try {
    const res = await fetch('/watchlist/delete', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({name: name}),
    });
    const r = await res.json();
    if (r.ok) {
      loadWatchlist();
    } else {
      alert('Delete failed: ' + (r.error || 'unknown error'));
    }
  } catch (e) {
    alert('Delete error: ' + e.message);
  }
}

function renderWatchlistStocks(symbols) {
  const body = document.getElementById('watchlist-stocks-body');
  if (!symbols || symbols.length === 0) {
    document.getElementById('watchlist-stocks-list').innerHTML = '<div style="padding: 24px 16px; text-align: center; color: var(--muted-dark);">Your watchlist is empty. Add stocks from the Scanners page.</div>';
    return;
  }
  // Deduplicate preserving first occurrence, so a stock added via two scans shows once
  const seen = new Set();
  const unique = [];
  for (const sym of symbols) {
    const key = (sym || '').replace('.NS', '').replace('.BO', '').toUpperCase();
    if (!key || seen.has(key)) continue;
    seen.add(key);
    unique.push(sym);
  }
  if (unique.length === 0) {
    document.getElementById('watchlist-stocks-list').innerHTML = '<div style="padding: 24px 16px; text-align: center; color: var(--muted-dark);">Your watchlist is empty. Add stocks from the Scanners page.</div>';
    return;
  }
  document.getElementById("watchlist-stocks-list").innerHTML = "";
  let html = '';
  unique.forEach((sym) => {
    html += '<tr>';
    html += '<td class="text-left" style="color:var(--text);font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" id="wl-sym-' + sym + '">' + sym + '</td>';
    html += '<td class="text-right" style="color:var(--muted-dark);font-size:0.72rem;" id="wl-close-' + sym + '">-</td>';
    html += '<td class="text-right" style="font-weight:600;font-size:0.72rem;" id="wl-change-' + sym + '">-</td>';
    html += '<td class="text-right"><button class="scan-btn" onclick="removeFromWatchlist(\'' + sym.replace(/'/g, "\\'") + '\')" style="padding:3px 8px;font-size:0.72rem;opacity:0.6;color:#e34948;">🗑</button></td>';
    html += '</tr>';
  });
  body.innerHTML = html;
  // Populate CLOSE / DAILY from stored EOD candles (local only, no live API)
  fetchWatchlistPrices(unique);
}

function applyWatchlistPrice(sym, close, day_change, day_change_pct) {
  watchlistPrices.set(sym, { close: close, day_change_pct: day_change_pct });
  const closeEl = document.getElementById('wl-close-' + sym);
  const changeEl = document.getElementById('wl-change-' + sym);
  const changeColor = day_change_pct > 0 ? '#1baf7a' : (day_change_pct < 0 ? '#e34948' : 'var(--muted-dark)');
  if (closeEl) closeEl.textContent = close.toFixed(2);
  if (changeEl) {
    changeEl.textContent = (day_change >= 0 ? '+' : '') + day_change.toFixed(2) + ' (' + day_change_pct.toFixed(2) + '%)';
    changeEl.style.color = changeColor;
  }
}

async function fetchWatchlistPrices(symbols) {
  // Deduplicate while preserving order
  const seen = new Set();
  const unique = [];
  for (const sym of symbols) {
    const key = (sym || '').replace('.NS', '').replace('.BO', '').toUpperCase();
    if (!key || seen.has(key)) continue;
    seen.add(key);
    unique.push(sym);
  }
  for (const sym of unique) {
    // Skip if already fetched this session (EOD data is static intraday)
    if (watchlistPriceFetched.has(sym)) continue;
    try {
      // Watchlist symbols are stored without .NS/.BO suffixes; detect market
      // from industryMap (Indian entries are keyed by clean symbol).
      const isIndian = industryMap.has(sym);
      const market = defaultMarket(isIndian ? "India" : "US");
      const res = await fetch('/stock-metrics?ticker=' + encodeURIComponent(sym) + '&market=' + encodeURIComponent(market));
      const r = await res.json();
      if (r.ok && r.close != null) {
        watchlistPriceFetched.add(sym);
        applyWatchlistPrice(sym, r.close, r.day_change != null ? r.day_change : 0, r.day_change_pct != null ? r.day_change_pct : 0);
      }
    } catch (e) {
      console.error('Price fetch failed for ' + sym + ':', e);
    }
  }
}

function renderWatchlistSortIndicator() {
  ['symbol', 'close', 'daily'].forEach(function(col) {
    var el = document.getElementById('wl-sort-' + col);
    if (!el) return;
    if (watchlistSort.column === col) {
      el.textContent = watchlistSort.direction === 'asc' ? ' ▲' : ' ▼';
      el.style.color = 'var(--accent)';
    } else {
      el.textContent = '';
    }
  });
}

function sortWatchlist(column) {
  var body = document.getElementById('watchlist-stocks-body');
  if (!body) return;
  if (watchlistSort.column === column) {
    watchlistSort.direction = watchlistSort.direction === 'asc' ? 'desc' : 'asc';
  } else {
    watchlistSort.column = column;
    watchlistSort.direction = 'asc';
  }
  renderWatchlistSortIndicator();
  var rows = Array.from(body.querySelectorAll('tr'));
  rows.sort(function(a, b) {
    var aSym = a.querySelector('[id^="wl-sym-"]');
    var bSym = b.querySelector('[id^="wl-sym-"]');
    var getVal = function(row, symEl) {
      var sym = symEl ? symEl.textContent.trim() : '';
      if (column === 'symbol') return sym.toUpperCase();
      if (column === 'close') {
        var closeEl = row.querySelector('[id^="wl-close-"]');
        var v = closeEl ? parseFloat(closeEl.textContent) : NaN;
        if (isNaN(v)) return watchlistSort.direction === 'asc' ? Infinity : -Infinity;
        return v;
      }
      if (column === 'daily') {
        var changeEl = row.querySelector('[id^="wl-change-"]');
        var m = changeEl ? changeEl.textContent.match(/[-+]?\d*\.?\d+/) : null;
        return m ? parseFloat(m[0]) : 0;
      }
      return sym.toUpperCase();
    };
    var va = getVal(a, aSym), vb = getVal(b, bSym);
    var cmp = va < vb ? -1 : va > vb ? 1 : 0;
    if (watchlistSort.direction === 'desc') cmp = -cmp;
    return cmp;
  });
  rows.forEach(function(row) { body.appendChild(row); });
}

async function loadWatchlistAlerts() {
  try {
    const res = await fetch('/watchlist/alerts');
    const r = await res.json();
    if (!r.ok || !r.alerts || r.alerts.length === 0) {
      document.getElementById('watchlist-alerts-banner').style.display = 'none';
      return;
    }
    const banner = document.getElementById('watchlist-alerts-banner');
    const text = document.getElementById('watchlist-alerts-text');
    const alerts = r.alerts;
    const itemsHtml = alerts.map(a => {
      return '<span class="alert-item" style="display:inline-flex;align-items:center;gap:6px;margin-right:12px;font-size:0.78rem;">' +
        '<span style="font-weight:600;color:var(--text);">' + escapeHtml(a.symbol) + '</span>' +
        '<span style="color:var(--muted-dark);font-size:0.7rem;">' + escapeHtml(a.scan || 'scan') + '</span>' +
        '<span style="color:var(--muted-dark);font-size:0.7rem;">' + escapeHtml(a.triggered_at || '') + '</span>' +
        '<button class="scan-btn" onclick="dismissWatchlistAlert(\'' + jsAttrString(a.id) + '\', \'' + jsAttrString(a.symbol) + '\', event)" style="padding:2px 6px;font-size:0.65rem;opacity:0.7;margin-left:6px;">Dismiss</button>' +
        '</span>';
    }).join('');
    text.innerHTML = itemsHtml;
    banner.style.display = 'flex';
  } catch (e) {
    console.error('Alerts load error:', e);
  }
}

async function dismissWatchlistAlert(id, symbol, event) {
  if (event) event.stopPropagation();
  try {
    const res = await fetch('/watchlist/alerts/dismiss', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({id: id, symbol: symbol}),
    });
    const r = await res.json();
    if (r.ok) {
      loadWatchlistAlerts();
    } else {
      alert('Dismiss failed: ' + (r.error || 'unknown error'));
    }
  } catch (e) {
    alert('Dismiss error: ' + e.message);
  }
}

async function generateAlerts() {
  try {
    const res = await fetch('/watchlist/alerts/generate', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({}),
    });
    const r = await res.json();
    if (!r.ok) {
      console.error('Alert generation failed:', r.error);
    }
  } catch (e) {
    console.error('Alert generation error:', e);
  }
}

async function dismissWatchlistAlerts() {
    // Dismiss all active alerts via the API, then refresh the banner.
    try {
      const res = await fetch('/watchlist/alerts');
      const r = await res.json();
      if (!r.ok || !r.alerts || r.alerts.length === 0) {
        document.getElementById('watchlist-alerts-banner').style.display = 'none';
        return;
      }
      const token = await getCsrfToken();
      for (const a of r.alerts) {
        if (a.dismissed) continue;
        await fetch('/watchlist/alerts/dismiss', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            ...(token ? {'X-CSRF-Token': token} : {}),
          },
          body: JSON.stringify({id: a.id, symbol: a.symbol}),
        });
      }
      loadWatchlistAlerts();
    } catch (e) {
      console.error('Dismiss all alerts error:', e);
      document.getElementById('watchlist-alerts-banner').style.display = 'none';
    }
  }

function toggleWatchlistManager() {
  const panel = document.getElementById('watchlist-manager-panel');
  if (!panel) return;
  panel.classList.toggle('open');
}

function removeFromWatchlist(symbol) {
  if (!confirm('Remove ' + symbol + ' from watchlist?')) return;
  fetch('/watchlist/remove', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({symbol: symbol}),
  }).then(res => res.json()).then(r => {
    if (r.ok) {
      loadWatchlist();
    } else {
      alert('Remove failed: ' + (r.error || 'unknown error'));
    }
  }).catch(e => alert('Remove error: ' + e.message));
}

function addToWatchlist(symbol) {
  symbol = (symbol || '').replace('.NS', '').replace('.BO', '').trim();
  if (!symbol) return;
  openWatchlistAddDialog(symbol);
}

/* ============ Watchlist Add dialog (Spotify-style "Add to playlist") ============ */
let watchlistAddSymbols = [];
let watchlistAddNewName = '';

function openWatchlistAddDialog(symbols) {
  // Accept a single symbol string or an array of symbols
  watchlistAddSymbols = Array.isArray(symbols) ? symbols.slice() : [(symbols || '').replace('.NS', '').replace('.BO', '').trim()].filter(Boolean);
  if (watchlistAddSymbols.length === 0) return;
  let overlay = document.getElementById('watchlist-add-overlay');
  if (!overlay) {
    overlay = document.createElement('div');
    overlay.id = 'watchlist-add-overlay';
    overlay.className = 'modal-overlay';
    overlay.innerHTML = `
      <div class="watchlist-add-modal modal" onclick="event.stopPropagation()">
        <div class="modal-header">
          <div class="modal-title">Add to watchlist</div>
          <button class="modal-close" onclick="closeWatchlistAddDialog()">×</button>
        </div>
        <div class="watchlist-add-body" id="watchlist-add-body">
          <div class="watchlist-add-empty">Loading watchlists…</div>
        </div>
        <div class="watchlist-add-footer">
          <button class="scan-btn" onclick="closeWatchlistAddDialog()" style="padding:8px 14px;">Cancel</button>
        </div>
      </div>
    `;
    document.body.appendChild(overlay);
    overlay.addEventListener('click', e => { if (e.target === overlay) closeWatchlistAddDialog(); });
  }
  // Dynamic title: single vs multiple
  const titleEl = overlay.querySelector('.modal-title');
  if (titleEl) {
    titleEl.textContent = watchlistAddSymbols.length === 1 ? 'Add to watchlist' : 'Add ' + watchlistAddSymbols.length + ' stocks to watchlist';
  }
  document.getElementById('watchlist-add-body').innerHTML = '<div class="watchlist-add-empty">Loading watchlists…</div>';
  overlay.classList.add('watchlist-add-open');
  document.addEventListener('keydown', closeWatchlistAddDialogEsc);
  fetchWatchlistAddLists();
}

function closeWatchlistAddDialog() {
  const overlay = document.getElementById('watchlist-add-overlay');
  if (overlay) overlay.classList.remove('watchlist-add-open');
  document.removeEventListener('keydown', closeWatchlistAddDialogEsc);
  watchlistAddSymbols = [];
  watchlistAddNewName = '';
}

function closeWatchlistAddDialogEsc(e) {
  if (e.key === 'Escape') closeWatchlistAddDialog();
}

async function fetchWatchlistAddLists() {
  try {
    const res = await fetch('/watchlist/lists');
    const r = await res.json();
    const body = document.getElementById('watchlist-add-body');
    if (!r.ok || !r.lists) {
      body.innerHTML = '<div class="watchlist-add-empty">Unable to load watchlists.</div>';
      return;
    }
    renderWatchlistAddLists(r.lists, r.active_list || 'My Watchlist');
  } catch (e) {
    document.getElementById('watchlist-add-body').innerHTML = '<div class="watchlist-add-empty">Unable to load watchlists.</div>';
    console.error('Watchlist add lists error:', e);
  }
}

function renderWatchlistAddLists(lists, active) {
  const body = document.getElementById('watchlist-add-body');
  const entries = Object.entries(lists || {});
  let html = '';
  if (entries.length === 0) {
    html += '<div class="watchlist-add-empty">No watchlists yet. Create one below.</div>';
  } else {
    html += '<div class="watchlist-add-list">';
    for (const [name, symbols] of entries) {
      const count = Array.isArray(symbols) ? symbols.length : 0;
      const isActive = name === active;
      html += '<div class="watchlist-add-row' + (isActive ? ' active' : '') + '" onclick="selectWatchlistForAdd(\'' + jsAttrString(name) + '\')">';
      html += '<div class="watchlist-add-row-info">';
      html += '<div class="watchlist-add-name">' + escapeHtml(name) + '</div>';
      html += '<div class="watchlist-add-meta">' + count + ' stock' + (count !== 1 ? 's' : '') + '</div>';
      html += '</div>';
      if (isActive) html += '<span class="watchlist-add-chip">Active</span>';
      else html += '<span class="watchlist-add-check">✓</span>';
      html += '</div>';
    }
    html += '</div>';
  }
  html += '<hr class="watchlist-add-divider">';
  html += '<div class="watchlist-add-new" onclick="startWatchlistAddCreate()">';
  html += '<div class="watchlist-add-new-label"><span class="plus">+</span> New watchlist</div>';
  html += '</div>';
  html += '<div id="watchlist-add-create-wrap" class="watchlist-add-create-wrap" style="display:none;">';
  html += '<input id="watchlist-add-new-input" placeholder="Watchlist name" maxlength="40" oninput="watchlistAddNewName=this.value" onkeypress="if(event.key===\"Enter\"){createWatchlistInDialog();return false;}">';
  html += '<button class="scan-btn" onclick="createWatchlistInDialog()" style="padding:8px 14px;">Create</button>';
  html += '<button class="scan-btn" onclick="startWatchlistAddCreate()" style="padding:8px 14px;opacity:0.7;">Cancel</button>';
  html += '</div>';
  body.innerHTML = html;
  const input = document.getElementById('watchlist-add-new-input');
  if (input) input.focus();
}

function startWatchlistAddCreate() {
  const wrap = document.getElementById('watchlist-add-create-wrap');
  if (!wrap) return;
  const showing = wrap.style.display !== 'none';
  wrap.style.display = showing ? 'none' : 'flex';
  if (!showing) {
    const input = document.getElementById('watchlist-add-new-input');
    if (input) { input.value = ''; watchlistAddNewName = ''; input.focus(); }
  }
}

async function selectWatchlistForAdd(name) {
  if (watchlistAddSymbols.length === 0) return;
  const symbols = watchlistAddSymbols.slice(); // capture before close resets state
  closeWatchlistAddDialog();
  if (symbols.length === 1) {
    addToWatchlistList(symbols[0], name);
  } else {
    addToWatchlistListBulk(symbols, name);
  }
}

async function createWatchlistInDialog() {
  const name = (watchlistAddNewName || document.getElementById('watchlist-add-new-input').value || '').trim();
  if (!name) return showToast('Enter a watchlist name.', 'error');
  if (watchlistAddSymbols.length === 0) return;
  try {
    const res = await fetch('/watchlist/create', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({name: name}),
    });
    const r = await res.json();
    if (!r.ok) return showToast(r.error || 'Create failed.', 'error');
    startWatchlistAddCreate();
    watchlistAddNewName = '';
    await fetchWatchlistAddLists();
    if (watchlistAddSymbols.length === 1) {
      addToWatchlistList(watchlistAddSymbols[0], name);
    } else {
      addToWatchlistListBulk(watchlistAddSymbols, name);
    }
  } catch (e) {
    showToast('Create error: ' + e.message, 'error');
  }
}

async function addToWatchlistList(symbol, watchlist) {
  try {
    const res = await fetch('/watchlist/add', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({symbol: symbol, watchlist: watchlist}),
    });
    const r = await res.json();
    if (r.ok) {
      showToast(symbol + ' added to "' + watchlist + '".');
      const input = document.getElementById('watchlist-search');
      if (input) input.value = '';
      updateWatchlistSearchClear();
      hideWatchlistSuggestions();
      // If on the watchlist page, refresh to reflect the change
      if (document.getElementById('watchlist-stocks-body')) loadWatchlist();
    } else if (r.duplicate) {
      showToast(symbol + ' is already in "' + watchlist + '".', 'info');
    } else {
      showToast('Add failed: ' + (r.error || 'unknown error'), 'error');
    }
  } catch (e) {
    showToast('Add error: ' + e.message, 'error');
  }
}

async function addToWatchlistListBulk(symbols, watchlist) {
  try {
    const res = await fetch('/watchlist/add-bulk', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({symbols: symbols, watchlist: watchlist}),
    });
    const r = await res.json();
    const input = document.getElementById('watchlist-search');
    if (input) input.value = '';
    updateWatchlistSearchClear();
    hideWatchlistSuggestions();
    if (r.ok) {
      let msg = '';
      if (r.added_count) msg += r.added_count + ' stock' + (r.added_count !== 1 ? 's' : '') + ' added to "' + (r.name || watchlist) + '"';
      if (r.invalid_count) msg += (msg ? '; ' : '') + r.invalid_count + ' invalid';
      showToast(msg || 'Added to "' + (r.name || watchlist) + '".');
      // If on the watchlist page, refresh to reflect the change
      if (document.getElementById('watchlist-stocks-body')) loadWatchlist();
    } else {
      showToast('Add failed: ' + (r.error || 'unknown error'), 'error');
    }
  } catch (e) {
    showToast('Add error: ' + e.message, 'error');
  }
}

function showToast(message, type) {
  let container = document.getElementById('toast-container');
  if (!container) {
    container = document.createElement('div');
    container.id = 'toast-container';
    document.body.appendChild(container);
  }
  const el = document.createElement('div');
  el.className = 'toast';
  el.innerHTML = '<span>' + escapeHtml(message) + '</span><button class="toast-close" onclick="this.parentElement.remove()">×</button>';
  container.appendChild(el);
  setTimeout(() => { try { el.remove(); } catch (e) {} }, 3000);
}

/* ============ Watchlist Symbol Search ============ */
let watchlistSearchTimer = null;
let watchlistSort = { column: 'symbol', direction: 'asc' };
// EOD app: prices come from local candles (/stock-metrics reads stored CSVs, no
// live API). Cache for the session since EOD data doesn't change intraday.
let watchlistPrices = new Map(); // symbol -> {close, day_change_pct}
let watchlistPriceFetched = new Set(); // symbols already fetched this session

function updateWatchlistSearchClear() {
  const input = document.getElementById('watchlist-search');
  const clear = document.getElementById('watchlist-search-clear');
  if (!input || !clear) return;
  if (input.value && input.value.trim()) {
    clear.style.visibility = 'visible';
    // Fetch suggestions after a short debounce
    if (watchlistSearchTimer) clearTimeout(watchlistSearchTimer);
    watchlistSearchTimer = setTimeout(() => {
      const q = input.value.trim();
      if (q.length >= 1) searchSymbols(q);
    }, 150);
  } else {
    clear.style.visibility = 'hidden';
    hideWatchlistSuggestions();
  }
}

function clearWatchlistSearch() {
  const input = document.getElementById('watchlist-search');
  if (input) input.value = '';
  updateWatchlistSearchClear();
}

function hideWatchlistSuggestions() {
  const box = document.getElementById('watchlist-search-suggestions');
  if (box) box.style.display = 'none';
}

async function searchSymbols(q) {
  try {
    const res = await fetch('/symbols/search?q=' + encodeURIComponent(q));
    const r = await res.json();
    if (!r.ok || !r.symbols) return;
    showWatchlistSuggestions(r.symbols);
  } catch (e) {
    console.error('Symbol search error:', e);
  }
}

function showWatchlistSuggestions(symbols) {
  const box = document.getElementById('watchlist-search-suggestions');
  const input = document.getElementById('watchlist-search');
  if (!box || !input) return;
  if (!symbols || symbols.length === 0) {
    box.style.display = 'none';
    return;
  }
  // Position below the search input
  const rect = input.getBoundingClientRect();
  box.style.left = rect.left + 'px';
  box.style.top = (rect.top + rect.height + 6) + 'px';
  box.style.width = rect.width + 'px';

  let html = '';
  symbols.forEach(s => {
    html += '<div style="padding:8px 10px;border-bottom:1px solid var(--border-light);cursor:pointer;font-size:0.8rem;" onclick="selectWatchlistSuggestion(\'' + s.symbol.replace(/'/g, "\\'") + '\')">';
    html += '<div style="color:var(--text);font-weight:600;">' + s.symbol + '</div>';
    html += '<div style="color:var(--muted-dark);font-size:0.68rem;">' + (s.name || '') + ' • ' + s.market + '</div>';
    html += '</div>';
  });
  box.innerHTML = html;
  box.style.display = 'block';
}

function selectWatchlistSuggestion(symbol) {
  const input = document.getElementById('watchlist-search');
  if (input) input.value = symbol;
  updateWatchlistSearchClear();
  addSearchedSymbol();
}

function addSearchedSymbol() {
  const input = document.getElementById('watchlist-search');
  if (!input) return;
  const symbol = input.value.trim().toUpperCase();
  if (!symbol) return;
  hideWatchlistSuggestions();
  hideSuggestions();
  addToWatchlist(symbol);
}

// Close suggestions when clicking outside
document.addEventListener('click', (e) => {
  const box = document.getElementById('watchlist-search-suggestions');
  const input = document.getElementById('watchlist-search');
  if (box && input && !box.contains(e.target) && !input.contains(e.target)) {
    box.style.display = 'none';
  }
  // Also close my new suggestion dropdowns
  for (const id of ['add-holding-symbol-suggestions', 'watchlist-suggestions']) {
    const el = document.getElementById(id);
    if (el && !el.contains(e.target)) {
      const theInput = document.getElementById(id === 'add-holding-symbol-suggestions' ? 'add-holding-symbol' : 'watchlist-search');
      if (!theInput || !theInput.contains(e.target)) {
        el.style.display = 'none';
        el.innerHTML = '';
      }
    }
  }
  activeSuggestionsId = null;
});

async function loadSectorMovement() {
  const wrap = document.getElementById('sm-table-wrap');
  wrap.innerHTML = '<div class="empty-state">Loading sector movement…</div>';

  let targetSector = null;

  if (marketSearchTicker) {
    // Look up which sector the searched stock belongs to.
    try {
      const res = await fetch('/stock-sector?market=' + encodeURIComponent(marketTabMarket) + '&ticker=' + encodeURIComponent(marketSearchTicker));
      const r = await res.json();
      if (r.ok && r.sector) {
        targetSector = r.sector;
      }
    } catch (e) {
      console.error('Sector lookup failed:', e);
    }
    if (!targetSector) {
      wrap.innerHTML = '<div class="empty-state">No sector found for ' + marketSearchTicker + '.</div>';
      document.getElementById('sm-latest-date').textContent = '—';
      document.getElementById('sm-previous-date').textContent = '—';
      return;
    }
  }

  try {
    const res = await fetch('/sector-movement?market=' + encodeURIComponent(marketTabMarket) + '&period=' + encodeURIComponent(sectorPeriod));
    const result = await res.json();
    if (!result.ok) {
      wrap.innerHTML = '<div class="empty-state">' + (result.error || 'Sector movement unavailable') + '</div>';
      document.getElementById('sm-latest-date').textContent = '—';
      document.getElementById('sm-previous-date').textContent = '—';
      return;
    }

    const movement = result.movement || [];

    if (targetSector) {
      const filtered = movement.filter(m => m.sector === targetSector);
      window.sectorMovementData = filtered;
      window.sectorMovementTargetSector = targetSector;
      document.getElementById('sm-latest-date').textContent = result.latest_date || '—';
      document.getElementById('sm-previous-date').textContent = result.previous_date || '—';
      renderSectorMovementTable(filtered);
      return;
    }

    window.sectorMovementData = movement;
    window.sectorMovementTargetSector = null;
    document.getElementById('sm-latest-date').textContent = result.latest_date || '—';
    document.getElementById('sm-previous-date').textContent = result.previous_date || '—';
    renderSectorMovementTable(movement);
  } catch (e) {
    console.error('Sector movement error:', e);
    wrap.innerHTML = '<div class="empty-state">Error loading sector movement: ' + e.message + '</div>';
  }
}

function renderSectorMovementTable(data) {
  const header = (label, key, cls) => {
    return '<th class="sortable ' + cls + '" onclick="sortSectorMovement(\'' + key + '\')">' + label + '</th>';
  };

  let html = '<table class="sp-table"><thead><tr style="background:var(--panel-bg);border-bottom:2px solid var(--border);">';
  html += header('#', 'movement_rank', 'text-center');
  html += header('Sector', 'sector', 'text-left');
  html += header('Δ Move', 'delta_pct', 'text-right');
  html += header('Rank Δ', 'rank_change', 'text-right');
  html += header('Latest Return', 'latest_return_pct', 'text-right');
  html += header('Previous Return', 'previous_return_pct', 'text-right');
  html += header('Symbols', 'symbol_count', 'text-right');
  html += '</tr></thead><tbody>';

  const expanded = window.sectorMovementExpandedSector || null;
  const historyCache = window.sectorMovementHistoryCache || {};
  const isDark = document.body.classList.contains('dark') || document.documentElement.classList.contains('dark');
  const accordionBg = isDark ? '#1e1f22' : '#e0e0dc';

  for (let i = 0; i < data.length; i++) {
    const m = data[i];
    const deltaCls = m.delta_pct != null && m.delta_pct > 0 ? '#1baf7a' : (m.delta_pct != null && m.delta_pct < 0 ? '#e34948' : 'var(--muted)');
    const rankCls = m.rank_change != null && m.rank_change > 0 ? '#1baf7a' : (m.rank_change != null && m.rank_change < 0 ? '#e34948' : 'var(--muted)');
    const pct = (v) => v != null ? (v > 0 ? '+' : '') + v.toFixed(2) + '%' : '—';
    const isExpanded = expanded && expanded === m.sector;
    const expandIcon = isExpanded ? '▲' : '▼';
    const expandStyle = isExpanded ? 'color:var(--accent);font-weight:700;' : 'color:var(--muted-dark);';
    const sectorNameHtml = sectorDisplayName(m.sector);

    html += '<tr>';
    html += '<td class="text-center" style="color:var(--muted-dark);font-weight:600;">' + (i + 1) + '</td>';
    html += '<td class="text-left" style="color:var(--text);font-weight:600;cursor:pointer;" onclick="toggleSectorMovementAccordion(\'' + m.sector.replace(/'/g, "\\'") + '\')" title="Click to show 12-month history for ' + sectorNameHtml + '">';
    html += '<span style="margin-right:6px;' + expandStyle + '">' + expandIcon + '</span>' + sectorNameHtml;
    html += '</td>';
    html += '<td class="text-right" style="color:' + deltaCls + ';">' + pct(m.delta_pct) + '</td>';
    html += '<td class="text-right" style="color:' + rankCls + ';">' + (m.rank_change != null ? (m.rank_change > 0 ? '+' : '') + m.rank_change : '—') + '</td>';
    const retCol = (v) => v == null ? 'var(--muted)' : (v >= 0 ? '#1baf7a' : '#e34948');
    html += '<td class="text-right" style="color:' + retCol(m.latest_return_pct) + ';">' + pct(m.latest_return_pct) + '</td>';
    html += '<td class="text-right" style="color:' + retCol(m.previous_return_pct) + ';">' + pct(m.previous_return_pct) + '</td>';
    html += '<td class="text-right" style="color:var(--muted-dark);">' + m.symbol_count + '</td>';
    html += '</tr>';

    // History rows aligned under parent columns — Date starts under Sector Name.
    // Column map (matches main list): # | Sector | Δ Move | Rank Δ | Latest Return | Previous Return | Symbols
    //                                   idx | Date   | ret    | rankChg| rs_pct      | prev_ret      | sym_count
    if (isExpanded) {
      const history = historyCache[m.sector] || [];
      if (history.length > 0) {
        const rows = history.slice().reverse(); // newest first
        for (let h = 0; h < rows.length; h++) {
          const row = rows[h];
          const prevRow = rows[h + 1]; // chronologically previous month
          const rankChange = row.rank != null && prevRow && prevRow.rank != null ? (prevRow.rank - row.rank) : null;
          const prevReturn = prevRow ? prevRow.return_pct : null;
          const pct2 = (v) => v != null ? (v > 0 ? '+' : '') + v.toFixed(2) + '%' : '—';
          const deltaCls = row.return_pct != null && row.return_pct > 0 ? '#1baf7a' : (row.return_pct != null && row.return_pct < 0 ? '#e34948' : 'var(--muted)');
          const rankCls = rankChange != null && rankChange > 0 ? '#1baf7a' : (rankChange != null && rankChange < 0 ? '#e34948' : 'var(--muted)');
          html += '<tr style="background:' + accordionBg + ';border-bottom:1px solid var(--border-light);">';
          html += '<td class="text-center" style="color:var(--muted-dark);font-size:0.68rem;">' + (h + 1) + '</td>';
          html += '<td class="text-left" style="color:var(--text);font-size:0.68rem;font-weight:600;">' + row.date + '</td>';
          html += '<td class="text-right" style="color:' + deltaCls + ';font-size:0.68rem;">' + pct2(row.return_pct) + '</td>';
          html += '<td class="text-right" style="color:' + rankCls + ';font-size:0.68rem;">' + (rankChange != null ? (rankChange > 0 ? '+' : '') + rankChange : '—') + '</td>';
          html += '<td class="text-right" style="color:var(--text);font-size:0.68rem;">' + pct2(row.rs_pct) + '</td>';
          html += '<td class="text-right" style="color:var(--muted-dark);font-size:0.68rem;">' + pct2(prevReturn) + '</td>';
          html += '<td class="text-right" style="color:var(--muted-dark);font-size:0.68rem;">' + (row.symbol_count != null ? row.symbol_count : '—') + '</td>';
          html += '</tr>';
        }
        html += '<tr><td colspan="7" style="font-size:0.65rem;color:var(--muted-dark);padding:4px 0;">' + history.length + ' monthly snapshots</td></tr>';
      } else {
        html += '<tr><td colspan="7" style="padding:12px 20px;font-size:0.72rem;color:var(--muted-dark);background:' + accordionBg + ';border-top:1px solid var(--border-light);">No history data available for ' + sectorNameHtml + '.</td></tr>';
      }
    }
  }

  html += '</tbody></table>';
  html += '<div style="margin-top:8px;font-size:0.72rem;color:var(--muted-dark);">' + data.length + ' sectors • click a sector row to expand its 12-month history</div>';
  document.getElementById('sm-table-wrap').innerHTML = html;
}

async function toggleSectorMovementAccordion(sector) {
  const currentlyExpanded = window.sectorMovementExpandedSector || null;
  if (currentlyExpanded === sector) {
    // Collapse
    window.sectorMovementExpandedSector = null;
    await loadSectorMovement(); // re-render table, collapsed
    return;
  }

  // Expand: fetch history (cached), then re-render so rows align under parent columns.
  window.sectorMovementExpandedSector = sector;
  const historyCache = window.sectorMovementHistoryCache || {};
  if (!historyCache[sector]) {
    try {
      const res = await fetch('/sector-history?market=' + encodeURIComponent(marketTabMarket) + '&sector=' + encodeURIComponent(sector) + '&period=' + encodeURIComponent(sectorPeriod));
      const result = await res.json();
      historyCache[sector] = result.ok ? (result.history || []) : [];
      window.sectorMovementHistoryCache = historyCache;
    } catch (e) {
      console.error('Sector history error:', e);
      historyCache[sector] = [];
      window.sectorMovementHistoryCache = historyCache;
    }
  }
  await loadSectorMovement();
}

/* ============ Sector Rotation (RRG) ============
 * Data: GET /sector-rrg?market=&timeframe=daily|weekly&tail=N
 * (src/scanners/sector_rrg.py). Axes are RS-Ratio (x) and RS-Momentum (y),
 * both centred on 100. Standard JdK layout: Leading top-right, Weakening
 * bottom-right, Lagging bottom-left, Improving top-left; rotation runs
 * clockwise.
 */
let rrgTimeframe = localStorage.getItem('stockpatterns-rrg-tf') || 'weekly';
let rrgTail = parseInt(localStorage.getItem('stockpatterns-rrg-tail') || '5', 10) || 5;
window.rrgHover = null;

function rrgColors() {
  const isDark = !document.body.classList.contains('light') && (document.body.classList.contains('dark') ||
    (getComputedStyle(document.body).getPropertyValue('--theme-kind').trim() === 'dark') ||
    rrgBgIsDark());
  return isDark ? {
    dark: true,
    Leading: '#4ade80', Improving: '#60a5fa', Lagging: '#f87171', Weakening: '#fbbf24',
    fill: { Leading: 'rgba(74,222,128,0.07)', Improving: 'rgba(96,165,250,0.07)', Lagging: 'rgba(248,113,113,0.07)', Weakening: 'rgba(251,191,36,0.07)' },
  } : {
    dark: false,
    Leading: '#15803d', Improving: '#2563eb', Lagging: '#dc2626', Weakening: '#d97706',
    fill: { Leading: 'rgba(21,128,61,0.07)', Improving: 'rgba(37,99,235,0.07)', Lagging: 'rgba(220,38,38,0.07)', Weakening: 'rgba(217,119,6,0.08)' },
  };
}

function rrgBgIsDark() {
  const bg = getComputedStyle(document.body).backgroundColor || '';
  const m = bg.match(/\d+/g);
  if (!m || m.length < 3) return false;
  const [r, g, b] = m.map(Number);
  return (0.299 * r + 0.587 * g + 0.114 * b) < 128;
}

function rrgQuadrant(x, y) {
  if (x >= 100 && y >= 100) return 'Leading';
  if (x >= 100) return 'Weakening';
  if (y >= 100) return 'Improving';
  return 'Lagging';
}

function setRRGTimeframe(tf) {
  rrgTimeframe = tf === 'daily' ? 'daily' : 'weekly';
  localStorage.setItem('stockpatterns-rrg-tf', rrgTimeframe);
  loadRRG();
}

function setRRGTail(n) {
  rrgTail = parseInt(n, 10) || 5;
  localStorage.setItem('stockpatterns-rrg-tail', String(rrgTail));
  loadRRG();
}

function rrgSyncControls() {
  ['daily', 'weekly'].forEach(tf => {
    const b = document.getElementById('rrg-tf-' + tf);
    if (b) b.classList.toggle('active', rrgTimeframe === tf);
  });
  const sel = document.getElementById('rrg-tail');
  if (sel) sel.value = String(rrgTail);
}

async function loadRRG() {
  const svg = document.getElementById('rrg-svg');
  const list = document.getElementById('rrg-sector-list');
  if (!svg) return;
  rrgSyncControls();
  svg.innerHTML = '<text x="20" y="40" fill="var(--muted)" font-size="12">Loading…</text>';
  try {
    const url = '/sector-rrg?market=' + encodeURIComponent(marketTabMarket) +
      '&timeframe=' + encodeURIComponent(rrgTimeframe) + '&tail=' + rrgTail;
    const res = await fetch(url);
    const result = await res.json();
    if (!result.ok || !result.trails) {
      svg.innerHTML = '<text x="20" y="40" fill="var(--muted)" font-size="12">' + escapeHtml(result.error || 'RRG data unavailable') + '</text>';
      if (list) list.innerHTML = '';
      window.rrgData = null;
      return;
    }
    const prevMarket = window.rrgMarket;
    window.rrgData = result.trails;
    window.rrgDates = result.dates || [];
    window.rrgInfo = result;
    window.rrgSectorRows = result.sectors || [];
    // Keep the user's selection across timeframe / tail changes; reset on a new market.
    if (!window.rrgSelectedSectors || prevMarket !== marketTabMarket) {
      window.rrgSelectedSectors = new Set(Object.keys(result.trails));
    }
    window.rrgMarket = marketTabMarket;
    const asof = document.getElementById('rrg-asof');
    if (asof) asof.textContent = 'vs ' + String(result.benchmark || '').replace(/\.NS$/, '') + ' • ' + (result.date || '');
    loadRRGSectors();
    renderRRG(rrgSelectedTrails(), window.rrgDates);
  } catch (e) {
    console.error('RRG error:', e);
    svg.innerHTML = '<text x="20" y="40" fill="var(--muted)" font-size="12">Error loading RRG: ' + escapeHtml(e.message) + '</text>';
  }
}

function rrgSelectedTrails() {
  const trails = window.rrgData || {};
  const out = {};
  (window.rrgSelectedSectors || new Set()).forEach(s => { if (trails[s]) out[s] = trails[s]; });
  return out;
}

// Kept as a function name for the theme-toggle hook; now renders from the RRG response.
function loadRRGSectors() {
  const list = document.getElementById('rrg-sector-list');
  if (!list) return;
  const rows = (window.rrgSectorRows || []).slice();
  const C = rrgColors();
  const qOrder = { Leading: 0, Improving: 1, Weakening: 2, Lagging: 3 };
  rows.sort((a, b) => {
    let av, bv;
    if (rrgSort.key === 'sector') { av = sectorDisplayName(a.sector); bv = sectorDisplayName(b.sector); }
    else if (rrgSort.key === 'quadrant') { av = qOrder[a.quadrant]; bv = qOrder[b.quadrant]; }
    else { av = a.rs_change_pct ?? -Infinity; bv = b.rs_change_pct ?? -Infinity; }
    if (av < bv) return rrgSort.dir === 'asc' ? -1 : 1;
    if (av > bv) return rrgSort.dir === 'asc' ? 1 : -1;
    return 0;
  });
  const sel = window.rrgSelectedSectors || new Set();
  let html = '';
  rows.forEach(m => {
    const qc = C[m.quadrant] || 'var(--muted)';
    const d = m.rs_change_pct;
    const dc = d > 0 ? C.Leading : (d < 0 ? C.Lagging : 'var(--muted)');
    const moved = m.prev_quadrant && m.prev_quadrant !== m.quadrant;
    const tip = sectorDisplayName(m.sector) + ' — RS-Ratio ' + m.rs_ratio.toFixed(2) + ', RS-Mom ' + m.rs_momentum.toFixed(2) +
      (moved ? ', moved from ' + m.prev_quadrant : '') + ' • ' + m.members + ' stocks';
    const esc = m.sector.replace(/\\/g, '\\\\').replace(/'/g, "\\'");
    html += '<label class="rrg-row' + (window.rrgHover === m.sector ? ' hover' : '') + '" title="' + escapeHtml(tip) + '"' +
      ' onmouseenter="rrgSetHover(\'' + esc + '\')" onmouseleave="rrgSetHover(null)">';
    html += '<input type="checkbox" value="' + escapeHtml(m.sector) + '" ' + (sel.has(m.sector) ? 'checked' : '') +
      ' onchange="toggleRRGSector(\'' + esc + '\')">';
    html += '<span class="rrg-row-name">' + escapeHtml(sectorDisplayName(m.sector)) + '</span>';
    html += '<span class="rrg-row-q" style="color:' + qc + ';"><span class="rrg-dot" style="background:' + qc + ';"></span>' +
      m.quadrant + (moved ? ' <span class="rrg-new" title="Entered this quadrant in the latest period">•</span>' : '') + '</span>';
    html += '<span class="rrg-row-d" style="color:' + dc + ';">' + (d == null ? '—' : (d > 0 ? '+' : '') + d.toFixed(2) + '%') + '</span>';
    html += '</label>';
  });
  list.innerHTML = html || '<div class="empty-state" style="padding:16px;">No sectors.</div>';
  const all = document.getElementById('rrg-select-all');
  if (all) all.checked = rows.length > 0 && rows.every(r => sel.has(r.sector));
  const cnt = document.getElementById('rrg-selected-count');
  if (cnt) cnt.textContent = sel.size;
  ['sector', 'quadrant', 'delta'].forEach(k => {
    const el = document.getElementById('rrg-sort-icon-' + k);
    if (el) el.textContent = (rrgSort.key === k) ? (rrgSort.dir === 'asc' ? ' ▲' : ' ▼') : '';
  });
}

function rrgSetHover(sector) {
  window.rrgHover = sector;
  document.querySelectorAll('#rrg-svg .rrg-series').forEach(g => {
    const on = !sector || g.getAttribute('data-sector') === sector;
    g.style.opacity = on ? '1' : '0.15';
  });
  document.querySelectorAll('#rrg-sector-list .rrg-row').forEach(r => {
    const inp = r.querySelector('input');
    r.classList.toggle('hover', !!sector && inp && inp.value === sector);
  });
}

function toggleRRGSector(sector) {
  if (!window.rrgSelectedSectors) window.rrgSelectedSectors = new Set();
  if (window.rrgSelectedSectors.has(sector)) window.rrgSelectedSectors.delete(sector);
  else window.rrgSelectedSectors.add(sector);
  loadRRGSectors();
  renderRRG(rrgSelectedTrails(), window.rrgDates || []);
}

function toggleRRGSelectAll() {
  const checked = document.getElementById('rrg-select-all').checked;
  window.rrgSelectedSectors = checked ? new Set(Object.keys(window.rrgData || {})) : new Set();
  loadRRGSectors();
  renderRRG(rrgSelectedTrails(), window.rrgDates || []);
}

function renderRRG(trails, dates) {
  const svg = document.getElementById('rrg-svg');
  if (!svg) return;
  // Theme hook passes the full data; honour the current selection.
  if (trails === window.rrgData) trails = rrgSelectedTrails();
  const rect = svg.getBoundingClientRect();
  const w = Math.max(rect.width > 50 ? rect.width : 760, 420);
  const h = Math.max(rect.height > 50 ? rect.height : 520, 320);
  const C = rrgColors();
  const cs = getComputedStyle(document.body);
  const grid = cs.getPropertyValue('--chart-gridline').trim() || (C.dark ? '#33363e' : '#d9dce1');
  const muted = cs.getPropertyValue('--muted').trim() || '#888';
  const text = cs.getPropertyValue('--text').trim() || (C.dark ? '#e6e6e6' : '#222');
  const surface = cs.getPropertyValue('--surface').trim() || (C.dark ? '#1e2126' : '#fff');

  const mL = 46, mR = 18, mT = 18, mB = 40;
  const plotW = w - mL - mR, plotH = h - mT - mB;

  // Axis range from ALL sectors so toggling the selection does not rescale.
  let span = 0.5;
  const all = window.rrgData || trails;
  Object.values(all).forEach(pts => pts.forEach(p => {
    span = Math.max(span, Math.abs(p.x - 100), Math.abs(p.y - 100));
  }));
  span = Math.ceil(span * 1.12 * 2) / 2;   // round up to 0.5
  const px = x => mL + plotW / 2 + (x - 100) / span * (plotW / 2);
  const py = y => mT + plotH / 2 - (y - 100) / span * (plotH / 2);
  const cx = px(100), cy = py(100);

  const parts = [];
  svg.setAttribute('viewBox', '0 0 ' + w + ' ' + h);
  // Quadrant fills
  parts.push('<rect x="' + cx + '" y="' + mT + '" width="' + (plotW / 2) + '" height="' + (plotH / 2) + '" fill="' + C.fill.Leading + '"/>');
  parts.push('<rect x="' + mL + '" y="' + mT + '" width="' + (plotW / 2) + '" height="' + (plotH / 2) + '" fill="' + C.fill.Improving + '"/>');
  parts.push('<rect x="' + mL + '" y="' + cy + '" width="' + (plotW / 2) + '" height="' + (plotH / 2) + '" fill="' + C.fill.Lagging + '"/>');
  parts.push('<rect x="' + cx + '" y="' + cy + '" width="' + (plotW / 2) + '" height="' + (plotH / 2) + '" fill="' + C.fill.Weakening + '"/>');
  // Grid ticks
  const step = span <= 2 ? 0.5 : (span <= 5 ? 1 : 2);
  for (let v = 100 - Math.floor(span / step) * step; v <= 100 + span + 1e-9; v += step) {
    const X = px(v), Y = py(v);
    if (Math.abs(v - 100) > 1e-9) {
      parts.push('<line x1="' + X + '" y1="' + mT + '" x2="' + X + '" y2="' + (mT + plotH) + '" stroke="' + grid + '" stroke-width="0.6" opacity="0.6"/>');
      parts.push('<line x1="' + mL + '" y1="' + Y + '" x2="' + (mL + plotW) + '" y2="' + Y + '" stroke="' + grid + '" stroke-width="0.6" opacity="0.6"/>');
    }
    parts.push('<text x="' + X + '" y="' + (mT + plotH + 14) + '" fill="' + muted + '" font-size="10" text-anchor="middle">' + v.toFixed(step < 1 ? 1 : 0) + '</text>');
    parts.push('<text x="' + (mL - 6) + '" y="' + (Y + 3) + '" fill="' + muted + '" font-size="10" text-anchor="end">' + v.toFixed(step < 1 ? 1 : 0) + '</text>');
  }
  parts.push('<line x1="' + cx + '" y1="' + mT + '" x2="' + cx + '" y2="' + (mT + plotH) + '" stroke="' + muted + '" stroke-width="1" opacity="0.7"/>');
  parts.push('<line x1="' + mL + '" y1="' + cy + '" x2="' + (mL + plotW) + '" y2="' + cy + '" stroke="' + muted + '" stroke-width="1" opacity="0.7"/>');
  // Quadrant names in the outer corners
  const qn = (label, x, y, anchor) => parts.push('<text x="' + x + '" y="' + y + '" fill="' + C[label] + '" font-size="13" font-weight="800" text-anchor="' + anchor + '" opacity="0.9">' + label + '</text>');
  qn('Improving', mL + 10, mT + 20, 'start');
  qn('Leading', mL + plotW - 10, mT + 20, 'end');
  qn('Lagging', mL + 10, mT + plotH - 10, 'start');
  qn('Weakening', mL + plotW - 10, mT + plotH - 10, 'end');
  // Axis titles
  parts.push('<text x="' + (mL + plotW / 2) + '" y="' + (h - 8) + '" fill="' + muted + '" font-size="11" text-anchor="middle">RS-Ratio →</text>');
  parts.push('<text x="12" y="' + (mT + plotH / 2) + '" fill="' + muted + '" font-size="11" text-anchor="middle" transform="rotate(-90 12 ' + (mT + plotH / 2) + ')">RS-Momentum →</text>');

  const names = Object.keys(trails);
  if (!names.length) {
    parts.push('<text x="' + (mL + 16) + '" y="' + (mT + 44) + '" fill="' + muted + '" font-size="12">Select at least one sector.</text>');
  }
  const labels = [];
  names.forEach(sector => {
    const pts = trails[sector];
    if (!pts || !pts.length) return;
    const last = pts[pts.length - 1];
    const q = rrgQuadrant(last.x, last.y);
    const col = C[q];
    const esc = sector.replace(/\\/g, '\\\\').replace(/'/g, "\\'");
    let g = '<g class="rrg-series" data-sector="' + escapeHtml(sector) + '" style="cursor:pointer;" onmouseenter="rrgSetHover(\'' + esc + '\')" onmouseleave="rrgSetHover(null)">';
    if (pts.length >= 2) {
      const d = pts.map((p, i) => (i ? 'L' : 'M') + px(p.x).toFixed(1) + ' ' + py(p.y).toFixed(1)).join(' ');
      g += '<path d="' + d + '" stroke="' + col + '" stroke-width="1.6" fill="none" opacity="0.75" stroke-linejoin="round"/>';
      pts.slice(0, -1).forEach((p, i) => {
        g += '<circle cx="' + px(p.x).toFixed(1) + '" cy="' + py(p.y).toFixed(1) + '" r="' + (1.6 + 1.2 * i / Math.max(1, pts.length - 2)) + '" fill="' + col + '" opacity="0.55"><title>' + escapeHtml(sectorDisplayName(sector) + ' ' + p.date + ': ' + p.x.toFixed(2) + ', ' + p.y.toFixed(2)) + '</title></circle>';
      });
    }
    const lx = px(last.x), ly = py(last.y);
    g += '<circle cx="' + lx.toFixed(1) + '" cy="' + ly.toFixed(1) + '" r="5" fill="' + col + '" stroke="' + surface + '" stroke-width="1.5"><title>' +
      escapeHtml(sectorDisplayName(sector) + ' — ' + q + ' • ' + last.date + ' • RS-Ratio ' + last.x.toFixed(2) + ', RS-Mom ' + last.y.toFixed(2)) + '</title></circle>';
    g += '</g>';
    parts.push(g);
    labels.push({ sector, x: lx, y: ly, col });
  });
  // Labels last, nudged apart vertically so close dots stay readable.
  labels.sort((a, b) => a.y - b.y);
  const placed = [];
  labels.forEach(l => {
    let ly = l.y + 4;
    const right = l.x < mL + plotW - 110;
    for (const p of placed) {
      if (Math.abs(p.x - l.x) < 90 && Math.abs(p.y - ly) < 11) ly = p.y + 11;
    }
    placed.push({ x: l.x, y: ly });
    parts.push('<text class="rrg-series" data-sector="' + escapeHtml(l.sector) + '" x="' + (right ? l.x + 8 : l.x - 8) + '" y="' + ly +
      '" fill="' + text + '" font-size="10.5" font-weight="600" text-anchor="' + (right ? 'start' : 'end') + '" pointer-events="none">' +
      escapeHtml(sectorDisplayName(l.sector)) + '</text>');
  });
  const info = window.rrgInfo || {};
  parts.push('<text x="' + (mL + plotW) + '" y="' + (h - 8) + '" fill="' + muted + '" font-size="10" text-anchor="end">' +
    (info.timeframe === 'daily' ? 'Daily' : 'Weekly') + ' • tail ' + (info.tail || '') + ' • ' + (dates[0] || '') + ' → ' + (dates[dates.length - 1] || '') + '</text>');
  svg.innerHTML = parts.join('');
  if (window.rrgHover) rrgSetHover(window.rrgHover);
}

// Redraw on resize while the RRG tab is visible.
window.addEventListener('resize', () => {
  if (typeof marketTab !== 'undefined' && marketTab === 'rrg' && window.rrgData) {
    clearTimeout(window._rrgResizeT);
    window._rrgResizeT = setTimeout(() => renderRRG(rrgSelectedTrails(), window.rrgDates || []), 120);
  }
});

function sortSectorMovement(key) {
  // Simple re-sort; could be enhanced with toggle dir
  const data = window.sectorMovementData || [];
  data.sort((a, b) => {
    let av = a[key], bv = b[key];
    if (av == null) av = -Infinity;
    if (bv == null) bv = -Infinity;
    if (av < bv) return 1;
    if (av > bv) return -1;
    return 0;
  });
  renderSectorMovementTable(data);
}

function sortSector(col) {
  if (window.sectorSortCol === col) {
    window.sectorSortDir = window.sectorSortDir === 'desc' ? 'asc' : 'desc';
  } else {
    window.sectorSortCol = col;
    window.sectorSortDir = 'desc';
  }
  renderSectorTable(window.sectorData || []);
}

/* ============ Rotation Map ============ */
async function loadRotation() {
  const container = document.getElementById('rotation-table');

  let targetSector = null;

  if (marketSearchTicker) {
    // Look up which sector the searched stock belongs to.
    try {
      const res = await fetch('/stock-sector?market=' + encodeURIComponent(marketTabMarket) + '&ticker=' + encodeURIComponent(marketSearchTicker));
      const r = await res.json();
      if (r.ok && r.sector) {
        targetSector = r.sector;
      }
    } catch (e) {
      console.error('Sector lookup failed:', e);
    }
    if (!targetSector) {
      container.innerHTML = '<div class="empty-state">No sector found for ' + marketSearchTicker + '.</div>';
      return;
    }
  }

  const res = await fetch('/sector-rotation?market=' + encodeURIComponent(marketTabMarket) + '&period=' + encodeURIComponent(rotationPeriod));
  const result = await res.json();
  if (!result.ok || !result.rotation || result.rotation.length === 0) {
    container.innerHTML = '<div class="empty-state">Rotation map unavailable: ' + (result.error || 'no data') + '<br><small>Run sector rotation computation to populate.</small></div>';
    return;
  }

  let sectors = result.rotation;

  if (targetSector) {
    sectors = sectors.filter(s => s.sector === targetSector);
    if (sectors.length === 0) {
      container.innerHTML = '<div class="empty-state">' + marketSearchTicker + ' is not in any rotation sector for ' + rotationPeriod + '.</div>';
      return;
    }
  }

  let html = '<table class="sp-table"><thead><tr style="background:var(--panel-bg);"><th class="text-left">Sector</th><th class="text-right">Sector Return %</th><th class="text-left">Top Stocks</th></tr></thead><tbody>';
  for (const r of sectors) {
    const col = r.sector_return >= 0 ? '#1baf7a' : '#e34948';
    const stocks = (r.top_stocks || []).map(s => {
      const isMatch = marketSearchTicker && String(s.ticker).toUpperCase() === marketSearchTicker;
      return '<span style="' + (isMatch ? 'color:#ff9800;font-weight:700;' : 'color:var(--muted-dark);') + 'font-size:0.72rem;">' + getSymbolDisplay(s.ticker) + '(' + s.return_pct + '%)</span>';
    }).join(', ');
    html += '<tr>';
    html += '<td class="text-left" style="color:var(--text);font-weight:600;">' + r.sector + '</td>';
    html += '<td class="text-right" style="color:' + col + ';">' + (r.sector_return >= 0 ? '+' : '') + r.sector_return_pct + '%</td>';
    html += '<td class="text-left">' + stocks + '</td>';
    html += '</tr>';
  }
  html += '</tbody></table>';
  html += '<div style="margin-top:8px;font-size:0.72rem;color:var(--muted-dark);">' + sectors.length + ' sector' + (sectors.length !== 1 ? 's' : '') + ' • ' + rotationPeriod + ' • ' + result.date + '</div>';
  container.innerHTML = html;
}

async function loadNews() {
  const wrap = document.getElementById('news-wrap');

  // When a single stock is searched, filter news to that ticker via the
  // existing custom-query path (/news?q=...).
  if (marketSearchTicker) {
    await loadNewsByQuery(marketSearchTicker);
    return;
  }

  const isUs = marketTabMarket && marketTabMarket.toLowerCase() === 'us stocks';
  let url, label;
  if (isUs) {
    const indSel = document.getElementById('news-industry');
    if (indSel && !indSel.value) {
      indSel.selectedIndex = 1;
    }
    const industry = indSel ? indSel.value : '';
    if (!industry) {
      wrap.innerHTML = '<div class="empty-state">No US industry available.</div>';
      return;
    }
    url = '/news?industry=' + encodeURIComponent(industry) + '&limit=25';
    label = industry;
  } else {
    const sel = document.getElementById('news-sector');
    const sector = sel ? sel.value : 'Nifty 50';
    url = '/news?sector=' + encodeURIComponent(sector) + '&limit=25';
    label = sector;
  }
  try {
    const res = await fetch(url);
    const result = await res.json();
    if (!result.ok) {
      wrap.innerHTML = '<div class="empty-state">News unavailable: ' + (result.error || 'unknown') + '</div>';
      return;
    }
    renderNews(result.headlines, result.sector || label);
  } catch (e) {
    wrap.innerHTML = '<div class="empty-state">Error loading news: ' + e.message + '</div>';
  }
}

async function loadSentiment() {
  const wrap = document.getElementById('sentiment-wrap');
  const stats = document.getElementById('sentiment-stats');
  const detail = document.getElementById('sentiment-detail');

  try {
    const res = await fetch('/sentiment');
    const result = await res.json();
    if (!result.ok) {
      stats.style.display = 'none';
      detail.innerHTML = '<div class="empty-state">No sentiment data yet. <strong>Click "Refresh from NSE" to fetch the latest FII/DII figures.</strong></div>';
      document.getElementById('sentiment-history-empty').style.display = 'block';
      document.getElementById('sentiment-history-body').innerHTML = '';
      return;
    }

    // Show stat cards
    stats.style.display = 'grid';

    const fiiNet = result.fii_net;
    const diiNet = result.dii_net;
    const combinedNet = result.combined_net;
    const score = result.sentiment_score;
    const label = result.sentiment_label;

    const fiiColor = fiiNet >= 0 ? '#1baf7a' : '#e34948';
    const diiColor = diiNet >= 0 ? '#1baf7a' : '#e34948';
    const combinedColor = combinedNet >= 0 ? '#1baf7a' : '#e34948';

    document.getElementById('sentiment-fii-net').textContent = (fiiNet >= 0 ? '+' : '') + fiiNet.toFixed(2);
    document.getElementById('sentiment-fii-net').style.color = fiiColor;
    document.getElementById('sentiment-fii-detail').textContent = 'Buy: ' + result.fii_buy.toFixed(2) + '  Sell: ' + result.fii_sell.toFixed(2);

    document.getElementById('sentiment-dii-net').textContent = (diiNet >= 0 ? '+' : '') + diiNet.toFixed(2);
    document.getElementById('sentiment-dii-net').style.color = diiColor;
    document.getElementById('sentiment-dii-detail').textContent = 'Buy: ' + result.dii_buy.toFixed(2) + '  Sell: ' + result.dii_sell.toFixed(2);

    document.getElementById('sentiment-combined-net').textContent = (combinedNet >= 0 ? '+' : '') + combinedNet.toFixed(2);
    document.getElementById('sentiment-combined-net').style.color = combinedColor;
    document.getElementById('sentiment-combined-detail').textContent = 'Data date: ' + result.date;

    document.getElementById('sentiment-score').textContent = score.toFixed(1);
    document.getElementById('sentiment-label').textContent = label;
    const labelColor = label === 'Extreme Bullish' || label === 'Bullish' ? '#1baf7a' : (label === 'Extreme Bearish' || label === 'Bearish' ? '#e34948' : '#f39c12');
    document.getElementById('sentiment-label').style.color = labelColor;

    document.getElementById('sentiment-detail').innerHTML = '<div style="font-size:0.7rem;color:var(--muted-dark);margin-top:12px;">FII/DII provisional data from NSE. Sentiment score 0-100 based on combined net flow. Higher = more bullish.</div>';

    // Load rolling history table.
    await loadSentimentHistory();
  } catch (e) {
    wrap.innerHTML = '<div class="empty-state">Error loading sentiment: ' + e.message + '</div>';
    stats.style.display = 'none';
  }
}

// Markets → Fundamentals: download fundamentals for one market's universe,
// skipping stocks already on disk (only the missing ones are fetched).
async function downloadMarketFundamentals(market, btn) {
  const isUS = String(marketCountry(market) || '').toLowerCase() === 'us';
  const url = isUS ? '/download-us-fundamentals' : '/download-indian-fundamentals';
  const label = market + ' fundamentals';
  if (btn) { btn.disabled = true; btn.textContent = 'Downloading…'; }
  try {
    const res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ market: market, max_age_days: null }),
    });
    const result = await res.json();
    if (!(result.ok && result.job_id)) {
      setFooterStatus(label + ' failed: ' + (result.error || ('HTTP ' + res.status)), '#e34948');
      if (btn) { btn.disabled = false; btn.textContent = 'Download missing'; }
      return;
    }
    pollFundamentalsJob(result.job_id, label, '#2a78d6', (job) => {
      const r = (job && job.result) || {};
      const ok = job && job.status === 'done';
      setFooterStatus(ok ? `${label}: ${r.scraped || 0} downloaded, ${r.skipped || 0} already there, ${r.failed || 0} failed`
                         : `${label} FAILED: ${(job && job.error) || 'unknown error'}`, ok ? '#1baf7a' : '#e34948');
      if (marketTabMarket === market) loadFundamentals();
    });
  } catch (e) {
    setFooterStatus(label + ' error: ' + e.message, '#e34948');
    if (btn) { btn.disabled = false; btn.textContent = 'Download missing'; }
  }
}

async function loadFundamentals() {
  const listEl = document.getElementById('fundamentals-list');
  const detailEl = document.getElementById('fundamentals-detail');
  const subtitleEl = document.getElementById('fundamentals-subtitle');

  try {
    // Fetch all symbols with fundamentals data.
    const res = await fetch('/fundamentals/symbols?market=' + encodeURIComponent(marketTabMarket));
    const result = await res.json();
    if (!result.ok) {
      listEl.innerHTML = '<div class="empty-state" style="padding:24px 16px;">Unable to load symbols: ' + (result.error || 'unknown') + '</div>';
      return;
    }

    let symbols = result.symbols || [];

    // Filter by current market.
    symbols = symbols.filter(s => s.market === marketTabMarket);

    // Apply global filter if set.
    if (marketSearchTicker) {
      symbols = symbols.filter(s => String(s.symbol).toUpperCase().startsWith(marketSearchTicker.toUpperCase()));
    }

    // Update subtitle with count, plus a download button when stocks of this
    // tab's universe have no fundamentals yet (e.g. a newly added market).
    if (subtitleEl) {
      const uc = result.universe_count;
      const have = (result.symbols || []).length;
      let txt = symbols.length + ' symbol' + (symbols.length !== 1 ? 's' : '');
      if (uc && !marketSearchTicker) txt = have + ' of ' + uc + ' symbols';
      subtitleEl.textContent = txt;
      if (uc && have < uc) {
        const b = document.createElement('button');
        b.className = 'filter-btn';
        b.style.cssText = 'margin-left:8px;padding:2px 8px;font-size:0.68rem;';
        b.textContent = 'Download missing (' + (uc - have) + ')';
        b.title = 'Download fundamentals for the ' + (uc - have) + ' stocks of ' + marketTabMarket + ' that have none yet. Progress shows in the status bar.';
        b.onclick = () => downloadMarketFundamentals(marketTabMarket, b);
        subtitleEl.appendChild(b);
      }
    }

    if (symbols.length === 0) {
      listEl.innerHTML = '<div class="empty-state" style="padding:24px 16px;">No fundamentals data for ' + marketTabMarket + (marketSearchTicker ? ' matching "' + marketSearchTicker + '"' : '') + '.</div>';
      detailEl.innerHTML = '<div class="empty-state" style="padding:40px 20px;text-align:center;">No symbol selected.</div>';
      return;
    }

    // Scores from analysis_summary.csv (built with the fundamentals download
    // or Rebuild analysis). Missing summary: list still works, no scores.
    window.fundamentalsScores = new Map();
    try {
      const sres = await fetch('/fundamentals/summary?market=' + encodeURIComponent(marketTabMarket));
      const sj = await sres.json();
      if (sj.ok) (sj.rows || []).forEach(r => window.fundamentalsScores.set(r.symbol, r));
      window.fundamentalsSummaryBuilt = sj.built_at || null;
    } catch (e) { /* no scores */ }

    window.fundamentalsSymbols = symbols;
    renderFundamentalsList();
    const keep = window.fundamentalsSelected && symbols.find(s => s.symbol === window.fundamentalsSelected);
    const first = keep ? window.fundamentalsSelected : (fundamentalsSortedSymbols()[0] || symbols[0]).symbol;
    window.fundamentalsSelected = null;
    selectFundamentalSymbol(first);

  } catch (e) {
    listEl.innerHTML = '<div class="empty-state" style="padding:24px 16px;">Error loading symbols: ' + e.message + '</div>';
    detailEl.innerHTML = '<div class="empty-state" style="padding:40px 20px;text-align:center;">Error loading data.</div>';
  }
}

// ---- Fundamentals: scored symbol list ----
const FA_COLORS = { Strong: '#1baf7a', OK: '#f39c12', Weak: '#e34948', 'No data': 'var(--muted)' };
const FA_GRADE_COLORS = { A: '#1baf7a', B: '#7cb342', C: '#f39c12', D: '#e34948' };
const FA_SORTS = [
  ['score', 'Score'], ['symbol', 'Symbol'], ['growth', 'Growth'], ['profitability', 'Profitability'],
  ['quality', 'Earnings quality'], ['balance', 'Balance sheet'], ['working', 'Working capital'],
  ['valuation', 'Valuation'], ['redflags', 'Fewest red flags'],
];
let fundamentalsSort = localStorage.getItem('fundamentalsSort') || 'score';

function faScoreColor(v) {
  if (v == null || v === '' || isNaN(v)) return 'var(--muted)';
  v = Number(v);
  return v >= 65 ? '#1baf7a' : (v >= 40 ? '#f39c12' : '#e34948');
}

function fundamentalsSortedSymbols() {
  const syms = (window.fundamentalsSymbols || []).slice();
  const sc = window.fundamentalsScores || new Map();
  if (fundamentalsSort === 'symbol' || sc.size === 0) return syms.sort((a, b) => a.symbol.localeCompare(b.symbol));
  const val = s => { const r = sc.get(s.symbol); const v = r ? parseFloat(r[fundamentalsSort]) : NaN; return isNaN(v) ? -1 : v; };
  return syms.sort((a, b) => (val(b) - val(a)) || a.symbol.localeCompare(b.symbol));
}

function setFundamentalsSort(v) {
  fundamentalsSort = v;
  localStorage.setItem('fundamentalsSort', v);
  renderFundamentalsList();
  const sel = window.fundamentalsSelected;
  if (sel) highlightFundamentalRow(sel);
}

function renderFundamentalsList() {
  const listEl = document.getElementById('fundamentals-list');
  if (!listEl) return;
  const sc = window.fundamentalsScores || new Map();
  const head = document.getElementById('fundamentals-list-head');
  if (head) {
    let h = '<span>Symbols</span>';
    if (sc.size) {
      h += '<select onchange="setFundamentalsSort(this.value)" title="Sort the list" style="margin-left:auto;font-size:0.7rem;padding:2px 4px;background:var(--surface);color:var(--text);border:1px solid var(--border);border-radius:4px;text-transform:none;font-weight:400;">';
      FA_SORTS.forEach(([k, l]) => { h += '<option value="' + k + '"' + (k === fundamentalsSort ? ' selected' : '') + '>Sort: ' + l + '</option>'; });
      h += '</select>';
    } else {
      h += '<span style="margin-left:auto;font-size:0.65rem;text-transform:none;font-weight:400;color:var(--muted);">No scores yet: Rebuild analysis</span>';
    }
    head.innerHTML = h;
  }
  let html = '';
  fundamentalsSortedSymbols().forEach(s => {
    const info = industryMap ? industryMap.get(s.symbol) : null;
    const r = sc.get(s.symbol);
    const name = (info && info.name) ? info.name : (r ? r.name : '');
    html += '<div class="fundamentals-row" data-symbol="' + s.symbol + '" onclick="selectFundamentalSymbol(\'' + s.symbol.replace(/'/g, "\\'") + '\')" style="padding:7px 12px;border-bottom:1px solid var(--row-border);cursor:pointer;display:flex;align-items:center;gap:8px;background:var(--surface);">';
    html += '<div style="font-weight:600;color:var(--text);min-width:86px;">' + s.symbol + '</div>';
    html += '<div style="font-size:0.72rem;color:var(--muted);flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">' + escapeHtml(name || '') + '</div>';
    if (r) {
      const key = (fundamentalsSort === 'symbol' || fundamentalsSort === 'score') ? null : fundamentalsSort;
      if (key) html += '<div title="' + key + ' score" style="font-size:0.7rem;font-variant-numeric:tabular-nums;color:' + faScoreColor(r[key]) + ';min-width:22px;text-align:right;">' + (r[key] === '' ? '–' : r[key]) + '</div>';
      if (r.valuation_label) html += '<div title="Valuation" style="font-size:0.62rem;color:var(--muted-dark);white-space:nowrap;">' + escapeHtml(r.valuation_label === 'Priced for perfection' ? 'Rich' : r.valuation_label) + '</div>';
      html += '<div title="Overall fundamentals score" style="font-size:0.72rem;font-weight:700;font-variant-numeric:tabular-nums;min-width:44px;text-align:right;color:' + faScoreColor(r.score) + ';">' + (r.score === '' ? '–' : r.score) + ' <span style="font-size:0.62rem;padding:0 4px;border-radius:3px;color:#fff;background:' + (FA_GRADE_COLORS[r.grade] || 'var(--muted)') + ';">' + escapeHtml(r.grade || '-') + '</span></div>';
    }
    html += '</div>';
  });
  listEl.innerHTML = html;
}

function highlightFundamentalRow(symbol) {
  const listEl = document.getElementById('fundamentals-list');
  if (!listEl) return;
  listEl.querySelectorAll('.fundamentals-row').forEach(r => { r.style.background = ''; r.style.borderLeft = ''; });
  const row = listEl.querySelector('.fundamentals-row[data-symbol="' + symbol + '"]');
  if (row) { row.style.background = 'var(--selected-bg)'; row.style.borderLeft = '4px solid var(--accent)'; }
}

// ---- Fundamentals: analysis view ----
function faSpark(sp) {
  const vals = sp.values || [];
  if (vals.length < 2) return '';
  const w = 150, h = 34, pad = 2;
  const mn = Math.min(...vals), mx = Math.max(...vals);
  const rng = (mx - mn) || 1;
  const pts = vals.map((v, i) => {
    const x = pad + i * (w - 2 * pad) / (vals.length - 1);
    const y = h - pad - (v - mn) / rng * (h - 2 * pad);
    return x.toFixed(1) + ',' + y.toFixed(1);
  }).join(' ');
  const up = vals[vals.length - 1] >= vals[0];
  const col = up ? '#1baf7a' : '#e34948';
  const zero = (mn < 0 && mx > 0) ? '<line x1="0" x2="' + w + '" y1="' + (h - pad - (0 - mn) / rng * (h - 2 * pad)).toFixed(1) + '" y2="' + (h - pad - (0 - mn) / rng * (h - 2 * pad)).toFixed(1) + '" stroke="var(--border)" stroke-dasharray="2,2"/>' : '';
  const last = vals[vals.length - 1];
  const fmtv = Math.abs(last) >= 1000 ? last.toLocaleString(undefined, { maximumFractionDigits: 0 }) : last.toLocaleString(undefined, { maximumFractionDigits: 1 });
  const title = (sp.periods || []).map((p, i) => p + ': ' + vals[i]).join('\n');
  const um = (sp.unit || '').match(/^([₹$€£])\s*(.*)$/);   // "₹ cr" -> ₹8,286 cr
  const valTxt = um ? um[1] + fmtv + (um[2] ? ' ' + um[2] : '') : fmtv + (sp.unit && sp.unit.length <= 4 ? ' ' + sp.unit : '');
  return '<div style="display:flex;flex-direction:column;gap:1px;min-width:150px;" title="' + escapeHtml(title) + '">' +
    '<div style="font-size:0.62rem;color:var(--muted-dark);">' + escapeHtml(sp.name) + ' <span style="color:var(--text);font-weight:600;">' + escapeHtml(valTxt) + '</span> <span style="color:var(--muted);">' + escapeHtml((sp.periods || [])[0] || '') + '–' + escapeHtml((sp.periods || [])[vals.length - 1] || '') + '</span></div>' +
    '<svg width="' + w + '" height="' + h + '" style="display:block;">' + zero + '<polyline fill="none" stroke="' + col + '" stroke-width="1.6" points="' + pts + '"/></svg></div>';
}

function faPill(verdict, label) {
  const c = FA_COLORS[verdict] || 'var(--muted)';
  return '<span style="font-size:0.64rem;font-weight:700;padding:2px 7px;border-radius:10px;border:1px solid ' + c + ';color:' + c + ';white-space:nowrap;">' + escapeHtml(label || verdict) + '</span>';
}

function faCard(sec) {
  let h = '<div style="border:1px solid var(--border);border-radius:8px;background:var(--panel-bg);padding:10px 12px;display:flex;flex-direction:column;gap:6px;min-width:0;">';
  h += '<div style="display:flex;align-items:center;gap:8px;">' +
    '<div style="font-size:0.72rem;font-weight:700;color:var(--text);text-transform:uppercase;letter-spacing:0.3px;flex:1;">' + escapeHtml(sec.title) + '</div>' +
    (sec.score != null ? '<div style="font-size:0.72rem;font-weight:700;color:' + faScoreColor(sec.score) + ';font-variant-numeric:tabular-nums;">' + sec.score + '</div>' : '') +
    faPill(sec.verdict, sec.key === 'valuation' && sec.label ? sec.label : null) + '</div>';
  h += '<div style="font-size:0.76rem;color:var(--text);line-height:1.35;">' + escapeHtml(sec.why || '') + '</div>';
  if (sec.spark && sec.spark.length) {
    h += '<div style="display:flex;flex-wrap:wrap;gap:10px 16px;">' + sec.spark.map(faSpark).join('') + '</div>';
  }
  if (sec.rows && sec.rows.length) {
    h += '<table style="width:100%;border-collapse:collapse;font-size:0.72rem;">';
    sec.rows.forEach(r => {
      const mark = r[0] === '⚠' || r[0] === '✓' || r[0] === 'ℹ';
      const col = r[0] === '⚠' ? '#e34948' : (r[0] === '✓' ? '#1baf7a' : 'var(--muted-dark)');
      if (mark) {
        h += '<tr><td style="padding:3px 4px;width:16px;color:' + col + ';vertical-align:top;">' + r[0] + '</td><td colspan="2" style="padding:3px 4px;color:' + (r[0] === 'ℹ' ? 'var(--muted)' : 'var(--text)') + ';">' + escapeHtml(r[1]) + '</td></tr>';
      } else {
        h += '<tr><td colspan="2" style="padding:3px 4px;color:var(--muted-dark);border-bottom:1px solid var(--border-light);">' + escapeHtml(r[0]) + '</td><td style="padding:3px 4px;text-align:right;color:var(--text);font-variant-numeric:tabular-nums;white-space:nowrap;border-bottom:1px solid var(--border-light);">' + escapeHtml(r[1]) + '</td></tr>';
      }
    });
    h += '</table>';
  }
  if (sec.key === 'valuation' && sec.dcf && sec.dcf.base) h += faDcfBlock(sec.dcf);
  if (sec.note) h += '<div style="font-size:0.64rem;color:var(--muted);">' + escapeHtml(sec.note) + '</div>';
  h += '</div>';
  return h;
}

// Two-stage DCF: base cash flow grows at g for N years, then at terminal rate.
function faDcfValue(d, g) {
  const r = d.discount / 100, gt = d.terminal / 100, gg = g / 100, n = Math.max(1, Math.round(d.years));
  if (!(r > gt) || !d.base || !d.shares) return null;
  let pv = 0, cf = d.base;
  for (let t = 1; t <= n; t++) { cf *= (1 + gg); pv += cf / Math.pow(1 + r, t); }
  const tv = cf * (1 + gt) / (r - gt);
  pv += tv / Math.pow(1 + r, n);
  return (pv + (d.net_cash || 0)) / d.shares;
}

function faDcfBlock(d) {
  window.faDcf = Object.assign({}, d);
  const inp = (k, label, step) => '<label style="display:flex;flex-direction:column;gap:2px;font-size:0.62rem;color:var(--muted-dark);">' + label +
    '<input type="number" step="' + step + '" value="' + d[k] + '" oninput="faDcfUpdate(\'' + k + '\', this.value)" style="width:72px;font-size:0.74rem;padding:3px 5px;background:var(--surface);color:var(--text);border:1px solid var(--border);border-radius:4px;"></label>';
  const baseVal = Math.round(d.base * 100) / 100;
  return '<div style="border-top:1px solid var(--border);padding-top:8px;margin-top:2px;">' +
    '<div style="font-size:0.66rem;font-weight:700;color:var(--muted-dark);text-transform:uppercase;letter-spacing:0.3px;margin-bottom:4px;">DCF calculator</div>' +
    '<div style="display:flex;flex-wrap:wrap;gap:8px;align-items:flex-end;">' +
    '<label style="display:flex;flex-direction:column;gap:2px;font-size:0.62rem;color:var(--muted-dark);">Base (' + escapeHtml(d.unit) + ')<input type="number" value="' + baseVal + '" oninput="faDcfUpdate(\'base\', this.value)" style="width:96px;font-size:0.74rem;padding:3px 5px;background:var(--surface);color:var(--text);border:1px solid var(--border);border-radius:4px;"></label>' +
    inp('growth', 'Growth %', '0.5') + inp('years', 'Years', '1') + inp('discount', 'Discount %', '0.5') + inp('terminal', 'Terminal %', '0.5') +
    '</div>' +
    '<div style="font-size:0.62rem;color:var(--muted);margin-top:3px;">Base is the ' + escapeHtml(d.base_label || 'cash flow') + '. Net cash ' + escapeHtml(d.cur) + ' ' + Math.round(d.net_cash || 0).toLocaleString() + ' ' + escapeHtml(d.unit.replace(/^\S+\s*/, '')) + ' added.</div>' +
    '<div id="fa-dcf-out" style="font-size:0.78rem;margin-top:6px;"></div></div>';
}

function faDcfUpdate(k, v) {
  if (!window.faDcf) return;
  if (k !== undefined) { const n = parseFloat(v); if (!isNaN(n)) window.faDcf[k] = n; }
  const d = window.faDcf;
  const out = document.getElementById('fa-dcf-out');
  if (!out) return;
  const val = faDcfValue(d, d.growth);
  if (val == null || !isFinite(val)) { out.innerHTML = '<span style="color:var(--muted);">Discount rate must be above the terminal rate.</span>'; return; }
  const up = (val / d.price - 1) * 100;
  // Growth the current price implies (bisection on g).
  let lo = -20, hi = 60, implied = null;
  const f = g => faDcfValue(d, g) - d.price;
  if (f(lo) < 0 && f(hi) > 0) { for (let i = 0; i < 60; i++) { const m = (lo + hi) / 2; if (f(m) > 0) hi = m; else lo = m; } implied = (lo + hi) / 2; }
  const col = up >= 15 ? '#1baf7a' : (up <= -15 ? '#e34948' : '#f39c12');
  out.innerHTML = 'Value ≈ <b>' + d.cur + ' ' + val.toLocaleString(undefined, { maximumFractionDigits: 0 }) + '</b> a share vs price ' + d.cur + ' ' + d.price.toLocaleString(undefined, { maximumFractionDigits: 2 }) +
    ' <span style="color:' + col + ';font-weight:700;">(' + (up >= 0 ? '+' : '') + up.toFixed(0) + '%)</span>' +
    (implied != null ? '<div style="font-size:0.68rem;color:var(--muted-dark);margin-top:2px;">Today\'s price implies ' + implied.toFixed(1) + '% a year for ' + Math.round(d.years) + ' years.</div>' : '');
}

async function loadFundamentalsAnalysis(symbol) {
  const el = document.getElementById('fundamentals-analysis');
  if (!el) return;
  el.innerHTML = '<div style="padding:10px 0;color:var(--muted);font-size:0.74rem;">Building analysis…</div>';
  try {
    const res = await fetch('/fundamentals/analysis/' + encodeURIComponent(symbol) + '?market=' + encodeURIComponent(marketTabMarket));
    const j = await res.json();
    if (window.fundamentalsSelected !== symbol) return;
    if (!j.ok) { el.innerHTML = '<div class="empty-state" style="padding:12px;">Analysis unavailable: ' + escapeHtml(j.error || 'unknown') + '</div>'; return; }
    const a = j.analysis;
    const secs = a.sections || {};
    const order = ['growth', 'profitability', 'quality', 'balance', 'working', 'valuation', 'redflags'];
    let h = '<div style="display:flex;flex-wrap:wrap;align-items:center;gap:14px;padding:10px 12px;border:1px solid var(--border);border-radius:8px;background:var(--panel-bg);margin-bottom:8px;">';
    h += '<div style="display:flex;align-items:baseline;gap:6px;"><span style="font-size:1.6rem;font-weight:800;color:' + faScoreColor(a.score) + ';font-variant-numeric:tabular-nums;">' + (a.score == null ? '–' : a.score) + '</span>' +
      '<span style="font-size:0.85rem;font-weight:700;padding:1px 7px;border-radius:4px;color:#fff;background:' + (FA_GRADE_COLORS[a.grade] || 'var(--muted)') + ';">' + escapeHtml(a.grade || '-') + '</span></div>';
    h += '<div style="font-size:0.7rem;color:var(--muted-dark);line-height:1.4;">Fundamentals score' + (a.rank ? '<br>#' + a.rank + ' of ' + a.rank_of : '') +
      (a.history_years != null && a.history_years < 5 ? '<br><span style="color:#f39c12;" title="Fewer than 5 years of results, so the score is pulled toward 50.">Short history: ' + a.history_years + 'y</span>' : '') + '</div>';
    h += '<div style="display:flex;flex-wrap:wrap;gap:6px;flex:1;">';
    order.forEach(k => {
      const s = secs[k]; if (!s) return;
      const short = { growth: 'Growth', profitability: 'Profitability', quality: a.is_bank ? 'Asset quality' : 'Earnings quality', balance: 'Balance sheet', working: 'Working capital', valuation: 'Valuation', redflags: 'Red flags' }[k];
      h += '<div onclick="document.getElementById(\'fa-sec-' + k + '\').scrollIntoView({behavior:\'smooth\',block:\'nearest\'})" title="' + escapeHtml(s.why || '') + '" style="cursor:pointer;display:flex;flex-direction:column;align-items:center;gap:1px;padding:4px 8px;border-radius:6px;border:1px solid var(--border);background:var(--surface);min-width:76px;">' +
        '<span style="font-size:0.6rem;color:var(--muted-dark);text-transform:uppercase;letter-spacing:0.2px;">' + short + '</span>' +
        '<span style="font-size:0.8rem;font-weight:700;color:' + (FA_COLORS[s.verdict] || 'var(--muted)') + ';">' + escapeHtml(k === 'valuation' && s.label ? (s.label === 'Priced for perfection' ? 'Rich' : s.label) : (s.score == null ? s.verdict : s.score)) + '</span></div>';
    });
    h += '</div>';
    const built = a.built_at ? a.built_at.replace('T', ' ').slice(0, 16) : '';
    h += '<div style="font-size:0.62rem;color:var(--muted);text-align:right;line-height:1.5;">' + (a.latest_fy ? 'Latest FY ' + escapeHtml(a.latest_fy) + '<br>' : '') + (built ? 'Built ' + escapeHtml(built) + '<br>' : '') +
      '<a href="#" onclick="rebuildFundamentalsAnalysis();return false;" style="color:var(--accent);">Rebuild analysis</a></div>';
    h += '</div>';
    if (a.peers && a.peers.n) {
      h += '<div style="font-size:0.66rem;color:var(--muted);margin:-2px 0 6px 2px;">Peers: ' + a.peers.n + ' stocks in ' + escapeHtml(a.peers.industry) + ' with saved fundamentals.</div>';
    }
    h += '<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(380px,1fr));gap:8px;">';
    order.forEach(k => { if (secs[k]) h += '<div id="fa-sec-' + k + '" style="display:flex;">' + faCard(secs[k]).replace('min-width:0;', 'min-width:0;flex:1;') + '</div>'; });
    h += '</div>';
    el.innerHTML = h;
    if (window.faDcf) faDcfUpdate();
  } catch (e) {
    el.innerHTML = '<div class="empty-state" style="padding:12px;">Analysis error: ' + escapeHtml(e.message) + '</div>';
  }
}

async function rebuildFundamentalsAnalysis() {
  setFooterStatus('Starting fundamentals analysis rebuild…', '#2a78d6');
  try {
    const res = await fetch('/build-fundamentals-analysis', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ market: marketTabMarket }),
    });
    const j = await res.json();
    if (!j.ok) { setFooterStatus('Analysis rebuild failed: ' + (j.error || 'unknown'), '#e34948'); return; }
    pollFundamentalsJob(j.job_id, 'Fundamentals analysis', '#2a78d6', (job) => {
      if (job.status === 'done' && typeof loadFundamentals === 'function') loadFundamentals();
    });
  } catch (e) {
    setFooterStatus('Analysis rebuild error: ' + e.message, '#e34948');
  }
}

function selectFundamentalSymbol(symbol) {
  const listEl = document.getElementById('fundamentals-list');
  const detailEl = document.getElementById('fundamentals-detail');

  // Update row selection highlight.
  highlightFundamentalRow(symbol);
  window.fundamentalsSelected = symbol;

  // Load normalized fundamentals for this symbol.
  loadFundamentalsDetail(symbol);
}

// Parse CSV that may contain quoted fields with embedded commas (e.g. "1,705").
function parseFundamentalsCSV(text) {
  const lines = text.split(/\r?\n/).filter(l => l.trim().length);
  if (lines.length < 2) return [];
  function splitLine(line) {
    const fields = [];
    let i = 0, cur = '', inQ = false;
    while (i < line.length) {
      const ch = line[i];
      if (inQ) {
        if (ch === '"') {
          if (line[i + 1] === '"') { cur += '"'; i += 2; continue; }
          inQ = false; i++; continue;
        }
        cur += ch; i++; continue;
      }
      if (ch === '"') { inQ = true; i++; continue; }
      if (ch === ',') { fields.push(cur); cur = ''; i++; continue; }
      cur += ch; i++;
    }
    fields.push(cur);
    return fields;
  }
  const headers = splitLine(lines[0]).map(h => h.trim());
  const rows = [];
  for (let i = 1; i < lines.length; i++) {
    const vals = splitLine(lines[i]);
    const row = {};
    headers.forEach((h, j) => { row[h] = j < vals.length ? vals[j] : ''; });
    rows.push(row);
  }
  return rows;
}

function renderCsvTable(rows) {
  if (rows.length === 0) return '';
  const cols = Object.keys(rows[0]);
  // Pre-parse every cell.
  const parsed = rows.map(r => {
    const out = {};
    cols.forEach(c => {
      const raw = r[c] || '';
      const s = String(raw).trim();
      if (s === '' || s === '-') { out[c] = { v: '—', kind: 'empty' }; return; }
      if (s.endsWith('%')) {
        const n = parseFloat(s.replace(/[%+]/g, ''));
        out[c] = { v: isNaN(n) ? s : (n + '%'), kind: 'pct', num: isNaN(n) ? null : n };
        return;
      }
      const cleaned = s.replace(/,/g, '');
      const n = parseFloat(cleaned);
      if (!isNaN(n) && cleaned !== '' && /^-?\d+(\.\d+)?$/.test(cleaned)) {
        out[c] = { v: n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 }), kind: 'num', num: n };
        return;
      }
      out[c] = { v: escapeHtml(s), kind: 'text' };
    });
    return out;
  });

  // Determine alignment per column: header + all cells consistent.
  // First column (metric names) always left; others right if every cell is numeric/pct/empty.
  const colAlign = cols.map((c, ci) => {
    if (ci === 0) return 'left';
    let allNum = true;
    for (const prow of parsed) {
      if (prow[c].kind === 'text') { allNum = false; break; }
    }
    return allNum ? 'right' : 'left';
  });

  let out = '<table style="width:100%;border-collapse:collapse;font-size:0.78rem;background:var(--surface);color:var(--text);"><thead><tr style="background:var(--panel-bg);color:var(--muted-dark);">';
  cols.forEach((c, ci) => {
    out += '<th style="text-align:' + colAlign[ci] + ';padding:6px 8px;font-size:0.7rem;text-transform:uppercase;font-weight:600;border-bottom:1px solid var(--border-light);white-space:nowrap;">' + escapeHtml(c) + '</th>';
  });
  out += '</tr></thead><tbody>';
  parsed.forEach((prow, ri) => {
    const zebra = ri % 2 === 1 ? 'background:rgba(0,0,0,0.03);' : '';
    out += '<tr style="' + zebra + '">';
    cols.forEach((c, ci) => {
      const cell = prow[c];
      out += '<td style="text-align:' + colAlign[ci] + ';padding:6px 8px;border-bottom:1px solid var(--border-light);white-space:nowrap;">' + cell.v + '</td>';
    });
    out += '</tr>';
  });
  out += '</tbody></table>';
  return out;
}

async function loadFundamentalsDetail(symbol) {
  const detailEl = document.getElementById('fundamentals-detail');
  detailEl.innerHTML = '<div style="padding:20px;color:var(--muted);">Loading ' + symbol + '…</div>';

  try {
    const res = await fetch('/fundamentals/normalized/' + encodeURIComponent(symbol) + '?market=' + encodeURIComponent(marketTabMarket));
    const result = await res.json();
    if (!result.ok || !result.data) {
      detailEl.innerHTML = '<div class="empty-state" style="padding:40px 20px;text-align:center;">No fundamentals for ' + symbol + '.</div>';
      return;
    }

    const d = result.data;
    // Currency: India (₹) vs US ($). Resolve country from Universe Config so
    // dynamic market names (e.g. "NSE Stocks") still map correctly.
    const mktEntry = (marketsLists || []).find(m => m.name === marketTabMarket);
    const isInr = mktEntry ? mktEntry.country === 'India' : marketTabMarket.toLowerCase().indexOf('indian') !== -1;
    const cur = isInr ? '₹' : '$';
    const pct = (v) => v == null ? '—' : (v * 100).toFixed(2) + '%';
    const raw = (v) => v == null ? '—' : v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    const rawCur = (v) => v == null ? '—' : cur + ' ' + v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    const mcapFmt = (v) => v == null ? '—' : cur + ' ' + (v / 1e7).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + (isInr ? ' Cr' : ' M');
    const priceFmt = (v) => v == null ? '—' : cur + ' ' + v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });

    const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":"&#39;"}[c]));

    const card = (label, value) =>
      '<div style="border:1px solid var(--border);border-radius:8px;background:var(--panel-bg);padding:8px 10px;display:flex;flex-direction:column;gap:2px;text-align:center;">' +
      '<div style="font-size:0.65rem;color:var(--muted-dark);text-transform:uppercase;letter-spacing:0.3px;font-weight:600;text-align:center;">' + esc(label) + '</div>' +
      '<div style="font-size:0.88rem;font-weight:700;color:var(--text);font-variant-numeric:tabular-nums;text-align:center;">' + esc(value) + '</div>' +
      '</div>';

    const price = priceFmt(d.current_price);
    const mcap = mcapFmt(d.market_cap);

    // Only show cards for fields that have actual values.
    const metrics = [
      ['P/E', raw(d.pe), d.pe != null],
      ['EPS', rawCur(d.eps), d.eps != null],
      ['Book Value', rawCur(d.book_value), d.book_value != null],
      ['Div Yield', pct(d.dividend_yield), d.dividend_yield != null],
      ['ROE', pct(d.roe), d.roe != null],
      ['ROCE', pct(d.roce), d.roce != null],
      ['Profit Margin', pct(d.profit_margin), d.profit_margin != null],
      ['Operating Margin', pct(d.operating_margin), d.operating_margin != null],
      ['Gross Margin', pct(d.gross_margin), d.gross_margin != null],
      ['Rev Growth', pct(d.revenue_growth), d.revenue_growth != null],
      ['Earn Growth', pct(d.earnings_growth), d.earnings_growth != null],
      ['Current Ratio', raw(d.current_ratio), d.current_ratio != null],
      ['Debt/Eq', raw(d.debt_to_equity), d.debt_to_equity != null],
      ['Beta', raw(d.beta), d.beta != null],
      ['52W High', rawCur(d.fifty_two_week_high), d.fifty_two_week_high != null],
      ['52W Low', rawCur(d.fifty_two_week_low), d.fifty_two_week_low != null],
      ['Sector', d.sector || '—', d.sector != null],
      ['Industry', d.industry || '—', d.industry != null],
    ].filter(m => m[2]);

    let html = '<div style="display:flex;align-items:center;justify-content:space-between;gap:16px;padding-bottom:10px;border-bottom:1px solid var(--border);margin-bottom:8px;">' +
      '<div style="flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">' +
      '<span style="font-size:0.95rem;font-weight:700;color:var(--text);">' + esc(d.symbol) + '</span>' +
      '<span style="font-size:0.72rem;color:var(--muted);margin-left:6px;">• ' + esc(d.name || '') + '</span>' +
      '<span style="font-size:0.72rem;color:var(--muted);margin-left:6px;">• Source: ' + esc(d.source) + '</span>' +
      '</div>' +
      '<div style="text-align:right;min-width:110px;white-space:nowrap;">' +
      '<span style="font-size:0.65rem;color:var(--muted-dark);text-transform:uppercase;letter-spacing:0.3px;">Current Price</span>' +
      '<span style="font-size:0.85rem;font-weight:700;color:var(--text);font-variant-numeric:tabular-nums;margin-left:6px;">' + price + '</span>' +
      '<span style="font-size:0.65rem;color:var(--muted-dark);text-transform:uppercase;letter-spacing:0.3px;margin-left:10px;">Market Cap</span>' +
      '<span style="font-size:0.85rem;font-weight:600;color:var(--text);font-variant-numeric:tabular-nums;margin-left:6px;">' + mcap + '</span>' +
      '</div>' +
      '</div>' +
      '<div id="fundamentals-analysis"></div>' +
      '<div style="font-size:0.7rem;color:var(--muted-dark);text-transform:uppercase;letter-spacing:0.3px;font-weight:700;margin:12px 0 6px 0;">Key metrics</div>' +
      '<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:8px;">';
    metrics.forEach(m => { html += card(m[0], m[1]); });
    html += '</div>';

    // Details tables (collapsible, fetched from the per-symbol CSV files).
    const tableLabels = {
      profit_loss: 'Profit & Loss',
      balance_sheet: 'Balance Sheet',
      cash_flow: 'Cash Flow',
      ratios: 'Ratios',
      quarterly_income_statement: 'Quarterly P&L',
      quarterly_balance_sheet: 'Quarterly Balance Sheet',
      quarterly_cash_flow: 'Quarterly Cash Flow',
      major_holders: 'Major Holders',
      institutional_holders: 'Institutional Holders',
      shareholding_quarterly: 'Shareholding (Quarterly)',
      shareholding_yearly: 'Shareholding (Yearly)',
    };
    const tables = d.tables || {};
    const entries = Object.entries(tables).filter(([key, path]) => !!path && path.indexOf('/data/') !== -1);
    // Fetch all CSVs in parallel, but preserve the original key order so the
    // table sections (Profit & Loss, Balance Sheet, …, Shareholding) always
    // render in the same sequence regardless of which network fetch finishes first.
    const results = await Promise.all(entries.map(async ([key, path]) => {
      const label = tableLabels[key] || key;
      const url = path.slice(path.indexOf('/data/'));
      let rows = [];
      try {
        const res = await fetch(url);
        if (res.ok) rows = parseFundamentalsCSV(await res.text());
      } catch (e) { /* ignore fetch/parse errors */ }
      return { key, label, rows };
    }));
    const tableParts = [];
    results.forEach(({ label, rows }) => {
      if (rows.length === 0) return;
      tableParts.push(
        '<details style="border:1px solid var(--border);border-radius:6px;background:var(--panel-bg);margin-top:6px;">' +
        '<summary style="padding:6px 10px;font-size:0.72rem;color:var(--muted-dark);text-transform:uppercase;letter-spacing:0.3px;font-weight:600;cursor:pointer;list-style:none;">' + escapeHtml(label) + '</summary>' +
        '<div style="padding:0 10px 8px 10px;overflow-x:auto;">' +
        renderCsvTable(rows) +
        '</div>' +
        '</details>'
      );
    });
    if (tableParts.length) {
      html += '<div style="margin-top:10px;border-top:1px solid var(--border);padding-top:6px;"><div style="font-size:0.7rem;color:var(--muted-dark);text-transform:uppercase;letter-spacing:0.3px;font-weight:700;margin-bottom:6px;">Details</div>' + tableParts.join('') + '</div>';
    }

    if (window.fundamentalsSelected !== symbol) return;
    detailEl.innerHTML = html;
    loadFundamentalsAnalysis(symbol);

  } catch (e) {
    detailEl.innerHTML = '<div class="empty-state" style="padding:40px 20px;text-align:center;">Error loading fundamentals: ' + e.message + '</div>';
  }
}

async function loadSentimentHistory() {
  const body = document.getElementById('sentiment-history-body');
  const empty = document.getElementById('sentiment-history-empty');
  try {
    const res = await fetch('/sentiment-history');
    const result = await res.json();
    const rows = result.rows || [];
    if (empty) empty.style.display = rows.length ? 'none' : 'block';
    body.innerHTML = '';
    for (const r of rows) {
      const tr = document.createElement('tr');
      const fiiColor = r.fii_net >= 0 ? '#1baf7a' : '#e34948';
      const diiColor = r.dii_net >= 0 ? '#1baf7a' : '#e34948';
      const combColor = r.combined_net >= 0 ? '#1baf7a' : '#e34948';
      const labelColor = r.sentiment_label === 'Extreme Bullish' || r.sentiment_label === 'Bullish' ? '#1baf7a' : (r.sentiment_label === 'Extreme Bearish' || r.sentiment_label === 'Bearish' ? '#e34948' : '#f39c12');
      tr.innerHTML =
        '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);">' + (r.data_date || r.run_at) + '</td>' +
        '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);text-align:right;color:' + fiiColor + ';">' + (r.fii_net >= 0 ? '+' : '') + r.fii_net.toFixed(2) + '</td>' +
        '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);text-align:right;color:' + diiColor + ';">' + (r.dii_net >= 0 ? '+' : '') + r.dii_net.toFixed(2) + '</td>' +
        '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);text-align:right;color:' + combColor + ';">' + (r.combined_net >= 0 ? '+' : '') + r.combined_net.toFixed(2) + '</td>' +
        '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);text-align:right;">' + Number(r.sentiment_score).toFixed(1) + '</td>' +
        '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);color:' + labelColor + ';">' + r.sentiment_label + '</td>';
      body.appendChild(tr);
    }
  } catch (e) {
    if (empty) {
      empty.textContent = 'Error loading history: ' + e.message;
      empty.style.display = 'block';
    }
  }
}

// ============ Insiders (SEBI PIT + NSE Bulk/Block/Large Deals) ============

let insidersDealsSubtab = 'bulk'; // 'bulk' | 'block' | 'large'
let insidersUniverse = new Set(); // cached uppercase symbols for the active market's universe
let insidersHistoryRows = []; // cached past-day rows from /insiders-history (excludes today)

function setDealsSubtab(kind) {
  insidersDealsSubtab = kind;
  ['deals-subtab-bulk','deals-subtab-block','deals-subtab-large'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.classList.toggle('active', id === 'deals-subtab-' + kind);
  });
  renderInsiders(window.__insidersData || null);
}

async function loadInsiders() {
  const detail = document.getElementById('insiders-deals-detail');
  const pitDetail = document.getElementById('insiders-pit-detail');
  try {
    const res = await fetch('/insiders');
    const result = await res.json();
    if (!result.ok) {
      detail.innerHTML = '<div class="empty-state">' + (result.error || 'No insider data yet.') + '</div>';
      pitDetail.innerHTML = '<div class="empty-state">PIT data unavailable until deals are loaded.</div>';
      return;
    }
    window.__insidersData = result;

    // Load universe symbols for the active market so deals can be split
    // into In-Universe / Outside-Universe lists.
    await loadInsidersUniverse();

    // Load past-day insider history (excluding today).
    await loadInsidersHistory();

    renderInsiders(result);
  } catch (e) {
    detail.innerHTML = '<div class="empty-state">Error loading insiders: ' + e.message + '</div>';
  }
}

/* ============ Events (NSE corporate event calendar) ============ */
let eventsData = null;            // {fetched_at, events:[{symbol, company, purpose, category, details, date}]}
let eventsUniverse = new Set();
let eventsCategory = localStorage.getItem('stockpatterns-events-cat') || 'all';

async function loadEvents() {
  const detail = document.getElementById('events-detail');
  try {
    const res = await fetch('/events');
    const result = await res.json();
    eventsData = result.ok ? result : null;
    eventsUniverse = new Set();
    const m = (marketsLists || []).find(x => x.name === marketTabMarket);
    if (m && m.universe) {
      try {
        const ur = await fetch('/symbols/universe?file=' + encodeURIComponent(m.universe));
        const ud = await ur.json();
        if (ud.ok && Array.isArray(ud.symbols)) ud.symbols.forEach(s => eventsUniverse.add(String(s).trim().toUpperCase()));
      } catch (_) { /* no universe: show all */ }
    }
    if (!result.ok) {
      if (detail) detail.innerHTML = '<div class="empty-state">' + escapeHtml(result.error || 'No event calendar yet.') + '</div>';
      const sub = document.getElementById('events-subtitle'); if (sub) sub.textContent = '';
      return;
    }
    renderEvents();
  } catch (e) {
    if (detail) detail.innerHTML = '<div class="empty-state">Error loading events: ' + escapeHtml(e.message) + '</div>';
  }
}

function setEventsCategory(cat) {
  eventsCategory = cat;
  localStorage.setItem('stockpatterns-events-cat', cat);
  renderEvents();
}

function renderEvents() {
  ['all', 'results', 'dividend', 'fund_raising', 'other'].forEach(c => {
    const el = document.getElementById('events-cat-' + c);
    if (el) el.classList.toggle('active', c === eventsCategory);
  });
  const detail = document.getElementById('events-detail');
  const sub = document.getElementById('events-subtitle');
  if (!detail || !eventsData) return;
  const onlyUni = (document.getElementById('events-universe-only') || {}).checked && eventsUniverse.size > 0;
  let rows = (eventsData.events || []).filter(e => eventsCategory === 'all' || e.category === eventsCategory);
  if (onlyUni) rows = rows.filter(e => eventsUniverse.has(String(e.symbol).toUpperCase()));
  if (marketSearchTicker) rows = rows.filter(e => String(e.symbol).toUpperCase().startsWith(marketSearchTicker.toUpperCase()));
  const fetched = eventsData.fetched_at ? String(eventsData.fetched_at).replace('T', ' ').slice(0, 16) : '';
  if (sub) sub.textContent = rows.length + ' event' + (rows.length !== 1 ? 's' : '') + (fetched ? ' · fetched ' + fetched : '');
  if (!rows.length) {
    detail.innerHTML = '<div class="empty-state">No upcoming events' + (onlyUni ? ' for ' + escapeHtml(marketTabMarket) + ' stocks' : '') + '.</div>';
    return;
  }
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const catLabel = EVENT_LABELS;
  const catColor = EVENT_COLORS;
  let html = '<table class="sp-table"><thead><tr style="background:var(--panel-bg);">'
    + '<th class="text-left" style="width:105px;">Date</th><th class="text-right" style="width:60px;">In</th>'
    + '<th class="text-left" style="width:120px;">Symbol</th><th class="text-left">Company</th>'
    + '<th class="text-left" style="width:110px;">Type</th><th class="text-left">Purpose</th></tr></thead><tbody>';
  for (const e of rows) {
    const d = new Date(e.date + 'T00:00:00');
    const days = Math.round((d - today) / 86400000);
    const inTxt = days === 0 ? 'today' : days + 'd';
    const soon = days <= 7;
    const sym = String(e.symbol);
    html += '<tr' + (e.details ? ' title="' + escapeHtml(e.details) + '"' : '') + '>'
      + '<td class="text-left">' + escapeHtml(e.date) + '</td>'
      + '<td class="text-right" style="' + (soon ? 'font-weight:600;color:#e0882c;' : 'color:var(--muted);') + '">' + inTxt + '</td>'
      + '<td class="text-left" style="font-weight:600;">' + escapeHtml(sym) + '</td>'
      + '<td class="text-left" style="color:var(--muted-dark);">' + escapeHtml(e.company || '') + '</td>'
      + '<td class="text-left" style="color:' + (catColor[e.category] || 'inherit') + ';"><span style="display:inline-block;width:8px;height:8px;border-radius:1px;margin-right:6px;vertical-align:1px;background:' + (catColor[e.category] || EVENT_COLORS.other) + ';"></span>' + (catLabel[e.category] || '') + '</td>'
      + '<td class="text-left">' + escapeHtml(e.purpose || '') + '</td>'
      + '</tr>';
  }
  html += '</tbody></table>';
  detail.innerHTML = html;
}

async function fetchEventsFromNse() {
  const btn = document.getElementById('btn-events-fetch');
  if (btn) { btn.disabled = true; btn.textContent = 'Fetching…'; }
  setFooterStatus('Fetching NSE event calendar…', '#2a78d6');
  try {
    const res = await fetch('/events-refresh', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
    const r = await res.json();
    if (r.ok) {
      setFooterStatus('NSE event calendar: ' + r.count + ' events.', '#1baf7a');
      scanEventsMap = null;
      setTimeout(clearFooterStatus, 5000);
      await loadEvents();
    } else {
      setFooterStatus('NSE event calendar failed: ' + (r.error || 'unknown'), '#e34948');
    }
  } catch (e) {
    setFooterStatus('NSE event calendar error: ' + e.message, '#e34948');
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = 'Fetch from NSE'; }
  }
}

/** Fetch the active market's universe symbol list and cache it as uppercase symbols. */
async function loadInsidersUniverse() {
  insidersUniverse = new Set();
  const market = marketTabMarket;
  if (!market) return;
  const m = (marketsLists || []).find(x => x.name === market);
  if (!m || !m.universe) return;
  try {
    const res = await fetch('/symbols/universe?file=' + encodeURIComponent(m.universe));
    const data = await res.json();
    if (data.ok && Array.isArray(data.symbols)) {
      for (const s of data.symbols) {
        insidersUniverse.add(String(s).trim().toUpperCase());
      }
    }
  } catch (e) {
    // ignore — universe unavailable, all deals treated as outside-universe
  }
}

/** Fetch past-day insider history (excluding today) from /insiders-history. */
async function loadInsidersHistory() {
  insidersHistoryRows = [];
  try {
    const res = await fetch('/insiders-history');
    const result = await res.json();
    if (result.ok && Array.isArray(result.rows)) {
      const today = window.__insidersData?.date;
      insidersHistoryRows = result.rows.filter(r => r.date !== today);
    }
  } catch (e) {
    // ignore — history unavailable
  }
}

/** Render a deals table for a given array of row objects. Returns HTML string. */
function renderDealsTable(rows) {
  if (!rows || rows.length === 0) {
    return '<div class="empty-state">No deals.</div>';
  }
  let html = '<div style="overflow-x:auto;"><table class="sp-table">';
  html += '<thead><tr style="background:var(--panel-bg);">';
  html += '<th class="text-left">Date</th>';
  html += '<th class="text-left">Symbol</th>';
  html += '<th class="text-left">Client</th>';
  html += '<th class="text-left">Side</th>';
  html += '<th class="text-right">Qty</th>';
  html += '<th class="text-right">Price</th>';
  html += '<th class="text-left">Remarks</th>';
  html += '</tr></thead><tbody>';
  for (const r of rows) {
    const sideColor = (r.side || '').toUpperCase() === 'BUY' ? '#1baf7a' : '#e34948';
    html += '<tr>';
    html += '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);">' + (r.date || '-') + '</td>';
    html += '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);font-weight:600;">' + (r.symbol || '-') + '</td>';
    html += '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);">' + (r.client || '-') + '</td>';
    html += '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);color:' + sideColor + ';font-weight:600;">' + (r.side || '-') + '</td>';
    html += '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);text-align:right;">' + (r.qty || '-') + '</td>';
    html += '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);text-align:right;">' + (r.price || '-') + '</td>';
    html += '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);font-size:0.68rem;color:var(--muted);">' + (r.remarks || '-') + '</td>';
    html += '</tr>';
  }
  html += '</tbody></table></div>';
  return html;
}

function renderInsiders(data) {
  if (!data) return;
  const detail = document.getElementById('insiders-deals-detail');
  const pitDetail = document.getElementById('insiders-pit-detail');

  // Combine today's deals with past days (last 7 days) for the active sub-tab.
  const todayDeals = data.deals || { bulk: [], block: [], large: [] };
  let rows = todayDeals[insidersDealsSubtab] || [];

  // Add past-day history rows for the same sub-tab.
  if (insidersHistoryRows && insidersHistoryRows.length > 0) {
    for (const day of insidersHistoryRows) {
      const dayDeals = day.deals || { bulk: [], block: [], large: [] };
      const dayRows = dayDeals[insidersDealsSubtab] || [];
      rows = rows.concat(dayRows);
    }
  }

  const subtabLabel = insidersDealsSubtab.charAt(0).toUpperCase() + insidersDealsSubtab.slice(1);

  // Apply the global Markets search filter to deals rows when a search is active.
  if (marketSearchTicker) {
    rows = rows.filter(r => String(r.symbol || '').toUpperCase().startsWith(marketSearchTicker));
  }

  // Split into In-Universe vs Outside-Universe based on the active market's universe.
  const inUniverse = [];
  const outsideUniverse = [];
  for (const r of rows) {
    const sym = String(r.symbol || '').trim().toUpperCase();
    if (insidersUniverse.has(sym)) {
      inUniverse.push(r);
    } else {
      outsideUniverse.push(r);
    }
  }

  if (!rows || rows.length === 0) {
    detail.innerHTML = '<div class="empty-state">No ' + subtabLabel + ' deals data available.</div>';
    return;
  }

  // Header row
  let html = '<div style="font-size:0.7rem;color:var(--muted-dark);margin-bottom:8px;flex-shrink:0;">';
  html += data.date ? 'Data date: ' + data.date + ' (latest)  |  ' : '';
  html += rows.length + ' ' + subtabLabel + ' deals (past 7 days)';
  html += '</div>';

  // In Universe table (unified across all days)
  html += '<div style="flex-shrink:0;">';
  html += '<div style="font-size:0.68rem;color:var(--accent);font-weight:600;margin-bottom:4px;">In Universe (' + inUniverse.length + ')</div>';
  html += renderDealsTable(inUniverse);
  html += '</div>';

  // Outside Universe table (unified across all days)
  html += '<div style="margin-top:12px;flex-shrink:0;">';
  html += '<div style="font-size:0.68rem;color:var(--muted-dark);font-weight:600;margin-bottom:4px;">Outside Universe (' + outsideUniverse.length + ')</div>';
  html += renderDealsTable(outsideUniverse);
  html += '</div>';

  detail.innerHTML = html;

  // SEBI PIT insider disclosures — filtered by the global Markets search when active.
  const pitRows = data.pit || [];
  let pitFiltered = pitRows;
  if (marketSearchTicker) {
    pitFiltered = pitRows.filter(r => String(r.symbol || '').toUpperCase().startsWith(marketSearchTicker));
  }
  renderPIT(pitFiltered, data.date);
}

function renderPIT(rows, date) {
  const pitDetail = document.getElementById('insiders-pit-detail');
  if (!pitDetail) return;
  if (!rows || rows.length === 0) {
    pitDetail.innerHTML = '<div class="empty-state">No PIT disclosures for this symbol.</div>';
    return;
  }
  let html = '<div style="font-size:0.7rem;color:var(--muted-dark);margin-bottom:8px;flex-shrink:0;">';
  html += date ? 'Data date: ' + date + '  |  ' : '';
  html += rows.length + ' PIT disclosure' + (rows.length !== 1 ? 's' : '');
  html += '</div>';
  html += '<div style="overflow-x:auto;"><table class="sp-table">';
  html += '<thead><tr style="background:var(--panel-bg);">';
  html += '<th class="text-left">Person</th>';
  html += '<th class="text-left">Category</th>';
  html += '<th class="text-left">Transaction</th>';
  html += '<th class="text-left">Mode</th>';
  html += '<th class="text-right">Buy Qty</th>';
  html += '<th class="text-right">Buy Value</th>';
  html += '<th class="text-right">Sell Qty</th>';
  html += '<th class="text-right">Sell Value</th>';
  html += '<th class="text-left">Date</th>';
  html += '<th class="text-left">Intimation</th>';
  html += '</tr></thead><tbody>';
  for (const r of rows) {
    html += '<tr>';
    html += '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);">' + (r.person || '-') + '</td>';
    html += '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);font-size:0.68rem;">' + (r.category || '-') + '</td>';
    html += '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);font-weight:600;">' + (r.transaction || '-') + '</td>';
    html += '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);font-size:0.68rem;">' + (r.mode || '-') + '</td>';
    html += '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);text-align:right;">' + (r.buy_qty || '-') + '</td>';
    html += '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);text-align:right;">' + (r.buy_value || '-') + '</td>';
    html += '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);text-align:right;">' + (r.sell_qty || '-') + '</td>';
    html += '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);text-align:right;">' + (r.sell_value || '-') + '</td>';
    html += '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);font-size:0.68rem;">' + (r.date || '-') + '</td>';
    html += '<td style="padding:6px 8px;border-bottom:1px solid var(--border-dark);font-size:0.68rem;">' + (r.intimation_date || '-') + '</td>';
    html += '</tr>';
  }
  html += '</tbody></table></div>';
  pitDetail.innerHTML = html;
}

async function loadInsidersRefresh() {
  const btn = document.getElementById('btn-market-refresh');
  const status = document.getElementById('market-status');
  const tokenEl = document.querySelector('meta[name="csrf-token"]');
  let token = '';
  if (tokenEl) token = tokenEl.getAttribute('content');
  // Also try fetching /csrf-token
  if (!token) {
    try {
      const cres = await fetch('/csrf-token');
      const cjson = await cres.json();
      token = cjson.csrf_token || '';
    } catch (e) { /* ignore */ }
  }

  if (btn) { btn.disabled = true; btn.textContent = '⏳ Refreshing…'; }
  if (status) { status.textContent = 'Refreshing insiders data…'; status.style.color = '#2a78d6'; }

  try {
    const res = await fetch('/insiders-refresh', {
      method: 'POST',
      headers: { 'X-CSRF-Token': token, 'Content-Type': 'application/json' },
      body: JSON.stringify({})
    });
    const result = await res.json();
    if (result.ok) {
      if (status) { status.textContent = 'Refreshed: ' + result.bulk_count + ' bulk, ' + result.block_count + ' block, ' + result.large_count + ' large, ' + result.pit_count + ' PIT'; status.style.color = '#1baf7a'; }
      await loadInsiders();
    } else {
      if (status) { status.textContent = 'Refresh error: ' + (result.error || 'unknown'); status.style.color = '#e34948'; }
      const detail = document.getElementById('insiders-deals-detail');
      if (detail) detail.innerHTML = '<div class="empty-state">Refresh failed: ' + (result.error || 'unknown error') + '</div>';
    }
  } catch (e) {
    if (status) { status.textContent = 'Refresh error: ' + e.message; status.style.color = '#e34948'; }
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = 'Refresh'; }
    if (status) { setTimeout(() => { status.textContent = ''; }, 3000); }
  }
}

function loadCustomNews() {
  const inp = document.getElementById('news-custom');
  if (!inp || !inp.value.trim()) return;
  loadNewsByQuery(inp.value.trim());
}

async function loadNewsByQuery(q) {
  const wrap = document.getElementById('news-wrap');
  let url = '/news?q=' + encodeURIComponent(q) + '&limit=25';
  try {
    const res = await fetch(url);
    const result = await res.json();
    if (!result.ok) {
      wrap.innerHTML = '<div class="empty-state">News unavailable: ' + (result.error || 'unknown') + '</div>';
      return;
    }
    renderNews(result.headlines, result.sector || q);
  } catch (e) {
    wrap.innerHTML = '<div class="empty-state">Error loading news: ' + e.message + '</div>';
  }
}

function renderNews(headlines, label) {
  const wrap = document.getElementById('news-wrap');
  if (!headlines || headlines.length === 0) {
    wrap.innerHTML = '<div class="empty-state">No headlines found for <b>' + escapeHtml(label) + '</b>.</div>';
    return;
  }
  const tagColor = { RESULTS: '#6b5b95', POLICY: '#d97706', NEWS: '#475569' };
  let html = '<div style="font-size:0.7rem;color:var(--muted-dark);margin-bottom:10px;">' + escapeHtml(label) + ' — ' + headlines.length + ' headlines</div>';
  html += '<div style="display:flex;flex-direction:column;gap:8px;">';
  for (const h of headlines) {
    const tag = h.tag || 'NEWS';
    const color = tagColor[tag] || tagColor.NEWS;
    const time = formatNewsTime(h.time);
    const title = escapeHtml(h.title);
    const source = escapeHtml(h.source || '');
    const link = h.link || '#';
    html += '<a href="' + escapeHtml(link) + '" target="_blank" rel="noopener noreferrer" style="text-decoration:none;color:inherit;display:flex;align-items:flex-start;gap:10px;padding:8px 10px;border:1px solid var(--border-light);border-radius:8px;background:var(--surface);transition:background 0.15s;">';
    html += '<span style="display:inline-block;min-width:56px;padding:1px 6px;border-radius:3px;font-size:0.62rem;font-weight:700;color:#fff;background:' + color + ';text-transform:uppercase;letter-spacing:0.3px;flex-shrink:0;">' + tag + '</span>';
    html += '<div style="min-width:0;">';
    html += '<div style="font-size:0.82rem;color:var(--text);font-weight:600;line-height:1.3;">' + title + '</div>';
    html += '<div style="font-size:0.66rem;color:var(--muted);margin-top:3px;display:flex;gap:8px;align-items:center;">';
    if (source) html += '<span>' + source + '</span>';
    if (time) html += '<span>·</span><span>' + time + '</span>';
    html += '</div></div></a>';
  }
  html += '</div>';
  wrap.innerHTML = html;
}

function formatNewsTime(iso) {
  if (!iso) return '';
  try {
    const d = new Date(iso);
    const now = new Date();
    const diffSec = (now - d) / 1000;
    if (diffSec < 60) return 'just now';
    if (diffSec < 3600) return Math.floor(diffSec / 60) + 'm ago';
    if (diffSec < 86400) return Math.floor(diffSec / 3600) + 'h ago';
    return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
  } catch (e) {
    return '';
  }
}

function escapeHtml(s) {
  if (s == null) return '';
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

// ============ Group Actions (Indian / US EOD pipeline) ============

let groupPollTimer = null;

function runGroup(country) {
  const titleEl = document.getElementById('group-modal-title');
  const stepTextEl = document.getElementById('group-step-text');
  const percentEl = document.getElementById('group-percent');
  const barEl = document.getElementById('group-progress-bar');
  const stepsListEl = document.getElementById('group-steps-list');
  const outputEl = document.getElementById('group-output');
  const closeBtn = document.getElementById('group-close-btn');
  const modal = document.getElementById('groupProgressModal');

  if (!modal) return;

  // Reset UI
  stepTextEl.textContent = 'Starting…';
  percentEl.textContent = '0%';
  barEl.style.width = '0%';
  barEl.className = 'progress-bar';
  stepsListEl.innerHTML = '';
  outputEl.textContent = '';
  outputEl.classList.remove('show');
  closeBtn.style.display = 'none';
  const groupLabel = country;
  titleEl.textContent = '📊 Running ' + groupLabel + ' Group';

  modal.classList.add('open');

  setFooterStatus('Running ' + groupLabel + ' group…', '#2a78d6');

  fetch('/run-group/' + encodeURIComponent(country), { method: 'POST' })
    .then(res => res.json())
    .then(result => {
      if (!result.ok || !result.job_id) {
        stepTextEl.textContent = 'Failed to start: ' + (result.error || 'unknown error');
        barEl.className = 'progress-bar error';
        closeBtn.style.display = 'inline-block';
        return;
      }
      const jobId = result.job_id;
      pollGroupStatus(jobId, country);
    })
    .catch(e => {
      stepTextEl.textContent = 'Error: ' + e.message;
      barEl.className = 'progress-bar error';
      closeBtn.style.display = 'inline-block';
    });
}

function pollGroupStatus(jobId, country) {
  const stepTextEl = document.getElementById('group-step-text');
  const percentEl = document.getElementById('group-percent');
  const barEl = document.getElementById('group-progress-bar');
  const stepsListEl = document.getElementById('group-steps-list');
  const outputEl = document.getElementById('group-output');
  const closeBtn = document.getElementById('group-close-btn');
  const modal = document.getElementById('groupProgressModal');

  groupPollTimer = setInterval(() => {
    fetch('/group-status/' + jobId)
      .then(res => res.json())
      .then(result => {
        if (!result.ok) {
          stepTextEl.textContent = 'Error fetching status.';
          barEl.className = 'progress-bar error';
          closeBtn.style.display = 'inline-block';
          clearInterval(groupPollTimer);
          groupPollTimer = null;
          return;
        }

        const currentStep = result.step || '';
        const stepName = result.step_name || '';
        const status = result.status || 'running';
        const percent = result.percent || 0;
        const stepsCompleted = result.steps_completed || 0;
        const output = result.output || '';

        // Prefer the backend's steps_config (config-derived, real market names);
        // fall back to a minimal country-based label set when the backend omits it.
        const knownSteps = result.steps_config || (isIndian ? [] : []);

        stepTextEl.textContent = currentStep || (status === 'running' ? 'Running…' : 'Done');

        const done = status === 'completed';
        const failed = status === 'failed' || status === 'error';
        const errorMsg = result.error || '';

        stepTextEl.textContent = currentStep || (status === 'running' ? 'Running…' : 'Done');
        percentEl.textContent = percent + '%';
        barEl.style.width = percent + '%';

        if (done || failed) {
          barEl.className = 'progress-bar ' + (done ? 'done' : 'error');
          if (failed && errorMsg) {
            stepTextEl.textContent = 'Failed: ' + errorMsg;
          }
          const outputParts = [];
          if (failed && errorMsg) outputParts.push('ERROR: ' + errorMsg);
          if (output) outputParts.push(output);
          if (outputParts.length) {
            outputEl.textContent = outputParts.join('\n');
            outputEl.classList.add('show');
          }
          closeBtn.style.display = 'inline-block';
          clearInterval(groupPollTimer);
          groupPollTimer = null;
          clearFooterStatus();
        }

        // Render step list from known steps + backend progress
        if (knownSteps && knownSteps.length) {
          stepsListEl.innerHTML = knownSteps.map((s, i) => {
            const isDone = i < stepsCompleted;
            const isRunning = (s.key === stepName && status === 'running');
            const isErr = failed && s.key === stepName;
            const cls = (isDone ? 'done' : (isErr ? 'error' : (isRunning ? 'running' : '')));
            const badge = isRunning ? '<span style="font-size:0.7rem;color:var(--accent);">running</span>'
              : (isErr ? '<span style="font-size:0.7rem;color:var(--chart-down);">failed</span>' : (isDone ? '<span style="font-size:0.7rem;color:var(--chart-up);">done</span>' : ''));
            return `<div class="group-step-item ${cls}">
              <div class="step-dot"></div>
              <div>${escapeHtml(s.name)}</div>
              ${badge}
            </div>`;
          }).join('');
        }
      })
      .catch(e => {
        console.error('Group status poll error:', e);
        clearInterval(groupPollTimer);
        groupPollTimer = null;
        stepTextEl.textContent = 'Polling error.';
        barEl.className = 'progress-bar error';
        closeBtn.style.display = 'inline-block';
      });
  }, 2500);
}

function closeGroupProgress() {
  const modal = document.getElementById('groupProgressModal');
  if (modal) modal.classList.remove('open');
  if (groupPollTimer) {
    clearInterval(groupPollTimer);
    groupPollTimer = null;
  }
}

// Close modal when clicking outside the content
document.getElementById('groupProgressModal').addEventListener('click', e => {
  if (e.target === document.getElementById('groupProgressModal')) {
    closeGroupProgress();
  }
});

// Close modal with Escape key
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') {
    const modal = document.getElementById('groupProgressModal');
    if (modal && modal.classList.contains('open')) {
      closeGroupProgress();
    }
  }
});

// ============ Backtesting (dedicated /page/backtest) ============

let btPollTimer = null;
let lastBacktestResult = null; // gross result, used to recompute slippage dynamically

const BT_STATE_KEY = 'stockpatterns-backtest-state';

// Capture the complete backtest form state so it survives a page refresh.
function captureBacktestState() {
  const g = id => {
    const el = document.getElementById(id);
    if (!el) return null;
    if (el.type === 'checkbox') return el.checked;
    return el.value;
  };
  // Capture scan criteria inputs (bt-crit-<param>)
  const criteria = {};
  const scan = g('bt-scan');
  const defaults = SCAN_CRITERIA_DEFAULTS[scan];
  if (defaults) {
    for (const param of Object.keys(defaults)) {
      const el = document.getElementById('bt-crit-' + param);
      if (el) criteria[param] = el.value;
    }
  }
  return {
    market: g('bt-market'),
    scan: scan,
    start_date: g('bt-start-date'),
    end_date: g('bt-end-date'),
    initial_capital: g('bt-capital'),
    stop_loss_mode: g('bt-stop-loss-type'),
    stop_loss_type: g('bt-stop-loss-type'),
    stop_loss_value: g('bt-stop-loss-value'),
    risk_amount: g('bt-risk-amount'),
    take_profit_pct: g('bt-take-profit'),
    max_concurrent: g('bt-max-concurrent'),
    capital_per_trade: g('bt-capital-per-trade'),
    trailing_stop_mode: g('bt-trailing-mode'),
    entry: g('bt-entry'),
    stop_basis: g('bt-stop-basis'),
    stop_atr_mult: g('bt-stop-atr-mult'),
    stop_box_atr: g('bt-stop-box-atr'),
    trailing_pct: g('bt-trailing-pct'),
    trailing_atr_mult: g('bt-trailing-atr-mult'),
    rank_by: g('bt-rank-by'),
    trend_break_lookback: g('bt-trend-break'),
    reentry_cooldown_days: g('bt-reentry-cooldown'),
    max_hold_days: g('bt-max-hold'),
    buy_limit: g('bt-buy-limit'),
    universe_file: g('bt-universe'),
    skip_profit_days: g('bt-skip-profit'),
    compound: g('bt-compound'),
    check_splits: g('bt-check-splits'),
    slippage: g('bt-slippage'),
    slippage_pct: g('bt-slippage-pct'),
    charges: g('bt-charges'),
    slippage_bps: g('bt-slippage-bps'),
    slippage_bps_val: g('bt-slippage-bps-val'),
    scan_criteria: criteria,
    ts: Date.now(),
  };
}

function saveBacktestState() {
  try {
    localStorage.setItem(BT_STATE_KEY, JSON.stringify(captureBacktestState()));
  } catch (e) {
    // localStorage may be blocked (private mode); ignore.
  }
}

// Apply a saved backtest state object to the form controls.
function applyBacktestState(state) {
  const set = (id, value) => {
    const el = document.getElementById(id);
    if (!el) return;
    if (el.type === 'checkbox') {
      el.checked = value === true || value === 'true';
    } else {
      el.value = value == null ? '' : value;
    }
  };
  if (state.market) set('bt-market', state.market);
  if (state.scan) set('bt-scan', state.scan);
  if (state.start_date) set('bt-start-date', state.start_date);
  if (state.end_date) set('bt-end-date', state.end_date);
  if (state.initial_capital != null) set('bt-capital', state.initial_capital);
  if (state.stop_loss_type) set('bt-stop-loss-type', state.stop_loss_type);
  // Older saved state: Risk/Trade "None" used to mean "no stop".
  if (!state.stop_basis && state.stop_loss_type === 'none') set('bt-stop-basis', 'none');
  if (state.stop_loss_value != null) set('bt-stop-loss-value', state.stop_loss_value);
  if (state.risk_amount != null) set('bt-risk-amount', state.risk_amount);
  if (state.take_profit_pct != null) set('bt-take-profit', state.take_profit_pct);
  if (state.max_concurrent != null) set('bt-max-concurrent', state.max_concurrent);
  if (state.capital_per_trade != null) set('bt-capital-per-trade', state.capital_per_trade);
  if (state.trailing_stop_mode) set('bt-trailing-mode', state.trailing_stop_mode);
  if (state.entry) set('bt-entry', state.entry);
  if (state.stop_basis) set('bt-stop-basis', state.stop_basis);
  if (state.stop_atr_mult != null && state.stop_atr_mult !== '') set('bt-stop-atr-mult', state.stop_atr_mult);
  if (state.stop_box_atr != null && state.stop_box_atr !== '') set('bt-stop-box-atr', state.stop_box_atr);
  if (state.trailing_pct != null && state.trailing_pct !== '') set('bt-trailing-pct', state.trailing_pct);
  if (state.trailing_atr_mult != null && state.trailing_atr_mult !== '') set('bt-trailing-atr-mult', state.trailing_atr_mult);
  if (state.rank_by) set('bt-rank-by', state.rank_by);
  if (state.trend_break_lookback != null && state.trend_break_lookback !== '') set('bt-trend-break', state.trend_break_lookback);
  if (state.reentry_cooldown_days != null && state.reentry_cooldown_days !== '') set('bt-reentry-cooldown', state.reentry_cooldown_days);
  if (state.max_hold_days != null && state.max_hold_days !== '') set('bt-max-hold', state.max_hold_days);
  if (state.buy_limit != null && state.buy_limit !== '') set('bt-buy-limit', state.buy_limit);
  setBtUniverse(state.universe_file || '');
  if (state.skip_profit_days != null && state.skip_profit_days !== '') set('bt-skip-profit', String(state.skip_profit_days));
  if (state.compound != null && state.compound !== '') set('bt-compound', String(state.compound));
  if (state.check_splits != null && state.check_splits !== '') set('bt-check-splits', String(state.check_splits));
  if (state.slippage != null) set('bt-slippage', state.slippage);
  if (state.slippage_pct != null) set('bt-slippage-pct', state.slippage_pct);
  if (state.charges != null) set('bt-charges', state.charges);
  if (state.slippage_bps != null) set('bt-slippage-bps', state.slippage_bps);
  if (state.slippage_bps_val != null) set('bt-slippage-bps-val', state.slippage_bps_val);

  // Remember scan criteria to apply after criteria inputs are rendered.
  if (state.scan_criteria && typeof state.scan_criteria === 'object') {
    pendingBacktestCriteria = state.scan_criteria;
  }

  // Apply stop-loss toggle so the UI reflects the restored state.
  applyStopLossToggle();
}

// Stop type / value / risk / trailing visibility.
// Stop type: "% below entry" (Stoploss %), "ATR multiple" (Stop ATR x) or
// "No stop". Risk/Trade only picks position sizing: None = equal weight (the
// stop still applies); Percent Of Capital / Fixed Amount = size so hitting the
// stop loses that much. Sizing by risk needs a stop, so it is off with No stop.
function btStopBasis() {
  const basisEl = document.getElementById('bt-stop-basis');
  let basis = basisEl ? basisEl.value : 'pct';
  if (basis === 'pct') {
    const v = parseFloat(document.getElementById('bt-stop-loss-value')?.value);
    if (!(v > 0)) basis = 'none';   // Stoploss % 0 or blank = no stop
  } else if (basis === 'atr') {
    const m = parseFloat(document.getElementById('bt-stop-atr-mult')?.value);
    if (!(m > 0)) basis = 'none';
  }
  return basis;
}

function applyStopLossToggle() {
  const basisEl = document.getElementById('bt-stop-basis');
  const slTypeEl = document.getElementById('bt-stop-loss-type');
  const riskWrap = document.getElementById('bt-risk-amount-wrap');
  const riskLabel = document.getElementById('bt-risk-amount-label');
  const riskEl = document.getElementById('bt-risk-amount');
  const pctWrap = document.getElementById('bt-stop-pct-wrap');
  const atrWrap = document.getElementById('bt-stop-atr-wrap');
  const boxWrap = document.getElementById('bt-stop-box-wrap');
  if (!slTypeEl) return;
  const sel = basisEl ? basisEl.value : 'pct';
  if (pctWrap) pctWrap.style.display = sel === 'pct' ? 'flex' : 'none';
  if (atrWrap) atrWrap.style.display = sel === 'atr' ? 'flex' : 'none';
  if (boxWrap) boxWrap.style.display = sel === 'box' ? 'flex' : 'none';
  const hasStop = btStopBasis() !== 'none';
  if (!hasStop) {
    slTypeEl.disabled = true;
    slTypeEl.value = 'none';
    if (riskWrap) riskWrap.style.display = 'none';
    if (riskEl) riskEl.disabled = true;
  } else {
    slTypeEl.disabled = false;
    const type = slTypeEl.value;
    if (riskWrap) riskWrap.style.display = type === 'none' ? 'none' : 'flex';
    if (riskEl) riskEl.disabled = type === 'none';
    if (riskLabel) riskLabel.textContent = type === 'amount' ? 'Fixed Risk Amount' : 'Risk % of Capital';
    if (riskEl) {
      if (type === 'pct_capital' && !riskEl.value) riskEl.value = '1.5';
    }
  }
  applyTrailingToggle();
  updateSidebar();
  saveBacktestState();
}

// Engine settings that used to be hidden (rank, trend-break, cooldown,
// compound, split check). Blank / invalid inputs fall back to the defaults.
function btEngineSettings() {
  const v = id => document.getElementById(id)?.value;
  const int = (id, d) => { const x = parseInt(v(id), 10); return Number.isFinite(x) && x >= 0 ? x : d; };
  return {
    rank_by: v('bt-rank-by') || 'rs',
    trend_break_lookback: int('bt-trend-break', 20),
    reentry_cooldown_days: int('bt-reentry-cooldown', 3),
    max_hold_days: int('bt-max-hold', 0),
    buy_limit: int('bt-buy-limit', 0),
    skip_profit_days: v('bt-skip-profit') === 'true',
    universe_file: v('bt-universe') || null,
    compound: v('bt-compound') === 'true',
    check_splits: v('bt-check-splits') === 'true',
  };
}

function applyTrailingToggle() {
  const mode = document.getElementById('bt-trailing-mode')?.value || 'none';
  const pw = document.getElementById('bt-trail-pct-wrap');
  const aw = document.getElementById('bt-trail-atr-wrap');
  if (pw) pw.style.display = mode === 'pct' ? 'flex' : 'none';
  if (aw) aw.style.display = mode === 'atr' ? 'flex' : 'none';
}

function initBacktestDefaults() {
  // Default date range: 2 years back to today
  const end = new Date();
  const start = new Date();
  start.setFullYear(end.getFullYear() - 2);
  const toISO = d => d.toISOString().slice(0, 10);

  const startInput = document.getElementById('bt-start-date');
  const endInput = document.getElementById('bt-end-date');
  if (startInput && !startInput.value) startInput.value = toISO(start);
  if (endInput && !endInput.value) endInput.value = toISO(end);

  // Populate market dropdown from marketsLists
  const marketSelect = document.getElementById('bt-market');
  if (marketSelect && marketsLists && marketsLists.length) {
    // Keep only scannable (non-ETF) markets
    const scannable = marketsLists.filter(m => m.showInScanners !== false);
    marketSelect.innerHTML = '';
    for (const m of scannable) {
      const o = document.createElement('option');
      o.value = m.name;
      o.textContent = m.name + (m.country ? ' (' + m.country + ')' : '');
      marketSelect.appendChild(o);
    }
  }

  loadBtUniverseOptions();

  // Restore persisted backtest state on refresh, if any. Takes precedence over
  // loading the last server job so the user's own configured state wins.
  let restored = false;
  try {
    const raw = localStorage.getItem(BT_STATE_KEY);
    if (raw) {
      const state = JSON.parse(raw);
      if (state && state.market && state.scan) {
        applyBacktestState(state);
        restored = true;
      }
    }
  } catch (e) {
    // Ignore malformed persisted state.
  }

  // Wire scan change + input changes to update the permanent sidebar
  const scanSel = document.getElementById('bt-scan');
  const marketSel = document.getElementById('bt-market');
  if (scanSel) {
    scanSel.addEventListener('change', () => {
      updateSidebar();
      renderBacktestCriteria(scanSel.value);
      loadLastBacktestForScan(marketSel ? marketSel.value : '', scanSel.value);
      saveBacktestState();
    });
  }
  if (marketSel) {
    marketSel.addEventListener('change', () => {
      fetchBacktestCriteria(marketSel.value);
      loadLastBacktestForScan(marketSel.value, scanSel ? scanSel.value : '');
      saveBacktestState();
    });
  }

  // On initial load, auto-load the last backtest for the default scan/market (if any).
  // Always run this so the latest result panel is populated, even when form state
  // was restored from localStorage.
  if (scanSel && marketSel) {
    fetchBacktestCriteria(marketSel.value);
    renderBacktestCriteria(scanSel.value);
    loadLastBacktestForScan(marketSel.value, scanSel.value, !restored);
  }
  ['bt-capital','bt-capital-per-trade','bt-stop-loss-type','bt-stop-loss-value','bt-take-profit','bt-max-concurrent'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.addEventListener('change', () => { updateSidebar(); saveBacktestState(); });
  });

  const slValEl = document.getElementById('bt-stop-loss-value');
  if (slValEl) {
    slValEl.addEventListener('input', applyStopLossToggle);
    slValEl.addEventListener('change', applyStopLossToggle);
    // Apply on init so the form starts in the correct state.
    applyStopLossToggle();
  }

  // When Stoploss Type changes, show/hide and relabel the risk-amount field.
  const slTypeEl = document.getElementById('bt-stop-loss-type');
  if (slTypeEl) {
    slTypeEl.addEventListener('change', applyStopLossToggle);
  }
  ['bt-stop-basis','bt-stop-atr-mult','bt-stop-box-atr'].forEach(id => {
    const el = document.getElementById(id);
    if (el) { el.addEventListener('change', applyStopLossToggle); el.addEventListener('input', applyStopLossToggle); }
  });
  ['bt-entry','bt-trailing-pct','bt-trailing-atr-mult','bt-risk-amount','bt-rank-by','bt-trend-break','bt-max-hold','bt-buy-limit','bt-skip-profit','bt-universe','bt-reentry-cooldown','bt-compound','bt-check-splits'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.addEventListener('change', () => { updateSidebar(); saveBacktestState(); });
  });

  // Stop-loss % input is always visible now (no method dropdown).
  const trailingModeSel = document.getElementById('bt-trailing-mode');
  const trailingWrap = document.getElementById('bt-trailing-mode-wrap');

  // Slippage: dynamic recompute of summary results when the % changes.
  const slippageCb = document.getElementById('bt-slippage');
  const slippageInput = document.getElementById('bt-slippage-pct');
  if (slippageCb) slippageCb.addEventListener('change', () => { recomputeSlippage(); saveBacktestState(); });
  if (slippageInput) slippageInput.addEventListener('input', () => { recomputeSlippage(); saveBacktestState(); });

  // Charges: dynamic recompute of summary results when toggled.
  const chargesCb = document.getElementById('bt-charges');
  if (chargesCb) chargesCb.addEventListener('change', () => { recomputeSlippage(); saveBacktestState(); });

  // Market-impact slippage (bps): dynamic recompute when toggled or value changes.
  const slippageBpsCb = document.getElementById('bt-slippage-bps');
  const slippageBpsInput = document.getElementById('bt-slippage-bps-val');
  if (slippageBpsCb) slippageBpsCb.addEventListener('change', () => { recomputeSlippage(); saveBacktestState(); });
  if (slippageBpsInput) slippageBpsInput.addEventListener('input', () => { recomputeSlippage(); saveBacktestState(); });

  // Persist state whenever any other backtest control changes.
  ['bt-start-date','bt-end-date','bt-capital','bt-capital-per-trade','bt-trailing-mode'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.addEventListener('change', saveBacktestState);
  });

  // Trailing stop mode change: update sidebar and persist.
  if (trailingModeSel) trailingModeSel.addEventListener('change', () => { applyTrailingToggle(); updateSidebar(); saveBacktestState(); });
  applyTrailingToggle();

  // Initial render
  updateSidebar();
}

// Scanner logic descriptions (mirrors src/scanners/backtest.py criteria)
const SCANNER_LOGIC = {
  'VCP': `
    <div style="margin-bottom: 8px;"><div style="font-weight:600;color:var(--accent);font-size:0.72rem;text-transform:uppercase;letter-spacing:0.4px;margin-bottom:2px;">Entry — Volatility Contraction Pattern</div>
    <div style="font-size:0.72rem;color:var(--muted-dark);">Buys stocks in a tightening base: shrinking daily ranges, drying volume, and strength vs benchmark.</div></div>
    <div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:6px;"><strong>Criteria (min 3 of 5 to fire):</strong></div>
    <ul style="font-size:0.72rem;color:var(--muted-dark);margin:0 0 8px 16px;padding:0;">
      <li>ATR(5)% / ATR(50)% &lt; 1.5 — volatility contracting</li>
      <li>5-day avg vol &lt; 0.9 × 25-day avg vol — volume dry-up</li>
      <li>5-day avg range &lt; 0.9 × 25-day median range — tightening</li>
      <li>RS vs benchmark ≥ −5% — relative strength</li>
      <li>Close &gt; 50-day SMA — above medium-term trend</li>
    </ul>
    <div style="font-size:0.68rem;color:var(--muted-dark);">No look-ahead: each criterion uses only data up to that day.</div>`,
  'Blue sky': `
    <div style="margin-bottom: 8px;"><div style="font-weight:600;color:var(--accent);font-size:0.72rem;text-transform:uppercase;letter-spacing:0.4px;margin-bottom:2px;">Entry — Blue Sky / New High</div>
    <div style="font-size:0.72rem;color:var(--muted-dark);">Buys stocks at or near all-time high with no overhead resistance, on volume support.</div></div>
    <div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:6px;"><strong>Criteria (min 3 of 4 to fire):</strong></div>
    <ul style="font-size:0.72rem;color:var(--muted-dark);margin:0 0 8px 16px;padding:0;">
      <li>Within 10% of 500-day all-time high</li>
      <li>Close &gt; prior 500-day resistance (shifted high)</li>
      <li>Volume ≥ 1.2 × 20-day avg volume</li>
      <li>RS vs benchmark ≥ −5%</li>
    </ul>
    <div style="font-size:0.68rem;color:var(--muted-dark);">No look-ahead: ATH and resistance computed from data up to that day only.</div>`,
  'Multi-year base': `
    <div style="margin-bottom: 8px;"><div style="font-weight:600;color:var(--accent);font-size:0.72rem;text-transform:uppercase;letter-spacing:0.4px;margin-bottom:2px;">Entry — Multi-Year Base</div>
    <div style="font-size:0.72rem;color:var(--muted-dark);">Buys breakouts from long sideways consolidations (1+ year base).</div></div>
    <div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:6px;"><strong>Criteria (min 3 of 4 to fire):</strong></div>
    <ul style="font-size:0.72rem;color:var(--muted-dark);margin:0 0 8px 16px;padding:0;">
      <li>Base band spread ≤ 40% over 1-year lookback</li>
      <li>Position in band ≥ 0.5 (upper half of base)</li>
      <li>Close &gt; base high — breakout above old resistance</li>
      <li>RS vs benchmark ≥ −5%</li>
    </ul>
    <div style="font-size:0.68rem;color:var(--muted-dark);">Lookback uses shifted windows so today's bar never sees itself.</div>`,
  'IPO base': `
    <div style="margin-bottom: 8px;"><div style="font-weight:600;color:var(--accent);font-size:0.72rem;text-transform:uppercase;letter-spacing:0.4px;margin-bottom:2px;">Entry — IPO Base</div>
    <div style="font-size:0.72rem;color:var(--muted-dark);">Buys recently listed stocks that have cooled off and are breaking out of a post-IPO consolidation.</div></div>
    <div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:6px;"><strong>Criteria (min 4 of 5 to fire):</strong></div>
    <ul style="font-size:0.72rem;color:var(--muted-dark);margin:0 0 8px 16px;padding:0;">
      <li>Base band spread ≤ 40% over 1-year lookback</li>
      <li>Position in band ≥ 0.5 OR close &gt; base high</li>
      <li>Close &gt; 20-day recent high</li>
      <li>RS vs benchmark ≥ −5%</li>
      <li>Listing proxy (always enabled in backtest)</li>
    </ul>
    <div style="font-size:0.68rem;color:var(--muted-dark);">IPO timing is approximated by first candle date.</div>`,
  'CAR + Darvas': `
    <div style="margin-bottom: 8px;"><div style="font-weight:600;color:var(--accent);font-size:0.72rem;text-transform:uppercase;letter-spacing:0.4px;margin-bottom:2px;">Entry — CAR + Darvas</div>
    <div style="font-size:0.72rem;color:var(--muted-dark);">Buys a stock bouncing back from a downtrend once it breaks last week's high.</div></div>
    <div style="font-weight:600;font-size:0.72rem;color:var(--fg-dark);margin:6px 0 2px 0;">CAR (Cumulative Average Reversal)</div>
    <div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:8px;">Average of daily closes since the highest high of the last 250 days. A CAR up day = CAR above yesterday's.</div>
    <div style="font-weight:600;font-size:0.72rem;color:var(--fg-dark);margin:6px 0 2px 0;">Weekly check (last trading day of the week)</div>
    <div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:8px;">CAR has risen 10 to 14 days in a row (a fresh bounce). Trigger = that week's high.</div>
    <div style="font-weight:600;font-size:0.72rem;color:var(--fg-dark);margin:6px 0 2px 0;">Buy</div>
    <div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:8px;">First close above the trigger in the following week. No close above it that week = the setup expires.</div>
    <div style="font-size:0.68rem;color:var(--muted-dark);">Exits come from the settings below.</div>`,
  'Follow The Leaders': `
    <div style="margin-bottom: 8px;"><div style="font-weight:600;color:var(--accent);font-size:0.72rem;text-transform:uppercase;letter-spacing:0.4px;margin-bottom:2px;">Entry — Follow The Leaders</div>
    <div style="font-size:0.72rem;color:var(--muted-dark);">Minervini: buy a stock that's already a leader when it breaks out of a tight pause near its highs.</div></div>
    <div style="font-weight:600;font-size:0.72rem;color:var(--fg-dark);margin:6px 0 2px 0;">Setup (at yesterday's close)</div>
    <ul style="font-size:0.72rem;color:var(--muted-dark);margin:0 0 8px 16px;padding:0;">
      <li>Leader: box high ≥ 100% above the 6-month low, or 6-month return in the top 10% of the universe</li>
      <li>Box high within 15% of the 52-week high</li>
      <li>Tight box: 10 to 25 bars, no deeper than 15% (longest such window)</li>
      <li>Box volume ≤ 50-day average volume</li>
    </ul>
    <div style="font-weight:600;font-size:0.72rem;color:var(--fg-dark);margin:6px 0 2px 0;">Buy</div>
    <div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:8px;">Close above the box high (next open or close), or a buy-stop at the box high with Entry = At trigger.</div>
    <div style="font-size:0.68rem;color:var(--muted-dark);">Stop type Box low puts the stop at the box low, or N ATR below it. Other exits come from the settings below.</div>`,
  'Donchian breakout': `
    <div style="margin-bottom: 8px;"><div style="font-weight:600;color:var(--accent);font-size:0.72rem;text-transform:uppercase;letter-spacing:0.4px;margin-bottom:2px;">Entry — Donchian Breakout</div>
    <div style="font-size:0.72rem;color:var(--muted-dark);">Buys closes above the prior 20-bar Donchian high, plus at least one confirmation.</div></div>
    <div style="font-weight:600;font-size:0.72rem;color:var(--accent);margin:8px 0 3px 0;">Mandatory (always required)</div>
    <div style="font-size:0.72rem;color:var(--fg-dark);margin-bottom:8px;">Close &gt; prior 20-bar Donchian high (shifted by 1 bar)</div>
    <div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:4px;"><strong>Plus at least one of these 3 confirmations:</strong></div>
    <div style="font-weight:600;font-size:0.72rem;color:var(--fg-dark);margin:6px 0 2px 0;">Volume support</div>
    <div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:8px;">RVol &gt; 1.0 × 20-day avg volume</div>
    <div style="font-weight:600;font-size:0.72rem;color:var(--fg-dark);margin:6px 0 2px 0;">Uptrend filter</div>
    <div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:8px;">Close &gt; EMA 200</div>
    <div style="font-weight:600;font-size:0.72rem;color:var(--fg-dark);margin:6px 0 2px 0;">Relative strength</div>
    <div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:8px;">RS vs benchmark ≥ −5%</div>
    <div style="font-size:0.68rem;color:var(--muted-dark);margin-top:8px;">Default min_criteria = 2 (breakout + 1 confirmation). Raise to 3 for breakout + 2 of 3, or 4 for breakout + all 3.</div>`
};

function updateSidebar() {
  const scanSel = document.getElementById('bt-scan');
  const scanName = scanSel ? scanSel.value : '';
  const capital = parseFloat(document.getElementById('bt-capital').value) || 100000;
  const stopMode = document.getElementById('bt-stop-loss-type')?.value || 'pct_capital';
  const stopBasis = btStopBasis();
  const stopValue = parseFloat(document.getElementById('bt-stop-loss-value').value) || 0;
  const stopAtrMult = parseFloat(document.getElementById('bt-stop-atr-mult')?.value) || 2;
  const entryMode = document.getElementById('bt-entry')?.value || 'open';
  const fixedSlAmount = parseFloat(document.getElementById('bt-risk-amount')?.value) || 0;
  const takeProfitInput = document.getElementById('bt-take-profit').value;
  const takeProfit = takeProfitInput ? parseFloat(takeProfitInput) : null;
  const maxConcurrent = parseInt(document.getElementById('bt-max-concurrent').value) || 5;
  const sizingMode = (stopBasis !== 'none' && stopMode !== 'none') ? 'risk_based' : 'equal_weight';

  const container = document.getElementById('bt-sidebar-config');
  if (!container) return;

  // ---- 1) Entry Logic (scan-specific) ----
  let html = SCANNER_LOGIC[scanName] || '<div style="font-size:0.72rem;color:var(--muted-dark);">Select a scan to view its logic.</div>';

  // ---- Entry fill ----
  html += entryMode === 'trigger'
    ? '<div style="font-size:0.72rem;color:var(--muted-dark);margin:8px 0;"><strong>Entry: at trigger</strong><br>A buy-stop sits at the trigger (CAR + Darvas: last week&#8217;s high). It fills the day the high crosses it, at the trigger, or at the open if it gaps above. Orders are ranked the evening before; Buy Limit caps fills a day.</div>'
    : entryMode === 'close'
    ? '<div style="font-size:0.72rem;color:var(--muted-dark);margin:8px 0;"><strong>Entry: signal-day close</strong><br>Buys at the close of the day the signal fires. Assumes you buy in the last minutes on a near-final price; not possible on upper-circuit days.</div>'
    : '<div style="font-size:0.72rem;color:var(--muted-dark);margin:8px 0;"><strong>Entry: next open</strong><br>Signal is read at the close; the buy fills at the next day&#8217;s open (gaps included). Stops and targets are set from the fill price.</div>';

  // ---- 2) Qty Calculation ----
  const capitalPerTradeInput = document.getElementById('bt-capital-per-trade').value;
  const capitalPerTrade = capitalPerTradeInput ? parseFloat(capitalPerTradeInput) : null;
  const capitalDeployed = capitalPerTrade && capitalPerTrade > 0 ? capitalPerTrade : (capital / maxConcurrent);
  const isIndian = (() => {
    const mv = document.getElementById('bt-market') ? String(document.getElementById('bt-market').value) : '';
    const c = (typeof marketCountry === 'function') ? marketCountry(mv) : '';
    return c ? String(c).toLowerCase() === 'india' : mv.toLowerCase().includes('nse');
  })();
  let qtyHtml = '';
  if (sizingMode === 'equal_weight') {
    // No risk sizing → Qty = Capital deployed ÷ Entry price
    qtyHtml =
      '<div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:6px;"><strong>Mode: Equal weight</strong></div>' +
      '<div style="font-size:0.72rem;color:var(--muted-dark);">' + (stopBasis === 'none' ? 'No stop, so no risk-based sizing.' : 'Risk/Trade = None: the stop still applies, sizing ignores it.') + '</div>' +
      '<div style="font-size:0.72rem;color:var(--text);font-family:monospace;margin-top:6px;">' +
      'capital deployed = ' + (capitalPerTrade && capitalPerTrade > 0 ? 'Capital/Trade override' : (btEngineSettings().compound ? 'Current equity ÷ max concurrent' : 'Initial capital ÷ max concurrent')) + '<br>' +
      'shares = capital deployed ÷ entry price<br>' +
      'example: ₹' + capitalDeployed.toLocaleString() + ' ÷ entry price = shares' +
      '</div>' +
      '<div style="font-size:0.68rem;color:var(--muted-dark);margin-top:6px;">Whole shares, so the trade value is at most ₹' + capitalDeployed.toLocaleString(undefined,{maximumFractionDigits:0}) + '.</div>';
  } else {
    // Stoploss > 0 → Risk-based: Qty = Risk per Trade ÷ Sl Points
    const slPointsExample = stopBasis === 'atr' ? stopAtrMult * 40 : 1250 * ((stopValue || 3) / 100);
    let riskExampleHtml = '';
    if (stopMode === 'pct_capital') {
      const riskPct = parseFloat(document.getElementById('bt-risk-amount')?.value) || 1.5;
      const riskAmt = capital * (riskPct / 100);
      riskExampleHtml =
        'risk per trade = capital × risk % ÷ 100<br>' +
        'example: ₹' + capital.toLocaleString() + ' × ' + riskPct + '% = ₹' + riskAmt.toLocaleString(undefined,{maximumFractionDigits:0}) + '<br>';
    } else if (stopMode === 'amount') {
      const riskAmt = fixedSlAmount > 0 ? fixedSlAmount : 0;
      riskExampleHtml =
        'risk per trade = fixed amount<br>' +
        'example: ₹' + riskAmt.toLocaleString(undefined,{maximumFractionDigits:0}) + '<br>';
    }
    qtyHtml =
      '<div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:6px;"><strong>Mode: Risk-based</strong></div>' +
      '<div style="font-size:0.72rem;color:var(--muted-dark);">Size by risk ÷ stop distance.</div>' +
      '<div style="font-size:0.72rem;color:var(--text);font-family:monospace;margin-top:6px;">' +
      (stopBasis === 'atr'
        ? 'sl points = ' + stopAtrMult + ' × ATR(14)<br>example: ATR ₹40 → ₹' + slPointsExample.toLocaleString(undefined,{maximumFractionDigits:1}) + ' per share<br>'
        : 'sl points = entry price × stop-loss % ÷ 100<br>example: ₹1250 × ' + (stopValue || 3) + '% = ₹' + slPointsExample.toLocaleString(undefined,{maximumFractionDigits:1}) + ' per share<br>') +
      riskExampleHtml +
      'shares = risk per trade ÷ sl points<br>' +
      'shares capped at ₹' + capitalDeployed.toLocaleString(undefined,{maximumFractionDigits:0}) + ' ÷ entry price<br>' +
      '</div>' +
      '<div style="font-size:0.68rem;color:var(--muted-dark);margin-top:6px;"><strong>Capping note:</strong> if risk-based shares exceed the Capital/Trade cap (₹' + capitalDeployed.toLocaleString(undefined,{maximumFractionDigits:0}) + ' ÷ entry price), shares are capped. The stop stays where it is, so the actual risk on that trade is smaller.</div>' +
      '<div style="font-size:0.68rem;color:var(--muted-dark);margin-top:6px;">Skips the trade if not even one whole share fits in the cap or in available cash.</div>';
  }
  // ---- Capital / trade (always shown) ----
  qtyHtml +=
    '<div style="font-size:0.72rem;color:var(--muted-dark);margin-top:10px;"><strong>Capital / trade: ₹' + capitalDeployed.toLocaleString(undefined,{maximumFractionDigits:0}) + '</strong></div>' +
    '<div style="font-size:0.72rem;color:var(--muted-dark);">' +
    (capitalPerTrade && capitalPerTrade > 0
      ? 'Capital/Trade override: the most any one position can cost.'
      : (btEngineSettings().compound
          ? 'Compound = current equity ÷ max concurrent (₹' + capitalDeployed.toLocaleString(undefined,{maximumFractionDigits:0}) + ' at the start, grows or shrinks with equity).'
          : 'Auto = Initial capital ÷ max concurrent: the most any one position can cost.')) +
    '</div>';
  // Share type note (Indian vs US)
  qtyHtml +=
    '<div style="font-size:0.68rem;color:var(--muted-dark);margin-top:6px;">' +
    (isIndian ? 'Indian market: whole shares only.' : 'US market: fractional shares allowed.') +
    '</div>';
  html += qtyHtml;

  // ---- 3) Stop Loss Method ----
  let stopHtml = '';
  if (stopBasis === 'none') {
    stopHtml =
      '<div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:6px;"><strong>No stop-loss</strong></div>' +
      '<div style="font-size:0.72rem;color:var(--muted-dark);">No stop-loss exit. The trailing stop (if on), trend-break (if on) and take-profit still apply.</div>' +
      '';
  } else if (stopBasis === 'atr') {
    stopHtml =
      '<div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:6px;"><strong>ATR stop</strong></div>' +
      '<div style="font-size:0.72rem;color:var(--muted-dark);">Exit at stop price if the low trades at or below it (at the open if it gaps below).</div>' +
      '<div style="font-size:0.72rem;color:var(--text);font-family:monospace;margin-top:6px;">' +
      'stop price = entry price − ' + stopAtrMult + ' × ATR(14)<br>' +
      'ATR from the signal day (Wilder)<br>' +
      'example: entry ₹1000, ATR ₹40 → stop ₹' + (1000 - stopAtrMult * 40).toLocaleString(undefined,{maximumFractionDigits:0}) +
      '</div>';
  } else {
    stopHtml =
      '<div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:6px;"><strong>Fixed % below entry</strong></div>' +
      '<div style="font-size:0.72rem;color:var(--muted-dark);">Exit at stop price if today&#8217;s low trades at or below it.</div>' +
      '<div style="font-size:0.72rem;color:var(--text);font-family:monospace;margin-top:6px;">' +
      'stop price = entry price × (1 − stop-loss % ÷ 100)<br>' +
      'current stop-loss: ' + stopValue.toFixed(2) + '%<br>' +
      'example: entry ₹1000, 8% stop → stop price ₹920' +
      '</div>';
  }
  // Trailing stop (appended to stop loss block)
  const trailingMode = document.getElementById('bt-trailing-mode').value;
  if (trailingMode === 'none') {
    stopHtml +=
      '<div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--border);"><div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:6px;"><strong>No trailing stop</strong></div>' +
      '<div style="font-size:0.72rem;color:var(--muted-dark);">Stop price stays fixed at entry; no upward trailing.</div></div>';
  } else if (trailingMode === 'atr') {
    const tm = parseFloat(document.getElementById('bt-trailing-atr-mult')?.value) || 3;
    stopHtml +=
      '<div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--border);"><div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:6px;"><strong>ATR trailing stop (Chandelier)</strong></div>' +
      '<div style="font-size:0.72rem;color:var(--muted-dark);">Trails ' + tm + ' × ATR(14) below the highest close since entry, recalculated each day, effective next day.</div>' +
      '<div style="font-size:0.72rem;color:var(--text);font-family:monospace;margin-top:6px;">' +
      'trail = highest close − ' + tm + ' × ATR(14)<br>' +
      'ratchets up only; the higher of stop and trail is used' +
      '</div></div>';
  } else if (trailingMode === 'pct') {
    const trailPct = parseFloat(document.getElementById('bt-trailing-pct')?.value) || 10;
    stopHtml +=
      '<div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--border);"><div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:6px;"><strong>Fixed % trailing stop</strong></div>' +
      '<div style="font-size:0.72rem;color:var(--muted-dark);">Stop trails up as price makes new highs, using ' + trailPct.toFixed(1) + '% below the high-since-entry.</div>' +
      '<div style="font-size:0.72rem;color:var(--text);font-family:monospace;margin-top:6px;">' +
      'trail = highest close × (1 − ' + trailPct.toFixed(1) + '% ÷ 100)<br>' +
      'stop price ratchets up only; never trails down' +
      '</div></div>';
  }
  html += stopHtml;

  // ---- 4) Target Method ----
  let targetHtml = '';
  if (takeProfit != null) {
    targetHtml =
      '<div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:6px;"><strong>Fixed % above entry</strong></div>' +
      '<div style="font-size:0.72rem;color:var(--muted-dark);">Exit at target price if today&#8217;s high trades at or above it.</div>' +
      '<div style="font-size:0.72rem;color:var(--text);font-family:monospace;margin-top:6px;">' +
      'target price = entry price × (1 + take-profit % ÷ 100)<br>' +
      'current take-profit: ' + takeProfit.toFixed(1) + '%<br>' +
      'example: entry ₹1000, 20% target → target ₹1200' +
      '</div>';
  } else {
    let trailNote = 'Position can only exit via stop-loss, trailing stop, trend-break, max hold, or end of history.';
    if (stopBasis === 'none' && (document.getElementById('bt-trailing-mode')?.value || 'none') === 'none' && btEngineSettings().trend_break_lookback <= 0 && btEngineSettings().max_hold_days <= 0) {
      trailNote = 'Warning: no stop, no trailing stop, no trend-break and no target — positions are held until the end of the test.';
    }
    targetHtml =
      '<div style="font-size:0.72rem;color:var(--muted-dark);margin-bottom:6px;"><strong>No profit target</strong></div>' +
      '<div style="font-size:0.72rem;color:var(--muted-dark);">Take-profit % is blank, so no target exit is used.</div>' +
      '<div style="font-size:0.68rem;color:var(--muted-dark);margin-top:6px;">' + trailNote + '</div>';
  }
  html += targetHtml;

  // ---- 5) Other exits & engine settings ----
  const es = btEngineSettings();
  const rankTxt = es.rank_by === 'rvol' ? 'highest relative volume (vs 20-day average) first'
    : (es.rank_by === 'none' ? 'alphabetical order (no ranking)' : 'highest relative strength vs benchmark first');
  html +=
    '<div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--border);font-size:0.72rem;color:var(--muted-dark);">' +
    '<div style="margin-bottom:4px;"><strong>Trend-break:</strong> ' +
    (es.trend_break_lookback > 0
      ? 'exit at the close when it closes below the lowest low of the previous ' + es.trend_break_lookback + ' days.'
      : 'off.') + '</div>' +
    '<div style="margin-bottom:4px;"><strong>Max hold:</strong> ' +
    (es.max_hold_days > 0 ? 'sell at the close after ' + es.max_hold_days + ' trading days.' : 'off.') + '</div>' +
    '<div style="margin-bottom:4px;"><strong>Universe:</strong> ' +
    (es.universe_file ? es.universe_file.replace(/\.csv$/i, '') + ' (symbol list).' : 'market default.') + '</div>' +
    '<div style="margin-bottom:4px;"><strong>Ranking:</strong> when more signals fire than free slots, ' + rankTxt + '.</div>' +
    '<div style="margin-bottom:4px;"><strong>Buy limit:</strong> ' +
    (es.buy_limit > 0 ? 'at most ' + es.buy_limit + ' new buy' + (es.buy_limit > 1 ? 's' : '') + ' a day, best ranked first.' : 'no limit.') + '</div>' +
    '<div style="margin-bottom:4px;"><strong>Skip profit booking days:</strong> ' +
    (es.skip_profit_days ? 'no new buys on a day a trade closes in profit; buys resume the next day.' : 'off.') + '</div>' +
    '<div style="margin-bottom:4px;"><strong>Re-entry cooldown:</strong> ' +
    (es.reentry_cooldown_days > 1 ? es.reentry_cooldown_days + ' trading days after an exit.' : 'can re-buy the next day.') + '</div>' +
    '<div style="margin-bottom:4px;"><strong>Position size:</strong> ' +
    (es.compound ? 'current equity ÷ max concurrent (compounds).' : 'initial capital ÷ max concurrent (fixed).') +
    (capitalPerTrade && capitalPerTrade > 0 ? ' Capital/Trade override wins.' : '') + '</div>' +
    '<div><strong>Split check:</strong> ' + (es.check_splits ? 'on (slow).' : 'off.') + '</div>' +
    '</div>';

  container.innerHTML = html;
}

// Backtest Universe dropdown: every symbol list CSV (GET /symbol-lists).
// There is no Market dropdown any more: the (hidden) bt-market follows the
// list picked here (btMarketForUniverse). A value set before the list loads
// is kept and applied once the options exist.
function btMarketForUniverse(file) {
  const all = marketsLists || [];
  const scannable = all.filter(m => m.showInScanners !== false);
  const f = String(file || '').toLowerCase();
  const own = scannable.find(m => String(m.universe || '').toLowerCase() === f)
           || all.find(m => String(m.universe || '').toLowerCase() === f);
  if (own) return own.name;
  const us = /^(sp|us[_-]|nasdaq|russell|dow|nyse)/i.test(f);
  const byCountry = scannable.find(m => String(m.country || '').toLowerCase() === (us ? 'us' : 'india'));
  return byCountry ? byCountry.name : '';
}

function btUniverseOfMarket(market) {
  const m = (marketsLists || []).find(x => x.name === market);
  return m ? (m.universe || '') : '';
}

function setBtUniverse(file) {
  const sel = document.getElementById('bt-universe');
  if (!sel) return;
  const mSel = document.getElementById('bt-market');
  if (!file) file = btUniverseOfMarket(mSel ? mSel.value : '');  // old runs: the market's own list
  sel.dataset.want = file || '';
  if (!file) return;
  if (![...sel.options].some(o => o.value === file)) {
    const o = document.createElement('option');
    o.value = file;
    o.textContent = file.replace(/\.csv$/i, '');
    sel.appendChild(o);
  }
  sel.value = file;
  syncBtMarketToUniverse(false);
}

// Point the hidden market at the picked list. fire=true runs the market's
// change handlers (criteria, last run for this market) like a user pick did.
function syncBtMarketToUniverse(fire) {
  const sel = document.getElementById('bt-universe');
  const mSel = document.getElementById('bt-market');
  if (!sel || !mSel || !sel.value) return;
  const mk = btMarketForUniverse(sel.value);
  if (!mk || mk === mSel.value) return;
  if (![...mSel.options].some(o => o.value === mk)) {
    const o = document.createElement('option'); o.value = mk; o.textContent = mk; mSel.appendChild(o);
  }
  mSel.value = mk;
  if (fire) mSel.dispatchEvent(new Event('change'));
}

async function loadBtUniverseOptions() {
  const sel = document.getElementById('bt-universe');
  if (!sel) return;
  if (!sel.dataset.wired) {
    sel.dataset.wired = '1';
    sel.addEventListener('change', () => { sel.dataset.want = sel.value; syncBtMarketToUniverse(true); });
  }
  try {
    const res = await fetch('/symbol-lists');
    const data = await res.json();
    const lists = (data && data.ok && Array.isArray(data.lists)) ? data.lists : [];
    const mSel = document.getElementById('bt-market');
    const want = sel.dataset.want || sel.value || btUniverseOfMarket(mSel ? mSel.value : '');
    sel.innerHTML = '';
    // Lists used by a Markets tab first, named after the tab.
    const used = [], rest = [];
    for (const l of lists) {
      const tabs = (marketsLists || []).filter(m => m.showInScanners !== false && String(m.universe || '').toLowerCase() === String(l.file).toLowerCase()).map(m => m.name);
      (tabs.length ? used : rest).push({ l, tabs });
    }
    for (const { l, tabs } of used.concat(rest)) {
      const o = document.createElement('option');
      o.value = l.file;
      o.textContent = l.name + (l.count ? ' (' + l.count + ')' : '') + (tabs.length ? ' · ' + tabs.join(', ') : '');
      sel.appendChild(o);
    }
    setBtUniverse(want);
  } catch (e) {
    // Leave the dropdown as it is.
  }
}

// Kept as alias for any external callers that still reference updateScannerLogic / updateMethodDisplays.
function updateScannerLogic(scanName) { updateSidebar(); }
function updateMethodDisplays() { updateSidebar(); }

function runBacktest() {
  const market = document.getElementById('bt-market').value;
  const scan = document.getElementById('bt-scan').value;
  const startDate = document.getElementById('bt-start-date').value;
  const endDate = document.getElementById('bt-end-date').value;
  const capital = parseFloat(document.getElementById('bt-capital').value) || 100000;
  // Stop: basis (pct / atr / none) is separate from Risk/Trade (sizing).
  const stopBasis = btStopBasis();
  const riskType = document.getElementById('bt-stop-loss-type').value;   // none / pct_capital / amount
  // Engine stop_loss_mode: "none" = no stop; otherwise the risk type, with
  // Risk/Trade None mapped to "pct" (stop on, equal-weight sizing).
  const stopLossMode = stopBasis === 'none' ? 'none' : (riskType === 'none' ? 'pct' : riskType);
  const stopLossRaw = parseFloat(document.getElementById('bt-stop-loss-value').value);
  const stopLossValue = (stopBasis === 'pct' && stopLossRaw > 0) ? stopLossRaw : null;
  const stopAtrMult = stopBasis === 'atr' ? parseFloat(document.getElementById('bt-stop-atr-mult').value) : null;
  const stopBoxAtr = stopBasis === 'box' ? Math.max(0, parseFloat(document.getElementById('bt-stop-box-atr')?.value) || 0) : null;
  if (stopBasis === 'box' && scan !== 'Follow The Leaders') {
    setBacktestStatus('Stop type Box low works with the Follow The Leaders scan only.', '#e34948');
    return;
  }
  const entryAtClose = (document.getElementById('bt-entry')?.value || 'open') === 'close';
  const entryAtTrigger = (document.getElementById('bt-entry')?.value || 'open') === 'trigger';
  const takeProfitInput = document.getElementById('bt-take-profit').value;
  const takeProfit = takeProfitInput ? parseFloat(takeProfitInput) : null;
  const maxConcurrent = parseInt(document.getElementById('bt-max-concurrent').value) || 5;
  // Sizing: risk-based only when there is a stop and Risk/Trade is set.
  const sizingMode = (stopBasis !== 'none' && riskType !== 'none') ? 'risk_based' : 'equal_weight';
  const capitalPerTradeInput = document.getElementById('bt-capital-per-trade').value;
  const capitalPerTrade = capitalPerTradeInput ? parseFloat(capitalPerTradeInput) : null;
  const trailingStopMode = document.getElementById('bt-trailing-mode').value;
  const trailingPct = parseFloat(document.getElementById('bt-trailing-pct')?.value);
  const trailingAtrMult = parseFloat(document.getElementById('bt-trailing-atr-mult')?.value);
  const slippageEl = document.getElementById('bt-slippage');
  const slippagePct = slippageEl && slippageEl.checked ? (parseFloat(document.getElementById('bt-slippage-pct').value) || 0) : 0;
  const chargesEl = document.getElementById('bt-charges');
  const chargesPct = chargesEl && chargesEl.checked ? 0.10 : 0;
  const slippageBpsEl = document.getElementById('bt-slippage-bps');
  const slippageBps = slippageBpsEl && slippageBpsEl.checked ? (parseFloat(document.getElementById('bt-slippage-bps-val').value) || 0) : 0;

  if (!market || !scan || !startDate || !endDate) {
    setBacktestStatus('Please fill in all required fields.', '#e34948');
    return;
  }

  // Hide empty state, show results placeholder
  const empty = document.getElementById('bt-empty');
  const results = document.getElementById('bt-results');
  if (empty) empty.style.display = 'none';
  if (results) results.style.display = 'block';
  setBacktestStatus('Running backtest for ' + scan + '…', '#888');

  const modal = document.getElementById('btProgressModal');
  const stepText = document.getElementById('bt-step-text');
  const percentEl = document.getElementById('bt-percent');
  const barEl = document.getElementById('bt-progress-bar');
  const closeBtn = document.getElementById('bt-close-btn');
  const outputEl = document.getElementById('bt-output');

  if (modal) {
    stepText.textContent = 'Starting…';
    percentEl.textContent = '0%';
    barEl.style.width = '0%';
    barEl.className = 'progress-bar';
    outputEl.textContent = '';
    outputEl.classList.remove('show');
    closeBtn.style.display = 'none';
    modal.classList.add('open');
  }

  const btn = document.getElementById('bt-run-btn');
  if (btn) { btn.disabled = true; btn.textContent = 'Running…'; }

  const payload = {
    market, scan, start_date: startDate, end_date: endDate,
    initial_capital: capital, stop_loss_mode: stopLossMode, stop_loss_value: stopLossValue,
    take_profit_pct: takeProfit, max_concurrent: maxConcurrent,
    sizing_mode: sizingMode, capital_per_trade: capitalPerTrade,
    entry_at_close: entryAtClose,
    entry_at_trigger: entryAtTrigger,
    stop_basis: stopBasis === 'atr' ? 'atr' : (stopBasis === 'box' ? 'box' : 'pct'),
    stop_atr_mult: stopAtrMult,
    stop_box_atr: stopBoxAtr,
    trailing_stop_mode: trailingStopMode,
    trailing_stop_pct: (trailingStopMode === 'pct' && trailingPct > 0) ? trailingPct : null,
    trailing_atr_mult: (trailingStopMode === 'atr' && trailingAtrMult > 0) ? trailingAtrMult : null,
    atr_period: 14,
    ...btEngineSettings(),
    slippage_pct: slippagePct,
    charges_pct: chargesPct,
    slippage_bps: slippageBps,
    scan_criteria: getBacktestCriteriaParams(),
  };
  // Send risk amount when Risk/Trade is set and there is a stop.
  // For "pct_capital" it's the risk % of capital (e.g. 1.5), for "amount" it's the fixed rupee (e.g. 2500).
  if (sizingMode === 'risk_based') {
    const riskEl = document.getElementById('bt-risk-amount');
    const riskAmt = riskEl ? (parseFloat(riskEl.value) || 0) : 0;
    if (riskAmt > 0) payload.risk_amount = riskAmt;
  }

  fetch('/run-backtest', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
    .then(res => res.json())
    .then(result => {
      if (!result.ok || !result.job_id) {
        stepText.textContent = 'Failed to start: ' + (result.error || 'unknown error');
        barEl.className = 'progress-bar error';
        closeBtn.style.display = 'inline-block';
        if (btn) { btn.disabled = false; btn.textContent = 'Run Backtest'; }
        setBacktestStatus('Failed to start backtest: ' + (result.error || 'unknown error'), '#e34948');
        return;
      }
      pollBacktestStatus(result.job_id);
    })
    .catch(e => {
      stepText.textContent = 'Error: ' + e.message;
      barEl.className = 'progress-bar error';
      closeBtn.style.display = 'inline-block';
      if (btn) { btn.disabled = false; btn.textContent = 'Run Backtest'; }
      setBacktestStatus('Error: ' + e.message, '#e34948');
    });
}

// ============ Backtest Scan Criteria ============

let btScanCriteria = {};  // { market: { scan: { param: value } } } — from GET /scan-criteria
let pendingBacktestCriteria = null;  // criteria to apply after render (from localStorage/library)

async function fetchBacktestCriteria(market) {
  try {
    const res = await fetch(`/scan-criteria?market=${encodeURIComponent(market)}`);
    const result = await res.json();
    if (result.ok && result.criteria) {
      btScanCriteria[market] = result.criteria || {};
    } else {
      btScanCriteria[market] = {};
    }
  } catch (e) {
    console.error('Failed to fetch backtest scan criteria:', e);
    btScanCriteria[market] = {};
  }
  renderBacktestCriteria(document.getElementById('bt-scan') ? document.getElementById('bt-scan').value : '');
}

function renderBacktestCriteria(scanName) {
  const list = document.getElementById('bt-criteria-list');
  const empty = document.getElementById('bt-criteria-empty');
  const sourceBadge = document.getElementById('bt-criteria-source');
  const market = document.getElementById('bt-market') ? document.getElementById('bt-market').value : '';

  if (!list) return;
  list.innerHTML = '';

  const defaults = SCAN_CRITERIA_DEFAULTS[scanName];
  if (!defaults) {
    list.style.display = 'none';
    if (empty) empty.style.display = 'block';
    if (sourceBadge) { sourceBadge.textContent = '(no criteria)'; sourceBadge.style.color = 'var(--muted-dark)'; }
    return;
  }

  const params = Object.keys(defaults);
  if (params.length === 0) {
    list.style.display = 'none';
    if (empty) empty.style.display = 'block';
    return;
  }

  list.style.display = 'flex';
  if (empty) empty.style.display = 'none';

  const saved = btScanCriteria[market]?.[scanName] || {};
  const hasSaved = Object.keys(saved).length > 0;

  if (sourceBadge) {
    sourceBadge.textContent = hasSaved ? '(saved criteria)' : '(using defaults)';
    sourceBadge.style.color = hasSaved ? 'var(--chart-up)' : 'var(--accent)';
  }

  for (const param of params) {
    const def = defaults[param];
    const value = saved[param] !== undefined ? saved[param] : def.default;
    const hint = def.hint || '';

    const item = document.createElement('div');
    item.style.display = 'flex';
    item.style.flexDirection = 'column';
    item.style.gap = '6px';
    item.style.minWidth = '110px';
    item.style.flex = '1';

    const label = document.createElement('label');
    label.className = 'ctl-label';
    label.textContent = param.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase());

    const input = document.createElement('input');
    input.type = 'number';
    input.step = def.type === 'int' ? '1' : '0.1';
    input.value = value;
    input.id = 'bt-crit-' + param;
    input.style.width = '100%';
    input.style.padding = '6px 8px';
    input.style.fontSize = '0.875rem';
    input.style.background = 'var(--bg)';
    input.style.border = '1px solid var(--border)';
    input.style.borderRadius = '4px';
    input.style.color = 'var(--text)';
    input.title = hint;

    item.appendChild(label);
    item.appendChild(input);
    list.appendChild(item);
  }

  // Apply pending criteria from localStorage/library (overrides defaults/saved).
  if (pendingBacktestCriteria) {
    for (const [param, value] of Object.entries(pendingBacktestCriteria)) {
      const el = document.getElementById('bt-crit-' + param);
      if (el) el.value = value;
    }
    pendingBacktestCriteria = null;
  }
}

function getBacktestCriteriaParams() {
  const scan = document.getElementById('bt-scan') ? document.getElementById('bt-scan').value : '';
  const defaults = SCAN_CRITERIA_DEFAULTS[scan];
  if (!defaults) return {};
  const params = {};
  for (const param of Object.keys(defaults)) {
    const el = document.getElementById('bt-crit-' + param);
    if (el) {
      const v = parseFloat(el.value);
      if (!isNaN(v)) params[param] = v;
    }
  }
  return params;
}

function pollBacktestStatus(jobId) {
  const stepText = document.getElementById('bt-step-text');
  const percentEl = document.getElementById('bt-percent');
  const barEl = document.getElementById('bt-progress-bar');
  const outputEl = document.getElementById('bt-output');
  const closeBtn = document.getElementById('bt-close-btn');
  const modal = document.getElementById('btProgressModal');
  const btn = document.getElementById('bt-run-btn');

  btPollTimer = setInterval(() => {
    fetch('/backtest-status/' + jobId)
      .then(res => res.json())
      .then(result => {
        if (!result.ok) {
          stepText.textContent = 'Error fetching status.';
          barEl.className = 'progress-bar error';
          closeBtn.style.display = 'inline-block';
          clearInterval(btPollTimer);
          btPollTimer = null;
          if (btn) { btn.disabled = false; btn.textContent = 'Run Backtest'; }
          return;
        }

        const status = result.status || 'running';
        const step = result.step || '';
        const percent = result.percent || 0;

        stepText.textContent = step || (status === 'running' ? 'Running…' : 'Done');
        percentEl.textContent = percent + '%';
        barEl.style.width = percent + '%';

        const done = status === 'completed';
        const failed = status === 'failed' || status === 'error';

        if (done || failed) {
          barEl.className = 'progress-bar ' + (done ? 'done' : 'error');
          if (failed) {
            stepText.textContent = 'Failed: ' + (result.error || '');
            setBacktestStatus('Backtest failed: ' + (result.error || 'unknown error'), '#e34948');
            if (result.error) {
              outputEl.textContent = 'ERROR: ' + result.error;
              outputEl.classList.add('show');
            }
          }
          closeBtn.style.display = 'inline-block';
          clearInterval(btPollTimer);
          btPollTimer = null;

          if (done) {
            // Fetch full result
            fetch('/backtest-result/' + jobId)
              .then(res => res.json())
              .then(data => {
                if (data.ok && data.result) {
                  const results = document.getElementById('bt-results');
                  const empty = document.getElementById('bt-empty');
                  if (results) results.style.display = 'flex';
                  if (empty) empty.style.display = 'none';
                  renderBacktestResults(data.result);
                  setBacktestStatus('Backtest done (' + jobId + ')', '#1baf7a');
                } else {
                  setBacktestStatus('No result data available.', '#e34948');
                }
                if (btn) { btn.disabled = false; btn.textContent = 'Run Backtest'; }
              })
              .catch(e => {
                setBacktestStatus('Error loading result: ' + e.message, '#e34948');
                if (btn) { btn.disabled = false; btn.textContent = 'Run Backtest'; }
              });
          } else {
            if (btn) { btn.disabled = false; btn.textContent = 'Run Backtest'; }
          }
        }
      })
      .catch(e => {
        console.error('Backtest status poll error:', e);
        clearInterval(btPollTimer);
        btPollTimer = null;
        stepText.textContent = 'Polling error.';
        barEl.className = 'progress-bar error';
        closeBtn.style.display = 'inline-block';
        if (btn) { btn.disabled = false; btn.textContent = 'Run Backtest'; }
      });
  }, 2500);
}

function closeBacktestProgress() {
  const modal = document.getElementById('btProgressModal');
  if (modal) modal.classList.remove('open');
  if (btPollTimer) {
    clearInterval(btPollTimer);
    btPollTimer = null;
  }
}

document.getElementById('btProgressModal')?.addEventListener('click', e => {
  if (e.target === document.getElementById('btProgressModal')) {
    closeBacktestProgress();
  }
});

function setBacktestStatus(msg, color) {
  const el = document.getElementById('bt-status');
  if (el) {
    el.textContent = msg;
    el.style.color = color || '#e34948';
  }
}

function renderBacktestResults(result) {
  // Keep the gross (no-cost) result so slippage/charges can be recomputed
  // dynamically without re-running the scan.
  lastBacktestResult = result;

  // Effective slippage: use the saved value on first render, then the UI input.
  const slippageEl = document.getElementById('bt-slippage');
  const slippageInput = document.getElementById('bt-slippage-pct');
  const savedPct = result.slippage_pct != null ? parseFloat(result.slippage_pct) : 0;
  const uiPct = slippageEl && slippageEl.checked ? (parseFloat(slippageInput ? slippageInput.value : '0') || 0) : 0;
  const pct = slippageEl && slippageEl.checked ? uiPct : savedPct;

  // Effective charges: use the saved value on first render, then the UI checkbox.
  const chargesEl = document.getElementById('bt-charges');
  const chargesSaved = result.charges_pct != null ? parseFloat(result.charges_pct) : 0;
  const chargesPct = chargesEl && chargesEl.checked ? chargesSaved : 0;

  renderNetResult(pct, chargesPct);
}

// ============ Scan Library ============

async function _getCsrfToken() {
  try {
    const res = await fetch('/csrf-token');
    const json = await res.json();
    return json.csrf_token || '';
  } catch (e) {
    return '';
  }
}

function closeLibraryModal() {
  const modal = document.getElementById('libraryModal');
  if (modal) modal.classList.remove('open');
}

function saveScanToLibrary() {
  const nameInput = document.getElementById('bt-save-name');
  const name = (nameInput && nameInput.value.trim()) || '';
  if (!name) {
    const entered = prompt('Enter a name to save this scan:');
    if (!entered) return;
    if (nameInput) nameInput.value = entered;
  }

  const marketSel = document.getElementById('bt-market');
  const scanSel = document.getElementById('bt-scan');
  const result = lastBacktestResult;
  if (!result) {
    showToast('No backtest result to save. Run a backtest first.', 'error');
    return;
  }

  const params = {
    market: marketSel ? marketSel.value : '',
    scan: scanSel ? scanSel.value : '',
    start_date: document.getElementById('bt-start-date')?.value || '',
    end_date: document.getElementById('bt-end-date')?.value || '',
    initial_capital: parseFloat(document.getElementById('bt-capital')?.value) || 0,
    stop_loss_type: document.getElementById('bt-stop-loss-type')?.value || 'pct_capital',
    stop_loss_mode: document.getElementById('bt-stop-loss-type')?.value || 'pct_capital',
    stop_loss_value: parseFloat(document.getElementById('bt-stop-loss-value')?.value) || 0,
    stop_basis: document.getElementById('bt-stop-basis')?.value || 'pct',
    stop_atr_mult: parseFloat(document.getElementById('bt-stop-atr-mult')?.value) || null,
    stop_box_atr: parseFloat(document.getElementById('bt-stop-box-atr')?.value) || 0,
    entry: document.getElementById('bt-entry')?.value || 'open',
    trailing_pct: parseFloat(document.getElementById('bt-trailing-pct')?.value) || null,
    trailing_atr_mult: parseFloat(document.getElementById('bt-trailing-atr-mult')?.value) || null,
    ...btEngineSettings(),
    risk_amount: parseFloat(document.getElementById('bt-risk-amount')?.value) || null,
    take_profit_pct: document.getElementById('bt-take-profit')?.value ? parseFloat(document.getElementById('bt-take-profit').value) : null,
    max_concurrent: parseInt(document.getElementById('bt-max-concurrent')?.value) || 5,
    // Sizing mode derived from stop-loss %: 0 → equal_weight, > 0 → risk_based.
    sizing_mode: (btStopBasis() !== 'none' && (document.getElementById('bt-stop-loss-type')?.value || 'none') !== 'none') ? 'risk_based' : 'equal_weight',
    capital_per_trade: document.getElementById('bt-capital-per-trade')?.value ? parseFloat(document.getElementById('bt-capital-per-trade').value) : null,
    trailing_stop_mode: document.getElementById('bt-trailing-mode')?.value || 'none',
    atr_period: parseInt(document.getElementById('bt-atr-period')?.value) || 14,
    atr_multiplier: parseFloat(document.getElementById('bt-atr-multiplier')?.value) || 3.0,
    slippage_pct: parseFloat(document.getElementById('bt-slippage-pct')?.value) || 0,
    charges_pct: parseFloat(document.getElementById('bt-charges-pct')?.value) || 0,
    scan_criteria: getBacktestCriteriaParams(),
  };

  const payload = {
    name: (nameInput && nameInput.value.trim()) || '',
    market: params.market,
    scan: params.scan,
    start_date: params.start_date,
    end_date: params.end_date,
    params,
    result,
  };

  _getCsrfToken().then(token => {
    fetch('/library/save', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRF-Token': token,
      },
      body: JSON.stringify(payload),
    })
      .then(res => res.json())
      .then(data => {
        if (data.ok) {
          if (nameInput) nameInput.value = '';
          showToast('Scan saved to library: ' + (data.name || name), 'success');
        } else {
          showToast('Save failed: ' + (data.error || 'unknown error'), 'error');
        }
      })
      .catch(e => showToast('Save error: ' + e.message, 'error'));
  });
}

function openLibraryModal() {
  const modal = document.getElementById('libraryModal');
  const emptyEl = document.getElementById('library-list-empty');
  const tableEl = document.getElementById('library-list-table');
  const bodyEl = document.getElementById('library-list-body');
  if (!modal || !emptyEl || !tableEl || !bodyEl) return;
  fetch('/library/list')
    .then(res => res.json())
    .then(data => {
      if (!data.ok) {
        emptyEl.textContent = 'Failed to load library.';
        emptyEl.style.display = '';
        tableEl.style.display = 'none';
        modal.classList.add('open');
        return;
      }
      const scans = data.scans || [];
      if (scans.length === 0) {
        emptyEl.textContent = 'No saved scans yet. Run a backtest and click "Save Scan" to add one.';
        emptyEl.style.display = '';
        tableEl.style.display = 'none';
      } else {
        emptyEl.style.display = 'none';
        let html = '<thead><tr><th style="text-align:left;padding:6px;border-bottom:1px solid var(--border);color:var(--muted-dark);min-width:180px;">Name</th><th style="text-align:left;padding:6px;border-bottom:1px solid var(--border);color:var(--muted-dark);min-width:100px;">Market</th><th style="text-align:left;padding:6px;border-bottom:1px solid var(--border);color:var(--muted-dark);min-width:100px;">Scan</th><th style="text-align:left;padding:6px;border-bottom:1px solid var(--border);color:var(--muted-dark);min-width:140px;">Saved</th><th style="text-align:right;padding:6px;border-bottom:1px solid var(--border);color:var(--muted-dark);min-width:100px;">Actions</th></tr></thead><tbody>';
        scans.forEach(s => {
          const date = s.created_at ? new Date(s.created_at).toLocaleString() : '';
          const idEsc = (s.id || '').replace(/'/g, "\\'");
          html += '<tr>' +
            '<td style="padding:6px;border-bottom:1px solid var(--border);font-size:0.78rem;white-space:nowrap;min-width:180px;">' + escapeHtml(s.name || '') + '</td>' +
            '<td style="padding:6px;border-bottom:1px solid var(--border);font-size:0.78rem;color:var(--muted-dark);white-space:nowrap;min-width:100px;">' + escapeHtml(s.market || '') + '</td>' +
            '<td style="padding:6px;border-bottom:1px solid var(--border);font-size:0.78rem;color:var(--muted-dark);white-space:nowrap;min-width:100px;">' + escapeHtml(s.scan || '') + '</td>' +
            '<td style="padding:6px;border-bottom:1px solid var(--border);font-size:0.78rem;color:var(--muted-dark);white-space:nowrap;min-width:140px;">' + escapeHtml(date) + '</td>' +
            '<td style="padding:6px;border-bottom:1px solid var(--border);text-align:right;white-space:nowrap;min-width:100px;">' +
            '<div style="display:inline-flex; gap:4px;">' +
            '<button class="scan-btn" style="padding:2px 8px;font-size:0.75rem;" onclick="loadLibraryScan(\'' + idEsc + '\')">Load</button>' +
            '<button class="scan-btn" style="padding:2px 8px;font-size:0.75rem;color:#e34948;" onclick="deleteLibraryScan(\'' + idEsc + '\')">🗑</button>' +
            '</div>' +
            '</td></tr>';
        });
        html += '</tbody>';
        bodyEl.innerHTML = html;
        tableEl.style.display = '';
      }
      modal.classList.add('open');
    })
    .catch(e => { emptyEl.textContent = 'Error loading library.'; emptyEl.style.display = ''; tableEl.style.display = 'none'; modal.classList.add('open'); });
}

function loadLibraryScan(id) {
  fetch('/library/scan/' + id)
    .then(res => res.json())
    .then(data => {
      if (!data.ok || !data.scan || !data.scan.params || !data.scan.result) {
        showToast('Failed to load saved scan.', 'error');
        return;
      }
      const p = data.scan.params;
      // Populate form fields
      const setVal = (id, val) => { const el = document.getElementById(id); if (el) el.value = val; };
      setVal('bt-market', p.market);
      setVal('bt-scan', p.scan);
      setVal('bt-start-date', p.start_date);
      setVal('bt-end-date', p.end_date);
      if (p.initial_capital != null) setVal('bt-capital', p.initial_capital);
      setVal('bt-stop-loss-type', p.stop_loss_type || p.stop_loss_mode || 'pct_capital');
      setVal('bt-stop-loss-value', p.stop_loss_value);
      if (p.risk_amount != null) setVal('bt-risk-amount', p.risk_amount);
      if (p.take_profit_pct != null) setVal('bt-take-profit', p.take_profit_pct);
      if (p.max_concurrent != null) setVal('bt-max-concurrent', p.max_concurrent);
      if (p.capital_per_trade != null) setVal('bt-capital-per-trade', p.capital_per_trade);
      setVal('bt-trailing-mode', p.trailing_stop_mode);
      // Scans saved before 2026-12-10 had no entry/stop type fields: they ran
      // at the signal-day close and trailed by the Stoploss %.
      setVal('bt-entry', p.entry || 'close');
      setVal('bt-stop-basis', p.stop_basis || ((p.stop_loss_type || p.stop_loss_mode) === 'none' ? 'none' : 'pct'));
      if (p.stop_atr_mult != null) setVal('bt-stop-atr-mult', p.stop_atr_mult);
      if (p.stop_box_atr != null) setVal('bt-stop-box-atr', p.stop_box_atr);
      setVal('bt-trailing-pct', p.trailing_pct != null ? p.trailing_pct : (p.stop_loss_value || 10));
      if (p.trailing_atr_mult != null) setVal('bt-trailing-atr-mult', p.trailing_atr_mult);
      // Older scans ran with the hidden defaults: RS rank, 20-day trend-break,
      // 3-day cooldown, fixed sizing, no split check.
      setVal('bt-rank-by', p.rank_by || 'rs');
      setVal('bt-trend-break', p.trend_break_lookback != null ? p.trend_break_lookback : 20);
      setVal('bt-reentry-cooldown', p.reentry_cooldown_days != null ? p.reentry_cooldown_days : 3);
      setVal('bt-max-hold', p.max_hold_days != null ? p.max_hold_days : 0);
      setVal('bt-buy-limit', p.buy_limit != null ? p.buy_limit : 0);
      setBtUniverse(p.universe_file || '');
      setVal('bt-skip-profit', p.skip_profit_days ? 'true' : 'false');
      setVal('bt-compound', p.compound ? 'true' : 'false');
      setVal('bt-check-splits', p.check_splits ? 'true' : 'false');
      if (p.atr_period != null) setVal('bt-atr-period', p.atr_period);
      if (p.atr_multiplier != null) setVal('bt-atr-multiplier', p.atr_multiplier);
      if (p.slippage_pct != null) setVal('bt-slippage-pct', p.slippage_pct);
      if (p.charges_pct != null) setVal('bt-charges-pct', p.charges_pct);
      if (p.slippage_bps != null) setVal('bt-slippage-bps-val', p.slippage_bps);
      if (p.slippage_bps != null && p.slippage_bps > 0) {
        const el = document.getElementById('bt-slippage-bps');
        if (el) el.checked = true;
      }

      // Update sidebar from loaded values.
      updateSidebar();
      applyStopLossToggle();

      // Apply saved scan criteria to the criteria inputs. Render after setting
      // bt-market/bt-scan so renderBacktestCriteria reads the right market and
      // badge, then overlays the library's criteria values on top of defaults.
      if (p.scan_criteria && typeof p.scan_criteria === 'object') {
        pendingBacktestCriteria = p.scan_criteria;
      }
      renderBacktestCriteria(p.scan);

      // Stop-loss % is always visible now (single mode: pct).
      const trailingModeSel = document.getElementById('bt-trailing-mode');
      const trailingWrap = document.getElementById('bt-trailing-mode-wrap');

      // Render the saved result
      renderBacktestResults(data.scan.result);
      saveBacktestState();
      closeLibraryModal();
    })
    .catch(e => showToast('Load error: ' + e.message, 'error'));
}

function deleteLibraryScan(id) {
  if (!confirm('Delete this saved scan?')) return;
  _getCsrfToken().then(token => {
    fetch('/library/delete/' + id, {
      method: 'POST',
      headers: {
        'X-CSRF-Token': token,
      },
    })
      .then(res => res.json())
      .then(data => {
        if (data.ok) {
          openLibraryModal(); // refresh list
        } else {
          showToast('Delete failed: ' + (data.error || 'unknown error'), 'error');
        }
      })
      .catch(e => showToast('Delete error: ' + e.message, 'error'));
  });
}

/**
 * Recompute backtest metrics from the gross result using a given slippage %,
 * then re-render the summary cards, equity curve and trade table.
 * Called when the user changes the slippage checkbox / % after a scan.
 */
function recomputeSlippage() {
  if (!lastBacktestResult) return;
  const slippageEl = document.getElementById('bt-slippage');
  const slippageInput = document.getElementById('bt-slippage-pct');
  const slippagePct = slippageEl && slippageEl.checked ? (parseFloat(slippageInput ? slippageInput.value : '0') || 0) : 0;
  const chargesEl = document.getElementById('bt-charges');
  const chargesPct = chargesEl && chargesEl.checked ? 0.10 : 0;
  renderNetResult(slippagePct, chargesPct);
}

function renderNetResult(slippagePct, chargesPct) {
  const result = lastBacktestResult;
  if (!result) return;
  const initialCapital = result.initial_capital || 0;

  // Gross trades + equity (no slippage).
  const trades = (result.trades || []).map(t => ({
    ticker: t.ticker,
    entry_date: t.entry_date,
    exit_date: t.exit_date,
    exit_reason: t.exit_reason,
    bars_held: t.bars_held,
    entry_price: Number(t.entry_price) || 0,
    shares: Number(t.shares) || 0,
    exit_price: Number(t.exit_price) || 0,
    gross_pnl: Number(t.pnl) || 0, // gross (no slippage)
    gross_return_pct: Number(t.return_pct) || 0,
  }));
  const equityGross = result.equity_gross || result.equity || [];

  const s = slippagePct / 100.0;
  const c = chargesPct / 100.0;
  let cumSlip = 0;
  const slipByDate = {};
  trades.forEach(t => {
    t.slippage_cost = s * t.entry_price * t.shares;
    t.charges_cost = c * t.entry_price * t.shares;
    t.total_cost = t.slippage_cost + t.charges_cost;
    t.net_pnl = t.gross_pnl - t.total_cost;
    t.net_return_pct = (t.entry_price * t.shares > 0) ? (t.net_pnl / (t.entry_price * t.shares)) * 100 : 0;
    slipByDate[t.exit_date] = (slipByDate[t.exit_date] || 0) + t.total_cost;
  });

  const finalCapitalNet = initialCapital + trades.reduce((sum, t) => sum + t.net_pnl, 0);

  // Cumulative slippage by exit date (sorted).
  const dates = Object.keys(slipByDate).sort();
  let running = 0;
  const cumByDate = {};
  dates.forEach(d => { running += slipByDate[d]; cumByDate[d] = running; });

  // Net equity curve = gross equity minus cumulative slippage realized up to each date.
  const netEquity = equityGross.map(e => {
    let c = 0;
    for (const d of dates) {
      if (d <= e.date) c = cumByDate[d];
      else break;
    }
    return { date: e.date, equity: e.equity - c };
  });

  // Drawdown on net equity (% of the peak account value at that time).
  let peak = initialCapital;
  let peakDate = result.start_date || (netEquity[0] && netEquity[0].date) || '';
  let maxDd = 0;
  let ddInfo = null; // {peak, peakDate, trough, troughDate} of the max drawdown
  netEquity.forEach(e => {
    if (e.equity > peak) { peak = e.equity; peakDate = e.date; }
    const dd = peak > 0 ? (peak - e.equity) / peak * 100 : 0;
    e.drawdown = dd;
    if (dd > maxDd) { maxDd = dd; ddInfo = { peak, peakDate, trough: e.equity, troughDate: e.date }; }
  });

  // CAGR.
  const startTs = result.start_date ? new Date(result.start_date).getTime() : 0;
  const endTs = result.end_date ? new Date(result.end_date).getTime() : 0;
  const years = (endTs - startTs) / (365.25 * 24 * 3600 * 1000);
  let cagrPct = 0;
  if (years > 0 && finalCapitalNet > 0 && initialCapital > 0) {
    cagrPct = (Math.pow(finalCapitalNet / initialCapital, 1 / years) - 1) * 100;
  }

  // Sharpe from daily net equity returns.
  let sharpe = 0;
  if (netEquity.length > 1) {
    const rets = [];
    for (let i = 1; i < netEquity.length; i++) {
      rets.push((netEquity[i].equity - netEquity[i - 1].equity) / netEquity[i - 1].equity);
    }
    const mean = rets.reduce((a, b) => a + b, 0) / rets.length;
    const variance = rets.reduce((a, b) => a + Math.pow(b - mean, 2), 0) / rets.length;
    const std = Math.sqrt(variance);
    if (std > 0) sharpe = (mean / std) * Math.sqrt(252);
  }

  // Win rate / avg win / avg loss / profit factor from net pnl.
  const numTrades = trades.length;
  const totalReturnPct = initialCapital > 0 ? (finalCapitalNet / initialCapital - 1) * 100 : 0;
  const winners = trades.filter(t => t.net_pnl > 0);
  const losers = trades.filter(t => t.net_pnl <= 0);
  const winRate = numTrades ? winners.length / numTrades * 100 : 0;
  const avgWin = winners.length ? winners.reduce((a, t) => a + t.net_return_pct, 0) / winners.length : 0;
  const avgLoss = losers.length ? losers.reduce((a, t) => a + t.net_return_pct, 0) / losers.length : 0;
  const grossGain = winners.reduce((a, t) => a + t.net_pnl, 0);
  const grossLoss = Math.abs(losers.reduce((a, t) => a + t.net_pnl, 0));
  const profitFactor = grossLoss > 0 ? grossGain / grossLoss : (grossGain > 0 ? 999 : 0);
  const avgHold = numTrades ? trades.reduce((a, t) => a + (t.bars_held || 0), 0) / numTrades : 0;

  const net = {
    total_return_pct: totalReturnPct,
    cagr_pct: cagrPct,
    max_drawdown_pct: maxDd,
    max_dd_info: ddInfo,
    sharpe: sharpe,
    win_rate_pct: winRate,
    avg_win_pct: avgWin,
    avg_loss_pct: avgLoss,
    profit_factor: profitFactor,
    num_trades: numTrades,
    final_capital: finalCapitalNet,
    avg_holding_period_days: avgHold,
    equity: netEquity,
    trades: trades,
  };
  renderNetMetrics(net, slippagePct, chargesPct, result);
}

function renderNetMetrics(net, slippagePct, chargesPct, result) {
  // Show gross in parentheses when slippage or charges is on.
  const mg = result.metrics_gross || {};
  const hasSlippage = slippagePct > 0 && mg && mg.total_return_pct != null;
  const hasCharges = chargesPct > 0 && mg && mg.total_return_pct != null;
  const grossReturn = (hasSlippage || hasCharges) ? ' (gross ' + mg.total_return_pct.toFixed(2) + '%)' : '';
  const initialCapital = result.initial_capital || 0;
  const finalCapital = net.final_capital != null ? net.final_capital : initialCapital;
  const totalNetPnl = finalCapital - initialCapital;
  const numTrades = net.num_trades || 0;
  const avgPnlPerTrade = numTrades ? totalNetPnl / numTrades : 0;

  const winners = (net.trades || []).filter(t => (t.net_pnl || 0) > 0);
  const losers = (net.trades || []).filter(t => (t.net_pnl || 0) <= 0);
  const maxProfit = winners.length ? Math.max.apply(Math, winners.map(t => t.net_pnl)) : 0;
  const maxLoss = losers.length ? Math.min.apply(Math, losers.map(t => t.net_pnl)) : 0;
  const lossRatePct = 100 - (net.win_rate_pct || 0);
  const calmar = net.max_drawdown_pct != 0 ? net.total_return_pct / Math.abs(net.max_drawdown_pct) : 0;
  const rewardRisk = net.avg_loss_pct != 0 ? net.avg_win_pct / Math.abs(net.avg_loss_pct) : 0;
  const expectancy = ((net.win_rate_pct / 100) * (net.avg_win_pct || 0) + (lossRatePct / 100) * (net.avg_loss_pct || 0));

  // ---- Streak analysis from trades ----
  let maxWinStreak = 0, maxLossStreak = 0, curWin = 0, curLoss = 0;
  (net.trades || []).forEach(t => {
    const pnl = t.net_pnl || 0;
    if (pnl > 0) { curWin++; curLoss = 0; if (curWin > maxWinStreak) maxWinStreak = curWin; }
    else { curLoss++; curWin = 0; if (curLoss > maxLossStreak) maxLossStreak = curLoss; }
  });

  // ---- Duration of max DD (in days) from equity curve ----
  let maxDdDays = 0;
  let peakEq = (net.equity && net.equity[0]) ? net.equity[0].equity : 0;
  let ddStartIdx = null;
  (net.equity || []).forEach((e, i) => {
    if (e.equity > peakEq) {
      peakEq = e.equity;
      if (ddStartIdx != null) { const d = i - ddStartIdx; if (d > maxDdDays) maxDdDays = d; ddStartIdx = null; }
    } else if (e.equity < peakEq) {
      if (ddStartIdx == null) ddStartIdx = i;
    }
  });
  if (ddStartIdx != null) { const d = (net.equity || []).length - ddStartIdx; if (d > maxDdDays) maxDdDays = d; }

  // ---- Max trades in a DD ----
  // Recompute running peak per equity point, then count trades closed while equity was below peak.
  let maxTradesInDd = 0, tradesInCurDd = 0;
  let tradePeak = (net.equity && net.equity[0]) ? net.equity[0].equity : 0;
  const eqByDate = {};
  (net.equity || []).forEach(e => { eqByDate[e.date] = e.equity; });
  (net.trades || []).forEach(t => {
    // Advance tradePeak to the trade's exit date using equity curve.
    let peakSoFar = tradePeak;
    const exitEq = eqByDate[t.exit_date] != null ? eqByDate[t.exit_date] : 0;
    // Approximate: if exit equity is below the running peak, we're in a DD.
    if (exitEq < tradePeak) {
      tradesInCurDd++;
      if (tradesInCurDd > maxTradesInDd) maxTradesInDd = tradesInCurDd;
    } else {
      tradesInCurDd = 0;
      tradePeak = exitEq;
    }
  });

  // ---- % profitable days from equity curve ----
  let profDays = 0, totDays = 0;
  for (let i = 1; i < (net.equity || []).length; i++) {
    totDays++;
    if (net.equity[i].equity > net.equity[i - 1].equity) profDays++;
  }
  const pctProfDays = totDays ? (profDays / totDays * 100).toFixed(2) : 0;

  // Metric cards
  let returnText = net.total_return_pct.toFixed(2) + '%' + grossReturn;
  setMetric('bt-metric-return', returnText);
  setMetric('bt-metric-pnl', (totalNetPnl >= 0 ? '+' : '') + totalNetPnl.toFixed(2));
  setMetric('bt-metric-winrate', net.win_rate_pct.toFixed(2) + '%');
  setMetric('bt-metric-dd', (-Math.abs(net.max_drawdown_pct)).toFixed(2) + '%');
  setMetric('bt-metric-sharpe', net.sharpe.toFixed(2));

  setMetric('bt-metric-overall-profit', (totalNetPnl >= 0 ? '+' : '') + totalNetPnl.toFixed(2));
  setMetric('bt-metric-num-trades', numTrades);
  setMetric('bt-metric-avg-profit-per-trade', (avgPnlPerTrade >= 0 ? '+' : '') + avgPnlPerTrade.toFixed(2));
  setMetric('bt-metric-max-profit', (maxProfit >= 0 ? '+' : '') + maxProfit.toFixed(2));
  setMetric('bt-metric-max-loss', (maxLoss >= 0 ? '+' : '') + maxLoss.toFixed(2));
  setMetric('bt-metric-win-pct', net.win_rate_pct.toFixed(2) + '%');
  setMetric('bt-metric-loss-pct', lossRatePct.toFixed(2) + '%');
  setMetric('bt-metric-avg-win', net.avg_win_pct.toFixed(2) + '%');
  setMetric('bt-metric-avg-loss', net.avg_loss_pct.toFixed(2) + '%');
  setMetric('bt-metric-max-dd', (-Math.abs(net.max_drawdown_pct)).toFixed(2) + '%');
  setMetric('bt-metric-max-dd-duration', maxDdDays + ' days');
  // Context for max drawdown: amount, the peak it fell from, and vs starting capital.
  {
    const btMarket = result.market || (result.params && result.params.market) ||
                     ((document.getElementById('bt-market') || {}).value) || '';
    const di = net.max_dd_info;
    let note = '';
    if (di && di.peak > 0) {
      const amt = di.peak - di.trough;
      const ofStart = initialCapital > 0 ? (amt / initialCapital * 100) : 0;
      note = '−' + fmtCurrency(amt, btMarket) + ' from ' + fmtCurrency(di.peak, btMarket) + ' peak (' + di.peakDate + ' → ' + di.troughDate + ')' +
             (initialCapital > 0 ? ' · ' + ofStart.toFixed(1) + '% of ' + fmtCurrency(initialCapital, btMarket) + ' start' : '');
    }
    ['bt-metric-dd-note', 'bt-metric-max-dd-note'].forEach(id => setMetric(id, note));
  }
  setMetric('bt-metric-return-maxdd', calmar.toFixed(2));
  setMetric('bt-metric-reward-risk', rewardRisk.toFixed(2));
  setMetric('bt-metric-expectancy', expectancy.toFixed(4));
  setMetric('bt-metric-profit-factor', net.profit_factor.toFixed(2));
  setMetric('bt-metric-max-win-streak', maxWinStreak);
  setMetric('bt-metric-max-loss-streak', maxLossStreak);
  setMetric('bt-metric-max-trades-dd', maxTradesInDd);
  setMetric('bt-metric-avg-premium', '—');
  setMetric('bt-metric-avg-days', net.avg_holding_period_days != null ? net.avg_holding_period_days.toFixed(1) + ' days' : '—');
  const openPositionsCount = (result.open_positions || []).length;
  setMetric('bt-metric-open-positions', openPositionsCount);
  setMetric('bt-metric-profitable-days', pctProfDays + '%');

  const bench = result.benchmark && result.benchmark.return_pct != null
    ? result.benchmark.return_pct.toFixed(2) + '%' : '—';
  const benchSym = result.benchmark && result.benchmark.symbol ? result.benchmark.symbol : '';
  setMetric('bt-metric-benchmark', bench + (benchSym ? '  (' + benchSym + ')' : ''));

  // Fees / slippage info row
  const feesText = [];
  if (slippagePct > 0) feesText.push('Slippage ' + slippagePct.toFixed(2) + '%');
  if (chargesPct > 0) feesText.push('Charges ' + chargesPct.toFixed(2) + '%');
  setMetric('bt-fees-text', feesText.length ? feesText.join('  |  ') : '—');

  // Color metric cards based on sign
  const retEl = document.getElementById('bt-metric-return');
  if (retEl) {
    retEl.style.color = net.total_return_pct >= 0 ? 'var(--chart-up)' : 'var(--chart-down)';
    retEl.innerHTML = returnText;
  }
  const ddEl = document.getElementById('bt-metric-dd');
  if (ddEl) ddEl.style.color = 'var(--chart-down)';
  const pnlEl = document.getElementById('bt-metric-pnl');
  if (pnlEl) pnlEl.style.color = totalNetPnl >= 0 ? 'var(--chart-up)' : 'var(--chart-down)';
  const ddEl2 = document.getElementById('bt-metric-max-dd');
  if (ddEl2) ddEl2.style.color = 'var(--chart-down)';

  // Equity curve chart (net of slippage)
  drawBacktestEquityChart(net.equity || [], result.benchmark);

  // Trade list table (net pnl / return)
  const body = document.getElementById('bt-trades-body');
  if (body) {
    body.innerHTML = '';
    for (const t of net.trades) {
      const pnlClass = (t.net_pnl || 0) >= 0 ? 'var(--chart-up)' : 'var(--chart-down)';
      const row = document.createElement('tr');
      row.innerHTML =
        '<td class="text-left">' + escapeHtml(t.ticker) + '</td>' +
        '<td class="text-left">' + escapeHtml(t.entry_date) + '</td>' +
        '<td class="text-right" style="color:' + pnlClass + '">' + Number(t.entry_price).toFixed(2) + '</td>' +
        '<td class="text-right" style="color:' + pnlClass + '">' + Number(t.shares).toFixed(0) + '</td>' +
        '<td class="text-left">' + escapeHtml(t.exit_date) + '</td>' +
        '<td class="text-right" style="color:' + pnlClass + '">' + Number(t.exit_price).toFixed(2) + '</td>' +
        '<td class="text-center">' + escapeHtml(t.exit_reason) + '</td>' +
        '<td class="text-right" style="color:' + pnlClass + '">' + Number(t.net_pnl).toFixed(0) + '</td>' +
        '<td class="text-right" style="color:' + pnlClass + '">' + Number(t.net_return_pct).toFixed(2) + '%</td>' +
        '<td class="text-center">' + (t.bars_held != null ? t.bars_held : '—') + '</td>';
      body.appendChild(row);
    }
  }

  const countEl = document.getElementById('bt-trades-count');
  if (countEl) countEl.textContent = net.num_trades + ' trades';

  // ---- Open positions (still open at end of history — not force-closed) ----
  const openWrap = document.getElementById('bt-open-positions-wrap');
  const openBody = document.getElementById('bt-open-positions-body');
  const openCount = document.getElementById('bt-open-count');
  const openEmpty = document.getElementById('bt-open-positions-empty');
  const openPositions = result.open_positions || [];

  if (openWrap) {
    if (openPositions.length) {
      openWrap.style.display = '';
      if (openEmpty) openEmpty.style.display = 'none';
      if (openCount) openCount.textContent = '(' + openPositions.length + ')';
      if (openBody) {
        openBody.innerHTML = '';
        for (const p of openPositions) {
          const pnlClass = (p.unrealized_pnl || 0) >= 0 ? 'var(--chart-up)' : 'var(--chart-down)';
          const row = document.createElement('tr');
          row.innerHTML =
            '<td class="text-left">' + escapeHtml(p.ticker) + '</td>' +
            '<td class="text-left">' + escapeHtml(p.entry_date) + '</td>' +
            '<td class="text-right" style="color:' + pnlClass + '">' + Number(p.entry_price).toFixed(2) + '</td>' +
            '<td class="text-right" style="color:' + pnlClass + '">' + Number(p.shares).toFixed(0) + '</td>' +
            '<td class="text-right" style="color:' + pnlClass + '">' + Number(p.current_price).toFixed(2) + '</td>' +
            '<td class="text-right" style="color:' + pnlClass + '">' + Number(p.current_value).toFixed(2) + '</td>' +
            '<td class="text-right" style="color:' + pnlClass + '">' + Number(p.unrealized_pnl).toFixed(2) + '</td>' +
            '<td class="text-right" style="color:' + pnlClass + '">' + Number(p.unrealized_pnl_pct).toFixed(2) + '%</td>' +
            '<td class="text-center">' + (p.bars_held != null ? p.bars_held : '—') + '</td>' +
            '<td class="text-right" style="color:var(--muted-dark);font-size:0.7rem;">' + (p.stop_price != null ? Number(p.stop_price).toFixed(2) : '—') + '</td>' +
            '<td class="text-right" style="color:var(--muted-dark);font-size:0.7rem;">' + (p.target_price != null ? Number(p.target_price).toFixed(2) : '—') + '</td>';
          openBody.appendChild(row);
        }
      }
    } else {
      openWrap.style.display = '';
      if (openEmpty) openEmpty.style.display = '';
      if (openCount) openCount.textContent = '(0)';
      if (openBody) openBody.innerHTML = '';
    }
  }

  // ---- Daily P&L Heatmap ----
  renderDailyPnLHeatmap(result);
}

/**
 * Render a calendar heatmap of daily P&L from the equity curve.
 * Each cell is one trading day, colored by P&L magnitude.
 */
function renderDailyPnLHeatmap(result) {
  const wrap = document.getElementById('bt-pnl-heatmap-wrap');
  const container = document.getElementById('bt-pnl-heatmap');
  const statsEl = document.getElementById('bt-heatmap-stats');

  if (!wrap || !container) return;

  const equity = result.equity || [];
  if (!equity.length) {
    wrap.style.display = 'none';
    return;
  }
  wrap.style.display = '';

  // Compute daily P&L as day-over-day equity change.
  const dailyPnL = [];
  for (let i = 1; i < equity.length; i++) {
    const pnl = Number(equity[i].equity) - Number(equity[i - 1].equity);
    dailyPnL.push({ date: equity[i].date, pnl: pnl });
  }

  const maxAbs = Math.max(0.01, ...dailyPnL.map(d => Math.abs(d.pnl)));

  function classify(pnl) {
    if (pnl === 0) return 'zero';
    const level = Math.min(5, Math.ceil((Math.abs(pnl) / maxAbs) * 5));
    return pnl > 0 ? ('gain-' + level) : ('loss-' + level);
  }

  // Group by month.
  const months = {};
  dailyPnL.forEach(d => {
    const dt = new Date(d.date + 'T00:00:00');
    const key = dt.getFullYear() + '-' + String(dt.getMonth() + 1).padStart(2, '0');
    if (!months[key]) months[key] = [];
    months[key].push(d);
  });

  const weekdayLabels = ['M', 'T', 'W', 'T', 'F', 'S', 'S'];

  let totalPnL = 0;
  let gainDays = 0, lossDays = 0, zeroDays = 0;

  container.innerHTML = '';

  const monthsWrap = document.createElement('div');
  monthsWrap.className = 'pnl-heatmap-months';
  container.appendChild(monthsWrap);

  // Render every month in the date range (from first to last equity date),
  // leaving blank placeholder months for months with no trading days.
  if (dailyPnL.length) {
    const startDt = new Date(dailyPnL[0].date + 'T00:00:00');
    const endDt = new Date(dailyPnL[dailyPnL.length - 1].date + 'T00:00:00');

    let y = startDt.getFullYear();
    let m = 1;  // always start from January of the first year
    const endY = endDt.getFullYear();
    const endM = endDt.getMonth() + 1;

    while (y < endY || (y === endY && m <= endM)) {
      const key = y + '-' + String(m).padStart(2, '0');
      const hasData = !!months[key];

      const monthDiv = document.createElement('div');
      monthDiv.className = 'pnl-heatmap-month';

      const header = document.createElement('div');
      header.className = 'pnl-heatmap-month-header';
      header.textContent = new Date(y, m - 1, 1).toLocaleDateString('en-US', { month: 'short', year: '2-digit' });
      monthDiv.appendChild(header);

      const weekdays = document.createElement('div');
      weekdays.className = 'pnl-heatmap-weekdays';
      weekdayLabels.forEach(label => {
        const d = document.createElement('div');
        d.textContent = label;
        weekdays.appendChild(d);
      });
      monthDiv.appendChild(weekdays);

      const grid = document.createElement('div');
      grid.className = 'pnl-heatmap-grid';

      const firstDay = new Date(y, m - 1, 1);
      const daysInMonth = new Date(y, m, 0).getDate();
      const startWeekday = firstDay.getDay(); // 0=Sun .. 6=Sat
      const startIdx = (startWeekday + 6) % 7; // 0=Mon .. 6=Sun

      // Empty padding cells before month start.
      for (let i = 0; i < startIdx; i++) {
        const cell = document.createElement('div');
        cell.className = 'pnl-heatmap-cell empty';
        grid.appendChild(cell);
      }

      // Build day lookup for this month (only if data exists).
      const dayMap = {};
      if (hasData) {
        months[key].forEach(d => {
          const dayNum = new Date(d.date + 'T00:00:00').getDate();
          dayMap[dayNum] = d;
        });
      }

      for (let day = 1; day <= daysInMonth; day++) {
        const cell = document.createElement('div');
        const d = dayMap[day];
        if (d) {
          const cls = classify(d.pnl);
          cell.className = 'pnl-heatmap-cell ' + cls + ' tooltip';
          cell.setAttribute('data-tip', d.date + ': ' + d.pnl.toFixed(2));
          totalPnL += d.pnl;
          if (d.pnl > 0) gainDays++;
          else if (d.pnl < 0) lossDays++;
          else zeroDays++;
        } else {
          cell.className = 'pnl-heatmap-cell empty';
        }
        grid.appendChild(cell);
      }

      monthDiv.appendChild(grid);
      monthsWrap.appendChild(monthDiv);

      // Advance to next month.
      if (m === 12) { y++; m = 1; } else { m++; }
    }
  }

  if (statsEl) {
    const totalDays = dailyPnL.length;
    const monthCount = (dailyPnL.length
      ? (() => {
          const s = new Date(dailyPnL[0].date + 'T00:00:00');
          const e = new Date(dailyPnL[dailyPnL.length - 1].date + 'T00:00:00');
          // Count from January of first year to last month
          return (e.getFullYear() - s.getFullYear()) * 12 + (e.getMonth() - 0) + 1;
        })()
      : 0);
    statsEl.textContent = totalDays + ' trading days • total ' + totalPnL.toFixed(2) + ' • ' + monthCount + ' months';
  }
}

/**
 * Load the most recent completed backtest result for the given market + scan,
 * populate the form fields with its saved parameters, and render the results.
 * Called whenever the user changes the scan or market dropdown.
 */
function clearBacktestResults() {
  lastBacktestResult = null;
  const results = document.getElementById('bt-results');
  const empty = document.getElementById('bt-empty');
  if (results) results.style.display = 'none';
  if (empty) empty.style.display = '';
  // Clear metric cards so stale values don't linger.
  ['bt-metric-dd-note', 'bt-metric-max-dd-note'].forEach(id => setMetric(id, ''));
  ['bt-metric-return','bt-metric-pnl','bt-metric-winrate','bt-metric-dd','bt-metric-sharpe',
   'bt-metric-overall-profit','bt-metric-num-trades','bt-metric-avg-profit-per-trade',
   'bt-metric-max-profit','bt-metric-max-loss','bt-metric-win-pct','bt-metric-loss-pct',
   'bt-metric-max-win-streak','bt-metric-max-loss-streak','bt-metric-open-positions',
   'bt-metric-profitable-days'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.textContent = '—';
  });
  const equityCanvas = document.getElementById('bt-equity-chart');
  if (equityCanvas && equityCanvas.getContext) {
    const ctx = equityCanvas.getContext('2d');
    ctx.clearRect(0, 0, equityCanvas.width, equityCanvas.height);
  }
  setBacktestStatus('No backtest result yet. Click Run Backtest.', '#e34948');
}

function loadLastBacktestForScan(market, scan, populateForm = true) {
  if (!scan) return;
  let latest = null;
  fetch('/backtest-jobs')
    .then(res => res.json())
    .then(data => {
      if (!data.ok || !data.jobs || !data.jobs.length) {
        clearBacktestResults();
        return;
      }
      // Jobs are already sorted newest first
      // Same scan; prefer the same market, but fall back to the newest run of
      // the scan so runs saved under an older market name still load.
      const ofScan = data.jobs.filter(j =>
        j.scan === scan && j.finished && (j.status || 'completed') === 'completed'
      );
      const sameMarket = ofScan.filter(j => j.market === market);
      const matches = sameMarket.length ? sameMarket : ofScan;
      if (!matches.length) {
        clearBacktestResults();
        return;
      }
      latest = matches[0];

      // Populate form fields from saved parameters — only when localStorage
      // state was NOT already restored (localStorage takes precedence).
      if (populateForm) {
        if (latest.start_date) document.getElementById('bt-start-date').value = latest.start_date;
        if (latest.end_date) document.getElementById('bt-end-date').value = latest.end_date;
        if (latest.initial_capital != null) document.getElementById('bt-capital').value = latest.initial_capital;
        // Backward compatibility: old saved jobs have stop_loss_pct /
        // disable_stop_loss instead of the new
        // stop_loss_mode / stop_loss_value. Infer the mode from those.
        let savedMode = latest.stop_loss_mode;
        let savedValue = latest.stop_loss_value;
        if (!savedMode) {
          if (latest.disable_stop_loss === true) {
            savedMode = 'none';
          } else {
            savedMode = 'pct';
            if (savedValue == null && latest.stop_loss_pct != null) {
              savedValue = latest.stop_loss_pct;
            }
          }
        }
        // Stop type and Risk/Trade are separate since 2026-12-10:
        // stop_loss_mode "pct" = stop on, Risk/Trade None (equal weight).
        const basisEl = document.getElementById('bt-stop-basis');
        if (basisEl) basisEl.value = savedMode === 'none' ? 'none' : (latest.stop_basis === 'atr' ? 'atr' : (latest.stop_basis === 'box' ? 'box' : 'pct'));
        if (savedMode && savedMode !== 'none') {
          const typeVal = savedMode === 'amount' ? 'amount' : (savedMode === 'pct' ? 'none' : 'pct_capital');
          document.getElementById('bt-stop-loss-type').value = typeVal;
        }
        if (savedValue != null) document.getElementById('bt-stop-loss-value').value = savedValue;
        if (latest.stop_atr_mult != null && document.getElementById('bt-stop-atr-mult')) document.getElementById('bt-stop-atr-mult').value = latest.stop_atr_mult;
        // Jobs saved before 2026-12-10 have no entry_at_close and ran at the close.
        const entryEl = document.getElementById('bt-entry');
        if (entryEl) entryEl.value = latest.entry_at_trigger ? 'trigger' : ((latest.entry_at_close === false) ? 'open' : 'close');
        if (latest.trailing_stop_pct != null && document.getElementById('bt-trailing-pct')) document.getElementById('bt-trailing-pct').value = latest.trailing_stop_pct;
        if (latest.trailing_atr_mult != null && document.getElementById('bt-trailing-atr-mult')) document.getElementById('bt-trailing-atr-mult').value = latest.trailing_atr_mult;
        {
          const sv = (id, val) => { const el = document.getElementById(id); if (el) el.value = val; };
          sv('bt-rank-by', latest.rank_by || 'rs');
          sv('bt-trend-break', latest.trend_break_lookback != null ? latest.trend_break_lookback : 20);
          sv('bt-reentry-cooldown', latest.reentry_cooldown_days != null ? latest.reentry_cooldown_days : 3);
          sv('bt-max-hold', latest.max_hold_days != null ? latest.max_hold_days : 0);
          sv('bt-buy-limit', latest.buy_limit != null ? latest.buy_limit : 0);
          setBtUniverse(latest.universe_file || '');
          sv('bt-skip-profit', latest.skip_profit_days ? 'true' : 'false');
          sv('bt-compound', latest.compound ? 'true' : 'false');
          sv('bt-check-splits', latest.check_splits ? 'true' : 'false');
        }
        const tpEl = document.getElementById('bt-take-profit');
        if (latest.take_profit_pct != null) {
          tpEl.value = latest.take_profit_pct;
          tpEl.placeholder = '';
        } else {
          tpEl.value = '';
          tpEl.placeholder = 'disabled';
        }
        if (latest.max_concurrent != null) document.getElementById('bt-max-concurrent').value = latest.max_concurrent;
        if (latest.capital_per_trade != null) {
          document.getElementById('bt-capital-per-trade').value = latest.capital_per_trade;
        }
        // Restore saved slippage so dynamic recompute starts from the saved value.
        const slippageCb = document.getElementById('bt-slippage');
        const slippageInput = document.getElementById('bt-slippage-pct');
        if (slippageCb && slippageInput && latest.slippage_pct != null) {
          slippageInput.value = latest.slippage_pct;
          slippageCb.checked = latest.slippage_pct > 0;
        }
        // Restore saved charges so dynamic recompute starts from the saved value.
        const chargesCb = document.getElementById('bt-charges');
        if (chargesCb && latest.charges_pct != null) {
          chargesCb.checked = latest.charges_pct > 0;
        }

        // Restore saved trailing-stop mode
        if (latest.trailing_stop_mode) document.getElementById('bt-trailing-mode').value = latest.trailing_stop_mode;

        // Restore saved risk amount (risk_amount) when Stoploss Type is not "None".
        if (latest.risk_amount != null) {
          document.getElementById('bt-risk-amount').value = latest.risk_amount;
        }

        // Recompute dependent UI states
        updateSidebar();
        applyStopLossToggle();
      }

      // Fetch and render the full result
      if (!latest || !latest.job_id) return;
      return fetch('/backtest-result/' + latest.job_id);
    })
    .then(res => {
      if (!res) return;
      return res.json();
    })
    .then(data => {
      if (data && data.ok && data.result && latest) {
        // Make sure the results panel is visible (it's hidden by default)
        const results = document.getElementById('bt-results');
        const empty = document.getElementById('bt-empty');
        if (results) results.style.display = 'flex';
        if (empty) empty.style.display = 'none';
        renderBacktestResults(data.result);
        setBacktestStatus('Loaded last backtest for ' + scan + ' (' + latest.job_id + ')', '#1baf7a');
      }
    })
    .catch(e => {
      setBacktestStatus('Could not load last backtest: ' + e.message, '#e34948');
    });
}

function setMetric(id, value) {
  const el = document.getElementById(id);
  if (el) el.textContent = value;
}

function drawBacktestEquityChart(equity, benchmark) {
  const svg = document.getElementById('bt-equity-chart');
  const placeholder = document.getElementById('bt-chart-placeholder');
  if (!svg) return;

  const w = svg.clientWidth || svg.parentElement.clientWidth || 700;
  const h = 300;
  const pad = { t: 24, r: 24, b: 30, l: 56 };
  const innerW = w - pad.l - pad.r;
  const innerH = h - pad.t - pad.b;

  svg.setAttribute('width', w);
  svg.setAttribute('height', h);
  svg.innerHTML = '';

  if (!equity || equity.length < 2) {
    if (placeholder) { placeholder.style.display = 'block'; }
    return;
  }
  if (placeholder) { placeholder.style.display = 'none'; }

  // Compute scales from both equity and benchmark values
  const eqValues = equity.map(e => e.equity);
  const eqMin = Math.min(...eqValues);
  const eqMax = Math.max(...eqValues);
  let rangeMin = eqMin;
  let rangeMax = eqMax;
  const benchSeries = benchmark && benchmark.series && benchmark.series.length > 1
    ? benchmark.series
    : null;
  if (benchSeries) {
    const benchValues = benchSeries.map(p => p.value);
    const bMin = Math.min(...benchValues);
    const bMax = Math.max(...benchValues);
    rangeMin = Math.min(eqMin, bMin);
    rangeMax = Math.max(eqMax, bMax);
  }
  const eqRange = rangeMax - rangeMin || 1;

  // Build polyline points for equity
  const eqPoints = equity.map((e, i) => {
    const x = pad.l + (i / (equity.length - 1)) * innerW;
    const y = pad.t + innerH - ((e.equity - rangeMin) / eqRange) * innerH;
    return x + ',' + y;
  }).join(' ');

  // Draw grid lines
  let gridHtml = '';
  const gridCount = 5;
  for (let g = 0; g <= gridCount; g++) {
    const gy = pad.t + (g / gridCount) * innerH;
    gridHtml += '<line x1="' + pad.l + '" y1="' + gy + '" x2="' + (pad.l + innerW) + '" y2="' + gy + '" stroke="var(--border-light)" stroke-width="1" />';
  }

  // Draw equity line
  const eqLine = '<polyline points="' + eqPoints + '" fill="none" stroke="var(--chart-up)" stroke-width="2" stroke-linejoin="round" />';

  // Draw benchmark line (normalized to initial capital) if series available
  let benchLine = '';
  if (benchSeries) {
    // Use index-based x positions aligned with equity curve (same time span)
    const benchPoints = benchSeries.map((pt, i) => {
      const x = pad.l + (i / (benchSeries.length - 1)) * innerW;
      const y = pad.t + innerH - ((pt.value - rangeMin) / eqRange) * innerH;
      return x + ',' + y;
    }).join(' ');
    benchLine = '<polyline points="' + benchPoints + '" fill="none" stroke="var(--accent)" stroke-width="2" stroke-dasharray="6,4" stroke-linejoin="round" opacity="0.7" />';
  } else {
    const benchRet = benchmark && benchmark.return_pct != null ? benchmark.return_pct : null;
    const initialCap = equity[0] ? equity[0].equity : 0;
    if (benchRet != null && equity.length > 1) {
      // Fallback: linear interpolation from initial capital to final benchmark value
      const benchPoints = equity.map((e, i) => {
        const norm = initialCap * (1 + (benchRet / 100) * (i / (equity.length - 1)));
        const x = pad.l + (i / (equity.length - 1)) * innerW;
        const y = pad.t + innerH - ((norm - rangeMin) / eqRange) * innerH;
        return x + ',' + y;
      }).join(' ');
      benchLine = '<polyline points="' + benchPoints + '" fill="none" stroke="var(--accent)" stroke-width="2" stroke-dasharray="6,4" stroke-linejoin="round" opacity="0.7" />';
    }
  }

  // Axis labels
  const yMaxLabel = eqMax.toFixed(0);
  const yMinLabel = eqMin.toFixed(0);
  const xStartLabel = equity[0].date;
  const xEndLabel = equity[equity.length - 1].date;

  svg.innerHTML =
    '<defs><style>.bt-axis { fill: var(--muted-dark); font: 10px sans-serif; }</style></defs>' +
    gridHtml +
    eqLine +
    benchLine +
    '<text class="bt-axis" x="' + pad.l + '" y="' + (pad.t - 8) + '" text-anchor="start">' + yMaxLabel + '</text>' +
    '<text class="bt-axis" x="' + pad.l + '" y="' + (pad.t + innerH + 4) + '" text-anchor="start">' + yMinLabel + '</text>' +
    '<text class="bt-axis" x="' + pad.l + '" y="' + (h - 6) + '" text-anchor="start">' + escapeHtml(xStartLabel) + '</text>' +
    '<text class="bt-axis" x="' + (pad.l + innerW) + '" y="' + (h - 6) + '" text-anchor="end">' + escapeHtml(xEndLabel) + '</text>' +
    '<text class="bt-axis" x="' + (pad.l + innerW / 2) + '" y="' + (h - 16) + '" text-anchor="middle" font-weight="600" fill="var(--text)">Equity (solid) vs Benchmark (dashed)</text>';

  // Tooltip on hover (simple)
  svg.addEventListener('mousemove', ev => {
    const rect = svg.getBoundingClientRect();
    const mx = ev.clientX - rect.left;
    if (mx < pad.l || mx > pad.l + innerW) return;
    const idx = Math.round(((mx - pad.l) / innerW) * (equity.length - 1));
    const e = equity[idx];
    if (!e) return;
    // Show a small title tooltip via nearest point
    svg.querySelectorAll('circle.tooltip-dot').forEach(c => c.remove());
    const x = pad.l + (idx / (equity.length - 1)) * innerW;
    const y = pad.t + innerH - ((e.equity - eqMin) / eqRange) * innerH;
    const dot = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
    dot.setAttribute('class', 'tooltip-dot');
    dot.setAttribute('cx', x);
    dot.setAttribute('cy', y);
    dot.setAttribute('r', '4');
    dot.setAttribute('fill', 'var(--chart-up)');
    svg.appendChild(dot);
  });
}

function exportBacktestCSV() {
  const body = document.getElementById('bt-trades-body');
  if (!body || body.rows.length === 0) {
    setBacktestStatus('No trades to export.', '#e34948');
    return;
  }

  const headers = ['Ticker', 'Entry date', 'Entry price', 'Shares', 'Exit date', 'Exit price', 'Exit reason', 'PnL', 'Return %', 'Bars held'];
  function esc(v) {
    if (v == null) return '';
    const s = String(v);
    return '"' + s.replace(/"/g, '""') + '"';
  }

  const lines = [headers.map(esc).join(',')];
  for (const row of body.rows) {
    lines.push(Array.from(row.cells).map(c => esc(c.textContent)).join(','));
  }

  const csv = lines.join('\n');
  const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
  const url = URL.createObjectURL(blob);
  const today = new Date().toISOString().slice(0, 10);
  const market = document.getElementById('bt-market').value.replace(/[^a-z0-9]/gi, '_');
  const scan = document.getElementById('bt-scan').value.replace(/[^a-z0-9]/gi, '_');
  const filename = `backtest_${market}_${scan}_${today}.csv`;

  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);

  setBacktestStatus('Exported ' + body.rows.length + ' trades to ' + filename, '#1baf7a');
}

// ============ Init ============
applyTheme(getSavedTheme());
initDataDirs();
fetchDataFreshness();


// ============ First-time Setup ============
// GET /setup-status, POST /setup-start, POST /setup-data-dir (restarts the
// server). Shown automatically until setup is complete; afterwards reachable
// from Settings. Progress also goes to the footer status bar.
let setupStatus = null;
let setupPollTimer = null;
const SETUP_LABELS = {
  folders: 'Create folders and configs',
  bhav_config: 'Bhavcopy folder',
  symbols_in: 'NSE index and sector lists',
  symbols_us: 'US index lists and industries',
  bhav: 'NSE bhavcopy history and India candles',
  candles: 'Index, ETF and US candles',
  fundamentals: 'Fundamentals',
  build: 'Build market data',
  scans: 'Run scanners',
};

async function fetchSetupStatus() {
  const res = await fetch('/setup-status', { cache: 'no-store' });
  if (!res.ok) throw new Error('HTTP ' + res.status);
  setupStatus = await res.json();
  applySetupVisibility();
  return setupStatus;
}

function applySetupVisibility() {
  const complete = !!(setupStatus && setupStatus.complete);
  const a = document.getElementById('actions-setup');
  if (a) a.style.display = (setupStatus && !complete) ? '' : 'none';
  const b = document.getElementById('settings-setup-btn');
  if (b) b.style.display = complete ? '' : 'none';
}

function openSetup() {
  if (actionsBtn) actionsBtn.parentElement.classList.remove('open');
  showPage('setup');
}

function setupEsc(t) {
  return String(t == null ? '' : t).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
}

function setupPreviewSteps() {
  const india = document.getElementById('setup-india')?.checked;
  const us = document.getElementById('setup-us')?.checked;
  const fund = document.getElementById('setup-fundamentals')?.checked;
  const keys = ['folders'];
  if (india) keys.push('bhav_config', 'symbols_in');
  if (us) keys.push('symbols_us');
  if (india) keys.push('bhav');
  keys.push('candles');
  if (fund) keys.push('fundamentals');
  keys.push('build', 'scans');
  const checks = (setupStatus && setupStatus.checks) || {};
  const doneList = (setupStatus && setupStatus.completed_steps) || [];
  return keys.map(k => ({ key: k, label: SETUP_LABELS[k],
    state: (checks[k] || doneList.includes(k)) ? 'done' : 'pending', detail: '' }));
}

function renderSetupSteps() {
  const ol = document.getElementById('setup-steps');
  if (!ol) return;
  const job = setupStatus && setupStatus.job;
  const steps = job ? job.steps : setupPreviewSteps();
  const icons = { done: '✓', running: '…', failed: '✗', pending: '○' };
  ol.innerHTML = steps.map(s => `<li class="${s.state}"><span class="ico">${icons[s.state] || '○'}</span>` +
    `<span>${setupEsc(s.label)}${s.detail ? `<span class="det">${setupEsc(s.detail)}</span>` : ''}</span></li>`).join('');
  const running = !!(setupStatus && setupStatus.running);
  const btn = document.getElementById('setup-start-btn');
  if (btn) {
    btn.disabled = running;
    const anyDone = steps.some(s => s.state === 'done' && s.key !== 'folders');
    btn.textContent = running ? 'Running…' : (job && job.status === 'failed') || (anyDone && !setupStatus.complete) ? 'Resume setup' : (setupStatus && setupStatus.complete ? 'Run setup again' : 'Start setup');
  }
  ['setup-india', 'setup-us', 'setup-from-year', 'setup-fundamentals', 'setup-bhav-dir', 'setup-data-dir', 'setup-data-dir-btn']
    .forEach(id => { const el = document.getElementById(id); if (el && running) el.disabled = true; });
  const done = document.getElementById('setup-done');
  if (done) done.style.display = (setupStatus && setupStatus.complete && !running) ? '' : 'none';
  const msg = document.getElementById('setup-start-msg');
  if (msg && job && job.status === 'failed') { msg.textContent = job.error || 'Setup stopped.'; msg.className = 'setup-msg err'; }
}

async function initSetupPage() {
  try { await fetchSetupStatus(); } catch (e) {
    const m = document.getElementById('setup-start-msg');
    if (m) { m.textContent = 'Could not reach the server: ' + e.message; m.className = 'setup-msg err'; }
    return;
  }
  const st = setupStatus;
  const opts = st.options || {};
  const dd = document.getElementById('setup-data-dir');
  if (dd) {
    dd.value = st.data_dir;
    dd.disabled = !!st.data_dir_from_env;
    const b = document.getElementById('setup-data-dir-btn');
    if (b) b.disabled = !!st.data_dir_from_env;
  }
  const ddm = document.getElementById('setup-data-dir-msg');
  if (ddm) {
    if (st.data_dir_from_env) ddm.textContent = 'Set by STOCKPATTERNS_DATA_DIR. Change it there and restart.';
    else if (st.saved_data_dir_missing) { ddm.textContent = 'Saved folder not found: ' + st.saved_data_dir + ' (drive not mounted?). Mount it and restart, or pick a folder.'; ddm.className = 'setup-msg err'; }
    else if (!st.saved_data_dir) ddm.textContent = 'Default folder. Change it now if you want the data somewhere else.';
    else ddm.textContent = '';
  }
  const bd = document.getElementById('setup-bhav-dir');
  if (bd) bd.value = opts.bhav_dir || st.bhav_dir || '';
  if (opts.india !== undefined) document.getElementById('setup-india').checked = !!opts.india;
  if (opts.us !== undefined) document.getElementById('setup-us').checked = !!opts.us;
  if (opts.from_year) document.getElementById('setup-from-year').value = String(opts.from_year);
  if (opts.fundamentals !== undefined) document.getElementById('setup-fundamentals').checked = !!opts.fundamentals;
  ['setup-india', 'setup-us', 'setup-fundamentals'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.onchange = () => { if (!(setupStatus && setupStatus.job)) renderSetupSteps(); };
  });
  renderSetupSteps();
  if (st.running) startSetupPoll();
}

async function setupStart() {
  const msg = document.getElementById('setup-start-msg');
  const body = {
    india: document.getElementById('setup-india').checked,
    us: document.getElementById('setup-us').checked,
    from_year: parseInt(document.getElementById('setup-from-year').value, 10),
    fundamentals: document.getElementById('setup-fundamentals').checked,
    bhav_dir: document.getElementById('setup-bhav-dir').value.trim(),
  };
  if (msg) { msg.textContent = ''; msg.className = 'setup-msg'; }
  try {
    const res = await fetch('/setup-start', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    const data = await res.json();
    if (!data.ok) { if (msg) { msg.textContent = data.error || 'Could not start setup'; msg.className = 'setup-msg err'; } return; }
    await fetchSetupStatus();
    renderSetupSteps();
    startSetupPoll();
  } catch (e) {
    if (msg) { msg.textContent = e.message; msg.className = 'setup-msg err'; }
  }
}

function startSetupPoll() {
  if (setupPollTimer) return;
  const tick = async () => {
    try { await fetchSetupStatus(); } catch (e) { return; }
    const job = setupStatus.job;
    renderSetupSteps();
    if (!job) return;
    const steps = job.steps || [];
    const idx = steps.findIndex(s => s.key === job.current);
    if (!job.finished) {
      const cur = steps[idx];
      setFooterStatus(`Setup ${idx + 1}/${steps.length}: ${cur ? cur.label : ''}${job.detail ? ' — ' + job.detail : ''}`);
    } else {
      clearInterval(setupPollTimer);
      setupPollTimer = null;
      if (job.status === 'completed') {
        setFooterStatus('Setup complete', '#1baf7a');
        if (typeof fetchDataFreshness === 'function') fetchDataFreshness();
      } else {
        setFooterStatus('Setup stopped: ' + (job.error || 'failed') + ' (open Setup to resume)', '#e34948');
      }
    }
  };
  setupPollTimer = setInterval(tick, 3000);
  tick();
}

async function setupSaveDataDir() {
  const input = document.getElementById('setup-data-dir');
  const msg = document.getElementById('setup-data-dir-msg');
  const path = input.value.trim();
  msg.className = 'setup-msg';
  msg.textContent = 'Saving…';
  try {
    const res = await fetch('/setup-data-dir', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ data_dir: path }) });
    const data = await res.json();
    if (!data.ok) { msg.textContent = data.error || 'Could not use that folder'; msg.className = 'setup-msg err'; return; }
    if (!data.restarting) { msg.textContent = 'Saved.'; await initSetupPage(); return; }
    msg.textContent = 'Folder created. Restarting the server…';
    const want = data.data_dir;
    for (let i = 0; i < 40; i++) {
      await new Promise(r => setTimeout(r, 750));
      try {
        const r = await _origFetch('/setup-status', { cache: 'no-store' });
        if (r.ok) { const st = await r.json(); if (st.data_dir === want) { location.reload(); return; } }
      } catch (e) { /* server still restarting */ }
    }
    msg.textContent = 'Server did not come back. Restart serve.py, then reload this page.';
    msg.className = 'setup-msg err';
  } catch (e) {
    msg.textContent = e.message;
    msg.className = 'setup-msg err';
  }
}


// ============ Recommendations page ============
// Swing and Positional picks per country, built on the server from the latest
// scan results and candles (src/scanners/recommendations.py).
let recCountry = localStorage.getItem('stockpatterns-rec-country') || 'india';
let recData = null;
let recSelected = null;  // {list: 'swing'|'positional'|'composite', idx}

function _recList(list) {
  if (!recData) return [];
  return (list === 'swing' ? recData.swing : list === 'positional' ? recData.positional : recData.composite) || [];
}

function initRecommendationsPage() {
  if (!['india', 'us'].includes(recCountry)) recCountry = 'india';
  fetch('/recommendations-settings').then(r => r.json()).then(d => {
    const el = document.getElementById('rec-top-n');
    if (el && d && d.ok && d.settings) el.value = d.settings.top_n;
  }).catch(() => {});
  setRecCountry(recCountry);
}

function setRecCountry(country) {
  recCountry = country;
  localStorage.setItem('stockpatterns-rec-country', country);
  ['india', 'us'].forEach(c => {
    const b = document.getElementById('rec-country-' + c);
    if (b) b.classList.toggle('active', c === country);
  });
  loadRecommendations(false);
}

function _recFmt(v) {
  if (v === null || v === undefined || v === '') return '–';
  const n = Number(v);
  if (!isFinite(n)) return '–';
  return n >= 1000 ? n.toLocaleString(undefined, {maximumFractionDigits: 1}) : n.toFixed(2);
}

function _recScoreTip(p) {
  const sp = p.score_parts || {};
  const max = {Scans: 36, RS: 30, Sector: 10, RVOL: 10, Fundamentals: 10, Fresh: 8};
  const rows = Object.keys(max).filter(k => k in sp).map(k => k + ' ' + sp[k] + ' / ' + max[k]);
  return escapeHtml(rows.length ? 'Score ' + p.score + ' = ' + rows.join(' + ') : 'Score ' + p.score);
}

function _recLevels(arr) {
  if (!arr || !arr.length) return '–';
  return arr.map(x => _recFmt(x.level)).join(' / ');
}

function _recEvent(e) {
  if (!e) return '';
  const txt = escapeHtml(e.what || 'Event') + ' ' + escapeHtml(e.date) + (e.days === 0 ? ' (today)' : ' (' + e.days + 'd)');
  return e.warn ? '<span class="rec-event-warn" title="Event within the warning window">⚠ ' + txt + '</span>' : txt;
}

function _recStatus(s) {
  const cls = s === 'Breakout' ? 'rec-breakout' : (s === 'Near trigger' ? 'rec-near' : '');
  return '<span class="rec-badge ' + cls + '">' + escapeHtml(s || '') + '</span>';
}

async function loadRecommendations(rebuild) {
  const meta = document.getElementById('rec-meta');
  const label = recCountry === 'india' ? 'India' : 'US';
  setFooterStatus((rebuild ? 'Rebuilding' : 'Loading') + ' ' + label + ' recommendations…');
  if (meta) meta.textContent = '';
  try {
    const res = rebuild
      ? await fetch('/recommendations-rebuild', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({country: recCountry})})
      : await fetch('/recommendations?country=' + encodeURIComponent(recCountry), {cache: 'no-store'});
    const d = await res.json();
    if (!document.getElementById('rec-swing-body')) return;  // left the page
    if (!d.ok) {
      recData = null;
      renderRecommendations();
      setFooterStatus(label + ' recommendations: ' + (d.error || 'failed'), '#e34948');
      _recClearStatusSoon(8000);
      return;
    }
    recData = d;
    recSelected = null;
    renderRecommendations();
    if (meta) meta.textContent = 'Data ' + (d.data_date || '–') + ' · built ' + (d.built_at || '').replace('T', ' ') + ' · ' + (d.markets || []).join(', ');
    setFooterStatus(label + ' recommendations: ' + d.swing.length + ' swing, ' + d.positional.length + ' positional, ' + (d.composite || []).length + ' composite', '#1baf7a');
    _recClearStatusSoon(4000);
  } catch (e) {
    setFooterStatus('Recommendations failed: ' + e.message, '#e34948');
    _recClearStatusSoon(8000);
  }
}

// Clear our own status line after a delay, unless something else replaced it.
function _recClearStatusSoon(ms) {
  const el = document.getElementById('footer-status');
  if (!el) return;
  const msg = el.textContent;
  setTimeout(() => {
    const now = document.getElementById('footer-status');
    if (now && now.textContent === msg) clearFooterStatus();
  }, ms);
}

function rebuildRecommendations() { loadRecommendations(true); }

async function saveRecTopN() {
  const el = document.getElementById('rec-top-n');
  const n = parseInt(el && el.value, 10);
  if (!n || n < 1) return;
  try {
    await fetch('/recommendations-settings', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({settings: {top_n: n}})});
    loadRecommendations(true);
  } catch (e) {
    setFooterStatus('Could not save Top: ' + e.message, '#e34948');
  }
}

function renderRecommendations() {
  const sw = document.getElementById('rec-swing-body');
  const ps = document.getElementById('rec-pos-body');
  if (!sw || !ps) return;
  const none = (cols, msg) => '<tr><td colspan="' + cols + '" class="rec-empty">' + msg + '</td></tr>';
  const cb = document.getElementById('rec-comp-body');
  const ci = document.getElementById('rec-comp-info');
  if (!recData) {
    sw.innerHTML = none(13, 'No recommendations yet. Run the scans, then Rebuild.');
    ps.innerHTML = none(13, '');
    if (cb) cb.innerHTML = none(14, '');
    if (ci) ci.innerHTML = '';
    return;
  }
  const why = p => {
    const r = p.reasons || [];
    return '<td class="rec-why" title="' + escapeHtml(r.join('\n')) + '"><div class="rec-clamp">' + escapeHtml(r.join(' · ')) + '</div></td>';
  };
  const ev = p => '<td class="text-left rec-ev" title="' + escapeHtml(p.event ? (p.event.what + ' ' + p.event.date) : '') + '"><div class="rec-clamp">' + _recEvent(p.event) + '</div></td>';
  const rr = p => {
    if (p.rr !== null && p.rr !== undefined) return p.rr;
    if (p.target && p.entry && p.stop && p.entry > p.stop) return ((p.target - p.entry) / (p.entry - p.stop)).toFixed(1);
    return '–';
  };
  const wl = p => '<td><button class="scan-btn" title="Add to watchlist" onclick="event.stopPropagation(); addToWatchlist(\'' + jsAttrString(p.symbol) + '\')" style="padding:2px 7px;font-size:0.7rem;">+</button></td>';
  sw.innerHTML = recData.swing.length ? recData.swing.map((p, i) =>
    '<tr id="rec-row-swing-' + i + '" title="Click for chart, levels and reasons" onclick="selectRecommendation(\'swing\',' + i + ',true)">' +
    '<td class="text-left rec-sym"><span class="rec-caret">▸</span>' + escapeHtml(p.symbol) + '</td>' +
    '<td class="text-right">' + _recFmt(p.close) + '</td>' +
    '<td class="text-right rec-score" title="' + _recScoreTip(p) + '">' + (p.score ?? '–') + '</td>' +
    '<td class="text-left">' + _recStatus(p.status) + '</td>' +
    '<td class="text-right">' + _recFmt(p.entry) + '</td>' +
    '<td class="text-right" style="color:#e34948;">' + _recFmt(p.stop) + ' <span style="opacity:.7">(' + (p.risk_pct ?? '–') + '%)</span></td>' +
    '<td class="text-right" style="color:#1baf7a;">' + _recFmt(p.target) + '</td>' +
    '<td class="text-right">' + rr(p) + '</td>' +
    '<td class="text-right">' + _recLevels(p.supports) + '</td>' +
    '<td class="text-right">' + (p.blue_sky ? 'Blue sky' : _recLevels(p.resistances)) + '</td>' +
    ev(p) + why(p) + wl(p) + '</tr>').join('')
    : none(13, 'No swing setups pass the filters today.');
  ps.innerHTML = recData.positional.length ? recData.positional.map((p, i) =>
    '<tr id="rec-row-positional-' + i + '" title="Click for chart, levels and reasons" onclick="selectRecommendation(\'positional\',' + i + ',true)">' +
    '<td class="text-left rec-sym"><span class="rec-caret">▸</span>' + escapeHtml(p.symbol) + '</td>' +
    '<td class="text-right">' + _recFmt(p.close) + '</td>' +
    '<td class="text-right rec-score" title="' + _recScoreTip(p) + '">' + (p.score ?? '–') + '</td>' +
    '<td class="text-left">' + _recStatus(p.status) + '</td>' +
    '<td class="text-right">' + _recFmt(p.entry) + '</td>' +
    '<td class="text-right" style="color:#e34948;">' + _recFmt(p.stop) + ' <span style="opacity:.7">(' + (p.risk_pct ?? '–') + '%)</span></td>' +
    '<td class="text-right" style="color:#1baf7a;">' + (p.target ? _recFmt(p.target) : 'Open') + '</td>' +
    '<td class="text-right">' + rr(p) + '</td>' +
    '<td class="text-right">' + _recLevels(p.supports) + '</td>' +
    '<td class="text-right">' + (p.blue_sky ? 'Blue sky' : _recLevels(p.resistances)) + '</td>' +
    ev(p) + why(p) + wl(p) + '</tr>').join('')
    : none(13, 'No positional candidates pass the filters today.');
  renderCompositeRecs(cb, ci, none, ev, why, wl);
}

async function saveRecCompEquity() {
  const el = document.getElementById('rec-comp-equity');
  const v = parseFloat(el && el.value);
  if (!v || v < 1000) return;
  try {
    await fetch('/recommendations-settings', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({settings: {comp_equity: v}})});
    loadRecommendations(true);
  } catch (e) {
    setFooterStatus('Could not save equity: ' + e.message, '#e34948');
  }
}

function _recCompStatus(s) {
  const cls = s === 'Buy next open' ? 'rec-breakout' : 'rec-near';
  return '<span class="rec-badge ' + cls + '">' + escapeHtml(s || '') + '</span>';
}

function renderCompositeRecs(cb, ci, none, ev, why, wl) {
  if (!cb) return;
  const info = recData.composite_info || {};
  const rg = info.regime || {};
  if (ci) {
    let html = '';
    if (rg.state === 'on' || rg.state === 'off') {
      const on = rg.state === 'on';
      html += '<span class="rec-badge ' + (on ? 'rec-breakout' : 'rec-near') + '">Market filter ' + (on ? 'ON' : 'OFF') + '</span> ' +
        'NIFTY 50 ' + _recFmt(rg.close) + (on ? ' above ' : ' below ') + 'its ' + rg.ma + '-day average ' + _recFmt(rg.ma_value) +
        ' (' + (rg.pct > 0 ? '+' : '') + rg.pct + '%, ' + escapeHtml(rg.date || '') + ')' + (on ? '' : ' · no new buys');
    } else if (recCountry === 'india') {
      html += '<span class="rec-badge rec-near">Market filter ?</span> ' + escapeHtml(rg.note || 'NIFTY 50 candles missing: run Download Candle Data.');
    }
    if (recCountry === 'india') {
      html += ' · ' + escapeHtml(info.universe || 'Nifty 200') + ' · ₹' + Number(info.per_trade || 20000).toLocaleString('en-IN') + ' a trade (' + (info.pct ?? 10) + '% of equity ' +
        '<input type="number" id="rec-comp-equity" min="1000" step="1000" value="' + Number(info.equity || 200000) + '" title="Your current equity for this strategy. Each trade is ' + (info.pct ?? 10) + '% of it (compounding); update it as it grows." onchange="saveRecCompEquity()" style="width:90px;font-size:0.72rem;padding:1px 4px;">' +
        '), max ' + (info.max_open || 10) + ' open · results are modelled: paper-trade 40-60 trading days first';
    }
    if (info.note) html += (html ? ' · ' : '') + escapeHtml(info.note);
    ci.innerHTML = html;
  }
  const list = recData.composite || [];
  if (!list.length) {
    cb.innerHTML = none(14, recCountry === 'india' ? 'No Composite pullback signals on the latest close.' : 'India only.');
    return;
  }
  cb.innerHTML = list.map((p, i) =>
    '<tr id="rec-row-composite-' + i + '" title="Click for chart and reasons" onclick="selectRecommendation(\'composite\',' + i + ',true)"' + (p.in_slots ? '' : ' style="opacity:.6"') + '>' +
    '<td class="text-right">' + p.rank + '</td>' +
    '<td class="text-left rec-sym"><span class="rec-caret">▸</span>' + escapeHtml(p.symbol) + (p.asm_gsm ? ' <span title="Under ASM/GSM" style="color:#e0882c">⚑</span>' : '') + '</td>' +
    '<td class="text-right">' + _recFmt(p.close) + '</td>' +
    '<td class="text-left">' + _recCompStatus(p.status) + '</td>' +
    '<td class="text-right">Next open</td>' +
    '<td class="text-right" style="color:#e34948;">' + _recFmt(p.stop) + ' <span style="opacity:.7">(' + (p.risk_pct ?? '–') + '%)</span></td>' +
    '<td class="text-right" style="color:#e0882c;">' + _recFmt(p.low20) + '</td>' +
    '<td class="text-right">' + (p.rs_63_pct === null || p.rs_63_pct === undefined ? '–' : (p.rs_63_pct > 0 ? '+' : '') + p.rs_63_pct + '%') + '</td>' +
    '<td class="text-right">' + (p.comp_score ?? '–') + '/6</td>' +
    '<td class="text-right">' + (p.rvol ?? '–') + '</td>' +
    '<td class="text-right" title="₹' + (p.value ?? '–') + ' at today\'s close">' + (p.qty ?? '–') + '</td>' +
    ev(p) + why(p) + wl(p) + '</tr>').join('');
}

function _recNarrow() { return true; }  // details always open under the clicked row

async function selectRecommendation(list, idx, fromUser) {
  if (!recData) return;
  const p = _recList(list)[idx];
  if (!p) return;
  const narrow = _recNarrow();
  const same = recSelected && recSelected.list === list && recSelected.idx === idx;
  document.querySelectorAll('.rec-expand').forEach(r => r.remove());
  document.querySelectorAll('.rec-table tbody tr').forEach(tr => tr.classList.remove('rec-selected'));
  document.querySelectorAll('.rec-caret').forEach(c => c.textContent = '▸');
  // Narrow screens show the detail under the clicked row; a second click closes it.
  if (narrow && (!fromUser || same)) { recSelected = same ? null : recSelected; if (!fromUser) recSelected = null; return; }
  recSelected = {list, idx};
  const row = document.getElementById('rec-row-' + list + '-' + idx);
  if (row) {
    row.classList.add('rec-selected');
    const caret = row.querySelector('.rec-caret');
    if (caret) caret.textContent = '▾';
  }
  let chartId = 'rec-chart', bodyId = 'rec-detail-body';
  if (narrow && row) {
    const tr = document.createElement('tr');
    tr.className = 'rec-expand';
    tr.innerHTML = '<td colspan="' + row.children.length + '"><div class="rec-expand-inner"><div id="rec-x-chart" class="rec-chart"></div><div id="rec-x-body" class="rec-detail-body"></div></div></td>';
    row.after(tr);
    chartId = 'rec-x-chart'; bodyId = 'rec-x-body';
  }
  const title = document.getElementById('rec-detail-title');
  if (title) title.textContent = p.symbol + ' · ' + (list === 'swing' ? 'Swing' : list === 'positional' ? 'Positional' : 'Composite pullback') + (p.sector ? ' · ' + p.sector : '');
  const body = document.getElementById(bodyId);
  if (body && list === 'composite') {
    const lv = (k, v) => '<div class="k">' + k + '</div><div>' + v + '</div>';
    body.innerHTML =
      '<div style="margin-bottom:6px;"><b>#' + p.rank + ' by 63-day return</b> <span style="color:var(--muted-dark)">· signal ' + escapeHtml(p.signal_date || '') + ' · ' + escapeHtml(p.status || '') + '</span></div>' +
      '<b>Why</b><ul>' + (p.reasons || []).map(r => '<li>' + escapeHtml(r) + '</li>').join('') + '</ul>' +
      '<div class="rec-levels">' +
      lv('Entry', 'Next day\'s open') +
      lv('Stop', 'Entry − 2 × ATR (' + _recFmt(p.atr) + '); from today\'s close ' + _recFmt(p.stop) + ' (' + (p.risk_pct ?? '–') + '%)') +
      lv('Exit', '20-day low, raised daily from the day after entry, never lowered. Today ' + _recFmt(p.low20)) +
      lv('Target', 'None') +
      lv('Size', (p.qty ?? '–') + ' shares ≈ ₹' + (p.value ?? '–')) +
      (p.event ? lv('Event', _recEvent(p.event)) : '') +
      '</div>';
  } else if (body) {
    const lv = (k, v) => '<div class="k">' + k + '</div><div>' + v + '</div>';
    body.innerHTML =
      (p.score_parts ? '<div style="margin-bottom:6px;"><b>Score ' + p.score + '</b> <span style="color:var(--muted-dark)">= ' + Object.entries(p.score_parts).map(([k, v]) => k + ' ' + v).join(' + ') + '</span></div>' : '') +
      '<b>Why</b><ul>' + (p.reasons || []).map(r => '<li>' + escapeHtml(r) + '</li>').join('') + '</ul>' +
      '<div class="rec-levels">' +
      lv('Entry', _recFmt(p.entry)) + lv('Stop', _recFmt(p.stop) + ' (' + (p.risk_pct ?? '–') + '% risk)') +
      lv('Target', p.target ? _recFmt(p.target) + (p.rr ? ' (R:R ' + p.rr + ')' : '') : 'Open') +
      lv('Resistance', p.blue_sky ? 'Blue sky (near all-time high)' : (p.resistances || []).map(r => _recFmt(r.level) + (r.kind === 'ATH' ? ' (ATH)' : (r.touches > 1 ? ' (' + r.touches + ' touches)' : ''))).join(', ') || '–') +
      lv('Support', (p.supports || []).map(s => _recFmt(s.level) + (s.kind !== 'swing' ? ' (' + s.kind + ')' : (s.touches > 1 ? ' (' + s.touches + ' touches)' : ''))).join(', ') || '–') +
      (p.event ? lv('Event', _recEvent(p.event)) : '') +
      '</div>';
  }
  const box = document.getElementById(chartId);
  if (!box) return;
  box.innerHTML = '';
  try {
    const qs = new URLSearchParams({ticker: p.ticker || p.symbol});
    if (p.market) qs.set('market', p.market);
    const resp = await fetch('/candles?' + qs.toString());
    const d = await resp.json();
    if (!d.ok) throw new Error(d.error || 'no candles');
    if (!recSelected || recSelected.list !== list || recSelected.idx !== idx) return;
    let c = (d.candles || []).map(r => ({date: r[0], o: r[1], h: r[2], l: r[3], c: r[4]}));
    if (list === 'positional') c = aggregateCandles(c, 'Weekly').slice(-104);
    else if (list === 'composite') c = c.slice(-90);
    else c = c.slice(-120);
    drawRecChart(box, c, p);
  } catch (e) {
    box.innerHTML = '<div class="rec-empty">Chart unavailable: ' + escapeHtml(e.message) + '</div>';
  }
}

function drawRecChart(box, candles, p) {
  if (!candles.length) { box.innerHTML = '<div class="rec-empty">No candles.</div>'; return; }
  const W = Math.max(box.clientWidth || 480, 300), H = box.clientHeight || 300;
  const padL = 6, padR = 125, padT = 10, padB = 18;
  const lines = [];
  (p.supports || []).forEach((s, i) => lines.push({v: s.level, c: '#1baf7a', lab: 'S' + (i + 1)}));
  (p.resistances || []).forEach((r, i) => lines.push({v: r.level, c: '#e34948', lab: r.kind === 'ATH' ? 'ATH' : 'R' + (i + 1)}));
  if (p.entry) lines.push({v: p.entry, c: '#4a90e2', lab: 'Entry', dash: true});
  if (p.stop) lines.push({v: p.stop, c: '#e34948', lab: 'Stop', dash: true});
  if (p.target) lines.push({v: p.target, c: '#1baf7a', lab: 'Target', dash: true});
  if (p.low20) lines.push({v: p.low20, c: '#e0882c', lab: '20D low', dash: true});
  let lo = Math.min(...candles.map(k => k.l)), hi = Math.max(...candles.map(k => k.h));
  lines.forEach(l => { lo = Math.min(lo, l.v); hi = Math.max(hi, l.v); });
  const span = (hi - lo) || 1; lo -= span * 0.03; hi += span * 0.03;
  const y = v => padT + (hi - v) / (hi - lo) * (H - padT - padB);
  const n = candles.length, cw = (W - padL - padR) / n;
  const x = i => padL + i * cw + cw / 2;
  let svg = '<svg viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="none" xmlns="http://www.w3.org/2000/svg">';
  candles.forEach((k, i) => {
    const up = k.c >= k.o, col = up ? '#1baf7a' : '#e34948';
    const bw = Math.max(1, cw * 0.65);
    svg += '<line x1="' + x(i) + '" x2="' + x(i) + '" y1="' + y(k.h) + '" y2="' + y(k.l) + '" stroke="' + col + '" stroke-width="1"/>';
    const top = y(Math.max(k.o, k.c)), bot = y(Math.min(k.o, k.c));
    svg += '<rect x="' + (x(i) - bw / 2) + '" y="' + top + '" width="' + bw + '" height="' + Math.max(1, bot - top) + '" fill="' + col + '"/>';
  });
  // Lines at the same price share one label; labels are pushed apart so none overlap.
  const merged = [];
  lines.forEach(l => {
    const m = merged.find(o => Math.abs(o.v - l.v) <= Math.abs(l.v) * 0.0005);
    if (m) m.lab += ' / ' + l.lab; else merged.push(Object.assign({}, l));
  });
  merged.forEach(l => { l.y = y(l.v); l.ty = l.y + 3; });
  merged.sort((a, b) => a.y - b.y);
  for (let i = 1; i < merged.length; i++) {
    if (merged[i].ty - merged[i - 1].ty < 11) merged[i].ty = merged[i - 1].ty + 11;
  }
  merged.forEach(l => {
    svg += '<line x1="' + padL + '" x2="' + (W - padR) + '" y1="' + l.y + '" y2="' + l.y + '" stroke="' + l.c + '" stroke-width="1" ' + (l.dash ? 'stroke-dasharray="5,4"' : 'opacity="0.8"') + '/>';
    svg += '<text x="' + (W - padR + 4) + '" y="' + l.ty + '" font-size="10" fill="' + l.c + '">' + l.lab + ' ' + _recFmt(l.v) + '</text>';
  });
  svg += '<text x="' + padL + '" y="' + (H - 4) + '" font-size="10" fill="currentColor" opacity="0.6">' + escapeHtml(candles[0].date) + '</text>';
  svg += '<text x="' + (W - padR) + '" y="' + (H - 4) + '" font-size="10" fill="currentColor" opacity="0.6" text-anchor="end">' + escapeHtml(candles[n - 1].date) + '</text>';
  svg += '</svg>';
  box.innerHTML = svg;
}
