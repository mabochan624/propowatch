#!/usr/bin/env python3
"""プロポウォッチ: 自治体・官公庁の公募型プロポーザル情報を取得・構造化・静的サイト化する。

使い方:
  python3 propo.py fetch --days 3     # 直近N日分を官公需情報ポータルAPIから取得し data/notices.json を更新
  python3 propo.py build              # data/notices.json から site/ を生成
  python3 propo.py digest             # 直近24時間の新着をテキスト要約 (メール本文用) で出力

依存: Python 標準ライブラリのみ。
出典: 官公需情報ポータルサイト 検索API (https://www.kkj.go.jp/s/) 。利用規約に従い出典明記・リンク設置・低頻度アクセス。
"""
import argparse, datetime as dt, hashlib, html, json, os, re, sys, time, unicodedata
import urllib.parse, urllib.request
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data", "notices.json")
SITE = os.path.join(ROOT, "site")
CONF = json.load(open(os.path.join(ROOT, "site.json"), encoding="utf-8"))
API = "https://www.kkj.go.jp/api/"
QUERY = "プロポーザル OR 企画提案 OR 企画競争"
KEEP_DAYS = 150
JST = dt.timezone(dt.timedelta(hours=9))

CATS = [  # (slug, 表示名, 件名にマッチする正規表現) 優先順
    ("ai", "生成AI・AI活用", r"生成AI|ＡＩ|AI|チャットボット|RPA|ChatGPT"),
    ("web", "Webサイト制作・運用", r"ホームページ|ウェブサイト|[WwＷ][EeＥ][BbＢ]サイト|CMS|ポータルサイト|サイト.{0,6}(構築|制作|リニューアル|運用|更新|改修)|ウェブ"),
    ("video", "動画・映像制作", r"動画|映像|ムービー|撮影|配信"),
    ("system", "システム・DX", r"システム|アプリ|ソフトウ|クラウド|ネットワーク|サーバ|デジタル|DX|ＤＸ|ICT|ＩＣＴ|端末|LGWAN|データ連携|電子"),
    ("pr", "広報・プロモーション", r"プロモーション|広報|ＰＲ|PR|SNS|ＳＮＳ|広告|情報発信|ブランディング|誘客|魅力発信|宣伝|マーケティング"),
    ("design", "デザイン・印刷・編集", r"デザイン|パンフレット|ポスター|冊子|広報紙|広報誌|印刷|ガイドブック|ロゴ|編集|リーフレット|記念誌"),
    ("research", "調査・計画策定・コンサル", r"調査|計画.{0,6}策定|策定|コンサル|アドバイザ|分析|アンケート|ビジョン|検討支援|構想"),
    ("training", "研修・人材育成", r"研修|セミナー|講座|人材育成|講師|ワークショップ"),
    ("event", "イベント・運営", r"イベント|フェア|式典|開催|展示|運営業務|事務局"),
]
CAT_NAME = dict((s, n) for s, n, _ in CATS)
CAT_NAME["other"] = "その他"
FOCUS = ["ai", "web", "video", "system", "pr", "design", "research", "training", "event"]


def nfkc(s):
    return unicodedata.normalize("NFKC", s or "")


# ---------- 取得 ----------
def api_get(params):
    url = API + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "propowatch/0.1 (daily batch; low volume)"})
    with urllib.request.urlopen(req, timeout=120) as r:
        raw = r.read()
    text = raw.decode("utf-8", errors="replace")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except ET.ParseError:
        return parse_loose(text)
    out = []
    for sr in root.iter("SearchResult"):
        out.append({c.tag: (c.text or "") for c in sr})
    hits = root.findtext(".//SearchHits") or "0"
    return int(hits), out


def parse_loose(text):
    out = []
    for blk in re.findall(r"<SearchResult>(.*?)</SearchResult>", text, re.S):
        d = {}
        for tag, cdata, plain in re.findall(r"<(\w+)>(?:<!\[CDATA\[(.*?)\]\]>|([^<]*))</\1>", blk, re.S):
            d[tag] = cdata or html.unescape(plain)
        out.append(d)
    m = re.search(r"<SearchHits>(\d+)", text)
    return int(m.group(1)) if m else len(out), out


ERA = {"令和": 2018, "R": 2018, "r": 2018}
DATE_RE = re.compile(r"(?:(令和|R)\s*(\d{1,2}|元)\s*[年.．/]|(20\d{2})\s*[年/.])?\s*(\d{1,2})\s*[月/.]\s*(\d{1,2})\s*日?")


def _wd(y, mo, d):
    try:
        return "月火水木金土日"[dt.date(y, mo, d).weekday()]
    except ValueError:
        return None


NOISE_RE = re.compile(r"プレゼン|ヒアリング|審査|質問|質疑|回答|通知|説明会|開始")
GAP_RE = re.compile(r"プレゼン|ヒアリング|説明会|開始|招請|求め|配布|交付|閲覧")
GAP_WEAK_RE = re.compile(r"プレゼン|ヒアリング|説明会|開始|招請|求め|配布|交付|閲覧|質問|質疑|審査")


