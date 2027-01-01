# ThunarとFileManager1の共存に関する読取り調査

2027-01-01、基準 `b3ff5e5`。利用者が提出したノートでの観測と、同系統のThunar上流ソースを照合した。目的は受信側の共存方式を判断する材料を得ること。製品採用・設定変更・追加試験の実行を意味しない。[経路一覧](routes.md)、[Firefox観測](firefox-2027-01-01.md)も参照する。

## 利用者提供の実環境観測

添付された端末出力によると、ノート `tuyomori-dynabook-G83-HS` のセッションで `org.freedesktop.FileManager1` の所有者PIDは2747、同PIDは `Thunar --daemon`、親PID 2376は `xfce4-session` だった。FileManager1のシステムサービス定義は `Exec=/usr/bin/Thunar --gapplication-service` と `SystemdService=thunar.service` を示し、表示されたユーザーsystemd unitは `ExecStart=/usr/bin/Thunar --daemon` と別名 `org.xfce.FileManager` を使用する。systemd経由かD-Bus直接起動か、実際のPID 2747がどの手順で起動されたかはこの情報だけでは確定しない。親PID・時刻と設定は手掛かりである。

システムのxfce4-session設定にはFailsafe配列に `Thunar --daemon` があり、ユーザーのxfconf読取りにもFailsafe項目が示された。これは**その設定が現在のセッションに適用されて起動した証拠ではない**。autostartの検索は表示対象で一致なしだが、すべての起動経路の不在を示さない。

利用者がセッションバスに対して `Gio.bus_own_name` の `REPLACE` を使う取得要求を実行した結果、記録には取得失敗のコールバックによる表示がある。貼り付けにはコマンド行の表示崩れがあり、callbackの接続引数やD-Busエラー、待機キュー、実行後の所有者は記録されていない。従って、**その試行で取得成功の表示がなかったこと**は記録できるが、失敗理由を実測だけから確定できず、実行後に所有者が維持されたとも断定しない。別途、直前の[Firefox観測](firefox-2027-01-01.md#現在のfirefoxの限定的な実環境観測2027-01-01)ではThunarの所有を観測している。

`REPLACE` は実セッションの所有者変更を要求する操作であり、成功する条件では利用中のサービスに影響し得る。今回こちらから再実行していない。今後の同様の操作には対象・影響・停止条件を示した個別の承認が必要である。

今回の限定読取りではノートに `thunar` / `thunar-data` パッケージ `4.18.8-1build3` がインストールされていた。実行中プロセスのバイナリと当該パッケージの完全な一致、Ubuntuのビルドや全パッチと以下の上流タグの同一性は未照合。

## 指定された4点

| 確認点 | 上流Thunar 4.18.8の読取り | 実際の環境に対する限界 |
| --- | --- | --- |
| 所有権取得フラグ | `thunar_application_dbus_init` はセッションバスの `org.freedesktop.FileManager1` に `G_BUS_NAME_OWNER_FLAGS_NONE` を渡す。`ALLOW_REPLACEMENT` も `REPLACE` も指定せず、`DO_NOT_QUEUE` も指定していない。[上流ソース](https://github.com/xfce-mirror/thunar/blob/thunar-4.18.8/thunar/thunar-application.c)、[GIOフラグ](https://docs.gtk.org/gio/flags.BusNameOwnerFlags.html)。 | この上流の指定どおりなら、既存所有者の明示的な置換許可を前提とする他接続の `REPLACE` は所有者を置き換えられない。添付の失敗はこれと整合するが、単独で失敗原因を証明しない。 |
| 取得できない場合 | 同じ名前喪失コールバックは `g_warning` を出すだけで、明示的な終了処理は見当たらない。取得は非同期。フラグに `DO_NOT_QUEUE` がないため待機キューが関係し得る。[上流ソース](https://github.com/xfce-mirror/thunar/blob/thunar-4.18.8/thunar/thunar-application.c)、[GIOの非同期通知](https://docs.gtk.org/gio/func.bus_own_name.html)。 | 実際のキュー登録・解放・後続取得は未観測。警告を致命扱いする特殊な実行環境等も含め、あらゆる条件での継続を保証しない。 |
| FileManager1なしで本体が動くか | このコールバックに本体終了の明示処理はなく、初期化は別に `org.xfce.FileManager` の名前も要求し、アプリのstartup処理を続ける。通常動作を妨げない可能性を示す。[上流ソース](https://github.com/xfce-mirror/thunar/blob/thunar-4.18.8/thunar/thunar-application.c)。 | 所有失敗中のウィンドウ表示・ファイル操作・Xfce連携を実際に試していない。ソース読取りは実機での共存成立を意味しない。 |
| FileManager1だけを無効化する設定 | 調べた上流4.18.8の所有要求はstartupから無条件で呼ばれ、同ファイルのコマンドライン選択肢に専用無効化オプションは見当たらない。[上流ソース](https://github.com/xfce-mirror/thunar/blob/thunar-4.18.8/thunar/thunar-application.c)。 | 設定・配布パッチ・他の手段を網羅した証明ではないため「設定が存在しない」と断定しない。サービス定義の有無と、起動済みThunarが自ら所有要求することは別であり、サービス定義だけを変更しても既存所有を解除できるとは言えない。 |

## 判断と次の着手点

現行所有者の奪取を前提とする案は、上流フラグと利用者の試行結果から、この条件では期待しにくい。Thunarより先に別受信者が所有する場合は共存できる可能性があるが、起動順・待機キュー・Thunar通常操作・終了後の復帰・ログアウト等は未実証であり、方式の成立や安全な復元を断定できない。FileManager1が単一所有である以上、同時に両方を主所有者として扱うこともできない。

推奨する次の着手点は、**実環境を変更せずに選択肢を整理すること**: 既存Thunarを維持して現状のままにする案、独立した受信者を先に起動する案、対応しない案について、必要な権限・起動順・競合・終了時の戻り方・既存ファイラーへの影響と未確認を比較する。独立した検証が本当に必要なら、何を確かめるか、対象、所有権競合、後片付けと停止条件を先に決め、既存セッションの所有を変更しない隔離環境等を必要に応じて提案する。新規実証や実機設定変更・既存所有者の置換は別途承認が必要。ユーザーの優先事項に合わなければ研究を休止できる。
