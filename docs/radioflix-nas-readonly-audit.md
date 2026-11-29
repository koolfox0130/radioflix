# NAS制約付き監査（隔離SSHサービス・第2段階）

## 第1段階との違い

`nas-connectivity.yml` の Tailscale と NAS TCP/22 到達確認は成功済み。2026-11-29の初回 `restricted-audit` はSSH認証後、`radioflix-audit-v1: command not found` で停止した。**Dockerの監査自体は実行されていない**。

原因はUGREEN NAS標準の `/etc/ssh/force_command.sh`。グローバル `ForceCommand` が `authorized_keys` の `command=` を上書きし、管理者 `kool-fox` には元のSSHコマンドを実行させる。**公開鍵の `restrict` だけでは任意の非対話コマンドを禁止できない**。Tailscale SSHは無効（`RunSSH: false`）。監査鍵の登録は、`~/.ssh/authorized_keys` から `~/.ssh/authorized_keys.radioflix-disabled` へ退避済み（`AUDIT_KEY_DISABLED`）。旧経路での `restricted-audit` は再実行しない。

代わりに、NAS標準SSH（TCP/22）とは別の OpenSSH デーモンを**tailnetへの入口だけ**に接続する。カーネルモードでホストにTailscale IPv4が割り当てられていればそのアドレス上のTCP/2222に、Dockerユーザー空間モードで割り当てられていなければ **127.0.0.1:2222** にだけ待ち受ける。Tailscaleの公式Dockerイメージはユーザー空間モードで、tailnetからの着信TCPをホスト側localhostの同じポートへ転送する。NAS管理者の2026-11-29確認では `network_mode=host`、`TS_USERSPACE` 未設定、`tailscale0` なし、Serve設定なしだった。Dockerイメージの既定値はユーザー空間モードであり、このNASでは**Serve設定の追加もTailscaleコンテナの再作成も不要**とする。ただし着信転送とLANからの非到達は実機で別途検証する。

独立デーモンはUGOSの設定を `Include` せず、固定のroot所有監査プログラムを `ForceCommand` で強制する。公開鍵は専用のroot所有ファイルだけに置き、標準SSHの `authorized_keys` には戻さない。パスワード・PTY・転送・SFTPを禁止する。

GitHub-hosted runnerは保護付きEnvironmentの既存の監査SSH秘密鍵を使うが、TCP/2222で拒否用の任意コマンドを最初に送り、**監査プログラムが明示的に拒否したこと**を確認してから固定監査を行う。JSONはrunner内の一時ファイルに限り、ログには14項目のPASS／NEEDS ACTIONだけを出す。Tailscale OIDCの既存信頼条件はワークフローファイル名まで固定されているため、新規ワークフローは作らず `nas-connectivity.yml` を変更する。`tcp-only`（標準TCP/22、ログインなし）は変更しない。

## 監査の内容

- 対象コンテナ5件の起動状態、Tunnel専用内部ネットワークの種別と参加コンテナ
- フロントエンドとバックエンドのホスト公開ポートが閉じているか
- rfriends3とTimefreeの書き込みゲートが無効か、Timefree workerの起動モードが無効か
- Gatewayとworkerのrootfsが読み取り専用か
- backendとworkerが参照するComposeファイルがすべて実在するか

対象の名前はプログラム内の固定リスト。`docker inspect` と `docker network inspect` のみを実行する。コンテナ内のコマンド、録音、予約、`docker compose up/down`、ファイルの読み書き、再起動は行わない。環境変数は許可した安全フラグだけを真偽判定し、秘密値・イメージ識別子・マウント元・Compose全文は返さない。

公開ポートの判定ではDockerのホストポート設定に加えて実行時のポート割り当てとネットワークモードも検査する。`host`モードや別コンテナとのネットワーク共有では、ポート割り当てが空でも公開され得るため不合格とする。ただし、これはDockerの直接公開を確認する判定であり、リバースプロキシ・ルーター・別ホスト名からの認証迂回がないことの証明ではない。別途、外部回線とLANでのアクセス確認が必要。

PRでは、NAS接続資格情報を一切付与しない `.github/workflows/nas-audit-tests.yml` が監査用単体テストをPython 3.14で実行する。

## 導入前の条件と停止点（NAS適用は未実施）