def find_dates(s, base, nearest=False):
    """文字列中の日付を (位置, date) で返す。年省略時は基準日以降で最も近い年を採用。"""
    res = []
    for m in DATE_RE.finditer(s):
        era, ey, y, mo, d = m.groups()
        mo, d = int(mo), int(d)
        if not (1 <= mo <= 12 and 1 <= d <= 31):
            continue
        if era:
            year = ERA[era] + (1 if ey == "元" else int(ey))
        elif y:
            year = int(y)
        else:
            if "月" not in m.group(0):
                continue
            year = base.year
            wd = re.match(r"\s*\(([月火水木金土日])", s[m.end(): m.end() + 4])
            try:
                if wd:  # 曜日が書いてあれば、曜日が合う年を優先する（古い文書の日付を今年と誤認しないため）
                    ok = [y for y in (base.year - 1, base.year, base.year + 1) if _wd(y, mo, d) == wd.group(1)]
                else:
                    ok = []
                if ok:
                    fut = [y for y in ok if dt.date(y, mo, d) >= base - dt.timedelta(days=30)]
                    year = min(ok, key=lambda y: abs((dt.date(y, mo, d) - base).days)) if nearest or not fut else fut[0]
                elif nearest:  # 掲載日が不明なページ: 基準日に最も近い年とみなす（過去の募集を見分けるため）
                    year = min((base.year - 1, base.year, base.year + 1), key=lambda y: abs((dt.date(y, mo, d) - base).days))
                elif dt.date(year, mo, d) < base - dt.timedelta(days=30):
                    year += 1
            except ValueError:
                continue
        try:
            res.append((m.start(), dt.date(year, mo, d)))
        except ValueError:
            pass
    return res


AMT_RE = re.compile(
    r"(上限額|上限金額|上限価格|限度額|予定価格|予算額|予算規模|予算上限|委託料|委託金額|事業費|契約金額の上限|提案価格の上限|見積.{0,4}上限|参考見積額|概算業務価格|概算予定価格|規模\(.{0,12}上限\))"
    r"(?:\d年目|令和\d{1,2}年度)?[^0-9０-９]{0,40}?(?:金\s*|約\s*)?([0-9][0-9,]*(?:\.[0-9]+)?)\s*(百万円|万円|千円|円)")
UNIT = {"円": 1, "千円": 1000, "万円": 10000, "百万円": 1000000}


