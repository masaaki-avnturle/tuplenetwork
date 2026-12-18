#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""BadaSearch — リポジトリ全文検索エンジン (標準ライブラリのみ)

    python3 badasearch/badasearch.py build            # インデックスを作る
    python3 badasearch/badasearch.py search "Jones 多項式"
    python3 badasearch/badasearch.py serve            # ブラウザで検索ページを開く
    python3 badasearch/badasearch.py package          # 配布用の zip を作る

インデックスは badasearch/index/ に静的 JSON として書き出され、
同じファイルを index.html (ブラウザ) とこの CLI の両方が読む。

    index/meta.json      文書表 (パス・題名・長さ) と BM25 の統計
    index/p/XX.json      転置インデックス。語のハッシュで 256 分割
    index/d/NNN.json     文書の冒頭テキスト (スニペット用)。256 文書ごと

字句解析は index.html の tokenize() と完全に同じ規則でなければならない。
"""
import argparse
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import zipfile
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
FORMAT = 1
SHARDS = 256          # 転置インデックスの分割数
DOC_CHUNK = 256       # スニペット 1 ファイルあたりの文書数
HEAD_CHARS = 600      # スニペット用に保存する冒頭の文字数
MAX_CHARS = 300_000   # 1 文書から索引する最大文字数
MAX_BYTES = 8_000_000  # これより大きいテキストは先頭だけ読む
PDF_PAGES = 80        # PDF は先頭 N ページまで
TITLE_BOOST = 4       # パス・題名に現れる語の tf 加算
K1, B = 1.2, 0.75     # BM25

# 中身は意味が薄いので冒頭だけ索引する拡張子
SHALLOW_EXT = {"json": 20_000, "jsonl": 20_000, "csv": 2_000, "tsv": 2_000,
               "svg": 5_000, "xml": 20_000}
# 索引に載せない拡張子 (ビルド生成物)
SKIP_EXT = {"o", "a", "so", "pyc", "pyo", "class", "aux", "log", "dvi", "bb", "toc",
            "out", "synctex", "lock", "map", "bin", "exe", "dll", "dylib", "obj",
            "idx", "pack", "ds_store"}
DEFAULT_EXCLUDE = [".git/", ".venv/", "venv/", "site-packages/", "node_modules/",
                   "__pycache__/", "badasearch/index/"]


# ───────────────────────── 字句解析 ─────────────────────────
def _is_cjk(o):
    return (0x3040 <= o <= 0x30FF or 0x3400 <= o <= 0x4DBF or 0x4E00 <= o <= 0x9FFF
            or o == 0x3005 or 0xF900 <= o <= 0xFAFF)


def _is_ascii_word(o):
    return 0x30 <= o <= 0x39 or 0x61 <= o <= 0x7A


def normalize(text):
    return unicodedata.normalize("NFKC", text).lower()


def tokenize(text, normalized=False):
    """英数字は単語、かな漢字は 2-gram。index.html の tokenize() と同じ規則。"""
    s = text if normalized else normalize(text)
    out = []
    n = len(s)
    i = 0
    while i < n:
        o = ord(s[i])
        if _is_ascii_word(o):
            j = i + 1
            while j < n and _is_ascii_word(ord(s[j])):
                j += 1
            if 2 <= j - i <= 32:
                w = s[i:j]
                if not (w.isdigit() and len(w) > 8):
                    out.append(w)
            i = j
        elif _is_cjk(o):
            j = i + 1
            while j < n and _is_cjk(ord(s[j])):
                j += 1
            if j - i == 1:
                out.append(s[i])
            else:
                for k in range(i, j - 1):
                    out.append(s[k:k + 2])
            i = j
        elif o >= 0xC0 and s[i].isalpha():
            # ギリシャ文字・キリル文字など。ξ や ζ は 1 文字でも語とする
            j = i + 1
            while j < n and ord(s[j]) >= 0xC0 and s[j].isalpha() and not _is_cjk(ord(s[j])):
                j += 1
            if j - i <= 32:
                out.append(s[i:j])
            i = j
        else:
            i += 1
    return out


def shard_of(term):
    """FNV-1a 32bit (UTF-8) の下位 8 ビット。index.html の shardOf() と同じ。"""
    h = 0x811C9DC5
    for b in term.encode("utf-8"):
        h ^= b
        h = (h * 0x01000193) & 0xFFFFFFFF
    return h % SHARDS


# ───────────────────────── テキスト抽出 ─────────────────────────
def ext_of(path):
    name = os.path.basename(path)
    if "." not in name.strip("."):
        return ""
    return name.rsplit(".", 1)[1].lower().rstrip("~")


def decode(data):
    for enc in ("utf-8", "cp932", "euc_jp"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def looks_binary(data):
    head = data[:4096]
    if b"\0" in head:
        return True
    ctrl = sum(1 for b in head if b < 9 or 13 < b < 32)
    return len(head) > 0 and ctrl / len(head) > 0.1


_TAG = re.compile(r"(?is)<(script|style)\b.*?</\1>|<[^>]+>")
_WS = re.compile(r"\s+")


def strip_html(text):
    return html.unescape(_TAG.sub(" ", text))


def html_title(text):
    m = re.search(r"(?is)<title[^>]*>(.*?)</title>", text[:20000])
    return _WS.sub(" ", html.unescape(m.group(1))).strip() if m else ""


def pdf_text(path):
    if shutil.which("pdftotext"):
        try:
            r = subprocess.run(
                ["pdftotext", "-l", str(PDF_PAGES), "-enc", "UTF-8", "-q", path, "-"],
                capture_output=True, timeout=60)
            if r.returncode == 0:
                return r.stdout.decode("utf-8", "replace")
        except (subprocess.TimeoutExpired, OSError):
            pass
    try:
        import logging
        import pypdf  # 任意。無ければ PDF は題名だけ索引される
        logging.getLogger("pypdf").setLevel(logging.CRITICAL)
        reader = pypdf.PdfReader(path)
        return "\n".join((p.extract_text() or "") for p in reader.pages[:PDF_PAGES])
    except Exception:
        return ""


def docx_text(path):
    try:
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml").decode("utf-8", "replace")
    except Exception:
        return ""
    xml = re.sub(r"</w:p>", "\n", xml)
    return html.unescape(re.sub(r"<[^>]+>", "", xml))


def guess_title(path, ext, text):
    if ext in ("html", "htm"):
        t = html_title(text)
        if t:
            return t
    if ext == "md":
        m = re.search(r"(?m)^#{1,3}\s+(.+?)\s*#*\s*$", text[:8000])
        if m:
            return re.sub(r"[*_`]|<[^>]+>", "", m.group(1)).strip()[:140]
    if ext == "tex":
        m = re.search(r"\\title\{([^{}]{2,140})\}", text[:20000])
        if m:
            return _WS.sub(" ", m.group(1).replace("\\\\", " ")).strip()
    return ""


def first_line(text):
    """PDF / Word の題名として、本文の最初の意味のある行を使う。"""
    for line in text[:2000].splitlines():
        line = _WS.sub(" ", line).strip()
        if len(line) >= 4 and not line.isdigit():
            return line[:120]
    return ""


def extract(root, rel):
    """(種別, 題名, 本文) を返す。種別: text / pdf / doc / name (名前のみ)"""
    path = os.path.join(root, rel)
    ext = ext_of(rel)
    if ext == "pdf":
        text = pdf_text(path)
        return "pdf", first_line(text), text
    if ext == "docx":
        text = docx_text(path)
        return "doc", first_line(text), text
    # それ以外は拡張子を問わず中身を覗き、テキストなら索引する
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_BYTES)
    except OSError:
        return "name", "", ""
    if looks_binary(data):
        return "name", "", ""
    text = decode(data)
    title = guess_title(rel, ext, text)
    if ext in ("html", "htm"):
        text = strip_html(text)
    if ext in SHALLOW_EXT:
        text = text[:SHALLOW_EXT[ext]]
    return "text", title, text


# ───────────────────────── 構築 ─────────────────────────
def list_files(root, exclude):
    files = None
    try:
        r = subprocess.run(["git", "-C", root, "ls-files", "-z"],
                           capture_output=True, timeout=120)
        if r.returncode == 0 and r.stdout:
            files = [p.decode("utf-8", "surrogateescape") for p in r.stdout.split(b"\0") if p]
    except (OSError, subprocess.TimeoutExpired):
        pass
    if files is None:
        files = []
        for dp, dn, fn in os.walk(root):
            dn[:] = [d for d in dn if d != ".git"]
            for f in fn:
                files.append(os.path.relpath(os.path.join(dp, f), root).replace(os.sep, "/"))
    out = []
    for rel in files:
        probe = "/" + rel
        if any(("/" + x) in probe for x in exclude):
            continue
        if ext_of(rel) in SKIP_EXT:
            continue
        try:
            rel.encode("utf-8")
        except UnicodeEncodeError:
            continue
        if os.path.isfile(os.path.join(root, rel)) and not os.path.islink(os.path.join(root, rel)):
            out.append(rel)
    return sorted(out)


def file_digest(path):
    h = hashlib.sha1()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def load_config(path):
    cfg = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    return cfg


def git_root(start):
    try:
        r = subprocess.run(["git", "-C", start, "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            return r.stdout.strip()
    except OSError:
        pass
    return os.path.dirname(start)


def build(root, out_dir, cfg, quiet=False):
    t0 = time.time()
    say = (lambda *a: None) if quiet else (lambda *a: print(*a, file=sys.stderr))
    exclude = DEFAULT_EXCLUDE + list(cfg.get("exclude", []))
    files = list_files(root, exclude)
    say(f"[badasearch] {len(files)} files under {root}")

    # 同一内容のファイルは 1 文書にまとめる (最も浅く短いパスを代表にする)
    with ThreadPoolExecutor(8) as ex:
        digests = list(ex.map(lambda r: file_digest(os.path.join(root, r)), files))
    groups = {}
    for rel, dg in zip(files, digests):
        size = os.path.getsize(os.path.join(root, rel))
        key = dg if (dg and size > 0) else "path:" + rel
        groups.setdefault(key, []).append(rel)
    reps = []
    for paths in groups.values():
        paths.sort(key=lambda p: (p.count("/"), len(p), p))
        reps.append((paths[0], paths[1:]))
    reps.sort()
    say(f"[badasearch] {len(reps)} unique documents; extracting text…")

    with ThreadPoolExecutor(max(4, (os.cpu_count() or 4) * 2)) as ex:
        extracted = list(ex.map(lambda r: extract(root, r[0]), reps))

    docs, heads = [], []
    postings = [dict() for _ in range(SHARDS)]
    total_len = 0
    kinds = {}
    for i, ((rel, dups), (kind, title, text)) in enumerate(zip(reps, extracted)):
        text = text[:MAX_CHARS]
        body = tokenize(text)
        name_tokens = tokenize(rel.replace("/", " ") + " " + title)
        tf = {}
        for t in body:
            tf[t] = tf.get(t, 0) + 1
        for t in set(name_tokens):
            tf[t] = tf.get(t, 0) + TITLE_BOOST
        dl = len(body) + len(name_tokens)
        total_len += dl
        for t, c in tf.items():
            lst = postings[shard_of(t)].setdefault(t, [])
            lst.append(i)
            lst.append(min(c, 255))
        if not body and kind != "name":
            kind = "name" if kind == "text" else kind
        kinds[kind] = kinds.get(kind, 0) + 1
        row = [rel, title, dl, os.path.getsize(os.path.join(root, rel)), kind]
        if dups:
            row.append(dups[:20])
        docs.append(row)
        heads.append(_WS.sub(" ", text[:HEAD_CHARS * 3]).strip()[:HEAD_CHARS])

    # 書き出し
    tmp = out_dir + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(os.path.join(tmp, "p"))
    os.makedirs(os.path.join(tmp, "d"))
    dump = lambda o: json.dumps(o, ensure_ascii=False, separators=(",", ":"))
    n_terms = 0
    for s, table in enumerate(postings):
        n_terms += len(table)
        enc = {}
        for t in sorted(table):
            lst, prev, row = table[t], 0, []
            for k in range(0, len(lst), 2):
                row.append(lst[k] - prev)   # 文書番号は差分で持つ
                row.append(lst[k + 1])
                prev = lst[k]
            enc[t] = row
        with open(os.path.join(tmp, "p", f"{s:02x}.json"), "w", encoding="utf-8") as f:
            f.write(dump(enc))
    for c in range(0, len(heads), DOC_CHUNK):
        with open(os.path.join(tmp, "d", f"{c // DOC_CHUNK}.json"), "w", encoding="utf-8") as f:
            f.write(dump(heads[c:c + DOC_CHUNK]))
    repo = cfg.get("repo", "")
    branch = cfg.get("branch", "main")
    meta = {
        "format": FORMAT,
        "name": cfg.get("name") or os.path.basename(root),
        "repo": repo,
        "branch": branch,
        "blob": f"https://github.com/{repo}/blob/{branch}/" if repo else "",
        "raw": f"https://raw.githubusercontent.com/{repo}/{branch}/" if repo else "",
        "site": cfg.get("site") or "",
        "built": time.strftime("%Y-%m-%d", time.gmtime()),
        "shards": SHARDS,
        "chunk": DOC_CHUNK,
        "n": len(docs),
        "avgdl": round(total_len / max(1, len(docs)), 2),
        "terms": n_terms,
        "docs": docs,
    }
    # 中身が変わっていなければ更新日を据え置く (自動更新で無意味な差分を作らないため)
    try:
        with open(os.path.join(out_dir, "meta.json"), encoding="utf-8") as f:
            old = json.load(f)
        if dict(old, built="") == dict(json.loads(dump(meta)), built=""):
            meta["built"] = old["built"]
    except (OSError, ValueError, KeyError):
        pass
    with open(os.path.join(tmp, "meta.json"), "w", encoding="utf-8") as f:
        f.write(dump(meta))
    shutil.rmtree(out_dir, ignore_errors=True)
    os.replace(tmp, out_dir)
    size = sum(os.path.getsize(os.path.join(dp, f))
               for dp, _, fn in os.walk(out_dir) for f in fn)
    say(f"[badasearch] {len(docs)} docs {kinds}, {n_terms} terms, "
        f"index {size / 1e6:.1f} MB, {time.time() - t0:.1f}s → {out_dir}")
    return meta


# ───────────────────────── 検索 ─────────────────────────
_QTOKEN = re.compile(r'(-?)(?:(ext|path|repo):)?(?:"([^"]*)"|(\S+))')


def parse_query(q):
    """→ (語, 除外語, フィルタ)。 ext:pdf  path:hologram  -除外  "句" が使える。"""
    terms, neg, filt = [], [], {"ext": [], "path": [], "-ext": [], "-path": []}
    for m in _QTOKEN.finditer(q):
        minus, field, quoted, bare = m.groups()
        val = quoted if quoted is not None else bare
        if field in ("ext", "path"):
            filt[("-" if minus else "") + field].append(normalize(val).lstrip("."))
        elif field == "repo":
            continue  # 複数リポジトリ横断はブラウザ側の機能
        elif minus:
            neg.extend(tokenize(val))
        else:
            terms.extend(tokenize(val))
    seen, uniq = set(), []
    for t in terms:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
    return uniq, neg, filt


class Index:
    def __init__(self, index_dir):
        self.dir = index_dir
        with open(os.path.join(index_dir, "meta.json"), encoding="utf-8") as f:
            self.meta = json.load(f)
        self.docs = self.meta["docs"]
        self._shards = {}
        self._heads = {}

    def postings(self, term):
        s = shard_of(term)
        if s not in self._shards:
            with open(os.path.join(self.dir, "p", f"{s:02x}.json"), encoding="utf-8") as f:
                self._shards[s] = json.load(f)
        return self._shards[s].get(term)

    def head(self, i):
        c = i // self.meta["chunk"]
        if c not in self._heads:
            with open(os.path.join(self.dir, "d", f"{c}.json"), encoding="utf-8") as f:
                self._heads[c] = json.load(f)
        return self._heads[c][i % self.meta["chunk"]]

    def _passes(self, i, filt):
        path = normalize(self.docs[i][0])
        ext = ext_of(path)
        if filt["ext"] and ext not in filt["ext"]:
            return False
        if ext in filt["-ext"]:
            return False
        if any(p not in path for p in filt["path"]):
            return False
        if any(p in path for p in filt["-path"]):
            return False
        return True

    def search(self, query, limit=10):
        import math
        terms, neg, filt = parse_query(query)
        n, avgdl = self.meta["n"], self.meta["avgdl"] or 1
        score, hits = {}, {}
        for t in terms:
            row = self.postings(t)
            if not row:
                continue
            df = len(row) // 2
            idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
            d = 0
            for k in range(0, len(row), 2):
                d += row[k]
                tf = row[k + 1]
                dl = self.docs[d][2]
                s = idf * tf * (K1 + 1) / (tf + K1 * (1 - B + B * dl / avgdl))
                score[d] = score.get(d, 0.0) + s
                hits[d] = hits.get(d, 0) + 1
        banned = set()
        for t in neg:
            row = self.postings(t) or []
            d = 0
            for k in range(0, len(row), 2):
                d += row[k]
                banned.add(d)
        if not terms and any(filt.values()):
            score = {i: 1.0 for i in range(n)}
            hits = {i: 1 for i in range(n)}
        nt = max(1, len(terms))
        res = []
        for d, s in score.items():
            if d in banned or not self._passes(d, filt):
                continue
            res.append((s * (hits[d] / nt) ** 3, d))
        res.sort(key=lambda x: (-x[0], x[1]))
        return len(res), [(s, d) for s, d in res[:limit]]


def snippet(head, query, width=160):
    words = [w for w in re.split(r"\s+", normalize(re.sub(r'(?:ext|path|repo):\S+|["-]', " ", query))) if w]
    low = normalize(head)
    pos = min([p for p in (low.find(w) for w in words) if p >= 0] or [0])
    # NFKC で長さが変わる文字は稀なので位置はそのまま使う
    start = max(0, pos - 40)
    s = head[start:start + width]
    return ("…" if start else "") + s + ("…" if start + width < len(head) else "")


# ───────────────────────── CLI ─────────────────────────
def cmd_build(a):
    cfg = load_config(a.config)
    root = os.path.abspath(a.root) if a.root else git_root(HERE)
    build(root, os.path.abspath(a.out), cfg, quiet=a.quiet)


def cmd_search(a):
    if not os.path.exists(os.path.join(a.index, "meta.json")):
        sys.exit("インデックスがありません。先に `badasearch.py build` を実行してください。")
    ix = Index(a.index)
    q = " ".join(a.query)
    t0 = time.time()
    total, res = ix.search(q, a.n)
    ms = (time.time() - t0) * 1000
    if a.json:
        print(json.dumps([{"score": round(s, 3), "path": ix.docs[d][0], "title": ix.docs[d][1]}
                          for s, d in res], ensure_ascii=False, indent=1))
        return
    print(f"{total} 件 ({ms:.0f} ms) — {ix.meta['name']} {ix.meta['n']} 文書")
    for s, d in res:
        row = ix.docs[d]
        title = f"  — {row[1]}" if row[1] else ""
        print(f"\n{s:7.2f}  {row[0]}{title}")
        sn = snippet(ix.head(d), q)
        if sn:
            print(f"         {sn}")
        if len(row) > 5:
            print(f"         (同一内容: {len(row[5])} 件 — {row[5][0]} …)")


def package(out_dir, src=HERE, extra=None):
    """配布用の一式 (エンジン + 検索ページ + 索引) を out_dir/badasearch と zip に書き出す。

    配布版はリポジトリの外で動くので、config.json に standalone を立てて
    検索結果のリンク先を GitHub / 公開サイトに向ける。
    """
    if not os.path.exists(os.path.join(src, "index", "meta.json")):
        sys.exit("インデックスがありません。先に `badasearch.py build` を実行してください。")
    dest = os.path.join(out_dir, "badasearch")
    shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest)
    for name in ("badasearch.py", "index.html", "README.md"):
        shutil.copy2(os.path.join(src, name), dest)
    shutil.copytree(os.path.join(src, "index"), os.path.join(dest, "index"))
    cfg = load_config(os.path.join(src, "config.json"))
    cfg["standalone"] = True
    # 他リポジトリの索引を同梱する (--with 名前=索引ディレクトリ)。
    # 同名の remote があれば、ネット越しではなく同梱した索引を読むように差し替える。
    for name, index_dir in (extra or {}).items():
        sub = "index-" + re.sub(r"[^a-z0-9_-]+", "-", name.lower())
        shutil.copytree(index_dir, os.path.join(dest, sub))
        remotes = [r for r in cfg.get("remotes", []) if r.get("name") != name]
        cfg["remotes"] = remotes + [{"name": name, "index": sub + "/"}]
    with open(os.path.join(dest, "config.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    with open(os.path.join(dest, "START.txt"), "w", encoding="utf-8") as f:
        f.write("BadaSearch — %s\n\n"
                "  python3 badasearch.py serve              ブラウザで検索ページを開く\n"
                "  python3 badasearch.py search \"Jones 多項式\"   端末で検索する\n\n"
                "Python 3.8 以上があれば動きます (追加インストール不要)。\n"
                "index.html を直接ダブルクリックしても索引は読めません。serve を使ってください。\n"
                % (cfg.get("name") or ""))
    zpath = os.path.join(out_dir, "badasearch.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for dp, dn, fn in os.walk(dest):
            dn.sort()
            for name in sorted(fn):
                full = os.path.join(dp, name)
                z.write(full, os.path.relpath(full, out_dir))
    return dest, zpath


def cmd_package(a):
    extra = {}
    for item in a.extra:
        name, _, path = item.partition("=")
        if not path or not os.path.exists(os.path.join(path, "meta.json")):
            sys.exit(f"--with は 名前=索引ディレクトリ で指定してください: {item}")
        extra[name] = os.path.abspath(path)
    dest, zpath = package(os.path.abspath(a.out), extra=extra)
    print(f"{dest}\n{zpath}  ({os.path.getsize(zpath) / 1e6:.1f} MB)")


def cmd_serve(a):
    import functools
    import http.server
    standalone = load_config(os.path.join(HERE, "config.json")).get("standalone")
    root = os.path.abspath(a.root) if a.root else (os.path.dirname(HERE) if standalone else git_root(HERE))
    rel = os.path.relpath(HERE, root).replace(os.sep, "/")
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=root)
    handler.log_message = lambda *x: None
    with http.server.ThreadingHTTPServer((a.host, a.port), handler) as srv:
        url = f"http://{a.host}:{a.port}/{rel}/"
        print(f"BadaSearch → {url}   (Ctrl-C で終了)")
        if not a.no_open:
            try:
                import webbrowser
                webbrowser.open(url)
            except Exception:
                pass
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass


def main(argv=None):
    p = argparse.ArgumentParser(prog="badasearch", description="BadaSearch — リポジトリ全文検索")
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="インデックスを作る")
    b.add_argument("--root", help="索引するディレクトリ (既定: このリポジトリ)")
    b.add_argument("--out", default=os.path.join(HERE, "index"))
    b.add_argument("--config", default=os.path.join(HERE, "config.json"))
    b.add_argument("-q", "--quiet", action="store_true")
    b.set_defaults(fn=cmd_build)
    s = sub.add_parser("search", help="検索する")
    s.add_argument("query", nargs="+")
    s.add_argument("-n", type=int, default=10, help="表示件数")
    s.add_argument("--index", default=os.path.join(HERE, "index"))
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_search)
    k = sub.add_parser("package", help="配布用の一式 (zip) を作る")
    k.add_argument("--out", default=os.path.join(os.path.dirname(HERE), "dist"))
    k.add_argument("--with", dest="extra", action="append", default=[], metavar="NAME=INDEX_DIR",
                   help="他リポジトリの索引を同梱する (複数指定可)")
    k.set_defaults(fn=cmd_package)
    v = sub.add_parser("serve", help="検索ページをローカルで開く")
    v.add_argument("--root")
    v.add_argument("--host", default="127.0.0.1")
    v.add_argument("--port", type=int, default=8765)
    v.add_argument("--no-open", action="store_true")
    v.set_defaults(fn=cmd_serve)
    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
