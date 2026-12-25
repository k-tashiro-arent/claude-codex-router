#!/usr/bin/env python3
"""claude-codex-router: decides whether to send work to Claude or Codex, from the headroom of both usage windows.

Main side and sub side: the side used mainly is set by --main claude|codex (or main in config, default claude). The other side is the sub side.

Windows: every window the API returns is handled (their number, length and limit are assumed to change).
  Claude: each window in limits of the usage API (every kind). The length is the one the name with the same reset states (five_hour, seven_day;
          name_length). When the name states none, or the reads disagree with it, it is estimated from the reads (estimate_length: the median,
          over the latest periods whose start lies closely between two reads, of the reset minus the middle of those reads); until some period's
          start has been read closely, only a lower bound (the largest reset minus the period's first read).
          Model-scoped windows (windows with a scope) are shown only, not used for the decision.
  Codex : every window in the response, under any key (the API returns the length); all are used. Kinds are named by the exact length
          (in days, hours or minutes, whichever divides it: 7d, 5h, 90m).

Usage is counted in cost (USD): token counts in the conversation logs × per-model price.
  Prices are taken at run time from LiteLLM's price data and cached in <DIR>/data/litellm-prices.json (sample refetches it when older than 1 day;
  when it cannot be fetched, the cache is used). prices in config can override them per model. Models without a price count as 0, with a note.
  Cost records: <DIR>/data/cost-claude.jsonl and cost-codex.jsonl (conversation logs can disappear, so what has been read is copied and accumulated).
  Use on other machines or on claude.ai is not included.

Limit amount (estimated per window at run time):
  If usage u is LIMIT_NOW_U (10%) or more, from the current window: 100 × cost from the window start (reset − window length) until now ÷ u
  (only when the length is known; history first when the cost records start after the window start or the window's cost is 0: see limit_usd).
  Below that, from history: going back 1 hour at a time from just before now, 100 × cost until the usage growth reaches one window's worth (100%) ÷ usage growth (%)
  (excluding time spent at the limit and time before the usage records start; no fixed span; not used if the growth is under 20%). If that is unavailable too, from the current window.
Exhaust probability X (probability of reaching the limit before the window's next reset) = P(S ≥ limit × (1 − u/100)).
  S is the distribution of the cost that would be used from now until the reset if there were no limit (x = reset − now, in seconds; any length).
  The lifecycle USD model uses both local cost streams. It uses reproducible synthetic references and recent spending at startup,
  shifts from the recent day to the full prefix over hours 24 to 72, and uses eligible paired historical intervals with longer records.
  With at least 28 days of history, horizons through 7 days use native first-day paths followed by historical spend increments.
  Exhaust probability integrates the weighted marginal at the reset. Mature weekly contracts follow these weighted scenarios. Other contracts follow equal-ranked cumulative paths through
  forecast anchors at resets, with monotone projection and linear interpolation to intermediate period boundaries.
  Held-back time is not used as it is: from the first read at or above 95% (U_HOLD) until the reset of that window,
  the inputs are replaced by use at the pace from the window start until that read (the use if there were no limit).
  A window with no cost to estimate from (no cost records on this machine for that side, or no limit in cost) gets X from its own usage growth instead:
    the historical Analog forecast run on the window's usage growth (in %; the growth seen at the first read of a period is spread evenly back to the period start),
    X = P(growth until the reset ≥ 100 − u). With a single read the growth is only the one spread evenly back to the period start, until reads accumulate.
  No X when the cost records are too short for a forecast, or the window's length is not known yet (no period read; the window is not used).

Decision (once a stage decides, later stages are not looked at):
  1. Full: if only one side has reached the limit (full in config, default 98%) in some window, the other side. If both have, go on.
  2. Guard: if X of any main-side window exceeds guard_risk in config (default 0.5), the sub side (the sub side's X is not looked at).
     When the main side reaches its limit, the side that drives the work with it stops too. If the sub side reaches its limit, work continues by
     returning to the main side (the delegation skills do so), so the sub side has no guard.
     Only one side read: that side, except that the sub side is chosen when the main side is read and over guard (the sub side's state is not needed).
  3. Compare: the side whose contract is expected to leave more cost ($) unused although it could be used. For a side, T = the next reset of its longest
     window (where unused cost is lost; a shorter window's leftover is still held by the longest one; with estimated lengths, every window that may be
     the longest counts and the earliest reset is taken). Along forecast paths of the use until T, the use actually possible is cut by every window's
     remaining amount in each of its periods (a period starting before T makes its whole limit usable); the cost that could still be used on top,
     as far as every window's period allows, is the leftover (contract_leftover); its mean over the paths is compared.
     If a side has no leftover in cost (a window without a limit in cost, X from usage growth, or a window without X), the cost cannot be compared:
     the leftover probability 1 − X of each side's longest window with X is compared instead, reason leftover_prob. If equal, or a side has no X at all, tie_default in config (default codex).

Usage records (each environment accumulates its own):
  <DIR>/data/usage.jsonl. 1 line = 1 read of 1 window {"ts", "side", "id": window kind, "win": window length (min; the API gives it for Codex only, lines of earlier versions have it for Claude too), "u": usage, "r": reset time,
  "scoped": whether the window is model-scoped, "src"}. Lines without id: Codex by the length; Claude (imported or from earlier versions) joined to
  the kind with the same reset times.
  DIR is the environment variable CLAUDE_CODEX_ROUTER_DIR (default ~/.claude-codex-router).
  How they are read (neither calls a model, so the windows are not used up):
    Claude: GET https://api.anthropic.com/api/oauth/usage (same as /usage in Claude Code; not publicly documented).
            The token is only read from $CLAUDE_CONFIG_DIR (default ~/.claude)/.credentials.json and never refreshed.
            On macOS, when it is stored in the Keychain, it is read with the security command.
    Codex : GET https://chatgpt.com/backend-api/wham/usage (the endpoint written in the Codex CLI executable; not publicly documented).
            The token is only read from $CODEX_HOME (default ~/.codex)/auth.json and never refreshed.

Usage:
  router.py now [--json] [--main claude|codex]   decide now (reads both and also adds them to the records). Exit code 0=both read 1=one side only 2=neither read
                                                 64=wrong argument or unknown command 70=stopped by an unexpected error
  router.py sample      reads both and adds them to the records; adds cost records from the conversation logs (the timer install.sh sets up calls it every 5 minutes)
  router.py forecast-cost SECONDS [SECONDS ...]   predict cumulative USD per side from retained local records and prices, as weighted atoms in JSON
"""
import bisect
import datetime
import json
import math
import os
import random
import re
import sys
import time
from itertools import chain

USAGE = """claude-codex-router: pick Claude or Codex for the next task from the headroom of both usage limits.

usage:
  router.py now [--json] [--main claude|codex]  decide now (reads both, also records). exit 0=both read 1=one side 2=neither
  router.py sample      read both and record; add cost rows from the conversation logs (the timer calls this every 5 min)
  router.py forecast-cost SECONDS [SECONDS ...]   predict cumulative USD per side from local records and prices (JSON; no network or writes)

now --json fields: pick, main, reason (full|guard|tie|leftover|leftover_prob|codex_unreadable|claude_unreadable|codex_not_logged_in|claude_not_logged_in|both_unreadable), tie,
  guard (main-side windows over guard_risk, when they sent the pick to the sub side), full (all windows at full, not model-scoped),
  claude_left_usd, codex_left_usd (expected leftover $ of each contract), claude_L, codex_L (leftover probability), windows, errors, notes. Data and settings: $CLAUDE_CODEX_ROUTER_DIR (default ~/.claude-codex-router)."""

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_DEFAULTS = os.path.join(os.path.dirname(HERE), 'defaults')   # when run directly from the repository
DIR = os.path.expanduser(os.environ.get('CLAUDE_CODEX_ROUTER_DIR') or '~/.claude-codex-router')
DATA = os.path.join(DIR, 'data')
USAGE_LOG = os.path.join(DATA, 'usage.jsonl')
COST_LOG = {'claude': os.path.join(DATA, 'cost-claude.jsonl'), 'codex': os.path.join(DATA, 'cost-codex.jsonl')}
COST_STATE = os.path.join(DATA, 'cost-state.json')
PRICE_FILE = os.path.join(DATA, 'litellm-prices.json')
FORECAST_FILE = os.path.join(DATA, 'forecast.json')   # forecast paths of every forecast window, written by sample
SAMPLE_STAMP = os.path.join(DATA, 'last-sample')   # when sample last ran (to check that periodic sampling has not stopped)
VERSION_FILE = os.path.join(DIR, '.version')       # stands in for the install time (when sample has never run yet)
TP = os.path.expanduser(os.environ.get('TOKEN_PACE_DIR') or '~/.claude/token-pace') + '/'   # claude-token-pace records (added to the usage records if found)
CLAUDE_HOME = os.path.expanduser(os.environ.get('CLAUDE_CONFIG_DIR') or '~/.claude')
CODEX_HOME = os.path.expanduser(os.environ.get('CODEX_HOME') or '~/.codex')
PRICE_URL = (os.environ.get('CLAUDE_CODEX_ROUTER_PRICE_URL')   # for tests (file:// also works)
             or 'https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json')


def _conf(name):
    """<DIR>/name, or the repository's defaults/name if it is missing."""
    for d in (DIR, REPO_DEFAULTS):
        f = os.path.join(d, name)
        if os.path.exists(f):
            return f
    return os.path.join(DIR, name)


def _load_json(name):
    try:
        return json.load(open(_conf(name)))
    except (OSError, ValueError):
        return {}


CONFIG = {'main': 'claude', 'guard_risk': 0.5, 'tie_default': 'codex', 'full': 98.0, 'claude_min_interval': 60,
          'prices': {}, **_load_json('config.json')}
MAIN = CONFIG['main'] if CONFIG['main'] in ('claude', 'codex') else 'claude'
GUARD_RISK = float(CONFIG['guard_risk'])     # guard: if the main side's exhaust probability exceeds this, send to the sub side
FULL = float(CONFIG['full'])                 # at or above this, the side is treated as unusable
try:   # if a Claude record read within this many seconds exists, use it without calling the API (calling repeatedly gives 429). 0 or less disables this
    CLAUDE_MIN_INTERVAL = float(CONFIG['claude_min_interval'])
except (TypeError, ValueError):
    CLAUDE_MIN_INTERVAL = 60.0
RECENT_MAX_AGE = 600   # max age (s) of the record used instead on 429. Records are every 5 minutes, so this is 2 records' worth
TIE_DEFAULT = CONFIG['tie_default'] if CONFIG['tie_default'] in ('claude', 'codex') else 'codex'
LIMIT_NOW_U = 10.0   # if usage is at least this, the limit is estimated from the current window
LIMIT_PRIOR_U = 20.0   # the previous periods' limit counts as this much usage (%) next to the current period's (limit_usd)
LEN_RECENT = 5     # the length is the median over this many latest periods whose start was bracketed closely (so that it follows a change)


# ---- prices (LiteLLM) ----
_prices = None
_price_src = None


def fetch_prices(timeout=30):
    """Fetch LiteLLM's price data and write the cache. Returns the price data."""
    import urllib.request
    with urllib.request.urlopen(PRICE_URL, timeout=timeout) as r:
        d = json.load(r)
    if not isinstance(d, dict) or len(d) < 100:
        raise ValueError('unexpected price data format')
    os.makedirs(DATA, exist_ok=True)
    tmp = f'{PRICE_FILE}.{os.getpid()}.tmp'   # its own name, so that runs writing at the same time do not replace each other's file
    with open(tmp, 'w') as f:
        json.dump(d, f)
    os.replace(tmp, PRICE_FILE)
    return d


def load_prices(refresh=False):
    """Price data. With refresh, refetch a cache older than 1 day. Fetch it if there is no cache. If fetching fails, the cache (empty if none)."""
    global _prices, _price_src
    if _prices is not None and not refresh:
        return _prices
    stale = not os.path.exists(PRICE_FILE) or time.time() - os.path.getmtime(PRICE_FILE) >= 86400
    if not os.path.exists(PRICE_FILE) or (refresh and stale):
        try:
            _prices, _price_src = fetch_prices(), 'fetched'
            return _prices
        except Exception as e:   # noqa: BLE001 — use the cache if fetching fails
            _price_src = f'fetch failed ({e})'
    try:
        _prices = json.load(open(PRICE_FILE))
        _price_src = _price_src or ('cache (older than 1 day)' if stale else 'cache')
    except (OSError, ValueError):
        _prices = {}
    return _prices


def price(model):
    """dict of USD per 1M tokens (in, out, cw5m, cw1h, cr). prices in config take precedence. None if not found."""
    return _model_price(model, load_prices())


def _model_price(model, d):
    """Resolve a model's USD price from the given LiteLLM data and configuration."""
    ov = (CONFIG.get('prices') or {}).get(model or '')
    e = None
    for k in (model, 'anthropic/' + (model or ''), 'openai/' + (model or ''), (model or '')[:-9] if (model or '')[-9:-8] == '-' else None):
        v = d.get(k) if k else None
        if isinstance(v, dict) and v.get('input_cost_per_token') is not None:
            e = v
            break
    if not e and not ov:
        return None
    out = {}
    if e:
        inp = e['input_cost_per_token']
        cw = e.get('cache_creation_input_token_cost', inp)
        g = lambda k, dflt: e[k] if e.get(k) is not None else dflt   # noqa: E731
        out = {'in': inp * 1e6, 'out': g('output_cost_per_token', 0.0) * 1e6, 'cw5m': g('cache_creation_input_token_cost', inp) * 1e6,
               'cw1h': g('cache_creation_input_token_cost_above_1hr', cw if cw is not None else inp) * 1e6,
               'cr': g('cache_read_input_token_cost', inp) * 1e6}
    out.update({k: float(v) for k, v in (ov or {}).items() if k in ('in', 'out', 'cw5m', 'cw1h', 'cr')})
    if 'in' not in out:
        return None
    for k in ('out', 'cw5m', 'cw1h', 'cr'):   # keys not given in the override (models not in LiteLLM) are treated as equal to in
        out.setdefault(k, out['in'])
    return out