def extract(rec, back=3, nearest=False):
    """back: 基準日より何日前までの期限を拾うか。巡回分は過去の募集を落とすため大きくする。"""
    name = nfkc(rec.get("ProjectName", "")).strip()
    desc = nfkc(rec.get("ProjectDescription", ""))
    desc = re.sub(r"[ \t　]+", " ", desc)
    flat = re.sub(r"\s+", "", desc)
    issue = (rec.get("CftIssueDate") or rec.get("Date") or "")[:10]
    try:
        base = dt.date.fromisoformat(issue)
    except ValueError:
        base = dt.datetime.now(JST).date()
    # 種別
    if re.search(r"中止|取消|取り消し|取りやめ", name):
        kind = "cancel"
    elif re.search(r"結果|決定|選定しました|特定しました|受託候補者|契約候補者|優先交渉権者|審査講評", name):
        kind = "result"
    elif re.search(r"質問.{0,8}回答|質疑|Q&A", name):
        kind = "qa"
    else:
        kind = "open"
    # 上限額
    budget = None
    for m in AMT_RE.finditer(flat):
        try:
            v = float(m.group(2).replace(",", "")) * UNIT[m.group(3)]
        except ValueError:
            continue
        if 100_000 <= v <= 20_000_000_000:
            budget = int(v)
            break
    # 期限 (参加表明 / 提案書)
    def deadline(strong, weak):
        lo, hi = base - dt.timedelta(days=back), base + dt.timedelta(days=150)
        tiers = []
        for keys, gap_re in ((strong, GAP_RE), (weak, GAP_WEAK_RE)):
            cands = []
            for km in re.finditer(keys, flat):
                win = flat[km.end(): km.end() + 70]
                ds = [(p, d) for p, d in find_dates(win, base, nearest) if lo <= d <= hi]
                if not ds or ds[0][0] > 30 or gap_re.search(win[:ds[0][0]]):
                    continue
                pick = ds[0][1]
                if len(ds) > 1 and re.search(r"から|~|〜|～|-", win[ds[0][0]: ds[1][0]]) and ds[1][0] - ds[0][0] < 30:
                    pick = ds[1][1]  # 「A から B まで」は終了日を採用
                # 直前の日付: 日程表が「日付→項目」の順に並ぶ文書では、こちらが正しい期限
                pre = flat[max(0, km.start() - 48): km.start()]
                pds = [(p, d) for p, d in find_dates(pre, base, nearest) if lo <= d <= hi]
                alt = None
                if pds:
                    dm = DATE_RE.match(pre, pds[-1][0])
                    if dm and len(pre) - dm.end() <= 24 and not NOISE_RE.search(pre[dm.end():]):
                        alt = pds[-1][1]
                cands.append((km.start(), pick, alt))
            tiers.append(cands)
        every = [c for t in tiers for c in t]
        # 見出しの少し後ろに「提出期限 日付」がある書き方（裏付け専用。単独では採用しない）
        for km in re.finditer(weak + r".{0,90}?(?:提出|受領|受付)?(?:期限|期間|締切)[^0-9]{0,8}", flat):
            ds = [(p_, d) for p_, d in find_dates(flat[km.end() - 4: km.end() + 60], base, nearest) if lo <= d <= hi]
            if ds and ds[0][0] <= 8:
                pick = ds[0][1]
                if len(ds) > 1 and re.search(r"から|~|〜|～|-", flat[km.end() - 4:][ds[0][0]: ds[1][0]]) and ds[1][0] - ds[0][0] < 30:
                    pick = ds[1][1]
                every.append((km.start(), pick, None))
        # 「公告日 公告 次の日付」と並んでいれば「日付→項目」の順の日程表
        anchor = None
        for am in re.finditer(r"(公告|公示|公募開始|募集開始|手続開始)", flat):
            pre = flat[max(0, am.start() - 30): am.start()]
            pd_ = find_dates(pre, base, nearest)
            nx = find_dates(flat[am.end(): am.end() + 22], base, nearest)
            if pd_ and nx and pd_[-1][1] == base and nx[0][0] <= 2 and nx[0][1] != base:
                dm = DATE_RE.match(pre, pd_[-1][0])
                if dm and len(pre) - dm.end() <= 5:
                    anchor = am.start()
                    break
        if anchor is None:  # 表の見出しが「日程｜内容」の順で、直後が日付
            hm = re.search(r"(日程|日時|期日|年月日|月日)等?(\(予定\))?(内容|項目|事項|摘要)(?=(令和|R)?\d)", flat)
            if hm and find_dates(flat[hm.end(): hm.end() + 14], base, nearest):
                anchor = hm.start()
        for cands in tiers:
            out = []
            for pos, pick, alt in cands:
                if alt and alt != pick:
                    sup = lambda d: any(q != pos and pk == d for q, pk, _ in every)
                    if (anchor is not None and 0 < pos - anchor < 700) or (sup(alt) and not sup(pick)):
                        pick = alt
                out.append(pick)
            if out:
                return min(out)
        return None
    entry = deadline(r"参加(表明|申込|申請|意向申出|意思表明)書?(等|類)?(の)?(提出|受付)?(期限|締切|締め切り|〆切)",
                     r"参加(表明|申込|申請|意向申出|意思表明)書?(等|類)?(の)?(提出|受付)(期間|日)?")
    doc = r"(?:提案書|企画書)(等|類)?(及び見積書|・見積書)?(の)?"
    prop = deadline(doc + r"(提出|受付|受領)?(期限|締切|締め切り|〆切|終了)",
                    doc + r"(提出|受付|受領)(期間|日)?")
    if entry and prop and entry > prop:
        entry = None
    # 要件フラグ
    local = bool(re.search(r"(市内|町内|村内|区内|県内|府内|道内|都内|管内)に.{0,20}(本店|本社|支店|営業所|事業所|事務所)", flat))
    track = bool(re.search(r"実績を有|受託実績|履行実績|業務実績|契約実績|元請.{0,6}実績", flat))
    roster = bool(re.search(r"入札参加資格者名簿|有資格者名簿|競争入札参加資格.{0,24}(登録|認定|有する|有している)|参加資格者名簿", flat))
    jv = bool(re.search(r"共同企業体|共同事業体|コンソーシアム", flat))
    # カテゴリ
    cats = [slug for slug, _, rx in CATS if re.search(rx, name)]
    if not cats:
        head = flat[:400]
        cats = [slug for slug, _, rx in CATS if re.search(rx, head)][:1]
    if not cats:
        cats = ["other"]
    body = desc.replace(name, " ").strip()
    excerpt = re.sub(r"\s+", " ", body)[:260]
    key = rec.get("Key", "") or rec.get("ExternalDocumentURI", "")
    return {
        "id": hashlib.sha1(key.encode("utf-8")).hexdigest()[:12],
        "name": name[:200],
        "org": nfkc(rec.get("OrganizationName", "")).strip(),
        "pref": rec.get("PrefectureName", "") or "",
        "city": rec.get("CityName", "") or "",
        "url": rec.get("ExternalDocumentURI", ""),
        "issued": issue,
        "seen": (rec.get("Date") or "")[:10] or issue,
        "kind": kind,
        "cats": cats,
        "budget": budget,
        "entry": entry.isoformat() if entry else None,
        "due": prop.isoformat() if prop else None,
        "local": local, "track": track, "roster": roster, "jv": jv,
        "excerpt": excerpt,
    }


def load():
    if os.path.exists(DATA):
        return json.load(open(DATA, encoding="utf-8"))
    return {}


def cmd_fetch(a):
    db = load()
    today = dt.datetime.now(JST).date()
    new = 0
    for i in range(a.days):
        day = today - dt.timedelta(days=i)
        rng = f"{day.isoformat()}/{day.isoformat()}"
        cache = os.path.join(ROOT, "data", "raw", f"{day.isoformat()}.json")
        try:
            if os.path.exists(cache) and day != today and not a.refresh:
                hits, recs = json.load(open(cache, encoding="utf-8"))
            else:
                hits, recs = api_get({"Query": QUERY, "CFT_Issue_Date": rng, "Count": 300})
                os.makedirs(os.path.dirname(cache), exist_ok=True)
                json.dump([hits, recs], open(cache, "w", encoding="utf-8"), ensure_ascii=False)
                time.sleep(a.sleep)
        except Exception as e:  # ネットワーク障害は次回実行で再取得
            print(f"{day} ERROR {e}", file=sys.stderr)
            continue
        for r in recs:
            n = extract(r)
            head = nfkc(r.get("ProjectName", "") + r.get("ProjectDescription", "")[:800])
            if not n["name"] or not n["url"] or not re.search(r"プロポーザル|企画提案|企画競争|提案募集|提案公募|公募型", head):
                continue
            if n["id"] not in db:
                new += 1
                n["first"] = today.isoformat()
            else:
                n["first"] = db[n["id"]].get("first", today.isoformat())
            db[n["id"]] = n
        print(f"{day} hits={hits} got={len(recs)}")
    cutoff = (today - dt.timedelta(days=KEEP_DAYS)).isoformat()
    db = {k: v for k, v in db.items() if v["issued"] >= cutoff}
    os.makedirs(os.path.dirname(DATA), exist_ok=True)
    json.dump(db, open(DATA, "w", encoding="utf-8"), ensure_ascii=False, indent=0, sort_keys=True)
    print(f"total={len(db)} new={new}")


