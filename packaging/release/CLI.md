# Dpane 管理CLI操作ガイド

対象はXubuntu 24.04 / Xfce / X11です。展開した `dpane-candidate` フォルダで端末を開いて実行してください。管理CLIは展開物の `admin/dpane-admin` です。更新・復元・撤去にも使うため、この展開物を本人が管理する安全な場所に保管してください。インストールとGUIの操作は同梱の `INSTALL.md` と `GUI.md` を参照してください。

## よく使う操作

| 操作 | コマンド | 内容 |
| --- | --- | --- |
| 状態確認 | `./admin/dpane-admin inspect` | 管理情報や配置の診断をJSON形式で表示します。実行可能な操作の保証や所有確認ではありません。 |
| インストール | `./admin/dpane-admin install --version 1.0.0` | 初回導入、または撤去済みの記録を確認して再導入します。導入済み・未完了・不明状態は上書きせず停止します。 |
| 候補登録 | `./admin/dpane-admin register-candidate` | フォルダを開くアプリの候補に追加します。既定を維持できない場合は停止します。 |
| 既定変更 | `./admin/dpane-admin set-default-file-manager` | フォルダの既定ファイラーをDpaneに変更します。適用される起動経路には制約があります。 |
| 既定の復元 | `./admin/dpane-admin restore-default-file-manager` | Dpaneによる既定変更を復元します。候補登録は残ります。 |
| 候補登録の取消し | `./admin/dpane-admin restore-candidate-registration` | Dpaneが既定の場合は先に解除し、候補登録を取り消して対応する設定を復元します。 |
| 撤去 | `./admin/dpane-admin uninstall` | 候補・メニュー・配置を処理します。設定・ブックマーク・エラー履歴は保持され、管理記録なども残る場合があります。 |

`1.0.0` は展開した配布物の版を指定します。`reinstall --version 1.0.0` は互換用の別名で、同じ `install` の処理を行います。`purge` と `--force` は提供していません。

更新時は、GUIを終了し、新しい配布物を別の安全な場所に展開して、**新しい配布物の** 管理CLIでその版を指定します。例えば `./admin/dpane-admin update --version 1.0.1` の `1.0.1` は例です。旧版を削除する `prune --version <版>` もありますが、稼働版は削除できません。

開発版などからの設定引継ぎには `migrate-settings --from-dir <元フォルダ>` を使います。コピー先に既存ファイルがある場合は停止し、失敗時は途中までコピーされたものが残ることがあります。

## 失敗したとき

表示されたエラーと `inspect` の結果を保存し、配置・設定・管理記録を保持してください。権限や容量などの原因を確認し、状態に合う再開方法が不明な場合は停止します。`inspect` はJSONの診断情報で、次の操作を自動判定しません。手動で不明なファイルや記録を削除・上書きしないでください。

記録済みの候補登録・既定変更・既定解除・候補撤去は、原因を解消した後に同じ操作を再実行すると、記録と実際の状態が一致する場合に再開します。記録済みの更新は同じ版を指定した `update` または `resume-published-update`、旧版整理は同じ版を指定した `prune` または `resume-unstarted-prune` で再開できます。部分記録、未記録の一時物、対象の競合など照合できない状態では保持して停止します。配置が欠けている場合も `inspect` で記録を読めますが、その結果だけで復旧操作を許可しません。

旧形式のMIME記録や新方式に対応していない起動入口がある場合、候補登録・新方式の操作は停止します。記録や配置を手動で置き換えず、表示された理由と `inspect` の結果を確認してください。

`resume-install`、`resume-basic-menu`、`resume-candidate-install`、`resume-unstarted-uninstall`、`resume-published-update`、`cancel-unstarted-update`、`resume-unstarted-prune`、`recover-first-commit`、`finalize-committed-cleanup`、`finalize-default-file-manager-restore`、`cancel-unstarted-default-file-manager-restore` は、それぞれ決められた中断状態の照合と再開・後処理用です。すべての故障を復旧できるわけではなく、状態が合わなければ停止します。原因と対応が分からない場合は実行せず、エラーと診断結果を添えて相談してください。

`begin-default-file-manager-change` と `capture-default-file-manager-change` は現在利用できません。既定変更は上の `set-default-file-manager` を使います。各コマンドの引数一覧は `./admin/dpane-admin --help` でも表示できます。