def cost_of(side, row):
    """Cost (USD) of one row of the cost records. None if there is no price."""
    p = price(row.get('model'))
    if not p:
        return None
    return _token_cost(side, row, p)


def _token_cost(side, row, p):
    if side == 'claude':
        return (row.get('in', 0) * p['in'] + row.get('out', 0) * p['out'] + row.get('cw5m', 0) * p['cw5m']
                + row.get('cw1h', 0) * p['cw1h'] + row.get('cr', 0) * p['cr']) / 1e6
    return ((row.get('in', 0) - row.get('cached', 0)) * p['in'] + row.get('cached', 0) * p['cr'] + row.get('out', 0) * p['out']) / 1e6


# ---- cost records (copied from the conversation logs and accumulated) ----
def _walk_jsonl(root):
    for d, _, fs in os.walk(root):
        for f in fs:
            if f.endswith('.jsonl'):
                yield os.path.join(d, f)


def _ts(s):
    return datetime.datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()


def _claude_rows(path, start):
    """Token counts per response in a Claude Code conversation log (from byte start). Returns (list of rows, position read up to)."""
    out = []
    with open(path, 'rb') as f:
        f.seek(start)
        data = f.read()
    end = data.rfind(b'\n') + 1          # a partially written last line is left for next time
    for line in data[:end].decode('utf-8', 'replace').splitlines():
        if '"usage"' not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        m = d.get('message')
        if not isinstance(m, dict) or not isinstance(m.get('usage'), dict) or not d.get('timestamp') or not m.get('model'):
            continue
        u = m['usage']
        cc = u.get('cache_creation') or {}
        w1h, w5m = cc.get('ephemeral_1h_input_tokens'), cc.get('ephemeral_5m_input_tokens')
        if w1h is None and w5m is None:
            w5m, w1h = u.get('cache_creation_input_tokens') or 0, 0
        try:
            ts = _ts(d['timestamp'])
        except ValueError:
            continue
        out.append({'k': f'{m.get("id")}|{d.get("requestId")}', 'ts': ts, 'model': m['model'], 'in': u.get('input_tokens') or 0,
                    'out': u.get('output_tokens') or 0, 'cw5m': w5m or 0, 'cw1h': w1h or 0, 'cr': u.get('cache_read_input_tokens') or 0})
    return out, start + end


def _codex_rows(path, start, st, usage=None):
    """Increments of token_count in a Codex conversation log (from byte start). st is {model, tot, n} (continued from last time).
    If usage (a list) is given, the usage in token_count (rate_limits) is also added to it as usage record rows."""
    out = []
    with open(path, 'rb') as f:
        f.seek(start)
        data = f.read()
    end = data.rfind(b'\n') + 1
    for line in data[:end].decode('utf-8', 'replace').splitlines():
        if '"turn_context"' not in line and '"token_count"' not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        p = d.get('payload') or {}
        if d.get('type') == 'turn_context' or p.get('type') == 'turn_context':
            st['model'] = p.get('model') or st.get('model')
            continue
        if p.get('type') != 'token_count':
            continue
        if usage is not None and d.get('timestamp'):
            _codex_usage_rows(p.get('rate_limits') or {}, d['timestamp'], usage)
        tot = (p.get('info') or {}).get('total_token_usage')
        if not tot or not d.get('timestamp'):
            continue
        cur = [tot.get('input_tokens') or 0, tot.get('cached_input_tokens') or 0, tot.get('output_tokens') or 0]
        prev = st.get('tot')
        if prev and cur[0] < prev[0]:
            prev = None                      # the running total went back (counting restarted)
        dl = [c - (prev[k] if prev else 0) for k, c in enumerate(cur)]
        st['tot'] = cur
        if sum(dl) <= 0:
            continue
        st['n'] = (st.get('n') or 0) + 1
        try:
            ts = _ts(d['timestamp'])
        except ValueError:
            continue
        out.append({'k': f'{os.path.basename(path)}#{st["n"]}', 'ts': ts, 'model': st.get('model'), 'in': dl[0], 'cached': dl[1], 'out': dl[2]})
    return out, start + end


def _windows_in(v, has, path=()):
    """Every object under v (dicts and lists, any depth) that has all the keys of has, with its path of keys (any number of windows)."""
    if isinstance(v, dict):
        if all(v.get(k) is not None for k in has):
            yield path, v
            return
        for k, x in v.items():
            yield from _windows_in(x, has, path + (str(k),))
    elif isinstance(v, list):
        for i, x in enumerate(v):
            yield from _windows_in(x, has, path + (str(i),))


def _codex_usage_rows(rl, stamp, out):
    """rate_limits in a Codex conversation log → usage record rows: every window in it (any number, any key)."""
    try:
        ts = int(_ts(stamp))
    except ValueError:
        return
    found = list(_windows_in(rl, ('window_minutes', 'used_percent', 'resets_at')))
    lens = [w.get('window_minutes') for _, w in found]
    for path, w in found:
        try:
            out.append({'ts': ts, 'side': 'codex', 'win': int(w['window_minutes']), 'u': float(w['used_percent']), 'r': int(w['resets_at']),
                        'src': 'codex-sessions', **({'place': '.'.join(path)} if lens.count(w['window_minutes']) > 1 else {})})
        except (TypeError, ValueError, KeyError):
            continue


def _token_pace_rows(path, start, name):
    """claude-token-pace records (from byte start) → usage record rows. Returns (list of rows, position read up to)."""
    with open(path, 'rb') as f:
        f.seek(start)
        data = f.read()
    end = data.rfind(b'\n') + 1
    out = []
    for line in data[:end].decode('utf-8', 'replace').splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        if name == 'pace.jsonl':   # Claude: every field k with a reset field k + 'r'; which window it is, is found from the reset times (load_series)
            vals = [('claude', k, None, d.get(k), d.get(k + 'r')) for k in d if k != 'ts' and k + 'r' in d]
        else:                      # Codex: every group of fields w<suffix> (length Codex reported), u<suffix>, r<suffix>
            vals = [('codex', None, d.get(k), d.get('u' + k[1:]), d.get('r' + k[1:])) for k in d if k.startswith('w') and 'u' + k[1:] in d and 'r' + k[1:] in d]
        for side, key, win, u, r in vals:
            try:
                if (key or win) and r and u is not None:
                    row = {'ts': int(d['ts']), 'side': side, 'u': float(u), 'r': int(r), 'src': 'token-pace'}
                    row.update({'tp': key} if key else {'win': int(win)})
                    out.append(row)
            except (TypeError, ValueError, KeyError):
                continue
    return out, start + end


def sync_costs(full=False, wait=True):
    """Add the new part of the conversation logs to the cost records. Unless full, read from the previous position (if there are no cost records yet, the first now or sample reads everything).
    In the same read, add the usage in the Codex conversation logs and the claude-token-pace records (if found) to the usage records (overlapping rows are not added).
    One run at a time (flock on COST_STATE.lock): two runs reading the same previous position would add the same rows twice.
    If another run holds the lock, wait for it, or (not wait) return None without adding anything.
    Returns {side: rows added, 'usage': usage rows added}."""
    import fcntl
    os.makedirs(DATA, exist_ok=True)
    with open(COST_STATE + '.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        return _sync_costs(full)


def _sync_costs(full):
    import fcntl
    try:
        state = json.load(open(COST_STATE))
    except (OSError, ValueError):
        state = {}
    if not state and not full:
        return {}
    added = {}
    usage, reread = [], bool(full)   # reread: a part read before was read again (usage rows may overlap)
    for side, root in (('claude', os.path.join(CLAUDE_HOME, 'projects')), ('codex', os.path.join(CODEX_HOME, 'sessions'))):
        ss = state.setdefault(side, {})
        have = {}
        if side == 'claude':
            for x in _iter_jsonl(COST_LOG[side]):
                have[x.get('k')] = max(have.get(x.get('k'), -1), x.get('out', 0))
        new = []
        for path in _walk_jsonl(root):
            try:
                size, mtime = os.path.getsize(path), os.path.getmtime(path)
            except OSError:
                continue
            prev = ss.get(path) or {}
            if prev.get('size') == size and prev.get('mtime') == mtime:
                continue
            pos = prev.get('pos', 0) if prev.get('size', 0) <= size else 0
            reread = reread or (bool(prev) and pos == 0)
            if side == 'claude':
                rows, pos = _claude_rows(path, pos)
                for x in rows:
                    if x['out'] > have.get(x['k'], -1):
                        have[x['k']] = x['out']
                        new.append(x)
                ss[path] = {'size': size, 'mtime': mtime, 'pos': pos}
            else:
                cst = {k: prev.get(k) for k in ('model', 'tot', 'n')} if pos else {}
                rows, pos = _codex_rows(path, pos, cst, usage)
                new += rows
                ss[path] = {'size': size, 'mtime': mtime, 'pos': pos, **cst}
        if new:
            os.makedirs(DATA, exist_ok=True)
            with open(COST_LOG[side], 'a') as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                for x in sorted(new, key=lambda x: x['ts']):
                    f.write(json.dumps(x) + '\n')
        added[side] = len(new)
    tp = state.setdefault('token-pace', {})
    for name in ('pace.jsonl', 'codex.jsonl'):
        path = TP + name
        try:
            size, mtime = os.path.getsize(path), os.path.getmtime(path)
        except OSError:
            continue
        prev = tp.get(name) or {}
        if prev.get('size') == size and prev.get('mtime') == mtime:
            continue
        pos = prev.get('pos', 0) if prev.get('size', 0) <= size else 0
        reread = reread or (bool(prev) and pos == 0)
        rows, pos = _token_pace_rows(path, pos, name)
        usage += rows
        tp[name] = {'size': size, 'mtime': mtime, 'pos': pos}
    if usage and reread:
        have = {(x['ts'], x['side'], x.get('r'), x.get('u')) for x in _iter_jsonl(USAGE_LOG)}   # imported rows may carry other kinds
        uniq = []
        for x in usage:
            k = (x['ts'], x['side'], x.get('r'), x.get('u'))
            if k not in have:
                have.add(k)
                uniq.append(x)
        usage = uniq
    record(sorted(usage, key=lambda x: x['ts']))
    added['usage'] = len(usage)
    os.makedirs(DATA, exist_ok=True)
    tmp = f'{COST_STATE}.{os.getpid()}.tmp'
    with open(tmp, 'w') as f:
        json.dump(state, f)
    os.replace(tmp, COST_STATE)
    return added


def _iter_jsonl(path, complete_only=False):
    try:
        f = open(path, 'rb' if complete_only else 'r')
    except OSError:
        return
    with f:
        for line in f:
            if complete_only and not line.endswith(b'\n'):
                break
            try:
                yield json.loads(line)
            except ValueError:
                continue


def read_jsonl(path):
    return list(_iter_jsonl(path))


def cost_events(side, scope_model=None):
    """[(time, cost)] (in time order) and the list of models without a price. For Claude, each response becomes its one row with the largest output."""
    rows = read_jsonl(COST_LOG[side])
    if side == 'claude':
        best = {}
        for x in rows:
            k = x.get('k')
            if k not in best or x.get('out', 0) > best[k].get('out', 0):
                best[k] = x
        rows = list(best.values())
    else:
        rows = list({x.get('k'): x for x in rows}.values())
    ev, miss = [], set()
    for x in rows:
        if scope_model and scope_model.lower() not in (x.get('model') or '').lower():
            continue
        c = cost_of(side, x)
        if c is None:
            if x.get('model') != '<synthetic>':   # responses Claude Code writes itself (the API was not called)
                miss.add(x.get('model') or '(no model recorded)')
            c = 0.0
        ev.append((x['ts'], c))
    ev.sort()
    return ev, sorted(miss)


# ---- cost series (for the limit amount) ----
Q = 900


class CostSeries:
    """Cost every 15 minutes (for the limit amount). x[i] = cost in [T0 + i·Q, T0 + (i+1)·Q). T0 is local midnight of the first day with a cost.
    cost_between sums the events themselves (not the slots), so that the cost of the last few minutes counts with the usage read now."""

    def __init__(self, ev, t_end, slots=True, history_start=None):
        self._ts, self._cum = [], [0.0]
        for t, c in sorted(e for e in ev if e[0] < t_end):
            self._ts.append(t)
            self._cum.append(self._cum[-1] + c)
        first = history_start if history_start is not None else (ev[0][0] if ev else t_end)
        d0 = datetime.datetime.fromtimestamp(first).date()
        self.T0 = time.mktime((d0.year, d0.month, d0.day, 0, 0, 0, 0, 0, -1))
        if not slots:
            return
        self.n = int((t_end - self.T0) // Q) + 1   # the last slot is the (partial) one containing t_end
        self.x = [0.0] * self.n
        for t, c in ev:
            i = int((t - self.T0) // Q)
            if 0 <= i < self.n:
                self.x[i] += c
        self.cs = [0.0]
        for v in self.x:
            self.cs.append(self.cs[-1] + v)

    def S(self, i, n):
        return self.cs[min(i + n, self.n)] - self.cs[max(min(i, self.n), 0)]

    def cost_between(self, a, b):
        """Cost of the events in [a, b)."""
        return self._cum[bisect.bisect_left(self._ts, b)] - self._cum[bisect.bisect_left(self._ts, a)]


# ---- forecast of the use from now (the use if there were no limit) ----
U_HOLD = 95.0          # from this usage on, use is held back. Held-back time in the inputs is replaced
HOLD_STEP = 900        # the replaced use is spread every this many seconds
FC_GRID = 300          # past starts every this many seconds back from now (so that they share the time of day of now)
FC_HALFLIFE = 14 * 86400.0   # recency: a start this long ago weighs half
FC_SPAN = 10 * FC_HALFLIFE   # starts older than this are not used (they weigh under 0.001)
FC_ESS = 1000          # effective number of starts the kernel width is set to
FC_FRAC = 0.3          # with short records, at most this share of the starts (so that the state still counts)
FC_MIX = 2.0           # share of the distribution of all past outcomes: FC_MIX / (FC_MIX + outcomes of length x in the records) (forecast)
FC_TAUS = (3600.0, 6 * 3600.0, 86400.0, 7 * 86400.0)   # time constants of the decayed sums that describe the state
N_SAMP = 400


class _Cum:
    def __init__(self, ev):
        self.ts = [e[0] for e in ev]
        self.c = [0.0]
        for e in ev:
            self.c.append(self.c[-1] + e[1])

    def at(self, t):
        return self.c[bisect.bisect_left(self.ts, t)]


def held_back(sers, t):
    """[(from, to, window start, window length in s)] of the held-back time known at t: in each period of each window (not model-scoped), from the first read
    at or above U_HOLD (at or before t) until the period ends (cut at t). A period reset in the middle (usage back to 0 with the same reset time)
    ends at the first read after that reset, and the period after it starts there. A change of the limit in the middle ends the held-back time
    the same way, and it is looked for again on the new scale (the window start stays the period's)."""
    out = []
    for ser in sers:
        if ser.scoped:
            continue
        for g in ser.groups:
            tc = next((p for p, u in g['pts'] if u >= U_HOLD and p <= t), None)
            end = min(g['end'], t)
            if tc is not None and end > tc:
                out.append((tc, end, g['start'], ser.win))
    return out


def unheld(ev, held):
    """ev (events before now) with the held-back time replaced by use at the pace before it (from the window start until the first read at or above U_HOLD),
    spread every HOLD_STEP seconds; shorter windows overwrite longer ones. The forecast is of the use if there were no limit, so the inputs are too.
    Only the held-back time itself is replaced: events outside it stay as they are, even in the same HOLD_STEP cell."""
    hs = [h for h in sorted(held, key=lambda h: h[3]) if h[0] - h[2] >= HOLD_STEP]
    if not hs:
        return ev
    cum = _Cum(ev)
    done, add = [], []   # done: the replaced time so far, [(from, to)] apart and in order (shorter windows first)
    for tc, end, start, _ in hs:
        pace = (cum.at(tc) - cum.at(start)) / (tc - start)
        a = tc
        for d0, d1 in done + [(end, end)]:       # the parts of [tc, end) not replaced yet
            b = min(d0, end)
            k = math.floor(a / HOLD_STEP)
            while a < b:
                c = min(b, (k + 1) * HOLD_STEP)
                if c > a:
                    add.append(((a + c) / 2, pace * (c - a)))
                    a = c
                k += 1
            a = max(a, d1)
        merged = []
        for d0, d1 in sorted(done + [(tc, end)]):
            if merged and d0 <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], d1))
            else:
                merged.append((d0, d1))
        done = merged
    starts = [d0 for d0, _ in done]

    def replaced(s):
        i = bisect.bisect_right(starts, s) - 1
        return i >= 0 and s < done[i][1]
    out = [e for e in ev if not replaced(e[0])] + add
    out.sort()
    return out