# ---------- サイト生成 ----------
def e(s):
    return html.escape(str(s or ""), quote=True)


def yen(v):
    if not v:
        return "—"
    if v >= 100_000_000:
        return f"{v/100_000_000:.2f}".rstrip("0").rstrip(".") + "億円"
    if v >= 10_000:
        return f"{v/10_000:,.0f}万円"
    return f"{v:,}円"


def is_open(n, today):
    if n["kind"] != "open":
        return False
    last = n["due"] or n["entry"]
    if last:
        return last >= today.isoformat()
    if n.get("src") == "crawl" and not n.get("dated"):
        # 掲載日も期限も読めなかった巡回分は、取り込みから14日だけ表示する
        return n.get("first", n["issued"]) >= (today - dt.timedelta(days=14)).isoformat()
    return n["issued"] >= (today - dt.timedelta(days=30)).isoformat()


CSS = """
:root{--bg:#f7f6f2;--card:#fff;--ink:#1c2321;--sub:#5d6965;--line:#e3e0d8;--acc:#0b6e4f;--acc2:#e8f3ee;--warn:#9a5b00;--warnbg:#fdf3df}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.7 -apple-system,BlinkMacSystemFont,"Hiragino Sans","Noto Sans JP","Yu Gothic",sans-serif}
a{color:var(--acc)}header.top{background:#fff;border-bottom:1px solid var(--line)}
.wrap{max-width:1040px;margin:0 auto;padding:0 20px}
.top .wrap{display:flex;align-items:center;gap:20px;min-height:60px;flex-wrap:wrap}
.logo{font-weight:800;font-size:20px;color:var(--ink);text-decoration:none;letter-spacing:.02em}.logo span{color:var(--acc)}
nav{display:flex;gap:16px;font-size:14px;margin-left:auto;flex-wrap:wrap}nav a{color:var(--sub);text-decoration:none}nav a:hover{color:var(--acc)}
.hero{padding:44px 0 28px}.hero h1{font-size:clamp(26px,4.4vw,38px);line-height:1.35;margin:0 0 14px;text-wrap:balance}
.hero p{color:var(--sub);max-width:46em;margin:0 0 20px}
.btn{display:inline-block;background:var(--acc);color:#fff;text-decoration:none;padding:12px 22px;border-radius:8px;font-weight:700}
.btn.ghost{background:#fff;color:var(--acc);border:1px solid var(--acc)}
.stats{display:flex;gap:28px;flex-wrap:wrap;margin:22px 0 0;font-size:14px;color:var(--sub)}.stats b{display:block;font-size:24px;color:var(--ink);font-variant-numeric:tabular-nums}
h2{font-size:21px;margin:36px 0 14px}
.chips{display:flex;flex-wrap:wrap;gap:8px}.chip{background:#fff;border:1px solid var(--line);border-radius:999px;padding:5px 13px;font-size:14px;text-decoration:none;color:var(--ink)}
.chip:hover{border-color:var(--acc);color:var(--acc)}.chip small{color:var(--sub)}
.filters{display:flex;gap:10px;flex-wrap:wrap;margin:0 0 14px}.filters select,.filters input{font:inherit;font-size:14px;padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:#fff;min-width:0}
.list{display:grid;gap:10px}.item{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.item h3{font-size:16px;margin:0 0 6px;line-height:1.5}.item h3 a{text-decoration:none;color:var(--ink)}.item h3 a:hover{color:var(--acc)}
.meta{display:flex;gap:6px 14px;flex-wrap:wrap;font-size:13px;color:var(--sub)}
.tag{display:inline-block;font-size:12px;padding:1px 8px;border-radius:4px;background:var(--acc2);color:var(--acc);font-weight:600}
.tag.w{background:var(--warnbg);color:var(--warn)}.tag.g{background:#eee;color:#555}
.num{font-variant-numeric:tabular-nums;font-weight:700;color:var(--ink)}
table.kv{width:100%;border-collapse:collapse;background:#fff;border:1px solid var(--line);border-radius:10px;overflow:hidden}
.kv th,.kv td{text-align:left;padding:11px 14px;border-bottom:1px solid var(--line);vertical-align:top;font-size:15px}.kv th{width:11em;color:var(--sub);font-weight:600;background:#fbfaf7}
.note{font-size:13px;color:var(--sub)}.box{background:#fff;border:1px solid var(--line);border-radius:10px;padding:18px 20px;margin:18px 0}
.plans{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:14px}.plan{background:#fff;border:1px solid var(--line);border-radius:12px;padding:20px}
.plan.hl{border:2px solid var(--acc)}.plan h3{margin:0 0 4px}.price{font-size:28px;font-weight:800}.price small{font-size:14px;font-weight:400;color:var(--sub)}.plan ul{padding-left:1.2em;margin:12px 0;font-size:14px}
footer{margin-top:56px;border-top:1px solid var(--line);background:#fff;padding:24px 0;font-size:13px;color:var(--sub)}footer a{color:var(--sub)}
.crumb{font-size:13px;color:var(--sub);margin:20px 0 0}.crumb a{color:var(--sub)}
@media(max-width:600px){.kv th{width:7.5em}.hero{padding:28px 0 18px}}
"""


