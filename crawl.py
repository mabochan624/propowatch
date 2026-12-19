#!/usr/bin/env python3
"""自治体サイトの募集一覧ページを巡回し、公募型プロポーザルの個別ページを取り込む。

  python3 crawl.py            # seeds.json の全ページを巡回し data/notices.json に追記
  python3 crawl.py --dry      # 取り込まず、見つけたリンクだけ表示

方針: robots.txt を守る / 1ホストあたり2秒以上あける / 1シードあたり新規取得は最大 MAX_NEW 件 /
      既知のURLは再取得しない / 本文は保存せず抽出結果と冒頭の抜粋のみ保持する。
"""
import argparse, datetime as dt, hashlib, io, json, os, re, sys, time
import urllib.parse, urllib.request, urllib.robotparser
from html.parser import HTMLParser
import propo

UA = "propowatch-bot/0.1 (+https://github.com/mabochan624/propowatch)"
SEEDS = os.path.join(propo.ROOT, "seeds.json")
SEEN = os.path.join(propo.ROOT, "data", "crawl_seen.json")
MAX_NEW = 12
LINK_RE = re.compile(r"プロポーザル|企画提案|企画競争|提案募集|提案公募")
SKIP_RE = re.compile(r"結果|契約を締結|審査講評|指名競争|一般競争|決定|選定しました|特定しました|終了|締め切りました|締切りました|受付は終了|中止|取消|質問.{0,6}回答|一覧|について知りたい|とは|ガイドライン|要綱|制度")
DOC_RE = re.compile(r"実施要領|募集要項|募集要領|実施要項|公募要領|要領|要項|説明書|公告|公示|仕様書")


class Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links, self._href, self._buf, self.text, self._skip, self.h1, self._h1 = [], None, [], [], 0, "", False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self._skip += 1
        if tag == "a":
            self._href, self._buf = dict(attrs).get("href"), []
        if tag == "h1":
            self._h1 = True

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self._skip:
            self._skip -= 1
        if tag == "a" and self._href:
            self.links.append((self._href, re.sub(r"\s+", " ", "".join(self._buf)).strip()))
            self._href = None
        if tag == "h1":
            self._h1 = False

    def handle_data(self, data):
        if self._skip:
            return
        if self._href is not None:
            self._buf.append(data)
        if self._h1:
            self.h1 += data
        self.text.append(data)


_robots, _last = {}, {}