def _decayed(ev, grid):
    """For each time s of grid (ascending): [log1p(Σ over events before s of cost × exp(−(s − time)/τ)) for τ in FC_TAUS]."""
    out = []
    acc = [0.0] * len(FC_TAUS)
    last = grid[0] if grid else 0.0
    k = 0
    for s in grid:
        dt = s - last
        acc = [a * math.exp(-dt / tau) for a, tau in zip(acc, FC_TAUS)]
        last = s
        while k < len(ev) and ev[k][0] < s:
            te, c = ev[k]
            acc = [a + c * math.exp(-(s - te) / tau) for a, tau in zip(acc, FC_TAUS)]
            k += 1
        out.append([math.log1p(a) for a in acc])
    return out


def _day_frac(s):
    lt = time.localtime(s)
    return (lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec) / 86400.0


class Analog:
    """Forecast of the use in [t, t + x) for any x (seconds) from the events before t: the actual use that followed past starts s (s + x ≤ t),
    the starts whose state was like the state at t weighing more. State: the decayed sums of the use before the time (FC_TAUS) and the time of day.
    Weight of s = 0.5^((t − s)/FC_HALFLIFE) × exp(−d²/2h²) with d the distance of the states (each sum in units of its spread over the starts,
    the time of day in units of 3 hours), h set so that the effective number of starts is FC_ESS (at most FC_FRAC of them).
    x longer than half of the records: the sum of ⌈x/xb⌉ outcomes for xb = half of the records, drawn independently, scaled by x/(⌈x/xb⌉·xb).
    plain: every start weighs the same (no state, no recency): the distribution of all past outcomes."""

    def __init__(self, plain=False):
        self.plain = plain

    def fit(self, ev, t):
        self.t = t
        self.first = ev[0][0] if ev else None
        self.grid = []
        if self.first is None:
            return self
        n = int((t - max(self.first, t - FC_SPAN)) // FC_GRID)
        self.grid = [t - j * FC_GRID for j in range(n, 0, -1)]          # ascending, all before t
        if not self.grid:
            return self
        self.first = max(self.first, self.grid[0])
        self.cum = _Cum(ev)
        if self.plain:
            return self
        lo = bisect.bisect_left(ev, (self.grid[0] - 7 * max(FC_TAUS), -math.inf))   # older events no longer add to the sums
        f = _decayed(ev[lo:], self.grid + [t])
        fq, f = f[-1], f[:-1]
        sd = []
        for k in range(len(FC_TAUS)):
            col = [r[k] for r in f]
            m = sum(col) / len(col)
            sd.append(max(math.sqrt(sum((v - m) ** 2 for v in col) / len(col)), 1e-3))
        tq = _day_frac(t)
        self.d2 = []
        for s, fs in zip(self.grid, f):
            dd = abs(_day_frac(s) - tq)
            dd = min(dd, 1 - dd) * 24.0 / 3.0
            self.d2.append(dd * dd + sum(((a - b) / v) ** 2 for a, b, v in zip(fs, fq, sd)))
        self.rec = [0.5 ** ((t - s) / FC_HALFLIFE) for s in self.grid]
        return self

    def _weights(self, m):
        if self.plain:
            return [1.0] * m
        rec, d2 = self.rec[:m], self.d2[:m]
        target = min(FC_ESS, max(FC_FRAC * m, 1.0))
        if target >= m:
            return rec

        def ess_of(h):
            k = 1.0 / (2 * h * h)
            w = [r * math.exp(-d * k) if d * k < 700 else 0.0 for r, d in zip(rec, d2)]
            s1, s2 = sum(w), sum(v * v for v in w)
            return (s1 * s1 / s2 if s2 > 0 else 0.0), w
        h0 = math.sqrt(max(sorted(d2)[min(int(target), m - 1)], 1e-6) / 2)
        lo, hi = h0 / 16, h0 * 16
        for _ in range(14):
            mid = math.sqrt(lo * hi)
            if ess_of(mid)[0] < target:
                lo = mid
            else:
                hi = mid
        return ess_of(hi)[1]

    def predict_paths(self, offsets, n=N_SAMP, seed=0):
        """n paths of the cumulated use at each of offsets (seconds, ascending): each from one start s drawn with the weights for the horizon x = the last
        offset (cum(s + o) − cum(s)); x longer than half of the records: ⌈x/xb⌉ segments of x/⌈x/xb⌉ from starts drawn independently, one after another."""
        if not self.grid:
            return None
        x = offsets[-1]
        xb = min(x, (self.t - self.first) / 2)
        m = bisect.bisect_right(self.grid, self.t - xb)
        w = self._weights(m) if m and xb > 0 else []
        if not w or sum(w) <= 0:
            return None
        rng = random.Random(seed)
        k = int(math.ceil(x / xb - 1e-9))
        seg = x / k
        idx = rng.choices(range(m), weights=w, k=n * k)
        out = []
        for i in range(n):
            starts = [self.grid[j] for j in idx[i * k:(i + 1) * k]]
            full = [self.cum.at(s + seg) - self.cum.at(s) for s in starts]
            path = []
            for o in offsets:
                j = min(int(o // seg), k - 1)
                s = starts[j]
                path.append(sum(full[:j]) + self.cum.at(s + (o - j * seg)) - self.cum.at(s))
            out.append(path)
        return out

    def predict(self, xs, n=N_SAMP, seed=0):
        """Samples of the use in [t, t + x) for each x of xs (seconds). None if there are no records."""
        rng = random.Random(seed)
        out = []
        for x in xs:
            if not self.grid:
                out.append(None)
                continue
            xb = min(x, (self.t - self.first) / 2)
            m = bisect.bisect_right(self.grid, self.t - xb)                # starts whose outcome is known
            w = self._weights(m) if m and xb > 0 else []
            if not w or sum(w) <= 0:
                out.append(None)
                continue
            ys = [self.cum.at(s + xb) - self.cum.at(s) for s in self.grid[:m]]
            k = int(math.ceil(x / xb - 1e-9))
            draws = rng.choices(ys, weights=w, k=n * k)
            out.append([sum(draws[i * k:(i + 1) * k]) * x / (k * xb) for i in range(n)])
        return out


def forecast_paths(ev, t, offsets, n=N_SAMP, seed=0):
    """Paths of the cumulated use from t at each of offsets (seconds, ascending; the last is the horizon), the same mixture as forecast for the horizon:
    each path follows one past start (or, beyond half of the records, a few starts one after another), so the uses at the offsets belong together."""
    if not ev or not offsets:
        return None
    a = Analog().fit(ev, t).predict_paths(offsets, n, seed)
    b = Analog(plain=True).fit(ev, t).predict_paths(offsets, n, seed + 1)
    if not a or not b:
        return a or b
    k = int(round(n * FC_MIX / (FC_MIX + (t - ev[0][0]) / offsets[-1])))
    return a[:n - k] + b[:k]


def forecast(ev, t, xs, n=N_SAMP, seed=0):
    """Samples of the use in [t, t + x) for each x of xs (seconds) from the events ev before t (a list in the order of xs; None where there are no records).
    A mixture of Analog (by the state) and the distribution of all past outcomes; the latter's share is FC_MIX / (FC_MIX + n_b), n_b = (t − first event) / x,
    the number of outcomes of length x the records hold (when they are few, choosing among them by the state is unreliable)."""
    if not ev:
        return [None for _ in xs]
    a = Analog().fit(ev, t).predict(xs, n, seed)
    b = Analog(plain=True).fit(ev, t).predict(xs, n, seed + 1)
    out = []
    for x, sa, sb in zip(xs, a, b):
        if not sa or not sb:
            out.append(sa or sb)
            continue
        k = int(round(n * FC_MIX / (FC_MIX + (t - ev[0][0]) / x)))
        out.append(sa[:n - k] + sb[:k])
    return out


# ---- usage records ----
CONFIRM = 1800   # whether a rise or drop in usage is real is decided by majority vote of the observations within this many seconds after it
EPS = 0.5        # margin (%) within which usage values are treated as equal
RESET_U = 5.0    # only a drop to this or below in the middle of a period is treated as a reset (a reset counts again from 0)
RESCALE_CONFIRM = 3 * 3600   # a drop above RESET_U is a change of the limit only if no observation within this many seconds after it is back at the level
RESCALE_MIN_N = 5            # ... and they are at this many times or more, the last one CONFIRM or more after it (a few stale values in a row are not enough)
RESCALE_DROP = 2.0           # ... and it drops by at least this much (%; sources may disagree by 1 in rounding for hours)
RESCALE_RATIO = 0.8          # ... and to at most this share of the level (stale values from other sessions lag by a little)


def clean_points(pts):
    """From the observations [(ts, u)] of one period (in time order), drop stale values and cut at resets and at changes of the limit in the middle.
    Returns a list of segments (usage never decreases within a segment). A segment after the first starts at or below RESET_U after a reset, and above
    RESET_U after a change of the limit (the period goes on, its usage shown on a new scale).
    Several sessions each write the last usage they received, so stale values mix in between new ones.
    A risen value is taken if most later observations are the same or higher (this drops values that only look risen because of mixed-in stale values; values at or below RESET_U that look post-reset are not counted).
    A dropped value starts a new segment as a reset if it is at or below RESET_U and most later observations are also below the current value.
    A value above RESET_U dropped by at least RESCALE_DROP and to at most RESCALE_RATIO of the current value starts a new segment as a change of the limit
    if observations follow within RESCALE_CONFIRM seconds at RESCALE_MIN_N or more distinct times, the last one at least CONFIRM seconds after it,
    and none of them is back at the current value.
    Otherwise a dropped value is discarded as a stale value.
    Later observations: those within CONFIRM seconds. If there are none, the next one.
    The later observations are kept counted by value (a Fenwick tree over the distinct values) as the range slides, so dense observations
    do not make each point recount everything within CONFIRM seconds. Those within RESCALE_CONFIRM are looked at only for a drop that may be a change
    of the limit, and the part already found below the current value is not looked at again."""
    vals = sorted({u for _, u in pts})
    ts = [t for t, _ in pts]
    tree = [0] * (len(vals) + 1)

    def add(u, d):
        k = bisect.bisect_left(vals, u) + 1
        while k <= len(vals):
            tree[k] += d
            k += k & -k

    def below(k):   # the number of later observations among the k smallest distinct values
        c = 0
        while k > 0:
            c += tree[k]
            k -= k & -k
        return c

    segs, level, j, a, b = [[]], None, 0, 0, 0   # [a, b): the later observations now counted (within CONFIRM)
    chk = [None, 0, None]   # for a change of the limit: [level, up to which index the observations are below it, the first one back at it]
    for i, (t, u) in enumerate(pts):
        j = max(j, i + 1)
        while j < len(pts) and pts[j][0] <= t + CONFIRM:
            j += 1
        e = min(max(j, i + 2), len(pts))
        while b < e:
            add(pts[b][1], 1)
            b += 1
        while a < i + 1:
            add(pts[a][1], -1)
            a += 1
        n = b - a
        if level is None:
            segs[-1].append((t, u))
            level = u
        elif u >= level - EPS:
            k = bisect.bisect_left(vals, u - EPS)
            lo = below(k)
            hi = n - lo
            if RESET_U < level:   # values that look post-reset (at or below RESET_U) are not counted
                lo -= below(min(k, bisect.bisect_right(vals, RESET_U)))
            if hi >= lo:
                level = max(level, u)
                segs[-1].append((t, level))
        else:
            lo = below(bisect.bisect_left(vals, level - EPS))
            if u <= RESET_U and n and lo > n - lo:
                segs.append([(t, u)])
                level = u
            elif u > RESET_U and level - u >= RESCALE_DROP and u <= level * RESCALE_RATIO:
                j2 = bisect.bisect_right(ts, t + RESCALE_CONFIRM)   # the observations within RESCALE_CONFIRM: (i, j2)
                if j2 - (i + 1) >= RESCALE_MIN_N and ts[j2 - 1] - t >= CONFIRM:
                    if chk[0] != level or (chk[2] is not None and chk[2] <= i):
                        chk[:] = [level, i, None]
                    if chk[2] is None:
                        m = max(chk[1], i) + 1
                        while m < j2 and pts[m][1] < level - EPS:
                            m += 1
                        chk[1], chk[2] = m - 1, (m if m < j2 else None)
                    if chk[2] is None and len(set(ts[i + 1:j2])) >= RESCALE_MIN_N:
                        segs.append([(t, u)])
                        level = u
    return segs


def row_id(x):
    """Window kind of a record row. Claude: the id the API gave; rows without one (imported from claude-token-pace or written by earlier versions) get a
    provisional kind ('legacy:...'), which load_series joins to the API's kind with the same reset times. Codex: the exact length the API gave
    (rows of earlier versions too, whatever their id)."""
    if x.get('id') and x.get('side') != 'codex':
        return x['id']
    if x.get('side') == 'claude':
        return f'legacy:{x["tp"]}' if x.get('tp') else f'legacy:{x.get("win")}'
    try:   # Codex: by the exact length the API gave (the place in the response too, when two windows are as long)
        return exact_label(int(x['win'])) + (f'@{x["place"]}' if x.get('place') else '')
    except (KeyError, TypeError, ValueError):
        return x.get('id') or '?'


def exact_label(win_min):
    """An exact length (whole minutes) as days, hours or minutes, in the largest unit that divides it (10080 → 7d, 300 → 5h, 90 → 90m)."""
    if win_min % 1440 == 0:
        return f'{win_min // 1440}d'
    if win_min % 60 == 0:
        return f'{win_min // 60}h'
    return f'{win_min}m'


def _join_legacy(reads, scoped=()):
    """{kind: [(ts, r, ...)]} → the same with each provisional kind ('legacy:...') joined to the API's kind (not model-scoped: earlier versions and
    claude-token-pace recorded only windows without a scope) whose reset times match most of its reads. A read matches a reset differing by less than
    1/20 of the time from the read to its reset (a part of a lower bound of the length, so the match does not depend on the length).
    A provisional kind matching none, or two kinds equally, stays as it is."""
    resets = {k: sorted(v[1] for v in rs if v[1]) for k, rs in reads.items() if not k.startswith('legacy:') and k not in scoped}
    out = {k: list(v) for k, v in reads.items() if not k.startswith('legacy:')}
    for k, rs in reads.items():
        if not k.startswith('legacy:'):
            continue
        hits = {}
        for v in rs:
            if not v[1] or v[0] >= v[1]:
                continue
            tol = (v[1] - v[0]) / 20
            for kk, rr in resets.items():
                i = bisect.bisect_left(rr, v[1] - tol)
                if i < len(rr) and abs(rr[i] - v[1]) < tol:
                    hits[kk] = hits.get(kk, 0) + 1
        best = sorted(hits.values(), reverse=True)
        to = max(hits, key=hits.get) if best and (len(best) == 1 or best[0] > best[1]) else k
        out.setdefault(to, []).extend(rs)
    return out


def periods_of(reads):
    """Periods [(first read, reset, read before the first read or None, largest usage)] from reads [(ts, r, u)] in time order. A read starts a new period
    when the previous period's reset has passed (its reset can drift between reads of one period: the latest is kept); a read after its own reset
    (an old session reporting a period already over) or without a reset (no period running) starts none; the read before is the latest one that showed
    a running period or none (not an old value). No tolerance in time is used."""
    out, cur, prev = [], None, None
    for ts, r, u in sorted(reads, key=lambda v: v[0]):
        if r and ts < r:
            if cur is None or ts >= cur[1]:
                cur = [ts, r, prev, u or 0.0]
                out.append(cur)
            else:
                cur[1] = max(cur[1], r)
                cur[3] = max(cur[3], u or 0.0)
        if not (r and ts >= r):   # a read of a period already over (an old value) says nothing about whether a new period has started
            prev = ts
    return [tuple(c) for c in out]


def win_label(win_min):
    """Length (min) as hours or days, to 1 decimal (an estimated length such as 299.8 min shows as 5h)."""
    try:
        w = float(win_min)
    except (TypeError, ValueError):
        return '?'
    return f'{round(w / 60, 1):g}h' if w < 1440 - 3 else f'{round(w / 1440, 1):g}d'


class Series:
    """Holds the observations [(ts, u, r)] of one window, split into periods (one per reset)."""

    def __init__(self, side, wid, win_min, samples, scoped=False, known=True, lo=None, hi=None, contiguous=None, ordered=False):
        self.side, self.id, self.win_min, self.win, self.scoped, self.known = side, wid, win_min, win_min * 60, scoped, known
        self.lo, self.hi = (win_min, win_min) if lo is None else (lo, hi)    # the length is in [lo, hi] (min; hi inf: only a lower bound)
        self.contiguous = contiguous    # whether each period starts at the previous reset (True), later (False), or not known (None)
        self.len_note = None            # set when the length the name states disagrees with the reads (load_series)
        self.name = f'{side}-{wid}'
        # drop values (t >= r) from old sessions that keep reporting a period already reset. A new period starts at the first read after the previous
        # period's reset (periods_of); the reset may drift between the reads of one period (the latest is kept)
        valid = ((t, u, r) for t, u, r in samples if r and t < r)
        s = valid if ordered else sorted(valid)
        clusters = []
        for t, u, r in s:
            if clusters and t < clusters[-1]['r']:
                clusters[-1]['pts'].append((t, u))
                clusters[-1]['r'] = max(clusters[-1]['r'], r)
                continue
            clusters.append({'r': r, 'pts': [(t, u)]})
        groups = []
        for c in clusters:
            segs = clean_points(c.pop('pts'))  # already ordered by time, then by usage
            groups.append({'r': c['r'], 'pts': segs[0]})
            for sg in segs[1:]:
                if sg[0][1] > RESET_U:   # a change of the limit (clean_points): the period goes on, its usage on a new scale (ratio: new ÷ old)
                    groups.append({'r': c['r'], 'pts': sg, 'from': sg[0][1], 'ratio': sg[0][1] / groups[-1]['pts'][-1][1]})
                else:
                    groups.append({'r': c['r'], 'pts': sg, 'start': sg[0][0]})
        groups.sort(key=lambda c: c['pts'][0][0])
        for i, g in enumerate(groups):
            if 'ratio' in g:          # the same period as the part before the change
                g['start'] = groups[i - 1]['start']
            g.setdefault('start', min(g['r'] - self.win, g['pts'][0][0]))
            g.setdefault('from', 0.0)   # the usage the part starts from (0, except after a change of the limit)
            nxt = groups[i + 1]['pts'][0][0] if i + 1 < len(groups) else None
            g['end'] = min(g['r'], nxt) if nxt else g['r']
        k = 1.0
        for g in reversed(groups):     # k: converts the part's usage to the scale of the latest part
            g['k'] = k
            k *= g.get('ratio', 1.0)
        self.groups = groups
        gs = [(g['pts'][0][0], g['end'], [p for p, _ in g['pts']], [u for _, u in g['pts']]) for g in groups]
        self._gs, self._firsts, self._base = gs, [g[0] for g in gs], []
        self.first = gs[0][0] if gs else float('inf')
        acc = 0.0
        for g, (_, _, _, us) in zip(groups, gs):
            self._base.append(acc)
            acc += g['k'] * (us[-1] - g['from'])

    def total(self, t):
        """Running total used up to t (%; summed across resets, on the scale of the latest limit)."""
        i = bisect.bisect_right(self._firsts, t) - 1
        if i < 0:
            return 0.0
        _, _, xs, us = self._gs[i]
        g = self.groups[i]
        return self._base[i] + g['k'] * (us[bisect.bisect_right(xs, t) - 1] - g['from'])

    def period_at(self, t):
        """(start, reset) of the period t is in, or None. After a reset in the middle of a period (usage back to 0 with the same reset time), the start
        is the first read after it. After a change of the limit, the period goes on: the start stays."""
        i = bisect.bisect_right(self._firsts, t) - 1
        if i < 0 or t >= self._gs[i][1]:
            return None
        return self.groups[i]['start'], self.groups[i]['r']

    def u_at(self, t):
        """Usage at t (0 after a period ends, until the next period is observed)."""
        i = bisect.bisect_right(self._firsts, t) - 1
        if i < 0 or t >= self._gs[i][1]:
            return 0.0
        _, _, xs, us = self._gs[i]
        return us[bisect.bisect_right(xs, t) - 1]


def estimate_length(reads):
    """Length of a window (min) from its reads [(ts, r, u)] (r None when no period was running), not from its kind (the usage API gives none, and it may
    change). Periods whose usage stayed 0 are not used as evidence (claude-token-pace recorded a placeholder reset while nothing was used); with nothing
    else, they give a lower bound only.
    Each period started at or before its first read t1 and after the read before it t0, so its length is in [r − t1, r − t0]. A period is bracketed
    closely when t1 − t0 is at most twice the usual bracket of the window (the median of t1 − t0 over its periods) and under half of r − t1.
    Returns {'len', 'lo', 'hi', 'known', 'contiguous'} or None without periods:
      known: the median, over the latest LEN_RECENT closely bracketed periods, of the middle of their brackets (so that it follows a change of the length,
             and a period that ended early does not move it); lo/hi: the bracket of that period. If a later period's r − t1 exceeds hi (the length grew),
             not known any more.
      not known: the largest r − t1 (a lower bound only; hi inf).
      contiguous: whether closely bracketed periods start at the previous period's reset (each bracket contains it) or after it (a gap); None if no evidence."""
    every = periods_of(reads)
    if not every:
        return None
    ps = [p[:3] for p in every if p[3] > 0]
    if not ps:   # nothing used yet: a lower bound only
        low = max((r - t1) / 60 for t1, r, _, _ in every)
        return {'len': low, 'lo': low, 'hi': math.inf, 'known': False, 'contiguous': None}
    widths = sorted(t1 - t0 for t1, _, t0 in ps if t0 is not None)
    usual = widths[len(widths) // 2] if widths else None
    tight = [(k, t1, r, t0) for k, (t1, r, t0) in enumerate(ps) if t0 is not None and t1 - t0 <= 2 * usual and t1 - t0 < (r - t1) / 2]
    lows = [(r - t1) / 60 for t1, r, _ in ps]
    cont = []
    for k, t1, r, t0 in tight:
        if k > 0:
            prev_r = ps[k - 1][1]
            cont.append(t0 <= prev_r <= t1)
    contiguous = (sum(cont) > len(cont) / 2) if cont else None
    if not tight:
        return {'len': max(lows), 'lo': max(lows), 'hi': math.inf, 'known': False, 'contiguous': contiguous}
    last = sorted(tight[-LEN_RECENT:], key=lambda v: v[2] - (v[1] + v[3]) / 2)
    _, t1, r, t0 = last[len(last) // 2]
    est, lo, hi = (r - (t1 + t0) / 2) / 60, (r - t1) / 60, (r - t0) / 60
    later = max(lows[tight[-1][0] + 1:], default=0.0)
    if later > hi:                        # a later period is longer than the bracket allows: the length grew
        return {'len': later, 'lo': later, 'hi': math.inf, 'known': False, 'contiguous': contiguous}
    return {'len': est, 'lo': lo, 'hi': hi, 'known': True, 'contiguous': contiguous}


def load_series(side, rows=None, until=None):
    """{window kind: Series}. Length: what the API gave (Codex; the latest), else (Claude) the length the window's name states (nwin, the latest) when
    the reads agree with it (it is within the length estimate_length gives, or at or above its lower bound) or give none, else estimate_length from the reads
    (the name kept while the length changed; Series.len_note says so)."""
    by, reads, meta, named = {}, {}, {}, {}
    for x in rows if rows is not None else read_log():
        if x.get('side') != side or (until is not None and x['ts'] > until):
            continue
        k = row_id(x)
        reads.setdefault(k, []).append((x['ts'], x.get('r'), float(x['u']) if x.get('u') is not None else None))
        if side == 'codex' and x.get('win'):
            meta[k] = int(x['win'])
        if side == 'claude' and x.get('nwin'):
            named[k] = (x['ts'], float(x['nwin'])) if k not in named or x['ts'] >= named[k][0] else named[k]
        if x.get('r'):
            by.setdefault(k, []).append((x['ts'], float(x['u']), x['r'], bool(x.get('scoped'))))
    if side == 'claude':
        scoped = {k for k, smp in by.items() if any(v[3] for v in smp)}
        reads = _join_legacy(reads, scoped)
        by = _join_legacy({k: [(v[0], v[2], v) for v in smp] for k, smp in by.items()}, scoped)
        by = {k: [v[2] for v in smp] for k, smp in by.items()}
    out = {}
    for k in list(by):
        smp = by.pop(k)
        smp.sort()
        e = estimate_length(reads.pop(k))
        nw = named[k][1] if k in named else None
        samples = ((t, u, r) for t, u, r, _ in smp)
        if k in meta:   # the length the API gave; periods for the contiguity only
            out[k] = Series(side, k, meta[k], samples, smp[-1][3], True, contiguous=e and e['contiguous'], ordered=True)
        elif nw and (not e or e['lo'] - 1e-9 <= nw <= e['hi'] + 1e-9):   # the length the name states, the reads agreeing
            out[k] = Series(side, k, nw, samples, smp[-1][3], True, contiguous=e and e['contiguous'], ordered=True)
        elif e:
            out[k] = Series(side, k, e['len'], samples, smp[-1][3], e['known'], e['lo'], e['hi'], e['contiguous'], ordered=True)
            if nw:
                out[k].len_note = (f'{side}-{k}: the name states {win_label(nw)}, but the reads give '
                                   + (f'{e["lo"]:.0f}-{e["hi"]:.0f} min' if e['known'] else f'at least {e["lo"]:.0f} min') + '; the reads are used')
    return out


def record(rows, src='live'):
    """Add to the records (flock, so lines do not interleave even if another process writes at the same time). Rows borrowed from the records (cached) are not added."""
    import fcntl
    rows = [x for x in rows if not x.get('cached')]
    if not rows:
        return
    os.makedirs(DATA, exist_ok=True)
    with open(USAGE_LOG, 'a') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        for x in rows:
            f.write(json.dumps({'ts': int(x.get('ts') or time.time()), 'side': x['side'], **{k: x[k] for k in ('id', 'tp', 'win', 'nwin', 'place') if x.get(k)},
                                'u': x['u'], 'r': x['r'], **({'scoped': True} if x.get('scoped') else {}), 'src': x.get('src', src)}) + '\n')


def read_log():
    return read_jsonl(USAGE_LOG)


class RoutingUsageLog:
    """A repeatable in-memory snapshot of quota reads. Window metadata repeats across reads."""

    def __init__(self, until):
        import struct
        self.record = struct.Struct('=Iddd')
        self.samples = bytearray()
        self.windows = []
        fields = ('side', 'id', 'tp', 'win', 'nwin', 'place', 'scoped', 'src')
        indices = {}
        for row in _iter_jsonl(USAGE_LOG, complete_only=True):
            if not isinstance(row, dict) or row.get('side') not in ('claude', 'codex'):
                continue
            stamp, usage, reset = row.get('ts'), row.get('u'), row.get('r')
            if not _finite_number(stamp) or stamp > until:
                continue
            if not _finite_number(usage) and (usage is not None or reset):
                continue
            if reset is not None and not _finite_number(reset):
                continue
            key = tuple(row.get(k) for k in fields)
            try:
                index = indices.get(key)
            except TypeError:  # malformed window identifiers in a retained record
                continue
            if index is None:
                index = indices[key] = len(self.windows)
                self.windows.append({k: v for k, v in zip(fields, key) if v is not None})
            self.samples.extend(self.record.pack(index, stamp, math.nan if usage is None else usage, math.nan if reset is None else reset))

    def __iter__(self):
        for index, stamp, usage, reset in self.record.iter_unpack(self.samples):
            yield dict(self.windows[index], ts=stamp, u=None if math.isnan(usage) else usage, r=None if math.isnan(reset) else reset)


# ---- limit amount and exhaust probability ----
def usage_events(ser, t):
    """[(time, growth in %)] of one window from its usage records (for the exhaust probability of a window with no cost to estimate from).
    The growth seen at the first observation of a period (from 0 at the period start) is spread evenly over the 15-minute slots from the period start to that observation;
    later growth (between two reads) is put at the later read. A period with no read at all counts as no use.
    After a change of the limit, only the growth from the first read on the new scale counts; all growth is on the scale of the latest limit."""
    ev = []
    for g in ser.groups:
        pts = [p for p in g['pts'] if p[0] <= t]
        if not pts:
            continue
        t1, u1 = pts[0]
        s = g['k']
        k = max(int(math.ceil((t1 - g['start']) / Q)), 1)
        ev += [(t1 - (j + 0.5) * (t1 - g['start']) / k, s * u1 / k) for j in range(k)] if u1 > 0 and 'ratio' not in g else []
        ev += [(b, s * (ub - ua)) for (_, ua), (b, ub) in zip(pts, pts[1:]) if ub > ua]
    return sorted(ev)


def limit_hist(ser, cs_, t):
    """Limit ($) from history: going back from t 1 hour at a time, cost until the usage growth reaches 100% ÷ growth. None if the growth is under 20%.
    It goes back at most to the start of the cost records or of the usage records (no fixed span: a long window needs a long history)."""
    c = du = 0.0
    b = t
    lo = max(cs_.T0, ser.first)    # time before the usage records start is not counted (only the cost would grow, with no growth in usage)
    while b - 3600 >= lo:
        a = b - 3600
        if max(ser.u_at(a), ser.u_at(b)) < FULL:
            c += cs_.cost_between(a, b)
            du += max(ser.total(b) - ser.total(a), 0.0)
            if du >= 100:
                break
        b = a
    return 100.0 * c / du if du >= 20 else None


def limit_usd(ser, cs_, u, t, r, win_min, known=True):
    """Limit ($) and how it was obtained. When the previous periods give one (limit_hist up to the start of the current period) and the current period's
    cost is known: both together ('blend'), the previous periods counting as LIMIT_PRIOR_U % of usage and the current period as its usage u, so that
    the current period weighs more as it is used (the limit rarely changes, but what 1% costs moves with the use, and a young period says little).
    Otherwise in order: from the current window (u ≥ LIMIT_NOW_U), from history, from the current window (when history is not enough).
    When the cost records start after the window start, history is used first; if unavailable, the current window with the cost before the records taken as 0
    (the same assumption as the cost covering only this computer's conversation logs). Not from the current window while the length is only a lower bound
    (known False: the window start is not known). After a reset in the middle of the period, the window starts at that reset (Series.period_at)."""
    start = r - win_min * 60
    p = ser.period_at(t) if ser else None
    if p and abs(p[1] - r) < 600 and p[0] > start:   # the same period (its reset time may drift by a few seconds between reads)
        start = p[0]
    c = cs_.cost_between(start, t)
    now = 100.0 * c / u if known and u > 0 and c > 0 else None   # if the cost is 0 (only use elsewhere), it cannot be estimated from the current window
    if known and start >= cs_.T0 and (c > 0 or u == 0):
        h0 = limit_hist(ser, cs_, start) if ser else None
        if h0:
            return 100.0 * (c + h0 * LIMIT_PRIOR_U / 100) / (u + LIMIT_PRIOR_U), 'blend'
    if now is not None and u >= LIMIT_NOW_U and start >= cs_.T0:
        return now, 'now'
    h = limit_hist(ser, cs_, t) if ser else None
    if h:
        return h, 'hist'
    return (now, 'now') if now else (None, None)


def leftover_horizon(wins):
    """The time T at which the contract's unused cost is lost: the next reset of its longest window. A shorter window's leftover at its reset is not lost:
    the longest window still holds it (using every shorter period fully would exceed the longer one). Lengths are known within [lo, hi] (an estimate);
    every window that may be the longest (hi ≥ the largest lo) counts as the longest, and the earliest of their resets is taken.
    wins: [{'r': reset, 'lo': min, 'hi': min (inf: a lower bound only), ...}]."""
    top = max(w['lo'] for w in wins)
    return min(w['r'] for w in wins if w['hi'] >= top)


def leftover_points(wins, t):
    """The times in (t, T] where some window's period changes, and T (leftover_horizon): the forecast paths are needed at these."""
    T = leftover_horizon(wins)
    pts = {T}
    for w in wins:
        b = w['r']
        while b < T:
            pts.add(b)
            b += w['len'] * 60
    return sorted(p for p in pts if p > t)


def contract_leftover(wins, paths, t, points=None):
    """Expected cost ($) the side's contract leaves unused although it could be used, until T = leftover_horizon(wins).
    For each forecast path (the use without a limit, cumulated at leftover_points): between those points, the use actually possible is the path's use cut
    by every window's remaining amount in its period at that time (the current period: what remains now; each later period that starts before T: the whole
    limit); then the cost that could still be used is added greedily, segment by segment, as far as every window's period allows. The expected leftover
    is the mean of that addition. A window whose periods allow more than another one does not bind; use beyond a period's limit cannot move to another
    period, so a short window binds period by period, not by its sum.
    wins: [{'m': remaining $, 'L': limit $, 'r': reset, 'len': length min, 'lo', 'hi'}]; paths: [[cumulated use at each of leftover_points]]."""
    if not wins or not paths:
        return None
    pts = leftover_points(wins, t) if points is None else points

    def period(w, a):
        return 0 if a < w['r'] else 1 + int((a - w['r']) // (w['len'] * 60))
    segs = []
    prev_p = t
    for p in pts:
        segs.append([(i, period(w, prev_p)) for i, w in enumerate(wins)])
        prev_p = p
    tot = 0.0
    for path in paths:
        rem = {}

        def room(seg):
            return min(rem.setdefault((i, k), wins[i]['m'] if k == 0 else wins[i]['L']) for i, k in seg)
        prev_c = 0.0
        for seg, c in zip(segs, path):
            a = min(max(c - prev_c, 0.0), room(seg))
            for key in seg:
                rem[key] -= a
            prev_c = c
        add = 0.0
        for seg in segs:
            a = max(room(seg), 0.0)
            for key in seg:
                rem[key] -= a
            add += a
        tot += add
    return tot / len(paths)


MAX_CONTRACT_POINTS = 1024
EXTRA_COST_KNOTS = 40
MAX_FALLBACK_DRAWS = 2_000_000


def _contract_points(wins, t):
    """Bound the number of future periods scored for an externally supplied set of windows."""
    end = leftover_horizon(wins)
    for w in wins:
        step, begin = w['len'] * 60, w['r']
        if not math.isfinite(step) or step <= 0 or begin + step == begin or (end - begin) / step >= MAX_CONTRACT_POINTS:
            return []
    points = leftover_points(wins, t)
    return points if len(points) <= MAX_CONTRACT_POINTS else []


def _cost_knots(resets, points):
    """Keep every current reset and terminal, filling in evenly spaced contract boundaries."""
    fixed = set(resets)
    if points:
        fixed.add(points[-1])
        extra = [p for p in points[:-1] if p not in fixed]
        if len(extra) > EXTRA_COST_KNOTS:
            extra = [extra[i * len(extra) // (EXTRA_COST_KNOTS + 1)] for i in range(1, EXTRA_COST_KNOTS + 1)]
        fixed.update(extra)
    return fixed


def _analog_within_budget(ev, t, offsets, n, paths=False):
    if not ev or not offsets:
        return True
    span = min(t - ev[0][0], FC_SPAN)
    width = FC_GRID * int(span // FC_GRID) / 2
    if width <= 0:
        return True
    if paths:
        return max(offsets) / width * len(offsets) * n <= MAX_FALLBACK_DRAWS
    return sum(max(1, h / width) for h in offsets) * n <= MAX_FALLBACK_DRAWS


def _usd_window_forecast(prepared, starts, t, n, aux, notes):
    sides = ('claude', 'codex')
    requirements, knots = {}, set()
    for side in sides:
        ev, need, need_u = prepared[side]
        resets = sorted({offset for _, offset, _ in need})
        wins, points = [], []
        if need and not need_u:
            wins = [{'m': m, 'L': st['limit_usd'], 'r': st['r'], 'len': st['win'], 'lo': st['win_lo'],
                     'hi': st['win_hi'] if st['win_hi'] is not None else math.inf} for st, _, m in need]
            points = _contract_points(wins, t)
            if not points:
                notes.append(f'{side}: expected leftover unavailable within the contract-period budget')
        side_knots = _cost_knots(resets, [p - t for p in points])
        knots.update(side_knots)
        requirements[side] = (resets, wins, points, side_knots)

    left = {side: None for side in sides}
    if not knots:
        return left
    horizons = sorted(knots)
    start = max((epoch for epoch, _ in starts.values() if epoch is not None), default=t)
    try:
        from usd_forecast.routing import interpolate_paths, spend_paths
        result = _predict_usd([prepared[side][0] for side in sides], start, t, horizons, n)
    except (ValueError, OverflowError) as exc:
        result = None
        notes.append(f'USD forecast: {exc}; using the historical forecast where available')
    indices = {h: i for i, h in enumerate(horizons)}
    for side_index, side in enumerate(sides):
        ev, need, _ = prepared[side]
        resets, wins, points, side_knots = requirements[side]
        offsets = [p - t for p in points]
        if not need:
            continue
        if result is None:
            samples = dict(zip(resets, forecast(ev, t, resets, n=n))) if _analog_within_budget(ev, t, resets, n) else {}
            for st, offset, remain in need:
                st['forecast_model'] = 'analog_cost_fallback'
                st['remain_usd'] = remain
                s = samples.get(offset)
                if s:
                    st['X'] = sum(v >= remain for v in s) / len(s)
                else:
                    st['note'] = 'historical cost forecast unavailable within the available records or forecast budget'
            if points and all(st['X'] is not None for st, _, _ in need) and _analog_within_budget(ev, t, offsets, n, paths=True):
                left[side] = contract_leftover(wins, forecast_paths(ev, t, offsets, n=n), t, points)
            continue

        laws, basis = result['laws'][side_index], result['basis'][side_index]
        models = result.get('models', ['life36'] * len(horizons))
        for st, offset, remain in need:
            i = indices[offset]
            st.update(remain_usd=remain, X=min(1.0, math.fsum(p for usd, p in laws[i] if usd >= remain)),
                      forecast_model=models[i], forecast_basis=basis[i])
        if points:
            xs = sorted(side_knots)
            paths = spend_paths(xs, [laws[indices[x]] for x in xs], [models[indices[x]] for x in xs], n)
            left[side] = contract_leftover(wins, interpolate_paths(xs, paths, offsets), t, points)
        if aux is not None:
            aux[side]['observed_from'] = start
    return left


def window_states(rows, t, log=None, n=N_SAMP, aux=None):
    """From the current reads rows, the state of each window {name: {...}} (per side), notes, and the expected leftover ($) of each side's contract
    (contract_leftover; None when some window of the side has no limit in cost or its forecast is missing).
    aux (a dict, optional) receives the forecast inputs: aux[side] = {'cost': the cost events used, 'usage': {window name: the usage events used}}."""
    notes = []
    out = {'claude': {}, 'codex': {}}
    if not rows:
        return out, notes, {'claude': None, 'codex': None}
    log = RoutingUsageLog(t) if log is None else log
    starts = _forecast_cost_starts(t, log)
    model_prices = {}
    prepared = {}
    for side in ('claude', 'codex'):
        rs = [x for x in rows if x['side'] == side]
        ev, miss, _, starts[side], cost_first = _forecast_cost_history(side, t, starts[side], None, model_prices)
        ev.sort()
        if miss and rs:
            notes.append(f'{side}: models without a price counted as 0 ({", ".join(miss)})')
        cs_ = CostSeries(ev, t, slots=False, history_start=cost_first) if cost_first is not None and rs else None
        if cs_ is None and rs:
            notes.append(f'{side}: no cost records on this machine; exhaust probability from usage growth')
        if not ev and not rs:
            prepared[side] = ([], [], [])
            continue
        cur = [{**x, 'ts': x.get('ts') or int(t)} for x in rs if not x.get('cached')]   # the current reads count for the length too
        sers = load_series(side, chain(log, cur))
        held = held_back(sers.values(), t)
        ev_in = unheld(ev, held)
        del ev
        if aux is not None:
            aux[side] = {'cost': ev_in, 'usage': {}}
        need, need_u = [], []
        for x in rs:
            name = f'{side}-{row_id(x)}'
            ser = sers.get(row_id(x))
            if side == 'codex' and x.get('win'):
                win, known, lo, hi = int(x['win']), True, int(x['win']), int(x['win'])   # the length the API gave (Codex)
            elif ser:
                win, known, lo, hi = ser.win_min, ser.known, ser.lo, ser.hi   # Claude: from the name, or estimated from the reads (load_series)
                if ser.len_note:
                    notes.append(ser.len_note)
            else:
                out[side][name] = {'u': float(x['u']), 'r': x.get('r'), 'win': None, 'scoped': bool(x.get('scoped')), 'X': None, 'limit_usd': None,
                                   'limit_src': None, 'rem_h': None, 'note': 'length unknown (no period has been read yet); used only for the full check'}
                continue
            u = float(x['u'])
            r, passed = x.get('r'), False
            contiguous = ser.contiguous if ser else None
            if r and r <= t:   # the window has reset since the read (a record used instead of a read): a new period, counted from 0
                passed, u = True, 0.0
                # periods that follow on at once (seen in the records): the next reset is a length later; otherwise a period starts at the next use,
                # so it ends at the earliest a length after now
                r = r + (int((t - r) // (win * 60)) + 1) * win * 60 if contiguous else t + win * 60
            elif not r:        # no period running: one starting now would end a length later
                r = t + win * 60
            st = {'u': u, 'r': r, 'win': win, 'win_known': known, 'win_lo': lo, 'win_hi': hi if hi != math.inf else None,
                  'scoped': bool(x.get('scoped')), 'X': None, 'limit_usd': None, 'limit_src': None, 'rem_h': (r - t) / 3600}
            out[side][name] = st
            if passed:
                notes.append(f'{name}: reset after the read used ({time.strftime("%H:%M:%S", time.localtime(x["ts"]))}); usage counted from 0')
            if st['scoped']:
                st['note'] = 'model-scoped window (shown only, not used for the decision)'
                continue
            if cs_ is None:
                need_u.append((st, x))
                continue
            L, src = limit_usd(ser, cs_, u, t, r, win, known)
            st['limit_usd'], st['limit_src'] = (L, src) if L else (None, None)
            if not L:
                st['note'] = 'limit unknown in cost (no cost or no usage in this window yet, and no usage history to estimate from); exhaust probability from usage growth'
                need_u.append((st, x))
            else:
                need.append((st, r - t, L * (1 - u / 100)))
        prepared[side] = (ev_in, need, need_u)
        del cs_, sers
        ser = None
        # windows with no cost to estimate from: the same forecast on the window's own usage growth (limit 100%). The current read is included even if not yet recorded
        for st, x in need_u:
            ser = load_series(side, chain(log, [{**x, 'ts': x.get('ts') or int(t), 'r': st['r'], 'u': st['u'],
                                                 'win': st['win'] if side == 'codex' else None}])).get(row_id(x))
            ue = unheld([(min(a, t - 1), v) for a, v in usage_events(ser, t)], held)      # growth seen at the read now happened before now
            if aux is not None:
                aux[side]['usage'][f'{side}-{row_id(x)}'] = ue
            offsets = [st['r'] - t]
            s = forecast(ue, t, offsets, n=n)[0] if _analog_within_budget(ue, t, offsets, n) else None
            st['basis'], st['remain_pct'], st['forecast_model'] = 'usage', 100.0 - st['u'], 'analog_usage'
            if s:
                st['X'] = sum(1 for v in s if v >= st['remain_pct']) / len(s)
        ser = None
    del log, model_prices
    return out, notes, _usd_window_forecast(prepared, starts, t, n, aux, notes)


def decide_states(states, main=MAIN, guard=GUARD_RISK, default=TIE_DEFAULT, left_usd=None):
    """states: {side: {window name: state}}; left_usd: {side: expected leftover $ of the contract or None} (window_states). Returns (chosen side, reasons).
    Model-scoped windows are not used. Windows without X are not used for the guard or the probability comparison.
    The comparison is by the expected leftover $ (stage 'leftover'); only when a side has none (no limit in cost), by the leftover probability 1 − X of
    each side's longest window (stage 'leftover_prob')."""
    left_usd = left_usd or {}
    sub = 'codex' if main == 'claude' else 'claude'
    use = {s: {k: v for k, v in states.get(s, {}).items() if not v.get('scoped')} for s in ('claude', 'codex')}

    def leftover(d):
        # the window whose unused amount is lost: the longest (a shorter window's leftover is still held by it); every window that may be the longest
        # within the estimate of the lengths counts, and the least is taken. None without any X (the side cannot be compared)
        v = [x for x in d.values() if x['X'] is not None]
        if not v:
            return None
        lo = {id(x): x.get('win_lo', x['win']) for x in v}
        hi = {id(x): x.get('win_hi', x['win']) if x.get('win_hi', x['win']) is not None else math.inf for x in v}
        top = max(lo.values())
        return min(1 - x['X'] for x in v if hi[id(x)] >= top)
    full = {s: [k for k, v in use[s].items() if v['u'] >= FULL] for s in use}
    over = [k for k, v in use[main].items() if v['X'] is not None and v['X'] > guard]
    L = {s: leftover(use[s]) for s in use}
    # guard lists windows only when the decision was made at that stage. full always lists every full window
    why = {'main': main, 'claude_L': L['claude'], 'codex_L': L['codex'], 'guard': [],
           'claude_left_usd': left_usd.get('claude'), 'codex_left_usd': left_usd.get('codex'),
           'full': full['claude'] + full['codex'], 'tie': False, 'stage': ''}
    if full[sub] and not full[main]:
        return main, dict(why, stage='full')
    if full[main] and not full[sub]:
        return sub, dict(why, stage='full')
    if over:
        return sub, dict(why, stage='guard', guard=over)
    if why['claude_left_usd'] is not None and why['codex_left_usd'] is not None:
        a, b, stage = why['claude_left_usd'], why['codex_left_usd'], 'leftover'
    else:   # a side has no limit in cost: the leftover cannot be compared in cost; compare the leftover probability instead
        a, b, stage = L['claude'], L['codex'], 'leftover_prob'
    if a is None or b is None or a == b:   # equal, or a side without any exhaust probability (nothing to compare)
        return default, dict(why, stage='tie', tie=True)
    return ('claude' if a > b else 'codex'), dict(why, stage=stage)


def decide_one_side(states, main=MAIN, guard=GUARD_RISK, other_logged_in=True):
    """Only one side was read. Returns (chosen side, reason, guard windows). The readable side, except: when it is the main side, some window of it is
    over guard and the other side is logged in, the sub side (if the sub side is at its limit, work returns to the main side, so its unknown state does
    not stop the work). A side that is not logged in (no plan login on this machine) is never chosen: work cannot be handed to it.
    reason: guard, <other>_unreadable (logged in, but not read now), or <other>_not_logged_in."""
    side = 'claude' if states.get('claude') else 'codex'
    other = 'codex' if side == 'claude' else 'claude'
    if side == main and other_logged_in:
        over = [k for k, v in states[side].items() if not v.get('scoped') and v['X'] is not None and v['X'] > guard]
        if over:
            return other, 'guard', over
    return side, f'{other}_unreadable' if other_logged_in else f'{other}_not_logged_in', []


# ---- read the current values directly (neither calls a model) ----
def claude_credentials():
    """Claude Code's OAuth credentials (read only, never refreshed: refreshing rotates the token and can break the authentication of Claude Code itself)."""
    import subprocess
    f = os.path.join(CLAUDE_HOME, '.credentials.json')
    if os.path.exists(f):
        return json.load(open(f))['claudeAiOauth']
    if sys.platform == 'darwin':   # on macOS they are stored in the Keychain
        p = subprocess.run(['security', 'find-generic-password', '-s', 'Claude Code-credentials', '-w'],
                           capture_output=True, text=True, timeout=10)
        if p.returncode == 0 and p.stdout.strip():
            return json.loads(p.stdout)['claudeAiOauth']
    raise NotLoggedIn(f'no Claude Code credentials ({f})')


class NotLoggedIn(RuntimeError):
    """The side has no plan login on this machine (work cannot be handed to it either)."""


class RateLimited(RuntimeError):
    pass


class TokenExpired(RuntimeError):
    """The login's access token has expired and has not been renewed since (the tool renews it when it runs; it is never renewed here)."""

    def __init__(self, msg, at):
        super().__init__(msg)
        self.at = at


class LoginRejected(RuntimeError):
    """The service rejected the login's token (HTTP 401/403) although it has not expired."""

    def __init__(self, msg, code):
        super().__init__(msg)
        self.code = code


LOGIN_CMD = {'claude': 'claude auth login', 'codex': 'codex login'}
TOOL = {'claude': 'Claude Code', 'codex': 'Codex'}


_NUM_WORDS = {w: i for i, w in enumerate('zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen '
                                          'seventeen eighteen nineteen twenty'.split())}
_NUM_WORDS.update(thirty=30, forty=40, fifty=50, sixty=60, ninety=90)
_UNIT_MIN = {'minute': 1, 'min': 1, 'hour': 60, 'day': 1440, 'week': 10080}


def name_length(name):
    """Length (min) a window's name states, as in five_hour or seven_day_opus: a number (in digits or an English word) and a unit
    (minute, hour, day or week) at the start. None when the name states none (a month has no fixed length, so it is not taken)."""
    m = re.match(r'([a-z]+|\d+)_(minute|min|hour|day|week)s?(?:_|$)', str(name).lower())
    if not m:
        return None
    n = int(m.group(1)) if m.group(1).isdigit() else _NUM_WORDS.get(m.group(1))
    return n * _UNIT_MIN[m.group(2)] if n else None


def parse_claude(d, notes=None):
    """Usage API response → [{side, id, u, r, scoped, nwin}]. The limits array if present, else every top-level object with utilization (older responses;
    the kind is its key). Every kind is taken. The limits array gives no length; nwin is the length (min) the name of the top-level object with the
    same reset time states (name_length: five_hour, seven_day), when exactly one length is found; load_series checks it against the reads."""
    def ts(s):
        return int(datetime.datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()) if s else None

    def exact(s):
        try:
            return datetime.datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp() if isinstance(s, str) else None
        except ValueError:
            return None
    named = {}   # exact reset time → {lengths the names of the top-level objects with it state}
    for key, w in d.items():
        if isinstance(w, dict) and exact(w.get('resets_at')) is not None and name_length(key):
            named.setdefault(exact(w['resets_at']), set()).add(name_length(key))
    out = []
    for w in d.get('limits') or []:
        if not isinstance(w, dict) or w.get('percent') is None:
            continue
        scope = w.get('scope') or None
        wid = w.get('kind') or w.get('group') or '?'
        if scope:
            m = (scope.get('model') or {}) if isinstance(scope, dict) else {}
            wid += ':' + str(m.get('display_name') or m.get('id') or (scope.get('surface') if isinstance(scope, dict) else '') or 'scope')
        row = {'side': 'claude', 'id': wid, 'u': float(w['percent']), 'r': ts(w.get('resets_at')), 'scoped': bool(scope)}
        lens = named.get(exact(w.get('resets_at')), set())
        if len(lens) == 1:
            row['nwin'] = next(iter(lens))
        out.append(row)
    if not out:
        for key, w in d.items():
            if isinstance(w, dict) and w.get('utilization') is not None:
                row = {'side': 'claude', 'id': key, 'u': float(w['utilization']), 'r': ts(w.get('resets_at')), 'scoped': False}
                if name_length(key):
                    row['nwin'] = name_length(key)
                out.append(row)
    return out


def read_claude(t, notes=None):
    """GET /api/oauth/usage, the same as /usage in Claude Code."""
    import urllib.error
    import urllib.request
    cred = claude_credentials()
    if cred.get('expiresAt') and cred['expiresAt'] / 1000 < t:
        at = cred['expiresAt'] / 1000
        raise TokenExpired(f'Claude access token expired at {time.strftime("%m-%d %H:%M", time.localtime(at))} '
                           '(unreadable until Claude Code refreshes it; not refreshed here)', at)
    url = 'https://api.anthropic.com/api/oauth/usage'
    test_url = os.environ.get('CLAUDE_CODEX_ROUTER_CLAUDE_URL', '')   # for tests. Only a local fake server is allowed, so the token is never sent out
    if test_url:
        if not test_url.startswith(('http://127.0.0.1:', 'http://localhost:')):
            raise RuntimeError('CLAUDE_CODEX_ROUTER_CLAUDE_URL must be http://127.0.0.1:... or http://localhost:...')
        url = test_url
    req = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + cred['accessToken'], 'anthropic-beta': 'oauth-2025-04-20'})
    try:
        d = json.load(urllib.request.urlopen(req, timeout=10))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise RateLimited('Claude usage API returned 429 (too many requests)') from e
        if e.code in (401, 403):
            raise LoginRejected(f'Claude usage API rejected the login (HTTP {e.code}) although the token has not expired', e.code) from e
        raise
    out = parse_claude(d, notes)
    if not out:
        raise RuntimeError('no Claude usage windows in the response')
    return out


def parse_codex(d):
    """ChatGPT usage response (/backend-api/wham/usage) → [{side, id, win, u, r, place?}]: every window in the response (any number, any key; the API
    gives the length), all used for the decision (what a window applies to is not given, so none is set aside by its key). The kind is the exact length
    (row_id: in days, hours or minutes, whichever divides it), with its place in the response when two windows are as long."""
    found = []
    for path, w in _windows_in(d or {}, ('used_percent', 'limit_window_seconds')):
        r = w.get('reset_at') or (time.time() + w['reset_after_seconds'] if w.get('reset_after_seconds') is not None else None)
        if r:
            found.append((path, w, int(w['limit_window_seconds']) // 60, int(r)))
    lens = [win for _, _, win, _ in found]
    out = []
    for path, w, win, r in found:
        x = {'side': 'codex', 'win': win, 'u': float(w['used_percent']), 'r': r, **({'place': '.'.join(path)} if lens.count(win) > 1 else {})}
        x['id'] = row_id(x)
        out.append(x)
    return out


def _jwt_exp(tok):
    import base64
    try:
        p = tok.split('.')[1]
        return json.loads(base64.urlsafe_b64decode(p + '=' * (-len(p) % 4))).get('exp')
    except (IndexError, ValueError, AttributeError):
        return None


def codex_tokens():
    """(access token, account id) of Codex's ChatGPT login ($CODEX_HOME/auth.json). NotLoggedIn without one."""
    f = os.path.join(CODEX_HOME, 'auth.json')
    try:
        with open(f) as fh:
            tokens = json.load(fh).get('tokens') or {}
    except (OSError, ValueError, AttributeError) as e:
        raise NotLoggedIn(f'no Codex login ({f}: {e.__class__.__name__})') from e
    if not tokens.get('access_token'):
        raise NotLoggedIn('Codex is not logged in with a ChatGPT plan (API-key login has no plan usage)')
    return tokens['access_token'], tokens.get('account_id')


def logged_in(side):
    """Whether side has a plan login on this machine (an expired token still counts: the tool refreshes it when used). Nothing is sent out."""
    try:
        claude_credentials() if side == 'claude' else codex_tokens()
    except NotLoggedIn:
        return False
    except Exception:   # noqa: BLE001 — unreadable for another reason: the login may still be there
        return True
    return True


def read_codex(t, timeout=15, notes=None):
    """ChatGPT usage (GET /backend-api/wham/usage; the endpoint written in the Codex CLI executable).
    The token is only read from Codex's login info ($CODEX_HOME/auth.json, default ~/.codex) and never refreshed (Codex refreshes it)."""
    import urllib.error
    import urllib.request
    tok, acct = codex_tokens()
    exp = _jwt_exp(tok)
    if exp and exp < t:
        raise TokenExpired(f'Codex access token expired at {time.strftime("%m-%d %H:%M", time.localtime(exp))} '
                           '(unreadable until Codex refreshes it; not refreshed here)', exp)
    url = 'https://chatgpt.com/backend-api/wham/usage'
    test_url = os.environ.get('CLAUDE_CODEX_ROUTER_CODEX_URL', '')   # for tests. Only a local fake server is allowed, so the token is never sent out
    if test_url:
        if not test_url.startswith(('http://127.0.0.1:', 'http://localhost:')):
            raise RuntimeError('CLAUDE_CODEX_ROUTER_CODEX_URL must be http://127.0.0.1:... or http://localhost:...')
        url = test_url
    h = {'Authorization': 'Bearer ' + tok, 'User-Agent': 'claude-codex-router'}
    if acct:
        h['ChatGPT-Account-Id'] = acct
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
            d = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise LoginRejected(f'ChatGPT usage API rejected the login (HTTP {e.code}) although the token has not expired', e.code) from e
        raise
    out = parse_codex(d)
    if not out:
        raise RuntimeError('no Codex usage windows in the response')
    return out


def recent_rows(side, t, max_age=RECENT_MAX_AGE):
    """The latest read of side in the records (within max_age seconds of t). [] if there is none."""
    rows = [x for x in _iter_jsonl(USAGE_LOG) if x.get('side') == side and x.get('src') == 'live' and t - max_age <= x['ts'] <= t]
    if not rows:
        return []
    last = max(x['ts'] for x in rows)
    return [{**x, 'cached': True} for x in rows if x['ts'] == last]


def last_read(side, log=None):
    """Time of the latest read of side by this tool in the records (None if there is none)."""
    rows = _iter_jsonl(USAGE_LOG) if log is None else log
    return max((x['ts'] for x in rows if x.get('side') == side and x.get('src') == 'live'), default=None)


def login_state(side, e, t, log=None):
    """What is known about side's login from the failure e of reading it: {'state', 'last_read', 'action'} (state not_logged_in | token_expired |
    login_rejected; expired_at or http too), or None when e is not about the login (network, the service, the response).
    Whether the login can still be renewed is not known here (the token is never renewed here), so the action gives both remedies in order."""
    tool, cmd = TOOL[side], LOGIN_CMD[side]
    if isinstance(e, NotLoggedIn):
        d = {'state': 'not_logged_in', 'action': f'{tool} is not logged in with a plan on this machine; to use it, log in (`{cmd}`)'}
    elif isinstance(e, TokenExpired):
        d = {'state': 'token_expired', 'expired_at': int(e.at),
             'action': f'{tool} has not renewed its login since {time.strftime("%m-%d %H:%M", time.localtime(e.at))} (it renews it when it runs): '
                       f'start {tool} once; if it still is not readable, log in again (`{cmd}`)'}
    elif isinstance(e, LoginRejected):
        d = {'state': 'login_rejected', 'http': e.code,
             'action': f'the service rejected the login of {tool} (HTTP {e.code}): start {tool} once; if it still is not readable, log in again (`{cmd}`)'}
    else:
        return None
    d['last_read'] = last_read(side, log)
    return d


def read_both(t, login=None):
    """Read both. If one side is unreadable, the other is still returned. Returns (rows, list of failures, list of notes).
    login (a dict, optional) receives login_state of each side whose login kept it from being read.
    For Claude, if there is a record within CLAUDE_MIN_INTERVAL seconds, it is used without calling the API.
    If Claude's API returns 429, the latest value in the records (within RECENT_MAX_AGE seconds) is used without calling again."""
    rows, errs, notes = [], [], []
    for name, f in (('Claude', read_claude), ('Codex', read_codex)):
        if name == 'Claude' and CLAUDE_MIN_INTERVAL > 0:
            old = recent_rows('claude', t, CLAUDE_MIN_INTERVAL)
            if old:
                rows += old
                notes.append(f'{name}: used the record from {time.strftime("%H:%M:%S", time.localtime(old[0]["ts"]))} (within {CLAUDE_MIN_INTERVAL:.0f} s; API not called)')
                continue
        try:
            got = f(t, notes=notes)
            for x in got:
                x['ts'] = int(t)
            rows += got
        except RateLimited as e:
            old = recent_rows('claude', t)
            if old:
                rows += old
                notes.append(f'{name}: 429; used the record from {time.strftime("%H:%M:%S", time.localtime(old[0]["ts"]))}')
            else:
                errs.append(f'{name}: {e} (no record within {RECENT_MAX_AGE // 60} min either)')
        except Exception as e:   # noqa: BLE001 — report why it could not be read as is
            errs.append(f'{name}: {e}')
            st = login_state(name.lower(), e, t) if login is not None else None
            if st:
                login[name.lower()] = st
    return rows, errs, notes


STALE_SAMPLE = 1800   # report when periodic sampling (sample every 5 minutes) has stopped for longer than this


def sample_note(t):
    """A note if periodic sampling has stopped (decisions can continue because now adds cost and usage; when it stops, updating the prices is delayed, and the records get gaps)."""
    try:
        last = os.path.getmtime(SAMPLE_STAMP)
    except OSError:
        try:
            if t - os.path.getmtime(VERSION_FILE) <= STALE_SAMPLE:
                return None
        except OSError:
            return None                  # not an installed copy (run directly from the repository)
        return 'periodic sample (every 5 min) has never run; check the timer (README: periodic sampling)'
    if t - last <= STALE_SAMPLE:
        return None
    return f'periodic sample (every 5 min) stopped {(t - last) / 3600:.1f} h ago (last {time.strftime("%m-%d %H:%M", time.localtime(last))}); check the timer (README: periodic sampling)'


def decide_now(t, main=MAIN):
    """Read both, add them to the records, and decide. Returns (result dict, exit code)."""
    login = {}
    rows, errs, notes = read_both(t, login=login)
    sn = sample_note(t)
    if sn:
        notes.append(sn)
    record(rows)
    try:
        # if there are no cost records yet (before sample), read all the conversation logs. Never wait for another run adding them (a delegation waits on this answer)
        if sync_costs(full=not os.path.exists(COST_STATE), wait=False) is None:
            notes.append('cost records are being added by another run; decided on the records so far')
    except Exception as e:   # noqa: BLE001 — decide even if the cost records could not be added
        notes.append(f'could not add cost records: {e}')
    states, n2, left = window_states(rows, t)
    notes += n2
    if _price_src and _price_src.startswith('fetch failed'):
        notes.append(f'prices: {_price_src}')
    res = {'pick': None, 'main': main, 'reason': '', 'tie': False, 'guard': [], 'full': [], 'claude_left_usd': None, 'codex_left_usd': None,
           'claude_L': None, 'codex_L': None,
           'windows': {}, 'login': login, 'errors': errs, 'notes': notes}
    for side in states:
        for k, v in states[side].items():
            res['windows'][k] = {kk: (round(vv, 4) if isinstance(vv, float) else vv) for kk, vv in v.items()}
    if states['claude'] and states['codex']:
        pick, why = decide_states(states, main, left_usd=left)
        res.update(pick=pick, tie=why['tie'], guard=why['guard'], full=why['full'],
                   **{f'{s}_L': (round(why[f'{s}_L'], 4) if why[f'{s}_L'] is not None else None) for s in ('claude', 'codex')}, reason=why['stage'],
                   **{f'{s}_left_usd': (round(why[f'{s}_left_usd'], 2) if why[f'{s}_left_usd'] is not None else None) for s in ('claude', 'codex')})
        miss = [s for s in ('claude', 'codex') if why[f'{s}_left_usd'] is None]
        if miss:
            notes.append(f'expected leftover in cost unknown for {" and ".join(miss)} (a window without a limit in cost); the comparison uses the leftover probability')
        return res, 0
    if states['claude'] or states['codex']:
        other = 'codex' if states['claude'] else 'claude'
        pick, reason, over = decide_one_side(states, main, other_logged_in=logged_in(other))
        res.update(pick=pick, reason=reason, guard=over)
        return res, 1
    ins = [s for s in ('claude', 'codex') if logged_in(s)]
    res.update(pick=ins[0] if len(ins) == 1 else TIE_DEFAULT, reason='both_unreadable')   # never a side that is not logged in, when the other is
    return res, 2


LIMIT_SRC = {'now': 'current window', 'hist': 'history', 'blend': 'history + current window'}


def print_human(res):
    def f(x):
        return time.strftime('%m-%d %H:%M', time.localtime(x))
    print(f'pick: {res["pick"]} (reason {res["reason"]}, main {res["main"]})')
    for e in res['errors']:
        print('  error:', e)
    for side, v in res.get('login', {}).items():
        last = time.strftime('%m-%d %H:%M', time.localtime(v['last_read'])) if v.get('last_read') else 'never'
        print(f'  login ({side}): {v["state"]}, last read {last}: {v["action"]}')
    for e in res['notes']:
        print('  note:', e)
    for k, v in res['windows'].items():
        extra = ''
        if v.get('limit_usd'):
            extra += f'  limit ${v["limit_usd"]:,.0f} ({LIMIT_SRC.get(v["limit_src"], v["limit_src"])})'
        if v.get('X') is not None and v.get('basis') == 'usage':
            extra += f'  remaining {v["remain_pct"]:.0f}%, exhaust probability {v["X"]:.2f} (from usage growth)'
        elif v.get('X') is not None:
            extra += f'  remaining ${v["remain_usd"]:,.0f}, exhaust probability {v["X"]:.2f}'
        if v.get('note'):
            extra += f'  {v["note"]}'
        if v.get('win') is None:
            print(f'  {k}: used {v["u"]:.0f}%  {v.get("note", "")}')
            continue
        # the length in parentheses, unless the name already is the length (Codex: named by the exact length the API gave)
        lab = '' if k.startswith('codex-') else ' (' + win_label(v['win']) + ('' if v.get('win_known', True) else ', at least') + ')'
        print(f'  {k}{lab}: used {v["u"]:.0f}%  resets {f(v["r"])} (in {v["rem_h"]:.1f} h){extra}')
    if res['reason'] in ('full', 'guard', 'tie', 'leftover', 'leftover_prob'):
        def usd(v):
            return f'${v:,.0f}' if v is not None else 'unknown'

        def pr(v):
            return f'{v:.2f}' if v is not None else 'unknown'
        print(f'  expected leftover Claude {usd(res["claude_left_usd"])} / Codex {usd(res["codex_left_usd"])}'
              f'  (leftover probability Claude {pr(res["claude_L"])} / Codex {pr(res["codex_L"])})  guard {res["guard"] or "none"}'
              f'  full {res["full"] or "none"}')


# ---- forecast paths of every forecast window, for other tools (sample writes them to FORECAST_FILE) ----
FC_STEPS = 100   # each window's period is cut into this many steps (from the reset back, so that the last step is the reset); paths are given at those after now


def forecast_data(rows, t, log=None, n=N_SAMP):
    """{'t', 'n', 'windows': {name: {...}}, 'notes'} for every window window_states forecasts (not model-scoped, length known). For each window: its state
    (u, r, win, limit_usd, basis), the step times after t ('ts') and n paths of the usage (%) at those times ('paths', None when the records are too short).
    A path is u + 100 × use ÷ limit, forecasting the USD distribution at each displayed horizon; a window without a limit in cost (basis usage) is forecast on its
    own usage growth, u + growth. Usage beyond 100 is kept (the use if there were no limit)."""
    aux = {}
    states, notes, _ = window_states(rows, t, log=log, n=n, aux=aux)
    histories = [aux.get(side, {}).get('cost', []) for side in ('claude', 'codex')]
    out = {}
    for side_index, side in enumerate(('claude', 'codex')):
        for name, st in states[side].items():
            if st.get('scoped') or not st.get('win') or (st.get('limit_usd') is None and st.get('basis') != 'usage'):
                continue
            step = st['win'] * 60 / FC_STEPS
            ts = [p for p in (st['r'] - (FC_STEPS - k) * step for k in range(1, FC_STEPS + 1)) if p > t]
            if st.get('basis') == 'usage':
                ev, scale = aux[side]['usage'].get(name), 1.0
            else:
                ev, scale = aux[side]['cost'], 100.0 / st['limit_usd']
            offsets = [p - t for p in ts]
            models = []
            if st.get('forecast_model') in ('life36', 'prefix_week'):
                from usd_forecast.routing import spend_paths
                # One window at a time keeps the number of requested horizons bounded by FC_STEPS.
                try:
                    result = _predict_usd(histories, aux[side]['observed_from'], t, offsets, n)
                    models = result.get('models', ['life36'] * len(offsets))
                    paths = spend_paths(offsets, result['laws'][side_index], models, n)
                    del result
                except (ValueError, OverflowError) as exc:
                    paths = None
                    notes.append(f'{name}: display forecast unavailable: {exc}')
            else:
                paths = forecast_paths(ev, t, offsets, n=n) if ts and ev and _analog_within_budget(ev, t, offsets, n, paths=True) else None
            out[name] = {'side': side, 'u': st['u'], 'r': int(st['r']), 'win': st['win'], 'win_known': st.get('win_known', True),
                         'win_lo': st.get('win_lo'), 'win_hi': st.get('win_hi'), 'basis': st.get('basis', 'cost'), 'limit_usd': st.get('limit_usd'),
                         'forecast_model': st.get('forecast_model'), 'forecast_basis': st.get('forecast_basis'),
                         'step_s': step, 'ts': [round(p, 1) for p in ts],
                         'paths': [[round(st['u'] + v * scale, 3) for v in path] for path in paths] if paths else None}
            if len(set(models)) > 1:
                out[name]['models_by_time'] = models
    return {'t': int(t), 'n': n, 'windows': out, 'notes': notes}


def write_forecast(rows, t, log=None, n=N_SAMP):
    """Write forecast_data to FORECAST_FILE (replaced at once, so that a reader never sees half of it). Returns the number of windows written."""
    d = forecast_data(rows, t, log=log, n=n)
    os.makedirs(DATA, exist_ok=True)
    tmp = f'{FORECAST_FILE}.{os.getpid()}.tmp'
    with open(tmp, 'w') as f:
        json.dump(d, f, separators=(',', ':'))
    os.replace(tmp, FORECAST_FILE)
    return len(d['windows'])


EXIT_USAGE = 64     # a wrong argument or an unknown command (fix the call)
EXIT_FAILURE = 70   # stopped by an unexpected error (a fault; see the traceback)


def _finite_number(value):
    return type(value) in (int, float) and -sys.float_info.max <= value <= sys.float_info.max


def _forecast_cost_rows(side, t):
    tokens = ('in', 'out', 'cw5m', 'cw1h', 'cr') if side == 'claude' else ('in', 'out', 'cached')
    for row in _iter_jsonl(COST_LOG[side], complete_only=True):
        if not isinstance(row, dict):
            continue
        stamp, model = row.get('ts'), row.get('model')
        if not _finite_number(stamp) or not 0 <= stamp < t:
            continue
        if (model is not None and not isinstance(model, str)) or not isinstance(row.get('k'), str):
            continue
        if all(_finite_number(row.get(key, 0)) for key in tokens):
            yield row


def _forecast_price_cache():
    """Read the same cached prices as now, with no network fallback."""
    try:
        with open(PRICE_FILE) as f:
            prices = json.load(f)
    except FileNotFoundError:
        return {}, 'missing'
    except (OSError, ValueError):
        return {}, 'unreadable'
    if not isinstance(prices, dict):
        return {}, 'unreadable'
    return prices, 'cached'


def _forecast_cost_starts(t, rows=None):
    starts = {side: (None, 'none') for side in COST_LOG}
    for row in rows if rows is not None else _iter_jsonl(USAGE_LOG, complete_only=True):
        if not isinstance(row, dict) or row.get('side') not in ('claude', 'codex'):
            continue
        side, stamp = row['side'], row.get('ts')
        if not _finite_number(stamp) or not 0 <= stamp < t:
            continue
        previous, _ = starts[side]
        if ((previous is None or stamp < previous) and _finite_number(row.get('u'))
                and (row.get('r') is None or _finite_number(row.get('r')))):
            starts[side] = (stamp, 'usage_log')
    return starts


def _forecast_cost_history(side, t, start, prices, model_prices):
    """Find retained coverage and keep the same per-response deduplication as cost_events."""
    best = {}
    for row in _forecast_cost_rows(side, t):
        key, stamp = row['k'], row['ts']
        if start[0] is None or stamp < start[0]:
            start = (stamp, 'cost_log')
        output = row.get('out', 0)
        if side == 'claude' and key in best and output <= best[key][0]:
            continue
        model = row.get('model')
        if model is not None:
            model = sys.intern(model)
        if model not in model_prices:
            try:
                p = _model_price(model, load_prices() if prices is None else prices)
                model_prices[model] = p if p and all(_finite_number(v) and v >= 0 for v in p.values()) else None
            except (TypeError, ValueError, OverflowError):
                model_prices[model] = None
        p = model_prices[model]
        best[key] = (output, stamp, model, _token_cost(side, row, p) if p else None)

    events, missing, invalid, first = [], {}, [], None
    for _, stamp, model, cost in best.values():
        if first is None or stamp < first:
            first = stamp
        if model == '<synthetic>':  # Claude Code responses written locally without a model call
            continue
        if cost is None:
            label = model or '(no model recorded)'
            missing[label] = max(stamp, missing.get(label, stamp))
        elif math.isfinite(cost) and cost >= 0:
            events.append((stamp, cost))
        else:
            invalid.append(stamp)
    return events, missing, invalid, start, first


def _predict_usd(histories, start, t, horizons, n):
    # Lazy imports in the forecast package must also preserve a read-only invocation.
    bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        from usd_forecast import UsageCostForecast
        return UsageCostForecast(sys.modules[__name__]).predict(histories, start, t, horizons, n=n,
                                                               native_history=[sorted(side) for side in histories])
    finally:
        sys.dont_write_bytecode = bytecode


def forecast_cost(t, horizons):
    """Return weighted, side-specific cumulative USD distributions for the requested seconds."""
    sides = ('claude', 'codex')
    prices, cache = _forecast_price_cache()
    starts = _forecast_cost_starts(t)
    model_prices, events, missing, invalid = {}, {}, {}, {}
    for side in sides:
        events[side], missing[side], invalid[side], starts[side], _ = _forecast_cost_history(side, t, starts[side], prices, model_prices)
    known = [start for start, _ in starts.values() if start is not None]
    start = max(known, default=t)
    observation_basis = ('no_retained_observations', 'one_side_retained_observations', 'both_sides_retained_observations')[len(known)]
    histories = [[event for event in events.pop(side) if start <= event[0]] for side in sides]
    del prices, model_prices
    result = _predict_usd(histories, start, t, horizons, N_SAMP)
    models = result.get('models', ['life36'] * len(horizons))
    by_side = {}
    for i, side in enumerate(sides):
        by_side[side] = {
            'observed_from': starts[side][0],
            'observation_start_basis': starts[side][1],
            'known_price_events': len(histories[i]),
            'missing_prices': sorted(model for model, stamp in missing[side].items() if start <= stamp),
            'invalid_cost_events': sum(start <= stamp for stamp in invalid[side]),
            'forecasts': [
                {'horizon_seconds': h, 'model': model, 'basis': basis, 'atoms': atoms}
                for h, model, basis, atoms in zip(result['horizons'], models, result['basis'][i], result['laws'][i])
            ],
        }
    return {
        'model': models[0] if len(set(models)) == 1 else 'mixed',
        'origin': t,
        'observed_from': start,
        'observation_start_basis': observation_basis,
        'currency': 'USD',
        'price_cache': cache,
        'sides': by_side,
        'model_metadata': {k: v for k, v in result.items() if k not in ('horizons', 'basis', 'laws', 'models')},
    }


def _arg(name):
    a = sys.argv
    return a[a.index(name) + 1] if name in a and a.index(name) + 1 < len(a) else None


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ''
    if cmd == 'forecast-cost':
        try:
            horizons = tuple(float(arg) for arg in sys.argv[2:])
            if not horizons or any(not math.isfinite(h) or h < 0 for h in horizons):
                raise ValueError
        except (OverflowError, ValueError):
            print('forecast-cost requires one or more finite, nonnegative horizons in seconds', file=sys.stderr)
            sys.exit(EXIT_USAGE)
        try:
            res = forecast_cost(time.time(), horizons)
        except ValueError as e:
            print(f'forecast-cost: {e}', file=sys.stderr)
            sys.exit(EXIT_USAGE)
        print(json.dumps(res, allow_nan=False, separators=(',', ':')))
        return
    if cmd == 'now':
        m = _arg('--main') or MAIN
        if m not in ('claude', 'codex'):
            print('--main must be claude or codex', file=sys.stderr)
            sys.exit(EXIT_USAGE)
        res, code = decide_now(time.time(), m)
        if '--json' in sys.argv:
            print(json.dumps(res))
        else:
            print_human(res)
        sys.exit(code)
    if cmd == 'sample':
        t = time.time()
        login = {}
        read, errs, notes = read_both(t, login=login)
        rows = [x for x in read if not x.get('cached')]
        record(rows)
        load_prices(refresh=True)
        try:
            added = sync_costs(full=not os.path.exists(COST_STATE))
        except Exception as e:   # noqa: BLE001
            added, notes = {}, notes + [f'could not add cost records: {e}']
        fc = None
        if read:
            try:
                fc = write_forecast(read, t)   # the records used instead (cached) count too, as for now
            except Exception as e:   # noqa: BLE001 — sampling goes on even if the forecast fails
                notes = notes + [f'could not write the forecast: {e}']
        os.makedirs(DATA, exist_ok=True)
        with open(SAMPLE_STAMP, 'w') as f:
            f.write(f'{int(t)}\n')
        usage_added = added.pop('usage', 0) if isinstance(added, dict) else 0
        lg = ', '.join(f'{k} {v["state"]}' for k, v in login.items())
        print(f'windows recorded {len(rows)}  cost rows {added}  usage rows from logs {usage_added}  forecast windows {fc}' + (f'  errors: {errs}' if errs else '')
              + (f'  login: {lg}' if lg else '') + (f'  notes: {notes}' if notes else ''))
        sys.exit(0 if rows else 1)
    print(USAGE)
    sys.exit(0 if cmd in ('', '-h', '--help', 'help') else EXIT_USAGE)


if __name__ == '__main__':
    try:
        main()
    except Exception:   # noqa: BLE001 — a fault: its own exit code, apart from the results of reading
        import traceback
        traceback.print_exc()
        sys.exit(EXIT_FAILURE)
