# NAS制約付き監査（読み取り専用・第2段階）

## 第1段階との違い

`nas-connectivity.yml` はTailscaleからNASのTCP/22に到達できることまで確認済み。**SSH認証成功・構成監査はまだ未確認**。

この段階では、管理者が事前にインストールした固定の監査プログラムだけを、専用SSH鍵の `authorized_keys` forced-command で起動できるようにする。GitHub-hosted runnerは新しいSSH秘密鍵を保護付きEnvironmentから受け取るが、任意のSSHコマンドやDocker書き込みは許可しない。結果のJSONはrunner内の一時ファイルだけに置き、公開Actionsログには固定の判定項目（PASS／NEEDS ACTION）だけを出す。既存Tailscale OIDCの信頼条件が**ワークフローファイル名まで固定**されているため、新規ワークフローは作らず、既存 `nas-connectivity.yml` に `restricted-audit` モードを追加する。既定の `tcp-only` は従来どおりSSHログインをしない。

## 監査の内容

- 対象コンテナ5件の起動状態、Tunnel専用内部ネットワークの種別と参加コンテナ
- フロントエンドとバックエンドのホスト公開ポートが閉じているか
- rfriends3とTimefreeの書き込みゲートが無効か、Timefree workerの起動モードが無効か
- Gatewayとworkerのrootfsが読み取り専用か
- backendとworkerが参照するComposeファイルがすべて実在するか

対象の名前はプログラム内の固定リスト。`docker inspect` と `docker network inspect` のみを実行する。コンテナ内のコマンド、録音、予約、`docker compose up/down`、ファイルの読み書き、再起動は行わない。環境変数は許可した安全フラグだけを真偽判定し、秘密値・イメージ識別子・マウント元・Compose全文は返さない。

公開ポートの判定ではDockerのホストポート設定に加えて実行時のポート割り当てとネットワークモードも検査する。`host`モードや別コンテナとのネットワーク共有では、ポート割り当てが空でも公開され得るため不合格とする。ただし、これはDockerの直接公開を確認する判定であり、リバースプロキシ・ルーター・別ホスト名からの認証迂回がないことの証明ではない。別途、外部回線とLANでのアクセス確認が必要。

PRでは、NAS接続資格情報を一切付与しない `.github/workflows/nas-audit-tests.yml` が監査用単体テストをPython 3.14で実行する。

## 初回セットアップ（まだ実施していない）

1. NAS管理者が公開済みの監査スクリプトの**固定コミット内容を確認**し、NASに root 所有・一般ユーザー編集不可で `/usr/local/libexec/radioflix-readonly-audit.py` として設置する。既存のNASチェックアウトは未コミット変更を持つため、無条件に `git pull` しない。Python3とDocker CLIの動作を確認する。
2. 管理者の信頼できる端末で**監査専用のEd25519鍵ペア**を新規作成し、秘密鍵は他用途に流用せず、GitHub Environment `radioflix-nas-readonly` の `RADIOFLIX_NAS_AUDIT_SSH_KEY` secretだけに登録する。**鍵をチャット、PR、ログに貼らない**。NAS側の公開鍵は以下のように `kool-fox` の `~/.ssh/authorized_keys` に1行追加する。`<監査用公開鍵>` は実際の公開鍵全文に置換する。

   ```text
   restrict,command="/usr/bin/python3 -I /usr/local/libexec/radioflix-readonly-audit.py" ssh-ed25519 <公開鍵のBase64部分> radioflix-ci-audit
   ```

   `restrict` はPTY、ポート転送、agent転送等を禁止する。コマンドは `SSH_ORIGINAL_COMMAND=radioflix-audit-v1` の完全一致を必要とする。インストール先がroot所有であることを必ず確認し、`kool-fox` が監査スクリプトを編集できないようにする。既存のauthorized_keys行を削除・置換しない。
3. GitHub Environment `radioflix-nas-readonly` のレビュアー必須・main限定・自己承認可の設定を維持する。Tailscale OIDC権限は `tag:radioflix-ci` とNAS TCP/22への既存最小許可のみ。SSH host keyは初回のSSH接続で確認したEd25519指紋に固定しており、NASのコンソールで実キーとの一致を再確認する。**不一致なら鍵を受け入れず停止**。
4. PRのCIと内容の確認後にmainへマージし、GitHub Actionsから `NAS connectivity preflight (read-only)` を手動実行して `restricted-audit` を選ぶ。Environmentの承認後にだけ一時SSH認証が行われる。秘密鍵やNAS上のDockerデータはArtifactsに保存しない。`tcp-only` はこれまでどおり接続確認だけを実施する。

## 期待される初回結果と停止条件

直近の管理者報告ではfrontend `3001`、backend `8001`がLANへ公開されたまま。backendとTimefree workerのCompose参照に欠落した一時ファイルもある。よって**初回の監査全項目PASSは期待しない**。ジョブが `NEEDS ACTION` を示した場合は安全に失敗して停止する。既存ポート閉鎖やコンテナ再作成を自動実行するものではない。

この手順を採用する前に、秘密鍵の取り扱い、専用SSHユーザー・権限、root所有のforced-commandスクリプトの保全をレビューする。DockerソケットへアクセスできるNASユーザーは強い権限を持つため、専用鍵の持つ権限を**forced-command以外には広げない**。

本番への適用、SSH鍵登録、環境Secret作成、ポート閉鎖、デプロイ、録音予約の書き込み有効化は別の承認とする。
