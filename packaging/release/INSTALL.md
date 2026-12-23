# Dpane 配布候補の操作ガイド

これはv1.0.0のリリース判定前の配布候補に同梱するガイドです。正式リリースは未判定です。対象はXubuntu 24.04 / Xfce / X11です。基本導入・更新・撤去はユーザー単位で行い、設定・ブックマーク・エラー履歴は撤去後も残ります。既定変更は別の明示操作です。

Python 3、PyGObject、GTK 3、WebKitGTK 4.1、GIOとセッションD-Busを利用します。Xubuntu 24.04では `python3 python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1` を用意します。展開例はPython 3.12で確認しています。依存の最低対応版は未検証です。システムライブラリは同梱しません。

配置・設定先では、必要な所有・権限に加え、協調ロック、排他的作成、リンク、同一ディレクトリ内の名前変更・置換、ファイルとディレクトリの同期などが必要です。操作先ごとに条件が異なり、FS名や診断だけでは成功を保証できません。失敗・確認不能時は案内を確認し、残存物・記録を保全してください。実機の受入は記録されたXubuntu環境に限り、未検証FS・ネットワークFSや電源断を受入済みとはしません。

## 準備と展開

提供元と版を確かめ、別途提供されるSHA-256とファイルを照合してください。ハッシュの一致は提供元の認証そのものではありません。展開先には他者が変更できない本人所有の安全な親を選びます。以下はPython 3.12の例です。アーカイブをカレントディレクトリの `dpane.tar.gz` とし、`dpane-unpacked` は新規に作成します。既存名があれば停止し、上書きしません。失敗時は途中の展開先を保持して調べてください。

```sh
python3 - dpane.tar.gz dpane-unpacked <<'PY'
import os, sys, tarfile
from pathlib import PurePosixPath

archive, destination = sys.argv[1:]
with tarfile.open(archive, 'r:gz') as source:
    members = source.getmembers()
    names = set()
    files = set()
    for member in members:
        name = member.name
        parts = name.split('/')
        if (not name or name.startswith('/') or '\\' in name
                or any(part in ('', '.', '..') for part in parts)
                or parts[0] != 'dpane-candidate'
                or not (member.isdir() or member.isfile())
                or name in names):
            raise ValueError(f'不正な項目: {name!r}')
        names.add(name)
        if member.isfile():
            files.add(name)
    for name in names:
        parents = PurePosixPath(name).parents
        if any(str(parent) in files for parent in parents):
            raise ValueError(f'通常ファイルの下に項目があります: {name!r}')
    os.mkdir(destination, 0o700)
    previous_umask = os.umask(0o077)
    try:
        source.extractall(destination, members=members, filter='data')
    finally:
        os.umask(previous_umask)
PY
```

リンク・特殊ファイル・絶対パス・親への脱出・重複名は拒否します。安全な親と展開中に他者が変更できないことは前提です。展開後は `dpane-unpacked/dpane-candidate/` の `LICENSE` と本ガイドを確認し、`admin/`・`entry/`・`runtime/` の位置関係を保ちます。管理CLIはこの展開物から実行するため、削除せず安全な場所に保管します。

## 導入と起動

以下の `1.0.0` は配布候補の版と一致させてください。既存の配置や設定、実効既定を確認してから、展開したディレクトリで実行します。`inspect` は読取り診断であり、対象物の所有確認や復旧の許可ではありません。

```sh
cd dpane-unpacked/dpane-candidate
./admin/dpane-admin inspect
./admin/dpane-admin install --version 1.0.0
```

基本導入はメニューとCLIを配置し、ディレクトリ候補と既定ファイラーの変更を行いません。起動はアプリメニューまたは `~/.local/bin/dpane` を使います。開発ツリーの `./dpane` は別の開発用プロファイルです。GUIを使うには対象のX11セッションが必要です。

ディレクトリ候補の登録と既定変更は、必要な場合に限って別操作で行います。候補登録だけでも既定が変わり得るため、維持条件を確認できない場合は停止します。

```sh
./admin/dpane-admin register-candidate
./admin/dpane-admin set-default-file-manager
```

後者は既定ファイラーをDpaneに変更します。Xfce固有helper経由の起動は対象外で、`xdg-open` や `exo-open` が別のファイラーを起動する場合があります。実機のGIO要求の独立した受付応答は未観測です。

## 更新・復元・撤去

GUIとCLIを終了し、対応する新しい候補を別の安全な新規領域へ展開します。**新しい候補の** `admin/dpane-admin` を使い、その候補と一致する版を指定します。以下の `1.0.1` は例です。

```sh
./admin/dpane-admin inspect
./admin/dpane-admin update --version 1.0.1
```

更新は既存の設定を保持し、稼働中のGUIと競合する場合は停止します。更新前後の設定と必要な起動を確認してください。既定変更の復元と撤去は、保管した対応候補の独立管理CLIで行います。

```sh
./admin/dpane-admin restore-default-file-manager
./admin/dpane-admin uninstall
```

既定を変更していない場合の復元操作や途中状態の扱いは診断・記録に従ってください。撤去では候補・メニュー・配置を処理しますが、設定・ブックマーク・エラー履歴、管理記録、共有親や保全物は残る場合があります。外部からの設定変更や所有不明物がある場合は保持して停止します。

## エラーと制約

操作が失敗したら対象・メッセージと `inspect` の結果を確認し、配置・設定・管理記録を保持してください。診断結果だけで所有を断定せず、未確認のファイルや記録を手動で削除・上書きしないでください。再開コマンドは操作と記録の状態が対応する場合に限ります。部分ステージや旧版部分削除などは自動復旧できない場合があります。原因が分からない場合は操作を止めてください。

一覧はフォルダごとに最大1000件です。複数項目の操作は一部だけ成功する場合があります。上書きの最終確認後に別プロセスが更新した内容は失われる可能性があります。実機・隔離で確認した条件は限定され、電源断・全ファイルシステム・すべての中断を保証しません。
