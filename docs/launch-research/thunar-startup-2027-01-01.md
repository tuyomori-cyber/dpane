# Thunar起動経路と既存の制御機構（2027-01-01）

## 目的と条件

先行取得の競争を避けるため、現在のThunarの起動元と既存機構による抑制・順序制御を調べる。ノート `tuyomori-dynabook-G83-HS`、通常ユーザー `tuyomori`、Xubuntu / X11 / XFCE、基準 `d15fedd` と未コミット文書差分。Thunar `4.18.8-1build3`、xfce4-session `4.18.3-1build2`、systemd `255.4-1ubuntu8.19`。実セッションと設定を読み取り、設定変更・再起動・所有者変更は行っていない。

## 現在の起動についての観測

- 19:14頃に起動した `xfce4-session` PID 2418 の子が `Thunar --daemon` PID 2805。セッションバスの `org.freedesktop.FileManager1` の所有者は `:1.42`、そのPIDは2805。Thunarは `session-c2.scope` に属する。
- 同時点で `thunar.service` は `inactive (dead)`、MainPID 0、static。従って現在の所有者は同サービスによる起動としては観測されず、Xfceセッションマネージャーから生成されたプロセスである。ただし親子関係だけでは、Xfceがどの設定項目・内部経路を選んだかまで確定しない。
- 稼働中のxfconfは `/general/SessionName=Default`、`/general/FailsafeSessionName=Failsafe`、`/general/SaveOnExit=false`。`/sessions/Failsafe/Client3_Command` は `Thunar`, `--daemon`、優先度30、Countは5。現在のセッションが実際にこのFailsafe設定を使った証拠ではない。
- 調査時点で `~/.cache/sessions/` 直下に `xfce4-session-*` という保存セッションファイルは見当たらなかった。過去のログイン時にも存在しなかったことや、別の保存場所・内部判断を排除しない。限定した当ブートの `xfce4-session` journal検索に起動経路を示す記録はなかった。
- 別の起動候補として、`/usr/share/dbus-1/services/org.xfce.Thunar.FileManager1.service` は `org.freedesktop.FileManager1` に対し `Thunar --gapplication-service` と `SystemdService=thunar.service` を指定。`org.xfce.FileManager` のサービス定義も同様。これは定義の確認であり、今回これらが起動を引き起こした証拠ではない。

## 既存機構と限界

| 機構 | 調査で分かったこと | 未確認・制限 |
| --- | --- | --- |
| Xfce Failsafe設定 | 実効設定にThunarコマンドと優先度がある。Xfce上流はFailsafeを優先度グループで起動する仕組みを導入している。[上流の変更記録](https://mail.xfce.org/pipermail/xfce4-commits/2019-May/111377.html)。 | 設定の変更による抑制・順序制御は未検証。グループの起動順は受信者のD-Bus名取得完了を保証しない。今回の起動への適用も未確定。 |
| 保存セッション・Xfce自動起動 | 独立した起動元の候補で、現在の起動を親子関係だけで識別できない。 | セッション再開、autostart、直接起動の個々の抑制・優先順位は今回検証していない。自動保存がfalseでも既存保存の読込みを否定できない。 |
| systemdユーザーサービス | 既存 `thunar.service` は `Type=dbus`、`BusName=org.xfce.FileManager`。systemd管理下のサービス間は依存・順序指定を検討できる。[systemd.service](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)。 | 現在のThunarは同ユニットの管理下ではなく、ユニット間の順序指定だけではXfce直起動を制御できない。`org.xfce.FileManager` の取得と目的の名前の取得を同一視しない。 |
| D-Busサービス自動起動 | 定義は存在し、要求に応じた別起動の候補になる。 | サービス定義の変更だけで、既に起動済みのThunarの所有要求やXfceによる起動を止められるとは限らない。実際の自動起動経路・抑制の影響は未検証。 |

## 今回の研究の判断（2027-01-01）

利用者は、Xfceの起動・復元、D-Bus自動起動、systemd、直接起動、配布版やDEの更新を横断して順序制御を保守する負担と開発資源の配分から、起動抑制による共存研究を保留し、今回の研究をクローズすると判断した。これらの候補すべてが今回の実セッションの起動元と確定したわけではなく、共存が技術的に不可能だと断定するものでもない。

独立受信者のFileManager1所有・試験用応答とThunarの待機・所有移行は[限定的な隔離試験](thunar-filemanager1-2027-01-01.md#隔離試験の結果2027-01-01)で観測した。Thunarの通常操作、引継ぎ後の要求応答、実環境での確実な先行取得は未確認。Dpaneの機能が十分に成熟した段階で既存ファイラーの置き換えを再検討し、Thunarを予備として残す選択肢も含める。アンインストール・製品採用は決定していない。

## 保留した確認候補

現在の親プロセスまでは確定したが、Failsafe・保存セッション・その他のどれが該当するかは未確定。起動時の限定観測や対象版のソース・標準設定の読取りは保留した候補であり、再開時に必要性と範囲を判断する。設定の抑制・順序変更や受信者の登録は各々別判断。起動順を設定できても名前取得完了の同期と他の起動元を別に評価する。
