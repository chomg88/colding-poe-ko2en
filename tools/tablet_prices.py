#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
POE2 서판 시세 — 수집기.

카탈로그(무엇을 물어볼지)를 읽어 카카오 거래소에 하나씩 물어보고, 답을

  tablet-prices.json  →  data 브랜치  →  raw.githubusercontent  →  페이지

로 올린다. 카탈로그는 tools/tablet_catalog.py 가 만들어 git 에 넣어 두고, 값은
여기서 만들어 사이트 빌드와 따로 올린다(DEPLOY.md 「서판 시세」).

왜 천천히 도는가
────────────────
거래소가 IP 로 한도를 건다. 검색 쪽이 제일 빡빡하다.

    검색   5:10:60, 15:60:300, 30:300:1800, 600:21600:3600
    상세   12:4:10, 16:12:300, 50:300:300, 1000:21600:1800
    환전   5:15:60, 10:90:300, 30:300:1800

읽는 법은 "600건까지 21600초(6시간) 안에, 넘으면 3600초 차단". 키 하나에 검색 1 +
상세 1 이므로 6시간에 600키가 천장이다. 45초에 하나(6시간 480키)면 천장에 닿지 않고,
한 바퀴 265키를 세 시간 남짓에 돈다. 응답 헤더의 잔량을 보고 스스로 더
늦추고, 그래도 막히면(429) 시키는 만큼 쉰다. 로그인은 쓰지 않는다 — 한도는 IP 로 걸린다.

무엇을 물어보는가
─────────────────
전부 물어보면 616키라 6시간에 안 들어온다. 두 단계로 나눈다.

    대표(rep)   옵션마다 가장 낮은 수치 하나씩              254키
    정밀(deep)  대표 중앙값이 200엑잘 이상인 옵션의 나머지 수치  ~11키

비싼 옵션만 수치별로 자세히 본다. 싼 옵션은 대표값 하나로 충분하다. 기준이 30엑잘일
때는 정밀이 227키라 한 바퀴가 여섯 시간이었고, 표의 줄마다 시각이 여섯 시간에 한 번
바뀌었다. 비싼 옵션만 가려내면 되므로 200엑잘로 올렸다.

    python3 tools/tablet_prices.py --once      # 한 바퀴만 돌고 끝 (시험용)
    python3 tools/tablet_prices.py             # 계속 돌면서 30분마다 게시
    python3 tools/tablet_prices.py --no-push   # 파일만 만들고 올리지는 않는다