def page(title, body, path, desc=""):
    base = CONF["base_url"].rstrip("/")
    depth = path.count("/")
    rel = "../" * depth
    canon = f"{base}/{path}".replace("index.html", "")
    doc = f"""<!doctype html><html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(title)}</title><meta name="description" content="{e(desc)[:150]}"><link rel="canonical" href="{e(canon)}">
<meta property="og:title" content="{e(title)}"><meta property="og:description" content="{e(desc)[:150]}"><meta property="og:type" content="website">
<style>{CSS}</style></head><body>
<header class="top"><div class="wrap"><a class="logo" href="{rel}index.html">プロポ<span>レーダー</span></a>
<nav><a href="{rel}index.html#list">新着案件</a><a href="{rel}c/index.html">分野別</a><a href="{rel}p/index.html">都道府県別</a><a href="{rel}pricing.html">料金</a><a href="{rel}about.html">運営・出典</a></nav></div></header>
<main class="wrap">{body}</main>
<footer><div class="wrap">出典：<a href="https://www.kkj.go.jp/s/">官公需情報ポータルサイト</a>（中小企業庁）の検索API、および各自治体の公式サイトの募集ページ。掲載内容は自動抽出のため誤りを含む場合があります。応募の際は必ず発注機関の原文をご確認ください。<br>
<a href="{rel}about.html">運営・出典・免責</a> ｜ <a href="{rel}pricing.html">料金</a> ｜ <a href="{rel}legal.html">特定商取引法に基づく表記</a> ｜ © {dt.date.today().year} {e(CONF['brand'])}</div></footer>
</body></html>"""
    full = os.path.join(SITE, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    open(full, "w", encoding="utf-8").write(doc)


def tags(n):
    t = []
    if n["local"]:
        t.append('<span class="tag w">地域要件あり</span>')
    if n["track"]:
        t.append('<span class="tag w">実績要件あり</span>')
    if n["roster"]:
        t.append('<span class="tag g">名簿登録の記載あり</span>')
    return "".join(t)


def item(n, rel=""):
    cat = "・".join(CAT_NAME[c] for c in n["cats"][:2])
    due = n["due"] or n["entry"]
    return f"""<div class="item" data-c="{' '.join(n['cats'])}" data-p="{e(n['pref'])}" data-b="{n['budget'] or 0}">
<h3><a href="{rel}n/{n['id']}.html">{e(n['name'])}</a></h3>
<div class="meta"><span>{e(n['org'])}</span><span>{e(cat)}</span><span>上限額 <span class="num">{yen(n['budget'])}</span></span><span>提出期限 <span class="num">{e(due or '原文確認')}</span></span><span>公告 {e(n['issued'])}</span>{tags(n)}</div></div>"""


def cta(rel=""):
    url = CONF.get("signup_url")
    if url:
        btn = f'<a class="btn" href="{e(url)}">{e(CONF.get("signup_label") or "毎朝の新着メールを無料で試す")}</a><p class="note" style="margin:10px 0 0">{e(CONF.get("signup_note") or "")}</p>'
    else:
        btn = '<span class="btn" style="opacity:.55">メール配信は準備中です</span>'
    return f"""<div class="box"><b>条件に合う案件だけ、毎朝メールで。</b><p class="note" style="margin:6px 0 14px">分野・地域・上限額・「地域要件なし」などの条件を保存すると、該当する新着プロポーザルを毎朝お届けします。<a href="{rel}pricing.html">料金を見る</a></p>{btn}</div>"""


def cmd_build(a):
    db = load()
    today = dt.datetime.now(JST).date()
    allv = sorted(db.values(), key=lambda n: (n["issued"], n["id"]), reverse=True)
    opens = [n for n in allv if is_open(n, today)]
    focus = [n for n in opens if any(c in FOCUS for c in n["cats"])]
    with_budget = [n for n in opens if n["budget"]]
    total_budget = sum(n["budget"] for n in with_budget)
    # index
    cat_counts = {s: sum(1 for n in opens if s in n["cats"]) for s in FOCUS + ["other"]}
    chips = "".join(f'<a class="chip" href="c/{s}/index.html">{e(CAT_NAME[s])} <small>{cat_counts[s]}</small></a>' for s in FOCUS)
    prefs = sorted({n["pref"] for n in opens if n["pref"]})
    opts_c = "".join(f'<option value="{s}">{e(CAT_NAME[s])}</option>' for s in FOCUS + ["other"])
    opts_p = "".join(f"<option>{e(p)}</option>" for p in prefs)
    listing = "".join(item(n) for n in opens[:400])
    js = """<script>
const q=s=>document.querySelector(s);function f(){const c=q('#fc').value,p=q('#fp').value,b=+q('#fb').value,k=q('#fk').value.trim(),nl=q('#fl').checked;let n=0;
document.querySelectorAll('#list .item').forEach(el=>{let ok=(!c||el.dataset.c.split(' ').includes(c))&&(!p||el.dataset.p===p)&&(+el.dataset.b>=b)&&(!k||el.textContent.includes(k))&&(!nl||!el.textContent.includes('地域要件あり'));el.style.display=ok?'':'none';if(ok)n++});q('#cnt').textContent=n}
['#fc','#fp','#fb','#fk','#fl'].forEach(s=>q(s).addEventListener('input',f));</script>"""
    body = f"""<section class="hero"><h1>自治体の公募型プロポーザルを、<br>上限額と参加要件つきで毎日一覧に。</h1>
<p>全国の自治体・官公庁が公告する企画提案（プロポーザル）案件を毎朝収集し、実施要領から<b>提案上限額・提出期限・地域要件・実績要件</b>を自動で抜き出します。Web制作、動画、システム、広報、調査・コンサルなど、提案で勝負する会社のための案件レーダーです。</p>
<a class="btn" href="#list">募集中の案件を見る</a> <a class="btn ghost" href="pricing.html">料金を見る</a>
<div class="stats"><div><b>{len(opens):,}</b>募集中とみられる案件</div><div><b>{len(with_budget):,}</b>うち上限額を抽出できた案件</div><div><b>{yen(total_budget)}</b>上限額の合計</div><div><b>{e(today.isoformat())}</b>最終更新</div></div></section>
<h2>分野から探す</h2><div class="chips">{chips}</div>
<h2 id="list">募集中の案件 <small class="note"><span id="cnt">{min(len(opens),400)}</span>件表示</small></h2>
<div class="filters"><select id="fc"><option value="">すべての分野</option>{opts_c}</select><select id="fp"><option value="">全国</option>{opts_p}</select>
<select id="fb"><option value="0">上限額 指定なし</option><option value="1000000">100万円以上</option><option value="5000000">500万円以上</option><option value="10000000">1,000万円以上</option><option value="30000000">3,000万円以上</option></select>
<input id="fk" placeholder="キーワード" size="14"><label class="note" style="align-self:center"><input type="checkbox" id="fl"> 地域要件なしのみ</label></div>
<div class="list">{listing}</div>{cta()}{js}"""
    page("プロポウォッチ｜自治体の公募型プロポーザル案件を上限額・参加要件つきで毎日更新", body, "index.html",
         "全国の自治体・官公庁の公募型プロポーザル（企画提案）案件を毎日収集。提案上限額・提出期限・地域要件・実績要件を自動抽出して一覧化。Web制作・動画・システム・広報・調査の案件探しに。")
    # category pages
    idx = ""
    for s in FOCUS + ["other"]:
        ns = [n for n in opens if s in n["cats"]]
        closed = [n for n in allv if s in n["cats"] and n["kind"] == "open" and not is_open(n, today)][:60]
        bs = sorted(n["budget"] for n in ns if n["budget"])
        med = yen(bs[len(bs)//2]) if bs else "—"
        idx += f'<a class="chip" href="{s}/index.html">{e(CAT_NAME[s])} <small>{len(ns)}</small></a>'
        body = f"""<p class="crumb"><a href="../../index.html">トップ</a> › <a href="../index.html">分野別</a> › {e(CAT_NAME[s])}</p>
<h1>{e(CAT_NAME[s])}の公募型プロポーザル案件</h1>
<p>募集中とみられる案件は <b>{len(ns)}件</b>、提案上限額の中央値は <b>{med}</b> です（{e(today.isoformat())} 時点・上限額を抽出できた{len(bs)}件から算出）。</p>
<div class="list">{''.join(item(n, '../../') for n in ns[:300])}</div>{cta('../../')}
<h2>最近締め切られた案件</h2><div class="list">{''.join(item(n, '../../') for n in closed)}</div>"""
        page(f"{CAT_NAME[s]}のプロポーザル案件一覧（{today.year}年{today.month}月）｜プロポウォッチ", body, f"c/{s}/index.html",
             f"{CAT_NAME[s]}分野の自治体・官公庁の公募型プロポーザル案件。募集中{len(ns)}件、上限額の中央値{med}。上限額・提出期限・参加要件つき。")
    page("分野別のプロポーザル案件｜プロポウォッチ", f'<h1>分野から探す</h1><div class="chips">{idx}</div>', "c/index.html", "分野別の公募型プロポーザル案件一覧。")
    # prefecture pages
    pidx = ""
    for i, p in enumerate(prefs):
        slug = hashlib.md5(p.encode()).hexdigest()[:6]
        ns = [n for n in opens if n["pref"] == p]
        pidx += f'<a class="chip" href="{slug}/index.html">{e(p)} <small>{len(ns)}</small></a>'
        body = f"""<p class="crumb"><a href="../../index.html">トップ</a> › <a href="../index.html">都道府県別</a> › {e(p)}</p>
<h1>{e(p)}の公募型プロポーザル案件</h1><p>{e(p)}内の自治体・機関で募集中とみられる案件は <b>{len(ns)}件</b> です（{e(today.isoformat())} 時点）。</p>
<div class="list">{''.join(item(n, '../../') for n in ns[:300])}</div>{cta('../../')}"""
        page(f"{p}のプロポーザル案件一覧（{today.year}年{today.month}月）｜プロポウォッチ", body, f"p/{slug}/index.html",
             f"{p}の自治体が公告する公募型プロポーザル案件。募集中{len(ns)}件。上限額・提出期限・参加要件つき。")
    page("都道府県別のプロポーザル案件｜プロポウォッチ", f'<h1>都道府県から探す</h1><div class="chips">{pidx}</div>', "p/index.html", "都道府県別の公募型プロポーザル案件一覧。")
    # notice pages
    kindname = {"open": "募集", "result": "結果公表", "qa": "質問回答", "cancel": "中止"}
    urls = ["index.html", "pricing.html", "about.html", "c/index.html", "p/index.html"] + [f"c/{s}/index.html" for s in FOCUS + ["other"]]
    for n in allv:
        if n["kind"] != "open":
            continue
        cat = n["cats"][0]
        flags = []
        flags.append("あり（所在地に関する記載を検出）" if n["local"] else "記載を検出せず")
        body = f"""<p class="crumb"><a href="../index.html">トップ</a> › <a href="../c/{cat}/index.html">{e(CAT_NAME[cat])}</a></p>
<h1 style="font-size:24px;line-height:1.5">{e(n['name'])}</h1>
<table class="kv">
<tr><th>発注機関</th><td>{e(n['org'])}（{e(n['pref'])}{e(n['city'])}）</td></tr>
<tr><th>分野</th><td>{e('・'.join(CAT_NAME[c] for c in n['cats']))}</td></tr>
<tr><th>提案上限額</th><td class="num">{yen(n['budget'])}{' <span class="note">（' + format(n['budget'], ',') + '円）</span>' if n['budget'] else ' <span class="note">自動抽出できませんでした。原文をご確認ください</span>'}</td></tr>
<tr><th>参加表明の期限</th><td class="num">{e(n['entry'] or '—')}</td></tr>
<tr><th>提案書の提出期限</th><td class="num">{e(n['due'] or '—')}</td></tr>
<tr><th>地域要件</th><td>{'あり（所在地に関する記載を検出）' if n['local'] else '記載を検出せず'}</td></tr>
<tr><th>実績要件</th><td>{'あり（同種業務の実績に関する記載を検出）' if n['track'] else '記載を検出せず'}</td></tr>
<tr><th>名簿登録</th><td>{'入札参加資格者名簿への登録に関する記載あり' if n['roster'] else '記載を検出せず'}</td></tr>
<tr><th>共同企業体</th><td>{'共同企業体・コンソーシアムに関する記載あり' if n['jv'] else '記載を検出せず'}</td></tr>
<tr><th>公告日</th><td>{e(n['issued'])}</td></tr>
<tr><th>原文</th><td><a href="{e(n['url'])}" rel="nofollow noopener">発注機関の公告・実施要領を開く</a></td></tr>
</table>
<p class="note">上限額・期限・要件は実施要領の本文から自動抽出した参考情報です。誤りや抽出漏れがあり得るため、応募判断の前に必ず原文をご確認ください。</p>
<div class="box"><b>公告の冒頭</b><p style="margin:8px 0 0;font-size:14px">{e(n['excerpt'])}…</p></div>{cta('../')}"""
        page(f"{n['name'][:60]}｜{n['org']}のプロポーザル｜プロポウォッチ", body, f"n/{n['id']}.html",
             f"{n['org']}の公募型プロポーザル「{n['name'][:50]}」。上限額{yen(n['budget'])}、提出期限{n['due'] or '原文確認'}。")
        urls.append(f"n/{n['id']}.html")
    # static pages
    stripe = CONF.get("checkout_url")
    paybtn = f'<a class="btn" href="{e(stripe)}">14日間無料で試す</a>' if stripe else '<span class="btn" style="opacity:.55">申込受付は準備中です</span>'
    body = f"""<h1>料金</h1><p>サイトでの案件閲覧は無料です。有料プランでは、保存した条件に合う新着案件が毎朝メールで届きます。</p>
<div class="plans">
<div class="plan"><h3>無料</h3><div class="price">0円</div><ul><li>募集中の全案件を閲覧</li><li>分野・地域・上限額で絞り込み</li><li>上限額・期限・要件の抽出結果</li></ul></div>
<div class="plan hl"><h3>アラート</h3><div class="price">{CONF['price_alert']:,}円<small> / 月（税込）</small></div><ul><li>毎朝の新着メール（条件3件まで保存）</li><li>「地域要件なし」「上限額◯円以上」で通知</li><li>締切7日前・3日前のリマインド</li><li>月次のCSVダウンロード</li></ul>{paybtn}</div>
<div class="plan"><h3>チーム</h3><div class="price">{CONF['price_team']:,}円<small> / 月（税込）</small></div><ul><li>アラートの全機能（条件無制限・5アドレス）</li><li>選定結果（受託者）の通知</li><li>発注機関別の過去案件・上限額の傾向</li></ul><span class="note">提供準備中</span></div>
</div><p class="note">いつでも解約できます。日割り返金はありませんが、解約後も当月末まで利用できます。</p>"""
    page("料金｜プロポウォッチ", body, "pricing.html", "プロポウォッチの料金。閲覧は無料、毎朝の新着メールは月額制。")
    body = f"""<h1>運営・出典・免責</h1>
<h2>このサイトについて</h2><p>プロポウォッチは、全国の自治体・官公庁が公告する公募型プロポーザル（企画提案・企画競争）の情報を毎日収集し、応募検討に必要な項目を自動抽出して一覧にするサービスです。収集・抽出・サイト更新はプログラムとAIによって自動で行われています。</p>
<h2>出典</h2><p>掲載情報は、中小企業庁が運営する<a href="https://www.kkj.go.jp/s/">官公需情報ポータルサイト</a>の検索APIと、政令指定都市・中核市・東京23区を中心とする自治体公式サイトの募集一覧ページ（robots.txtを守り、低頻度で巡回）から取得しています。各案件の原文は発注機関のWebサイトに掲載されたもので、当サイトは原文へのリンクと、応募検討のための要点のみを掲載しています。</p>
<h2>免責</h2><p>上限額・期限・参加要件は機械的に抽出した参考情報であり、正確性・完全性・最新性を保証しません。官公需情報ポータルサイトへの登録は発注機関の公開からおおむね1日後であり、すべての案件が収録されるわけでもありません。応募にあたっては必ず発注機関の原文を確認してください。本サイトの利用により生じた損害について、運営者は責任を負いません。</p>
<h2>掲載内容の訂正・削除</h2><p>掲載内容に誤りがある場合や削除を希望される発注機関の方は、{e(CONF.get('contact') or '（連絡先は公開準備中）')} までご連絡ください。</p>"""
    page("運営・出典・免責｜プロポウォッチ", body, "about.html", "プロポウォッチの運営方針、データの出典、免責事項。")
    page("特定商取引法に基づく表記｜プロポウォッチ", "<h1>特定商取引法に基づく表記</h1>" + (CONF.get("legal_html") or '<p class="note">有料プランの申込受付開始までに掲載します。</p>'), "legal.html", "特定商取引法に基づく表記。")
    base = CONF["base_url"].rstrip("/")
    sm = "".join(f"<url><loc>{e(base + '/' + u.replace('index.html',''))}</loc></url>" for u in urls)
    open(os.path.join(SITE, "sitemap.xml"), "w", encoding="utf-8").write(f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{sm}</urlset>')
    open(os.path.join(SITE, "robots.txt"), "w").write(f"User-agent: *\nAllow: /\nSitemap: {base}/sitemap.xml\n")
    json.dump([{k: n[k] for k in ("id", "name", "org", "pref", "cats", "budget", "entry", "due", "issued", "local", "track", "url")} for n in opens],
              open(os.path.join(SITE, "open.json"), "w", encoding="utf-8"), ensure_ascii=False)
    print(f"built: open={len(opens)} focus={len(focus)} with_budget={len(with_budget)} pages={len(urls)}")


def cmd_digest(a):
    db = load()
    today = dt.datetime.now(JST).date()
    new = [n for n in db.values() if n.get("first") == today.isoformat() and n["kind"] == "open"]
    new.sort(key=lambda n: -(n["budget"] or 0))
    base = CONF["base_url"].rstrip("/")
    print(f"【プロポウォッチ】{today} の新着 {len(new)}件\n")
    for n in new[: a.limit]:
        print(f"■ {n['name']}\n  {n['org']}｜上限 {yen(n['budget'])}｜提出期限 {n['due'] or '原文確認'}{'｜地域要件あり' if n['local'] else ''}\n  {base}/n/{n['id']}.html\n")


def match(n, sub):
    """購読条件: cats(分野), prefs(都道府県), min_budget(円), no_local(地域要件なしのみ), keywords"""
    if sub.get("cats") and not set(sub["cats"]) & set(n["cats"]):
        return False
    if sub.get("prefs") and n["pref"] not in sub["prefs"]:
        return False
    if sub.get("min_budget") and (n["budget"] or 0) < sub["min_budget"]:
        return False
    if sub.get("no_local") and n["local"]:
        return False
    if sub.get("keywords") and not any(k in n["name"] for k in sub["keywords"]):
        return False
    return True


def digest_text(items, sub):
    base = CONF["base_url"].rstrip("/")
    today = dt.datetime.now(JST).date()
    lines = [f"{sub.get('name', '')} 様" if sub.get("name") else "", f"本日（{today}）の新着プロポーザルのうち、ご登録の条件に合う案件は {len(items)}件 です。", ""]
    for n in items[:25]:
        req = "／".join(x for x in ["地域要件あり" if n["local"] else "", "実績要件あり" if n["track"] else ""] if x)
        lines += [f"■ {n['name']}", f"  {n['org']}｜上限額 {yen(n['budget'])}｜提案書の期限 {n['due'] or '原文をご確認ください'}" + (f"｜{req}" if req else ""), f"  {base}/n/{n['id']}.html", ""]
    lines += ["※上限額・期限・要件は自動抽出した参考情報です。応募の前に必ず発注機関の原文をご確認ください。",
              "出典：官公需情報ポータルサイト https://www.kkj.go.jp/s/", "",
              "―――", CONF.get("sender_block") or "", f"配信停止：このメールに「配信停止」とご返信ください。" ]
    return "\n".join(l for l in lines if l is not None)


def cmd_send(a):
    """購読者ごとに当日初出の該当案件をメール送信。SUBSCRIBERS_JSON と RESEND_API_KEY は環境変数 (GitHub Secrets)。"""
    subs = json.loads(os.environ.get("SUBSCRIBERS_JSON") or "[]")
    key = os.environ.get("RESEND_API_KEY")
    sender = CONF.get("mail_from")
    db = load()
    today = dt.datetime.now(JST).date().isoformat()
    new = sorted((n for n in db.values() if n.get("first") == today and n["kind"] == "open"), key=lambda n: -(n["budget"] or 0))
    sent = 0
    for sub in subs:
        items = [n for n in new if match(n, sub)]
        if not items:
            continue
        body = digest_text(items, sub)
        if a.dry or not key or not sender:
            print(f"--- (dry) to={sub['email'][:3]}*** items={len(items)}\n{body}\n")
            continue
        req = urllib.request.Request("https://api.resend.com/emails", method="POST",
            data=json.dumps({"from": sender, "to": [sub["email"]], "subject": f"【プロポウォッチ】新着 {len(items)}件（{today}）", "text": body}).encode(),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "propowatch/0.1"})
        try:
            urllib.request.urlopen(req, timeout=30).read(); sent += 1
        except Exception as ex:
            print(f"send failed: {type(ex).__name__}", file=sys.stderr)
        time.sleep(1)
    print(f"subscribers={len(subs)} new={len(new)} sent={sent}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    f = sp.add_parser("fetch"); f.add_argument("--days", type=int, default=3); f.add_argument("--sleep", type=float, default=3.0); f.add_argument("--refresh", action="store_true")
    sp.add_parser("build")
    d = sp.add_parser("digest"); d.add_argument("--limit", type=int, default=30)
    sd = sp.add_parser("send"); sd.add_argument("--dry", action="store_true")
    a = ap.parse_args()
    {"fetch": cmd_fetch, "build": cmd_build, "digest": cmd_digest, "send": cmd_send}[a.cmd](a)
