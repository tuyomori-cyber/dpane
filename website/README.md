# Dpaneドキュメントの生成と公開

`specification/`、`docs/`、`tests/` のMarkdownを正本とし、Zensicalで閲覧用HTMLを生成する。公開対象の原文は `build.py` の `PAGES` と `ASSETS` に明記する。サイト固有のトップページ・設定・スタイルはこのディレクトリで管理する。

## セットアップと生成

Python 3.11以降と、依存パッケージを取得できる環境が必要。リポジトリのルートで実行する。

```bash
python3 -m venv website/.venv
website/.venv/bin/pip install -r website/requirements.txt
website/.venv/bin/python website/build.py
website/.venv/bin/python website/check_site.py
```

生成物は `website/site/` に置く。ビルド用のMarkdownコピーは一時ディレクトリに作成し、終了時に消す。元のMarkdownには書き込まない。`website/site/` はGit管理対象外で、次回の成功したビルド時に置き換わる。既存の出力先に生成物を示すマーカーがない場合や、出力先がシンボリックリンクの場合は上書きしない。

公開対象に含めない既存のリポジトリ内ファイルへの相対リンクは、ビルド時のコピー上だけGitHubの `main` にある原文へのリンクへ変換する。存在しないファイルへのリンク、リポジトリ外への相対リンクはエラーにする。サイトの公開時に載せる対象を変更する場合は、`PAGES`・`ASSETS` とナビゲーション、リンクの両方を確認する。履歴や診断ログは自動で全公開しない。

## ブラウザーで確認

```bash
cd website/site
python3 -m http.server 8000 --bind 127.0.0.1
```

ブラウザーで `http://127.0.0.1:8000/` を開く。終了は端末で `Ctrl+C`。Markdownを変更したら、サーバーの実行前にリポジトリのルートでビルド・リンク確認を再実行する。

## GitHub Pagesへの公開

サイトに生成する対象は次のとおり。トップページ・スタイルと、次のMarkdown・画像のみを生成対象とする。リストの実際の定義は `build.py` の `PAGES` と `ASSETS`、ナビゲーションは `zensical.toml` にある。

- `README.md`、`release-notes.md`、`docs/操作ガイド.md`、`screenshot.png`、`DpaneImage.png`
- `specification/specification_v1.0.0.md`、`specification/roadmap.md`
- `docs/design/README.md`、`docs/design/アプリ構成とペイン管理.md`、`docs/design/外部要求と受付.md`

端末情報を含む詳細な受入試験、履歴・レポート・診断ログはサイトとして自動生成しない。受入試験へのリンクはGitHub原文へ移動し、リポジトリが公開されていれば、サイトに含めないファイルや履歴もGitHub上では閲覧可能。スクリーンショットは他アプリのアイコンやファイル名を含む現状のまま掲載する。公開前には対象文書、画像とリンク先を確認する。GitHub参照先は `main` のため、未プッシュの変更は含まない。

`.github/workflows/pages.yml` は `main` へのpushおよび手動実行でサイトをビルドし、内部リンク検証が成功した場合にのみPagesへデプロイする。手動実行で `main` 以外を選択した場合はビルドだけを行い、デプロイしない。生成物はリポジトリへコミットしない。

初回公開には、変更を `main` にコミット・プッシュしたうえで、GitHubリポジトリの **Settings → Pages → Build and deployment → Source** を **GitHub Actions** に設定する。Actionsの実行結果と `github-pages` のデプロイURLを確認する。設定や環境保護ルールによっては管理者の操作や承認が必要。独自ドメイン未設定時の予定URLは `https://tuyomori-cyber.github.io/dpane/` だが、実際のURL・公開状態はデプロイ結果で確認する。