"""
import argparse, glob, gzip, json, os, random, socket, statistics, subprocess, sys, time
import urllib.error, urllib.parse, urllib.request
import waystone_prices as ws      # 경로석 구간표 — 같은 프로세스에서 섞어 돈다

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE) if os.path.basename(HERE) == "tools" else HERE
DIST = os.path.join(ROOT, "web", "public", "data")
STATE_DIR = os.path.join(ROOT, ".cache", "tablet")      # git 제외
STATE = os.path.join(STATE_DIR, "prices-state.json")
OUT = os.path.join(STATE_DIR, "tablet-prices.json")

BASE = "https://poe.kakaogames.com"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
SAMPLE = 10             # 키마다 볼 매물 수 — 상세 한 번에 10개까지 온다
DEEP_MIN = 200.0        # 대표 중앙값이 이 값(엑잘) 이상이면 나머지 수치도 본다
GAP = 45                # 키 사이 기본 간격(초). 검색 600:21600 에서 뒤로 계산했다
RATE_TTL = 3600         # 디바인·카오스 환산은 한 시간에 한 번
PUBLISH_EVERY = 1800    # 30분마다, 바뀐 게 있으면 올린다
BRANCH = "data"
WHO = ("tablet-collector", "tablet-collector@colding.xyz")

# 매물 값을 엑잘로 맞출 화폐와, 그 값을 어느 환전 장에서 읽는가.
#
# 환전 장은 허수 호가투성이다. '1엑잘에 카오스 1개' 처럼 1:1 로 걸어 둔 매물이 바닥에
# 박혀 있기도 하고(카오스 실제 값은 40엑잘쯤), 반대로 '1개 500엑잘' 도 흔하다. 그래서
# 가장 싼 호가 하나를 믿지 않고, 싼 쪽부터 호가 세 건이 15% 안에 모인 첫 자리를
# 시장가로 본다. 싸게 걸린 진짜 매물은 금방 팔려 나가므로 시세는 바닥 근처에 모이고,
# 허수는 혼자 떠 있다.
#
#   디바인  엑잘 장에서     319 · 320 · 330 → 320엑잘
#   카오스  카오스를 내고 디바인을 사는 장에서  10 · 10 · 11 카오스 → 1 디바인이
#           10카오스, 400엑잘 ÷ 10 = 40엑잘. 디바인을 내고 카오스를 사는 장은 호가가
#           전부 허수가 됐다(0.25 · 1 · 1 · 1 · 5 디바인, 2026-09-15). 1:1 묶음이 모이는
#           자리로 잡혀 카오스가 400엑잘로, 한 번은 380만 엑잘로 환산됐다. 엑잘 장은
#           호가가 두세 건뿐이고 1:1 허수가 바닥에 있다.
#   바알    엑잘 장 바닥값. 호가가 3 · 10 · 30 · 100 · 500 이라 모이는 자리가 없다.
#           3엑잘은 옛 수집기의 2.4 와 같은 자릿수이고, 바알은 싸서 허수 바닥을 집어도
#           크게 틀리지 않는다 — 비싼 화폐에 바닥값을 쓰면 카오스처럼 40배 틀린다.
#           그 바닥에 1:1 허수가 끼어(1 · 3 · 10 · 100) 1엑잘로 잡힌 적이 있어 book 이
#           1:1 호가를 뺀다. 카오스·디바인 장은 1:1 허수뿐이고 바알을 내는 장은 비어 있다.
#
# 여기 없는 화폐(소멸·제왕 등)로 걸린 매물은 건너뛰고, 몇 개를 세었는지는 n 으로
# 싣는다. 서판 매물에서는 아직 못 봤다.
#
# 화폐 → (기준 화폐, 읽는 법, 뒤집나). 뒤집으면 이 화폐를 내고 기준 화폐를 사는 장을
# 읽는다. 그 장의 호가는 '기준 화폐 1개가 이 화폐 몇 개' 라 나눠서 쓴다.
RATES = {
    "divine": ("exalted", "cluster", False),
    "chaos": ("divine", "cluster", True),
    "vaal": ("exalted", "floor", False),       # 모이는 자리가 없으면 바닥값
}

# 환율끼리 맞춰 본다. (위, 아래, 최소, 최대) — 1 위 화폐가 아래 화폐 몇 개인가가 이
# 범위를 벗어나면 허수 묶음을 집은 것이다. 지금 1 디바인은 8~10카오스이고, 허수를 집었던
# 값(1 · 0.0001 · 320)은 전부 밖이다. 1 카오스는 13바알쯤이고(40 ÷ 3), 1엑잘로 잡힌 바알은
# 40이라 밖이다. 틀린 쪽은 얇은 장에서 읽은 아래 화폐로 본다.
SANE = [("divine", "chaos", 3, 40), ("chaos", "vaal", 5, 30)]


# ── 거래소 ───────────────────────────────────────────────────────────────

class Trade:
    """거래소 호출. 한도 헤더를 보고 스스로 늦춘다."""

    def __init__(self, league, verbose=True):
        self.league = league
        self.verbose = verbose
        self.until = {}     # 정책 → 이 시각까지 쉰다

    def _wait(self, policy):
        t = self.until.get(policy, 0) - time.time()
        if t > 0:
            self.log(f"  {policy} 한도 — {t:.0f}초 쉰다")
            time.sleep(t)

    def _headers(self, policy, h):
        """'12:4:10' 은 4초에 12건, 넘으면 10초 차단. 남은 자리가 한 칸 이하로
        떨어지면 그 창이 끝날 때까지 쉰다 — 차단당하는 것보다 싸다."""
        rules, state = h.get("X-Rate-Limit-Ip"), h.get("X-Rate-Limit-Ip-State")
        if not rules or not state:
            return
        for rule, cur in zip(rules.split(","), state.split(",")):
            try:
                cap, win, _ = (int(x) for x in rule.split(":"))
                used, _, blocked = (int(x) for x in cur.split(":"))
            except ValueError:
                continue
            if blocked:
                self.until[policy] = max(self.until.get(policy, 0), time.time() + blocked)
            elif used >= cap - 1:
                self.until[policy] = max(self.until.get(policy, 0), time.time() + win)

    def call(self, path, body=None, policy="search", tries=3):
        url = f"{BASE}{path}"
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        for attempt in range(tries):
            self._wait(policy)
            req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
            req.add_header("User-Agent", UA)
            req.add_header("Accept", "application/json")
            req.add_header("Accept-Encoding", "gzip")
            req.add_header("Referer", f"{BASE}/trade2/search/poe2/{urllib.parse.quote(self.league)}")
            if data:
                req.add_header("Content-Type", "application/json")
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    raw = r.read()
                    if r.headers.get("Content-Encoding") == "gzip":
                        raw = gzip.decompress(raw)
                    self._headers(policy, r.headers)
                    return json.loads(raw)
            except urllib.error.HTTPError as e:
                self._headers(policy, e.headers)
                if e.code == 429:
                    nap = int(e.headers.get("Retry-After") or 60)
                    self.until[policy] = time.time() + nap
                    self.log(f"  429 — {nap}초 쉬고 다시")
                    continue
                if 500 <= e.code < 600 and attempt < tries - 1:
                    time.sleep(5 * (attempt + 1))
                    continue
                raise RuntimeError(f"HTTP {e.code}")
            # socket.timeout 을 따로 적는다 — 3.10 부터는 TimeoutError 의 다른 이름이지만
            # 수집기가 도는 맥의 python3 은 3.9 라 거기서는 남남이다. 응답을 읽다 끊기면
            # urllib 이 감싸 주지도 않아, 안 적으면 그대로 올라가 프로세스가 죽는다.
            except (urllib.error.URLError, TimeoutError, socket.timeout,
                    json.JSONDecodeError) as e:
                if attempt == tries - 1:
                    raise RuntimeError(str(getattr(e, "reason", e))[:80])
                time.sleep(5 * (attempt + 1))
        raise RuntimeError("한도에 계속 걸린다")

    def log(self, msg):
        if self.verbose:
            print(msg, flush=True)


def query_for(mod, base, band):
    """카탈로그 한 줄 → 거래소 검색 본문. 잔여 사용 횟수 10회 서판으로 못 박고,
    옵션 하나를 얹는다. stat id 가 둘인 옵션(성소·금고 등)은 문구로 가를 수 없어
    count(최소 1) 묶음으로 둘 다 건다."""
    if mod["kind"] == "existence":
        value = None
    elif mod["sign"] < 0:
        value = {"max": -band}      # 거래소에는 '증가' 의 음수로 올라 있다
    else:
        value = {"min": band}

    if len(mod["ids"]) > 1:
        group = {"type": "count", "value": {"min": 1},
                 "filters": [dict({"id": i}, **({"value": value} if value else {}))
                             for i in mod["ids"]]}
    else:
        f = {"id": mod["ids"][0]}
        if value:
            f["value"] = value
        group = {"type": "and", "filters": [f]}

    return {
        "query": {
            "status": {"option": "securable"},
            "type": mod["base"],
            "stats": [
                {"type": "and", "filters": [
                    {"id": base["usesStat"], "value": {"min": base["uses"], "max": base["uses"]}}]},
                group,
            ],
        },
        "sort": {"price": "asc"},
    }


def sample(api, body, rates):
    """검색 한 번 + 상세 한 번. [본 시각, 매물 수, 값 낸 수, 최저, 중앙값, 검색id] 를
    돌려준다. 경로석 수집(tools/waystone_prices.py)도 이 함수로 값을 낸다."""
    league = urllib.parse.quote(api.league)
    s = api.call(f"/api/trade2/search/poe2/{league}", body, "search")
    ids, qid, total = s.get("result") or [], s.get("id", ""), s.get("total", 0)
    if not ids:
        return [int(time.time()), total, 0, None, None, qid]

    got = api.call(f"/api/trade2/fetch/{','.join(ids[:SAMPLE])}?query={qid}", None, "fetch")
    ex = []
    for it in got.get("result") or []:
        p = ((it or {}).get("listing") or {}).get("price") or {}
        rate = rates.get(p.get("currency"))
        if rate and p.get("amount"):
            ex.append(round(p["amount"] * rate, 3))
    ex.sort()
    return [int(time.time()), total, len(ex), ex[0] if ex else None,
            round(statistics.median(ex), 3) if ex else None, qid]


def look(api, mod, base, band, rates):
    """서판 키 하나."""
    return sample(api, query_for(mod, base, band), rates)


def cluster(vals, n=3, tol=1.15):
    """싼 쪽부터 호가 n 건이 tol 배 안에 모인 첫 자리의 중앙값. 없으면 None."""
    vals = sorted(vals)
    for i in range(len(vals) - n + 1):
        if vals[i + n - 1] <= vals[i] * tol:
            return statistics.median(vals[i:i + n])
    return None


def book(api, have, want):
    """환전 장 하나 → {화폐: [그 화폐 1개가 have 로 몇 개인가, ...]}."""
    d = api.call(f"/api/trade2/exchange/poe2/{urllib.parse.quote(api.league)}",
                 {"query": {"status": {"option": "online"}, "have": [have], "want": want},
                  "sort": {"have": "asc"}, "engine": "new"}, "exchange")
    seen = {}
    for row in (d.get("result") or {}).values():
        for o in ((row or {}).get("listing") or {}).get("offers") or []:
            give, get = o.get("exchange") or {}, o.get("item") or {}
            # 1:1 호가는 허수다. 값이 비슷한 화폐 짝이 없는데(엑잘 1 · 바알 3 · 카오스 40 ·
            # 디바인 400) 장마다 바닥에 1:1 이 박혀 있다.
            if give.get("amount") and get.get("amount") and give["amount"] != get["amount"]:
                seen.setdefault(get.get("currency"), []).append(give["amount"] / get["amount"])
    return seen


def odd(rates):
    """SANE 을 벗어난 화폐(짝의 아래쪽) 목록."""
    return [lo for hi, lo, a, z in SANE
            if hi in rates and lo in rates and not a <= rates[hi] / rates[lo] <= z]


def money(api, prev):
    """화폐 하나가 몇 엑잘인가(RATES 위 주석). 못 읽었거나 SANE 을 벗어난 화폐는 지난 값을
    그대로 두고, 지난 값마저 어긋나면 뺀다 — 틀린 환율로 세느니 그 화폐로 걸린 매물을
    안 세는 게 낫다. 380만 엑잘 카오스로 센 서판 값은 한 바퀴 내내 페이지를 망친다."""
    out = dict(prev, exalted=1.0)
    books = {}
    for c, (base, _, flip) in RATES.items():
        have, want = (c, base) if flip else (base, c)
        books.setdefault(have, []).append(want)
    for have, want in list(books.items()):
        try:
            books[have] = book(api, have, want)
        except RuntimeError as e:
            api.log(f"  환산({have} 장) 실패 — {e} (지난 값을 쓴다)")
            books[have] = None
    # RATES 순서대로 — 카오스는 디바인 값이 있어야 엑잘이 된다.
    for c, (base, how, flip) in RATES.items():
        have, want = (c, base) if flip else (base, c)
        if books[have] is None or base not in out:
            continue
        vals = books[have].get(want) or []
        v = cluster(vals)
        if v is None and how == "floor" and vals:
            v = min(vals)
        if v is None and len(vals) >= 3:
            # 장이 얇아 모이는 자리가 없을 때. 바닥값은 못 쓴다 — 카오스가 1엑잘로 잡혀
            # 40분의 1로 환산된 적이 있다. 싼 세 건의 중앙값이면 그 사고(1·40·41)에서도
            # 40이 나오고, 지금처럼 호가가 380·400·500 셋뿐일 때도 400을 집는다.
            v = statistics.median(sorted(vals)[:3])
            api.log(f"  환산({c}) 모이는 자리가 없다 — 싼 세 건의 중앙값 {v:g}")
        if v is None:
            api.log(f"  환산({c}) 호가가 모자란다({len(vals)}건) — 지난 값을 쓴다")
            continue
        rate = round(out[base] / v if flip else v * out[base], 3)
        if c in odd(dict(out, **{c: rate})):
            api.log(f"  환산({c}) {rate:g}엑잘은 {base} 와 안 맞는다 — 지난 값을 쓴다")
            continue
        out[c] = rate
    for c in odd(out):
        api.log(f"  환산({c}) 지난 값 {out.pop(c):g}엑잘도 안 맞는다 — 이 화폐 매물은 안 센다")
    return out


# ── 할 일 정하기 ─────────────────────────────────────────────────────────

def catalog():
    files = sorted(glob.glob(os.path.join(DIST, "tablet-catalog-*.json.gz")))
    if not files:
        sys.exit("카탈로그가 없다 — 먼저 python3 tools/tablet_catalog.py 를 돌려라")
    if len(files) > 1:
        sys.exit(f"카탈로그가 둘 이상이다 — 옛것을 지워라: {[os.path.basename(f) for f in files]}")
    with gzip.open(files[0]) as f:
        return os.path.basename(files[0]), json.load(f)


def weave(rep, deep):
    """대표와 정밀을 남은 수에 비례해 섞는다.

    그냥 오래된 것부터 돌면 한쪽이 몰린다 — 기계를 옮기던 날 정밀 키가 전부 더 오래돼서
    세 시간 넘게 정밀만 봤다. 화면의 줄마다 보이는 시각·중앙값은 대표 키 것이라, 그동안
    표가 멈춘 것처럼 보인다. 한 바퀴에 걸리는 시간은 그대로지만 골고루 새로워진다."""
    out, i, j = [], 0, 0
    while i < len(rep) or j < len(deep):
        if j >= len(deep) or (i < len(rep) and i * len(deep) <= j * len(rep)):
            out.append(rep[i]); i += 1
        else:
            out.append(deep[j]); j += 1
    return out


def plan(cat, b):
    """물어볼 키 목록. 대표부터 채우고, 대표가 비싼 옵션만 나머지 수치로 넘어간다."""
    bases = {x["type"]: x for x in cat["bases"]}
    rep, deep = [], []
    for m in cat["mods"]:
        base = bases.get(m["base"])
        if not base:
            continue
        bands = m["bands"] or [None]
        for i, (key, band) in enumerate(zip(m["keys"], bands)):
            job = (key, m, base, band)
            if i == 0:
                rep.append(job)
            elif (b.get(m["keys"][0]) or [None] * 5)[4] is not None \
                    and b[m["keys"][0]][4] >= DEEP_MIN:
                deep.append(job)
    return rep, deep


# ── 올리기 ───────────────────────────────────────────────────────────────

def compose(cat, name, b, rates, rep, deep):
    seen = lambda jobs: sum(1 for k, *_ in jobs if b.get(k))
    # 이번 계획에 없는 키는 싣지 않는다 — 기준이 바뀌어 더는 안 보는 수치가 옛 값 그대로
    # 남아 있으면 화면에서 지금 시세처럼 읽힌다. 상태 파일에는 남겨 둔다.
    planned = {k for k, *_ in rep + deep}
    ats = [v[0] for v in b.values() if v and v[0]]
    return {
        "schema": 1, "league": cat["league"], "catalog": name,
        "publishedAt": int(time.time()), "updatedAt": max(ats) if ats else 0,
        "rates": {k: v for k, v in rates.items() if k != "exalted"},
        "progress": {"rep": [seen(rep), len(rep)], "deep": [seen(deep), len(deep)]},
        "deepMin": DEEP_MIN, "sample": SAMPLE,
        "b": {k: v for k, v in b.items() if k in planned},
    }


def publish(files, push=True):
    """data 브랜치에 부모 없는 커밋 하나로 강제 푸시한다. 30분마다 쌓이면 안 되니
    기록을 남기지 않는다 — 사람이 이 브랜치에 커밋하지 않는다(DEPLOY.md).

    files 는 {올릴 파일명: 문서} 다. 서판과 경로석을 한 트리에 같이 올린다 — 브랜치에
    커밋 하나뿐이라, 한쪽만 올리면 다른 쪽이 트리에서 사라진다."""
    os.makedirs(STATE_DIR, exist_ok=True)
    paths = {}
    for fn, doc in files.items():
        paths[fn] = os.path.join(STATE_DIR, fn)
        with open(paths[fn], "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
    if not push:
        return "파일만 (--no-push)"

    def git(*a, **kw):
        return subprocess.run(("git",) + a, cwd=ROOT, capture_output=True, text=True,
                              check=True, **kw).stdout.strip()

    tree = git("mktree", input="".join(
        f"100644 blob {git('hash-object', '-w', paths[fn])}\t{fn}\n" for fn in sorted(paths)))
    when = time.strftime("%Y-%m-%d %H:%M")
    league = next(iter(files.values()))["league"]
    env = dict(os.environ, GIT_AUTHOR_NAME=WHO[0], GIT_AUTHOR_EMAIL=WHO[1],
               GIT_COMMITTER_NAME=WHO[0], GIT_COMMITTER_EMAIL=WHO[1])
    commit = subprocess.run(
        ["git", "commit-tree", tree, "-m", f"시세 {when} · {league}"],
        cwd=ROOT, capture_output=True, text=True, check=True, env=env).stdout.strip()
    git("push", "-f", "origin", f"{commit}:refs/heads/{BRANCH}")
    return f"{BRANCH} ← {commit[:7]} ({len(files)}개 파일)"


# ── 도는 부분 ────────────────────────────────────────────────────────────

def seed(league, name):
    """처음 도는 기계에서는 이미 올라가 있는 값을 씨앗으로 받는다. 한 바퀴가 여섯
    시간이라, 빈 상태로 올리면 그동안 페이지가 통째로 '대기' 로 보인다. 받은 값은
    오래된 것부터 차례로 덮인다."""
    try:
        subprocess.run(["git", "fetch", "-q", "origin", BRANCH], cwd=ROOT, check=True,
                       capture_output=True, text=True)
        raw = subprocess.run(["git", "show", f"origin/{BRANCH}:tablet-prices.json"], cwd=ROOT,
                             check=True, capture_output=True, text=True).stdout
        d = json.loads(raw)
    except (subprocess.CalledProcessError, ValueError) as e:
        print(f"  씨앗 없음 — 처음부터 모은다 ({str(e)[:60]})")
        return {}
    if d.get("league") != league or d.get("catalog") != name:
        print(f"  올라가 있는 값은 {d.get('league')}/{d.get('catalog')} — 처음부터 모은다")
        return {}
    print(f"  올라가 있는 값 {len(d.get('b') or {})}키를 씨앗으로 받았다")
    return d.get("b") or {}


def seed_rates():
    """지난 게시 파일의 환율로 시작한다. 빈 표로 시작했다가 환전 장을 한 번 못 읽으면
    디바인·카오스로 걸린 매물이 통째로 안 세어져, 다시 읽을 때까지(한 시간) 모은 값이 전부
    '매물 없음' 이 된다. 실제로 수집기를 다시 띄우다 그렇게 됐다.

    SANE 을 벗어난 값은 버린다 — 허수를 집었던 환율을 씨앗으로 이어받으면 환전 장을
    다시 못 읽는 동안 그 값으로 계속 센다."""
    try:
        with open(OUT, encoding="utf-8") as f:
            rates = dict(json.load(f).get("rates") or {}, exalted=1.0)
    except (OSError, ValueError):
        return {"exalted": 1.0}
    for c in odd(rates):
        print(f"  지난 환율 {c} {rates.pop(c):g}엑잘은 안 맞는다 — 버린다")
    return rates


def seed_ways(league):
    """경로석도 올라가 있는 값을 씨앗으로 받는다. 카탈로그가 없으니 리그만 맞으면 된다.

    이걸 안 하면 새 기계의 첫 게시가 거의 빈 waystone-prices.json 으로 브랜치를 덮는다 —
    두 파일을 한 트리에 같이 올리기 때문에, 한쪽이 비어 있어도 그대로 올라간다."""
    try:
        subprocess.run(["git", "fetch", "-q", "origin", BRANCH], cwd=ROOT, check=True,
                       capture_output=True, text=True)
        d = json.loads(subprocess.run(["git", "show", f"origin/{BRANCH}:waystone-prices.json"],
                                      cwd=ROOT, check=True, capture_output=True, text=True).stdout)
    except (subprocess.CalledProcessError, ValueError) as e:
        print(f"  경로석 씨앗 없음 — 처음부터 모은다 ({str(e)[:50]})")
        return {}
    if d.get("league") != league:
        print(f"  올라가 있는 경로석 값은 {d.get('league')} — 처음부터 모은다")
        return {}
    print(f"  올라가 있는 경로석 값 {len(d.get('b') or {})}키를 씨앗으로 받았다")
    return d.get("b") or {}


def load_state(league, name):
    """→ (서판 값, 경로석 값). 경로석은 카탈로그가 없어 리그만 맞으면 이어서 쓴다."""
    try:
        with open(STATE, encoding="utf-8") as f:
            s = json.load(f)
        if s.get("league") == league:
            w = s.get("w") or seed_ways(league)
            if s.get("catalog") == name:
                return s.get("b") or {}, w
            print("  카탈로그가 바뀌었다 — 서판 값을 처음부터 다시 모은다")
            return {}, w
        print("  리그가 바뀌었다 — 값을 처음부터 다시 모은다")
        return {}, seed_ways(league)
    except (OSError, ValueError):
        return seed(league, name), seed_ways(league)


def save_state(league, name, b, w):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"league": league, "catalog": name, "b": b, "w": w}, f, ensure_ascii=False)
    os.replace(tmp, STATE)


def main():
    # launchd 로 띄우면 stdout 이 터미널이 아니라서 블록 버퍼링이 걸린다 — 로그가
    # 4KB 쌓일 때까지 안 보인다. 줄 단위로 바꿔 둔다.
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    ap = argparse.ArgumentParser(description="POE2 서판 시세 수집")
    ap.add_argument("--once", action="store_true", help="한 바퀴만 돌고 끝낸다")
    ap.add_argument("--no-push", action="store_true", help="파일만 만들고 올리지 않는다")
    ap.add_argument("--gap", type=float, default=GAP, help=f"키 사이 간격(초, 기본 {GAP})")
    ap.add_argument("--limit", type=int, help="이번 실행에서 볼 키 수 (시험용)")
    args = ap.parse_args()

    name, cat = catalog()
    api = Trade(cat["league"])
    b, w = load_state(cat["league"], name)
    print(f"{cat['league']} · 카탈로그 {name} · 이미 본 키 서판 {len(b)} · 경로석 {len(w)}")

    rates, rates_at, last_pub, dirty = seed_rates(), 0.0, 0.0, False
    while True:
        if time.time() - rates_at > RATE_TTL:
            rates = money(api, rates)
            missing = [c for c in RATES if c not in rates]
            # 못 읽은 화폐가 있으면 한 시간이 아니라 5분 뒤에 다시 본다
            rates_at = time.time() - RATE_TTL + 300 if missing else time.time()
            print("  환산: " + " · ".join(f"1 {k} = {v} 엑잘"
                                        for k, v in rates.items() if k != "exalted")
                  + (f" · 못 읽음 {','.join(missing)} — 5분 뒤 다시" if missing else ""))

        rep, deep = plan(cat, b)
        # 오래 안 본 것부터. 아직 한 번도 안 본 키가 먼저다.
        for q in (rep, deep):
            q.sort(key=lambda j: (b.get(j[0]) or [0])[0])
        # 경로석은 60키뿐이라 서판에 섞어 돈다. 따로 돌리면 두 프로세스가 거래소 IP 한도를
        # 나눠 쓰게 돼 서판 쪽이 그만큼 느려진다(DEPLOY.md 「경로석 시세」).
        wj = sorted(ws.jobs(), key=lambda j: (w.get(j[0]) or [0])[0])
        jobs = weave([("t",) + j for j in weave(rep, deep)], [("w",) + j for j in wj])
        if args.limit:
            jobs = jobs[:args.limit]
        print(f"  서판 대표 {len(rep)} · 정밀 {len(deep)} · 경로석 {len(wj)} — 이번 바퀴 "
              f"{len(jobs)}키, {len(jobs) * args.gap / 3600:.1f}시간쯤 걸린다")

        def docs():
            return {"tablet-prices.json": compose(cat, name, b, rates, rep, deep),
                    "waystone-prices.json": ws.compose(cat["league"], w, rates,
                                                       sum(1 for k, *_ in wj if w.get(k)))}

        for n, job in enumerate(jobs, 1):
            kind, key = job[0], job[1]
            store = b if kind == "t" else w
            try:
                if kind == "t":
                    _, key, mod, base, band = job
                    rec, what = look(api, mod, base, band, rates), f"{mod['base']} {mod['text'][:28]}"
                else:
                    _, key, tier, parts = job
                    rec = ws.look(api, (key, tier, parts), rates, sample)
                    what = ws.label(tier, parts)
                store[key], dirty = rec, True
                save_state(cat["league"], name, b, w)
                print(f"  [{n}/{len(jobs)}] {key} {what} · 매물 {rec[1]} · 중앙 {rec[4]}")
            except RuntimeError as e:
                old = store.get(key) or [int(time.time()), 0, 0, None, None, ""]
                store[key] = old[:6] + [str(e)]     # 화면이 칸에 '오류' 를 띄운다
                dirty = True
                print(f"  [{n}/{len(jobs)}] {key} 실패 — {e}")

            if dirty and time.time() - last_pub > PUBLISH_EVERY:
                try:
                    print("  게시:", publish(docs(), not args.no_push))
                    last_pub, dirty = time.time(), False
                except subprocess.CalledProcessError as e:
                    print(f"  게시 실패 — {(e.stderr or '').strip()[:200]}")

            if n < len(jobs):
                time.sleep(args.gap * random.uniform(0.9, 1.1))

        try:
            print("  게시:", publish(docs(), not args.no_push))
            last_pub, dirty = time.time(), False
        except subprocess.CalledProcessError as e:
            print(f"  게시 실패 — {(e.stderr or '').strip()[:200]}")
        if args.once:
            return


if __name__ == "__main__":
    main()