1. `scripts/nas/isolated_audit_sshd.py` はデフォルトで**読み取り専用のpreflight**。`--apply` を明示しない限りsystemdやSSHファイルを変更しない。公開PRのコードをNASで自動実行しない。NAS作業は別承認とし、レビュー済みの固定コミットから取得してハッシュを検証してから使う。NASチェックアウトの未コミット変更は保持し、無条件の `git pull` を行わない。
2. preflightはTailscaleコンテナの `network_mode=host` とtailnet IPv4を確認する。そのIPv4がホストに割り当てられていれば直接待受、未割当ならlocalhostのみを選ぶ。加えてroot所有の監査スクリプトの固定SHA256、UGOS SSHでの監査鍵の非登録、退避済み公開鍵の指紋と制限、NASのホストED25519指紋を照合する。いずれか不一致なら停止する。監査鍵や秘密値を画面に出さない。
3. `--apply` は新しい `/etc/ssh/radioflix-audit/` の設定・公開鍵と `/etc/systemd/system/radioflix-audit-sshd.service` だけを作成し、専用サービスを起動する。UGOS既存の `/etc/ssh/sshd_config`、`force_command.sh`、TCP/22、Docker・Tailscale Serve構成は変更しない。別デーモンは `ListenAddress` にTailscale IPv4または `127.0.0.1` だけを指定し、`AllowUsers kool-fox`、公開鍵認証のみ、独立した `AuthorizedKeysFile`、Python監査の `ForceCommand`、転送・PTY禁止を設定する。
4. Tailscale管理者は `tag:radioflix-ci` → NAS **TCP/2222**の許可を追加し、既存の**TCP/22**許可も拒否確認のため維持する。Actionsは標準SSH（22番）で監査鍵の公開鍵認証が拒否されることを確認してから、専用SSH（2222番）で監査を実行する。標準SSHへの認証が成功したり、TCP/22に到達できなかったりすれば安全側に停止する。LANから `192.168.0.7:2222` に到達できないこと、およびtailnet内からTCP/2222に接続できることを実機で確認する。既存のEnvironment承認制、`main`限定、OIDCクレームは変更しない。`RADIOFLIX_NAS_AUDIT_SSH_KEY` の秘密値はチャット・ログ・PRに出さず、再登録も不要。
5. NAS管理者が明示承認した後、上記のpreflight → `--apply` → `sshd -T` → TCP/2222の拒否試験と正常監査 → TCP/22で同じ鍵が**認証拒否**されることを確認する。不正な要求が成功したら専用サービスを停止してワークフローは実行しない。TCP/2222のホスト鍵を独立に確認して指紋照合する。
6. すべて通過後に、GitHub Actions `NAS connectivity preflight (read-only)` を `main`・`restricted-audit` で手動起動し、Environment承認後に拒否プローブと14項目監査を実施する。NASのデプロイや予約書き込み有効化とは別承認。

### 切り戻し

レビュー済みの同じインストーラーをNASで `sudo python3 isolated_audit_sshd.py --rollback` として起動する。**専用の** `radioflix-audit-sshd.service` だけを停止・自動起動解除し、公開鍵・設定は回復のため保持する。UGOS標準SSHとパスワードログインは変更しない。もし `--apply` が途中で失敗したら手動でUGOSのSSH設定を編集せず、専用サービスの状態と出力を確認する。

## 期待される初回結果と停止条件

直近の管理者報告ではfrontend `3001`、backend `8001`がLANへ公開されたまま。backendとTimefree workerのCompose参照に欠落した一時ファイルもある。よって**初回の監査全項目PASSは期待しない**。ジョブが `NEEDS ACTION` を示した場合は安全に失敗して停止する。既存ポート閉鎖やコンテナ再作成を自動実行するものではない。

この手順を採用する前に、秘密鍵の扱い、専用ポートのtailnet境界、root所有のforced-commandとsystemd設定をレビューする。監査プログラムは`docker inspect`権限を必要とし、`kool-fox` のDockerアクセス権限は強い。**万一 `ForceCommand` が働かない場合は任意のDocker操作へつながり得る**ため、拒否プローブを必須としている。専用鍵をUGOS標準SSHに再登録しない。

本番への適用、SSH鍵登録、環境Secret作成、ポート閉鎖、デプロイ、録音予約の書き込み有効化は別の承認とする。
