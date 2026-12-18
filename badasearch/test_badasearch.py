# -*- coding: utf-8 -*-
"""python3 -m unittest badasearch/test_badasearch.py"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("badasearch_engine", os.path.join(HERE, "badasearch.py"))
bs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bs)

SAMPLES = [
    "Jones多項式 と Shannon Entropy の統一",
    "大域的部分積分多様体の不変量 Ξ、ζ(s) と Γ関数",
    "def tuple_space(x): return x_1 + foo2bar",
    "ｶﾀｶﾅ ＡＢＣ １２３ ゼータ関数ー々",
    "a b 愛 1234567890123 naïve Ωmega",
]


class TokenizerTest(unittest.TestCase):
    def test_words_and_bigrams(self):
        self.assertEqual(bs.tokenize("Jones多項式"), ["jones", "多項", "項式"])
        self.assertEqual(bs.tokenize("x 愛 ζ"), ["愛", "ζ"])
        self.assertEqual(bs.tokenize("ＡＢＣ ｶﾀｶﾅ"), ["abc", "カタ", "タカ", "カナ"])
        self.assertEqual(bs.tokenize("1234567890123 2025"), ["2025"])

    def test_shard_is_stable(self):
        self.assertEqual(bs.shard_of("jones"), bs.shard_of("jones"))
        self.assertTrue(all(0 <= bs.shard_of(t) < bs.SHARDS for t in ["a", "多項", "ζ"]))

    @unittest.skipUnless(shutil.which("node"), "node が無い")
    def test_same_as_javascript(self):
        """index.html の tokenize()/shardOf() が Python 版と同じ結果を返すこと。"""
        src = open(os.path.join(HERE, "index.html"), encoding="utf-8").read()
        js = src[src.index("const isCJK"):src.index("function parseQuery")]
        js += "\nconst S=%s;console.log(JSON.stringify(S.map(s=>tokenize(s).map(t=>[t,shardOf(t,256)]))));" \
            % json.dumps(SAMPLES)
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout
        expect = [[[t, bs.shard_of(t)] for t in bs.tokenize(s)] for s in SAMPLES]
        self.assertEqual(json.loads(out), expect)


class EngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        root = os.path.join(cls.tmp, "repo")
        os.makedirs(os.path.join(root, "papers"))
        os.makedirs(os.path.join(root, "src"))
        files = {
            "papers/jones.tex": "\\title{Jones多項式と結び目}\n結び目の不変量である Jones 多項式を計算する。",
            "papers/zeta.md": "# ゼータ関数の零点\nリーマンのゼータ関数とエントロピーについて。",
            "src/knot.py": "def jones(knot):\n    return bracket(knot)  # Kauffman bracket\n",
            "src/copy_of_knot.py": "def jones(knot):\n    return bracket(knot)  # Kauffman bracket\n",
            "src/page.html": "<html><title>Hologram</title><script>var jones=1</script><p>display</p></html>",
            "src/blob.dat": None,
        }
        for rel, text in files.items():
            with open(os.path.join(root, rel), "wb") as f:
                f.write(b"\0\1\2\3" * 50 if text is None else text.encode("utf-8"))
        cls.out = os.path.join(cls.tmp, "index")
        cls.meta = bs.build(root, cls.out, {"name": "t", "repo": "o/r"}, quiet=True)
        cls.ix = bs.Index(cls.out)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def paths(self, q):
        return [self.ix.docs[d][0] for _, d in self.ix.search(q)[1]]

    def test_duplicates_are_merged(self):
        self.assertEqual(self.meta["n"], 5)
        row = next(d for d in self.ix.docs if d[0] == "src/knot.py")
        self.assertEqual(row[5], ["src/copy_of_knot.py"])

    def test_japanese_and_ranking(self):
        self.assertEqual(self.paths("Jones 多項式")[0], "papers/jones.tex")
        self.assertEqual(self.paths("ゼータ関数"), ["papers/zeta.md"])

    def test_titles(self):
        titles = {d[0]: d[1] for d in self.ix.docs}
        self.assertEqual(titles["papers/jones.tex"], "Jones多項式と結び目")
        self.assertEqual(titles["papers/zeta.md"], "ゼータ関数の零点")
        self.assertEqual(titles["src/page.html"], "Hologram")

    def test_html_script_is_not_indexed(self):
        self.assertNotIn("src/page.html", self.paths("jones"))
        self.assertIn("src/page.html", self.paths("display"))

    def test_filters_and_negation(self):
        self.assertEqual(self.paths("jones ext:py"), ["src/knot.py"])
        self.assertEqual(self.paths("jones -kauffman"), ["papers/jones.tex"])
        self.assertEqual(self.paths("path:papers -ext:md"), ["papers/jones.tex"])

    def test_binary_is_found_by_name_only(self):
        self.assertEqual(self.paths("blob"), ["src/blob.dat"])

    def test_snippet_centres_on_query(self):
        self.assertIn("エントロピー", bs.snippet("あ" * 300 + "エントロピーについて", "エントロピー"))

    def test_package_is_standalone(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        for name in ("badasearch.py", "index.html", "README.md"):
            shutil.copy(os.path.join(HERE, name), src)
        shutil.copytree(self.out, os.path.join(src, "index"))
        with open(os.path.join(src, "config.json"), "w") as f:
            json.dump({"name": "t", "repo": "o/r",
                       "remotes": [{"name": "other", "index": "https://example.invalid/index/"}]}, f)
        dest, zpath = bs.package(os.path.join(self.tmp, "dist"), src, extra={"other": self.out})
        with open(os.path.join(dest, "config.json")) as f:
            cfg = json.load(f)
        self.assertTrue(cfg["standalone"])
        self.assertEqual(cfg["remotes"], [{"name": "other", "index": "index-other/"}])
        self.assertTrue(os.path.exists(os.path.join(dest, "index-other", "meta.json")))
        import zipfile
        names = zipfile.ZipFile(zpath).namelist()
        self.assertIn("badasearch/index/meta.json", names)
        self.assertIn("badasearch/badasearch.py", names)
        out = subprocess.run([sys.executable, os.path.join(dest, "badasearch.py"), "search", "ゼータ関数"],
                             capture_output=True, text=True, check=True).stdout
        self.assertIn("papers/zeta.md", out)

    def test_rebuild_keeps_date_when_unchanged(self):
        meta_path = os.path.join(self.out, "meta.json")
        with open(meta_path, encoding="utf-8") as f:
            meta = json.load(f)
        meta["built"] = "2001-01-01"
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False)
        again = bs.build(os.path.join(self.tmp, "repo"), self.out, {"name": "t", "repo": "o/r"}, quiet=True)
        self.assertEqual(again["built"], "2001-01-01")

    def test_shards_cover_all_terms(self):
        n = 0
        for f in os.listdir(os.path.join(self.out, "p")):
            with open(os.path.join(self.out, "p", f), encoding="utf-8") as fh:
                table = json.load(fh)
            for t in table:
                self.assertEqual("%02x.json" % bs.shard_of(t), f)
            n += len(table)
        self.assertEqual(n, self.meta["terms"])


if __name__ == "__main__":
    unittest.main()
