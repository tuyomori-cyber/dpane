# 起動経路の一覧と関係

最終更新: 2027-01-01。対象は主にXubuntu 24.04 / X11 / Xfce。既存の[調査](../design/フォルダ起動経路の調査-2027-01-01.md)と[受入記録](../../tests/受入試験仕様_v1.0.0.md)の索引であり、要求・試験結果を置き換えない。未確認を対応済みと扱わない。調査や実証の計画・承認状態は[研究TODO](todo.md)、製品への採用判断は[親ロードマップ](../../specification/roadmap.md)を参照する。

## 経路間の関係

以下は条件付きの技術的な委譲・競合であり、すべてのアプリや環境に適用される経路図ではない。分野間の開発上の依存とは別であり、製品への採用や他分野との依存は明示的な判断によってのみ成立する。

| 関係 | 条件・状態 | 根拠 |
| --- | --- | --- |
| GIO → MIME関連付け → desktop entry | 内容型の既定を解決する経路。DE別mimeappsも共通仕様の検索順に含まれる。desktop entryの実行先は別経路に進み得る。 | [MIME仕様](https://specifications.freedesktop.org/mime-apps/1.0.1/file.html)、[旧調査](../design/共通MIMEとXfce起動経路の境界-2026-12-21.md) |
| GIO → Xfce helper | 実効既定が `xfce4-file-manager.desktop` で、そのentryが `exo-open --launch FileManager` を呼ぶ場合。ノートでentryを読取り確認。常にそうなるわけではない。 | [旧調査](../design/共通MIMEとXfce起動経路の境界-2026-12-21.md) |
| `xdg-open` → `exo-open` → Xfce helper | ノートの `xdg-utils 1.1.3-4.1ubuntu3`・exo 4.18のXFCE分岐とディレクトリ条件。隔離環境では別々のMIME既定・helperへの到達を観測。実機当時のhelper値・中間プロセスは直接記録していない。 | [旧調査と条件](../design/共通MIMEとXfce起動経路の境界-2026-12-21.md)、[隔離記録](../../tests/受入試験仕様_v1.0.0.md#k4の3件の隔離調査2026-12-21) |
| Xfce設定画面 → helper設定・MIME設定 | ノートのxfce4-settings 4.18.4相当の上流実装と、一時HOME・専用D-Bus・Xvfbでの設定画面の観測。利用者環境全体の復元は未確認。 | [旧調査](../design/共通MIMEとXfce起動経路の境界-2026-12-21.md)、[隔離記録](../../tests/受入試験仕様_v1.0.0.md#k4-xfceの現在値と標準設定画面2026-12-21) |
| Portal `OpenDirectory` → FileManager1 `ShowItems` | 公式API説明上の経路。サービスが存在しない場合、対象の親に対する `OpenURI` へフォールバック。すべての失敗時にフォールバックするとは限らない。現在のノートで両呼出しを限定観測したが本文・応答は未確認。 | [実環境観測](firefox-2027-01-01.md#現在のfirefoxの限定的な実環境観測2027-01-01)、[Portal API](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.OpenURI.html) |
| KDE KIO → FileManager1 | KIOの `OpenFileManagerWindowJob` の公式説明ではLinuxで選択要求に使用し、失敗時は最初のURLの親を既定ファイラーで開く。対象配布版・実機は未確認。 | [KIO API](https://api.kde.org/kio-openfilemanagerwindowjob.html)、[R群調査](../design/フォルダ起動経路の調査-2027-01-01.md) |
| FileManager1 ↔ 既存ファイラー | 同一セッションバスのwell-known名の主所有者は一つ。名前の競合とサービス自動起動の解決は別であり、MIME既定の変更だけで所有者が切り替わるとは限らない。 | [D-Bus仕様](https://dbus.freedesktop.org/doc/dbus-specification.html)、[R群調査](../design/フォルダ起動経路の調査-2027-01-01.md) |

## 経路別の状態

| 経路 | 役割 | Dpane・調査の状態 | 次の確認候補 |
| --- | --- | --- | --- |
| [MIME / GIO](#mime--gio) | 内容型と既定アプリによる起動 | v1.0.0の対象。条件を限定した実機・隔離結果がある。 | 未観測の受付応答・条件 |
| [FileManager1](#filemanager1) | フォルダ・項目・属性の表示要求 | v1.0.0対象外。製品採用未決定。 | 独立した受信実証・競合 |
| [Xfce helper](#xfce-helper) | Xfceの用途別起動先 | v1.0.0対象外。一条件で開発版GUI起動を隔離観測。 | 対象表示・手動設定と復元 |
| [xdg-open](#xdg-open) | 環境に応じた起動の委譲 | 特定のXfce環境で経路を調査。 | 呼出し元・版別の委譲先 |
| [Portal](#portal) | アプリからの間接的な要求 | 仕様を調査。現在のノートで限定観測。 | API・版・サービス状態別の観測 |
| [DE固有](#de固有) | DE・ライブラリごとの起動手段 | XfceとKDEの一部を調査。網羅していない。 | 必要となった経路の調査 |
| [直接指定](#直接指定) | アプリが特定ファイラー等を指定 | 原則対象外。 | 必要時にアプリ設定を確認 |

## MIME / GIO

- **役割・関係:** GIO等がフォルダURIの内容型とdesktop IDから起動先を解決する。MIME設定とXfce helperは別の設定だが、上記のとおり委譲・設定変更は重なり得る。
- **Dpaneの現状:** v1.0.0は候補登録・既定変更・復元を明示操作で扱う。候補entryは `inode/directory` と `Exec ... %U` を持つ。[仕様](../../specification/specification_v1.0.0.md)、[登録実装](../../src/desktop_registration.py)。
- **確認済み:** ノート通常ユーザー、Xubuntu 24.04.5 / X11 / XFCE、候補ソース `0be4fb1` では、既定変更後の `gio open "$HOME"` の対象表示を利用者が報告。既定復元と候補撤去も記録。[実機記録](../../tests/受入試験仕様_v1.0.0.md#ノート通常ユーザー配布候補の実機試験2026-12-31)。
- **未確認・次候補:** 上記で独立した受付応答は未観測。他端末や現HEADでの同じ成功を意味しない。条件別の限界は[受入記録](../../tests/受入試験仕様_v1.0.0.md)を参照。

## FileManager1

- **役割・関係:** セッションD-Busで `ShowFolders` はフォルダ内容、`ShowItems` は親内の項目選択、`ShowItemProperties` は属性を要求する。複数項目の扱いは実装次第。[インターフェース](https://wiki.freedesktop.org/Specifications/file-manager-interface/)。
- **Dpaneの現状:** v1.0.0対象外。既存のDpane独自の外部要求APIとは別で、ファイル選択・属性表示を対応済みとしない。[受付設計](../design/外部要求と受付.md)。
- **Thunarとの競合:** ノートの利用者提供記録では所有者は `Thunar --daemon`、置換要求は取得成功に至らなかった。上流4.18.8は所有時に `NONE` を指定し、取得失敗時のコールバックは警告を出す。理由や共存の実機成立は未確定。[条件と4点の照合](thunar-filemanager1-2027-01-01.md)。
- **未確認・次候補:** 独立受信、待機キュー、Thunar通常操作・復帰、設定の有無の網羅は未確認。新規実証と製品接続は未承認。

## Xfce helper

- **役割・関係:** Xfceの `FileManager` カテゴリのhelper定義に起動を委譲する。exo 4.18のディレクトリ処理や設定画面とMIMEの関係は[旧調査](../design/共通MIMEとXfce起動経路の境界-2026-12-21.md)に条件を記録。
- **Dpaneの現状・確認済み:** v1.0.0対象外。ノートの一時HOME・専用D-Bus・Xvfbで標準設定画面から開発版Dpaneを指定し、対象ディレクトリ指定時のGUI起動を観測。正式版や実環境の確認ではない。[隔離記録](../../tests/受入試験仕様_v1.0.0.md#k4-xfceの現在値と標準設定画面2026-12-21)。
- **未確認・次候補:** 指定先の描画、正式版、既存設定との競合・復元。実環境の設定変更は別途承認が必要。

## xdg-open

- **役割・関係:** 環境や対象に応じて別のプログラムに委譲する。独立した共通MIME仕様ではない。
- **確認済み:** ノートの特定バージョンのXFCE分岐と隔離結果は上記の関係表に限定する。[旧調査](../design/共通MIMEとXfce起動経路の境界-2026-12-21.md)。
- **未確認・次候補:** 別DE・版・対象での委譲先やDpaneへの到達。実行終了0だけでは目的の表示を証明しない。

## Portal

- **役割・関係:** `OpenURI`、ローカルFDを扱う `OpenFile` と `OpenDirectory` がある。後者は対象の親を開き可能なら対象を選択する。FileManager1との条件付き関係は上記を参照。[API](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.OpenURI.html)。
- **Dpaneの現状:** Portal専用対応は未実装・未検証。
- **未確認・次候補:** 呼出し元、API版、sandbox、サービス状態による実際の経路。現在のノートではFirefoxからPortalへの呼出しを観測。当時の対象の同一性・応答や2026-12-31の経路は未確認。

## DE固有

- **役割・関係:** Xfce helperは上記に分けて記録。KDEのKIOの一例は関係表を参照する。DE固有の入口が共通のFileManager1に委譲する場合もある。
- **未確認・次候補:** KDEは公式説明の机上確認のみ。他DE・他版・全アプリを網羅しておらず、必要に応じて個別調査する。[R群調査](../design/フォルダ起動経路の調査-2027-01-01.md)。

## 直接指定

- **役割・関係:** アプリが特定ファイラーの実行ファイルや独自APIを指定する場合、共通設定を経由する保証はない。
- **現状・次候補:** 原則対象外。アプリ固有の選択設定があれば必要時に確認する。全アプリの挙動は未調査。[R群調査](../design/フォルダ起動経路の調査-2027-01-01.md)。

## 呼出し元の未確定例

2026-12-31のノート通常ユーザーの実機試験では、GIO既定をDpaneにした後、Firefoxのダウンロード一覧からThunarがDownloadsを開き対象を選択していた。呼出し経路は記録されておらず、Portal・FileManager1・直接指定等のいずれとも断定しない。[Firefoxの読取り調査](firefox-2027-01-01.md)は上流実装の分岐と次の検証案を整理しているが、当時の経路を確定していない。[実機記録](../../tests/受入試験仕様_v1.0.0.md#ノート通常ユーザー配布候補の実機試験2026-12-31)。

## 判断・変更履歴

- 2027-01-01: 利用者提供のThunar所有・取得要求の出力と上流4.18.8を照合。置換成功なし、フラグ `NONE` と警告処理を記録し、共存の実機成立は未確認とした。[調査](thunar-filemanager1-2027-01-01.md)。

- 2027-01-01: Firefoxの観測前の隔離先行案を白紙にし、観測後の[次の検討・検証案](firefox-2027-01-01.md#次の検討検証案未承認)を再構成。新規の実測・実証は行っていない。

- 2027-01-01: 現在のノートのFirefox Snap `162.0-1` の操作時、Firefox → Portal `OpenDirectory`、続いてPortal → FileManager1 `ShowItems` の呼出しを限定観測。Thunar表示は利用者が報告。本文・応答・選択状態は未確認。[実環境観測](firefox-2027-01-01.md#現在のfirefoxの限定的な実環境観測2027-01-01)。過去の実機操作の経路は未確定。

- 2027-01-01: Firefoxに対象を絞り上流ソースと既存記録を読取り調査。Portal・FileManager1・失敗時の親表示の候補を整理。当時の経路・版は未確認。[詳細](firefox-2027-01-01.md)。

- 2027-01-01: R群の既存調査・受入記録をもとに索引を作成。新規の実測・実証は行っていない。