def allowed(url):
    p = urllib.parse.urlsplit(url)
    host = f"{p.scheme}://{p.netloc}"
    if host not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            req = urllib.request.Request(host + "/robots.txt", headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as r:
                rp.parse(r.read().decode("utf-8", "replace").splitlines())
        except Exception:
            rp.parse([])  # robots.txt が無い/取得不可のときは制限なしとして扱う
        _robots[host] = rp
    return _robots[host].can_fetch(UA, url)


def get(url, limit=6_000_000):
    host = urllib.parse.urlsplit(url).netloc
    wait = 2.5 - (time.time() - _last.get(host, 0))
    if wait > 0:
        time.sleep(wait)
    _last[host] = time.time()
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ja"})
    with urllib.request.urlopen(req, timeout=40) as r:
        ctype = r.headers.get("Content-Type", "")
        raw = r.read(limit)
    return ctype, raw


def decode(raw, ctype):
    m = re.search(r"charset=([\w-]+)", ctype) or re.search(rb"charset=[\"']?([\w-]+)", raw[:2000])
    enc = (m.group(1).decode() if m and isinstance(m.group(1), bytes) else m.group(1)) if m else "utf-8"
    try:
        return raw.decode(enc, "replace")
    except LookupError:
        return raw.decode("utf-8", "replace")


def pdf_text(raw):
    try:
        import pypdf
    except ImportError:
        return ""
    try:
        r = pypdf.PdfReader(io.BytesIO(raw))
        return "\n".join((p.extract_text() or "") for p in r.pages[:20])
    except Exception:
        return ""


JUNK_RE = re.compile(r"案件$|案件情報$|プロポーザル情報$|発注情報$|等情報$|^契約・入札|公募関係|事業者向け情報|募集中のプロポーザル|に募集したプロポーザル|実施案件$|実施しました|審査委員会$|^様式|\((ワード|エクセル|PDF|Word|Excel)|^入札・契約|契約の締結|課の企画提案$|募集終了|平成\d+年度|令和元年度")
GEN_RE = re.compile(r"提出期限|提出締切|提出期間|受付期間|受付期限|募集期間|応募期間|申込期限|申込期間|申込締切|応募締切|締切日")


def fetch_detail(url, text, host, today):
    """個別ページ(と実施要領PDF最大2本)を読み、(件名, 本文, 掲載日) を返す。"""
    ctype, raw = get(url)
    body, title, issued = "", text, None
    if "pdf" in ctype or url.lower().endswith(".pdf"):
        return title, pdf_text(raw), None
    dp = Links(); dp.feed(decode(raw, ctype))
    body = " ".join(dp.text)
    if dp.h1.strip() and LINK_RE.search(dp.h1):
        title = re.sub(r"\s+", " ", dp.h1).strip()
    m = re.search(r"(更新日|掲載日|公開日|登録日|公告日|公示日|ページ更新|最終更新|ページID)[^0-9令R]{0,12}((?:令和|R)?\s*\d{1,4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日)", propo.nfkc(body))
    if m:
        ds = propo.find_dates(m.group(2), today)
        issued = ds[0][1] if ds else None
    npdf = 0  # 上限額・期限はPDF側にあることが多い
    for href, t in dp.links:
        if npdf >= 2:
            break
        if href and href.lower().split("?")[0].endswith(".pdf") and DOC_RE.search(t):
            purl = urllib.parse.urljoin(url, href)
            if urllib.parse.urlsplit(purl).netloc == host and allowed(purl):
                npdf += 1
                try:
                    _, praw = get(purl)
                    body += "\n" + pdf_text(praw)
                except Exception:
                    pass
    return title, body, issued


def build(url, text, host, sd, today, strict=False):
    """1件を取得して抽出する。募集中と判断できないもの（一覧ページ・結果・締切済み）は None。"""
    try:
        if not allowed(url):
            return None
        title, body, issued = fetch_detail(url, text, host, today)
    except Exception:
        if strict:
            raise  # 再点検では、取得失敗を「募集終了」と取り違えない
        return None
    if issued and issued < today - dt.timedelta(days=120):
        return None
    if JUNK_RE.search(propo.nfkc(title)) or SKIP_RE.search(title):
        return None
    rec = {"Key": url, "ExternalDocumentURI": url, "ProjectName": title, "ProjectDescription": body[:60000],
           "OrganizationName": sd["pref"] + sd["city"], "PrefectureName": sd["pref"], "CityName": sd["city"],
           "CftIssueDate": (issued or today).isoformat(), "Date": today.isoformat()}
    # 過去の募集を見分けるため、期限は約2年前まで遡って拾う
    n = propo.extract(rec, back=800, nearest=not issued)
    if n["kind"] != "open":
        return None
    last = n["due"] or n["entry"]
    if last and last < today.isoformat():
        return None  # すでに締切済み
    if not last:
        # 提案書の期限が読めないとき: 何らかの期限・期間の日付がすべて過去なら締切済みとみなす
        flat = re.sub(r"\s+", "", propo.nfkc(body[:60000]))
        gen = []
        for km in GEN_RE.finditer(flat):
            gen += [d for p, d in propo.find_dates(flat[km.end(): km.end() + 70], today, True) if p <= 30]
        if gen and max(gen) < today:
            return None
    n["src"], n["dated"] = "crawl", bool(issued)
    return n


def norm_key(org, name):
    s = propo.nfkc(name)
    s = re.sub(r"[\s【】「」『』()（）\[\]・,、。:：|｜\-]|令和\d+年度?|について|の実施|に係る|公募型|プロポーザル|募集|します|のお知らせ", "", s)
    return propo.nfkc(org)[-6:] + "|" + s[:18]


def process(sd, a, db, seen, known, today, lock):
    stats = []
    for _ in (0,):
        if a.only and a.only not in sd["city"]:
            continue
        found = new = added = 0
        try:
            if not allowed(sd["url"]):
                stats.append((sd["city"], "robots.txtで不可", 0, 0)); continue
            ctype, raw = get(sd["url"])
            lp = Links(); lp.feed(decode(raw, ctype))
        except Exception as ex:
            stats.append((sd["city"], f"取得失敗 {type(ex).__name__}", 0, 0)); continue
        host = urllib.parse.urlsplit(sd["url"]).netloc
        cands, dup = [], set()
        for href, text in lp.links:
            rx = re.compile(sd["any_re"]) if sd.get("any_re") else LINK_RE
            if not href or not text or not rx.search(text) or SKIP_RE.search(text) or len(text) < 12:
                continue
            url = urllib.parse.urldefrag(urllib.parse.urljoin(sd["url"], href))[0]
            if urllib.parse.urlsplit(url).netloc != host or url in dup or url == sd["url"]:
                continue
            dup.add(url); cands.append((url, text))
        found = len(cands)
        for url, text in cands:
            if url in seen:
                continue
            if a.dry:
                print(f"  {sd['city']} | {text[:60]} | {url}"); new += 1; continue
            if new >= a.max:
                break
            new += 1
            seen[url] = today.isoformat()
            n = build(url, text, host, sd, today)
            if not n:
                continue
            k = norm_key(n["org"], n["name"])
            with lock:
                if k in known:
                    continue
                known.add(k)
            n["first"] = today.isoformat()
            db[n["id"]] = n
            added += 1
        stats.append((sd["city"], "ok", found, added if not a.dry else new))
    return stats

def recheck(db, today):
    """収録済みの巡回分を取り直して再判定する。募集中と判断できなくなったものは削除。"""
    from concurrent.futures import ThreadPoolExecutor
    groups = {}
    for n in db.values():
        if n.get("src") == "crawl":
            groups.setdefault(urllib.parse.urlsplit(n["url"]).netloc, []).append(n)
    def run(items):
        out = []
        for old in items:
            sd = {"pref": old["pref"], "city": old["city"]}
            try:
                n = build(old["url"], old["name"], urllib.parse.urlsplit(old["url"]).netloc, sd, today, strict=True)
            except Exception:
                n = old  # 取得できなかったものは現状維持
            out.append((old, n))
        return out
    kept = dropped = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        for out in ex.map(run, groups.values()):
            for old, n in out:
                if n is None:
                    del db[old["id"]]; dropped += 1
                else:
                    n["first"] = old.get("first", old["issued"])
                    if not n["dated"]:
                        n["issued"], n["seen"] = old["issued"], old["seen"]
                    db[old["id"]] = n; kept += 1
    json.dump(db, open(propo.DATA, "w", encoding="utf-8"), ensure_ascii=False, indent=0, sort_keys=True)
    print(f"recheck kept={kept} dropped={dropped} total={len(db)}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--only", default="")
    ap.add_argument("--max", type=int, default=MAX_NEW)
    ap.add_argument("--recheck", action="store_true", help="収録済みの巡回分を取り直し、締切済み・一覧ページを取り除く")
    a = ap.parse_args()
    seeds = json.load(open(SEEDS, encoding="utf-8"))
    db = propo.load()
    seen = json.load(open(SEEN, encoding="utf-8")) if os.path.exists(SEEN) else {}
    known = {norm_key(n["org"], n["name"]) for n in db.values()}
    today = dt.datetime.now(propo.JST).date()
    stats = []
    if a.recheck:
        return recheck(db, today)
    import threading
    from concurrent.futures import ThreadPoolExecutor
    lock = threading.Lock()
    groups = {}
    for sd in seeds:
        groups.setdefault(urllib.parse.urlsplit(sd["url"]).netloc, []).append(sd)
    def run(group):
        out = []
        for sd in group:
            try:
                out += process(sd, a, db, seen, known, today, lock)
            except Exception as ex:
                out.append((sd["city"], f"失敗 {type(ex).__name__}", 0, 0))
        return out
    with ThreadPoolExecutor(max_workers=8) as ex:
        for out in ex.map(run, groups.values()):
            stats += out
    for s in stats:
        print("{:<8} {:<14} links={:<3} added={}".format(*s))
    if not a.dry:
        json.dump(db, open(propo.DATA, "w", encoding="utf-8"), ensure_ascii=False, indent=0, sort_keys=True)
        json.dump(seen, open(SEEN, "w", encoding="utf-8"), ensure_ascii=False, indent=0, sort_keys=True)
        print(f"total={len(db)} crawl_added={sum(s[3] for s in stats)}")


if __name__ == "__main__":
    main()
