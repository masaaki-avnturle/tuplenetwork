# BadaSearch

Bada / tuplenetwork の **論文 PDF・TeX・ソースコードを横断する全文検索エンジン**。
サーバー不要の静的サイトとして動き（GitHub Pages にそのまま載る）、同じ索引を
コマンドラインからも引けます。依存は Python 標準ライブラリだけです。

```sh
python3 badasearch/badasearch.py serve              # ブラウザで検索ページを開く
python3 badasearch/badasearch.py search "Jones 多項式"   # 端末から検索
python3 badasearch/badasearch.py build              # 索引を作り直す
python3 badasearch/badasearch.py package            # 配布用の zip を dist/ に作る
python3 -m unittest badasearch/test_badasearch.py   # テスト
```

## Web 上の検索エンジン

- <https://masaaki-avnturle.github.io/tuplenetwork/badasearch/> — tuplenetwork と Bada を横断検索
- <https://masaaki-avnturle.github.io/Bada/badasearch/> — 同じ検索を Bada 側から

`?q=検索語` を付けた URL はそのまま共有できます。ブラウザに検索エンジンとして登録する場合は
`…/badasearch/?q=%s` を指定してください（`opensearch.xml` 対応ブラウザは自動で検出します）。
索引は `main` への push ごとに Actions（`badasearch-index.yml`）が作り直してコミットします。

## ダウンロード

GitHub の **Actions → BadaSearch (bundle + Android APK + Windows EXE + Ubuntu)** の
実行結果（Artifacts）から、次の 4 つをダウンロードできます。

| Artifact | 中身 | 使い方 |
|:--|:--|:--|
| `badasearch-android` | `badasearch-debug.apk` | Android にインストール（提供元不明のアプリを許可） |
| `badasearch-windows` | `BadaSearch-1.0.0-x64.exe`（インストーラ）と `…-portable.exe` | 実行してインストール。ポータブル版はそのまま起動 |
| `badasearch-linux` | `BadaSearch-1.0.0-amd64.deb` と `…-x86_64.AppImage` | `sudo apt install ./BadaSearch-1.0.0-amd64.deb` |
| `badasearch-bada` | エンジン・検索ページ・索引の一式 | 展開して `python3 badasearch.py serve`（Python 3 のみ必要） |

アプリには Bada と tuplenetwork の両方の索引を同梱しているので、オフラインで横断検索できます
（検索結果のリンクは GitHub / 公開サイトをブラウザで開きます）。
アプリのラッパーは [`app/`](app/) にあります（Android は Cordova、Windows / Ubuntu は Electron）。
手動実行（Run workflow）でタグ名を入れると、同じファイルを GitHub Release にも添付します。

APK はデバッグ署名、EXE はコード署名なしです。Windows では初回起動時に SmartScreen の
警告が出るので「詳細情報 → 実行」を選んでください。

## 検索の書き方

| 入力 | 意味 |
|:--|:--|
| `Jones 多項式` | すべての語を含む文書を上位に（一部だけ含む文書は下位に） |
| `ext:pdf` `ext:bada` | 拡張子で絞り込み |
| `path:hologram` | パスの部分一致で絞り込み |
| `-ゼータ` `-ext:tex` | 除外 |
| `repo:bada` | リポジトリで絞り込み（ブラウザ版） |

## 仕組み

| 層 | 内容 |
|:--|:--|
| 収集 | `git ls-files` の全ファイル。`.venv` / `node_modules` / ビルド生成物は除外 |
| 重複排除 | 同一内容のファイルは 1 文書にまとめ、他のパスは「同一内容 N 件」として保持 |
| 抽出 | PDF は `pdftotext`（無ければ `pypdf`）、docx は XML、HTML はタグ除去、他はテキスト |
| 字句解析 | NFKC 正規化 → 英数字は単語、かな漢字は **2-gram**、ζ・Ξ などは 1 文字でも語 |
| 索引 | 転置インデックスを語のハッシュで 256 分割（`index/p/XX.json`）。検索時は必要な断片だけ読む |
| 順位 | **BM25**（k1=1.2, b=0.75）＋ パス・題名の語に加点 ＋ 一致した語の割合の 3 乗 |
| 連合 | `config.json` の `remotes` に他リポジトリの索引 URL を書くと、まとめて横断検索する |

Python（`badasearch.py`）と JavaScript（`index.html`）の字句解析は同じ規則で、
テストが両者の出力の一致を確かめます。

## 索引の更新

索引（`index/`）はリポジトリに含めてあり、`main` への push ごとに Actions が自動で作り直します。
手元で更新する場合は `build` を実行してください。日本語 PDF の本文を読むには
`poppler-utils` と `poppler-data` が必要です
（`apt install poppler-utils poppler-data`）。無い場合、PDF はファイル名だけで索引されます。

## 制限

- 1 文字だけのかな・漢字（例: `愛`）は、その文字が単独で現れる箇所にしか一致しません。2 文字以上で検索してください。
- PDF は先頭 80 ページ、テキストは先頭 30 万字までを索引します。
- 数式画像やスキャン PDF の中身は検索できません。
