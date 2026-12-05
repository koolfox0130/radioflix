# RadioFlix NAS: ホスト公開ポートの閉鎖候補（未適用）

## 確認済みの現状（2026-11-29）

- Cloudflare Access は `https://radioflix.kool-fox.com` を保護している。
- Cloudflare Tunnel の公開アプリケーション宛先は `http://radioflix-frontend:3000` に設定済み。`radioflix-tunnel` は内部bridgeで、参加コンテナは `cloudflared` と `radioflix-frontend` のみ。
- フロントエンドの3001番とバックエンドの8001番が、いずれもホスト側へ公開されたまま。WindowsからNASのLANアドレスで `/api/reservations` に直接HTTP 200で到達した記録がある。Cloudflare Accessを通らない経路のため、先にこの公開を閉じる。
- NASのバックエンドが参照する `/tmp/radioflix-prod-dryrun.CmQ9MGsI/backend-only-override.json` と、Timefree workerが参照する `/tmp/radioflix-image-pin.yml` は既に消えている。NASチェックアウトには未保存の変更が多数あるため、無条件の更新・上書き・`docker compose up` は禁止。
- GitHub Actions の `restricted-audit` [run #3／attempt 2](https://github.com/koolfox0130/radioflix/actions/runs/46265564170) はTailscaleからの監査に成功し、14項目中10項目PASS／4項目NEEDS ACTIONで意図どおり停止した。Dockerの更新は発生していない。
- `RFRIENDS_ENABLE_WRITES=0`、`RADIOFLIX_TIMEFREE_ENABLE_WRITES=0`、Timefree workerの`RADIOFLIX_TIMEFREE_BOOT_MODE=disabled`は監査でPASS。

## 永続化する候補

`docker-compose.private-ingress.yml` を、ベース・rfriends・Timefree-disabled・検証済みイメージ固定の最後に適用する。`!reset []` によりfrontend/backendのホスト公開ポートを空にし、frontendの既存default networkを維持したまま、外部`radioflix-tunnel`へ接続する。Backendの既存ネットワーク、Gateway、worker、書き込みゲートには触らない。

`cloudflared` は別のComposeプロジェクト。NAS側に既に作成された `/home/kool-fox/Docker/cloudflared/docker-compose.radioflix-tunnel.yml` が永続ファイルとして存在し、元Composeと合わせたconfigのネットワーク定義が検証済みという報告がある。ただし稼働中コンテナのComposeラベルはこの追加ファイルをまだ指していない。Cloudflare Tunnelは他サービスにも使われるため、今回の目的で再作成しない。

## 読み取り専用の再作成前検査

`scripts/nas/runtime_inventory.py` は、**古いNASチェックアウトからでも単体実行できる**標準ライブラリのみのスナップショット取得ツール。Dockerの固定コンテナ5件に対する`docker container inspect`だけを実行し、現在のイメージID、公開ポートの種別、対象マウントのRO状態、既知ネットワーク、Compose参照ファイルの存在と、書き込みゲートの限定値を1つのJSONに集約する。秘密の環境値・ホストマウント元・SSH鍵・tokenマウント先・未知のDockerラベルやネットワーク名は出力しない。

2026-11-29にNAS上で実行したこの読み取り専用スナップショットでは、frontend/backend/gateway/worker/rfriends3の5件が稼働し、backend/gateway/workerのrfriends書き込み0、backend/workerのTimefree書き込み0、worker boot disabledを確認した。backendとworkerのCompose参照は、それぞれ1件の消失した一時ファイルを含む。frontendの3001番、backendの8001番、およびrfriends3の8000番は全インターフェースに公開されている（IPv4/IPv6の重複表示あり）。ここで確認したのは公開バインドであり、インターネット側からの到達性ではない。rfriends3の8000番を変更する場合は別途依存先・管理経路を調査する。スナップショットは実機に変更を加えていない。

出力にはNASの稼働構成が含まれるため、**公開IssueやPRのコメント、GitHub Actionsログに貼り付けない**。NAS管理者が確認してから非公開の作業セッションへ渡す。Docker・録音・Compose・公開経路は一切変更せず、デプロイ承認フラグも常にfalseとなる。ソースをダウンロードする場合はレビュー済みの固定コミットから取得し、SHA256を照合してから実行すること。NASに現存する古い`main`や秘密鍵を更新する必要はない。

`scripts/nas/ingress_preflight.py` は稼働中コンテナとCompose候補を照合する補助ツール。**DockerのinspectとComposeのconfigだけ**を使い、秘密値・生のCompose JSON・イメージID・ホストマウント元を標準出力へ出さない。コンテナの再作成や予約処理は実行しない。

`scripts/nas/runtime_parity.py` は**消失した一時Composeの影響を絞り込む**ため、現在稼働するbackend/workerと、NASに存在する3つの永続Composeファイルだけを比較する単体の読み取り専用診断。イメージ参照先、環境値の一致（イメージ既定値を考慮）、マウント元と読み書きモード、コマンド、主要セキュリティ設定、ネットワークを項目別にPASS/NEEDS ACTIONで示す。秘密値・実際のイメージID・マウント元は出力しない。比較結果は再作成許可を意味せず、CPU/メモリ制限、Linux権限、`tmpfs`、永続化済みの全設定・リリースとバックアップの照合を代替しない。デプロイ前には不足項目を別途検査する。

- `command_matches` と `entrypoint_matches` は、**現在稼働中のイメージに固定したと仮定**した場合に、永続Composeが現行の起動設定を再現するかを別々に示す。`image_tag_matches` が `NEEDS ACTION` なら、この仮定は現時点の永続Composeでは満たされていない。
- `command_vs_running_image` と `entrypoint_vs_running_image` は、現在のコンテナとそのイメージの既定値を `SAME` / `DIFFERENT` / `UNKNOWN` で比較する。意図した上書きも `DIFFERENT` になるため、この情報行だけでは終了コードを変えない。引数や値は表示しない。
- [Docker Composeの仕様](https://docs.docker.com/reference/compose-file/container-spec/#entrypoint)に従い、`null` と明示的な空配列は区別する。起動情報が欠けている場合は一致扱いにしない。不一致や `UNKNOWN` が残る場合、実機の起動引数を推測してComposeを復元しない。
- [Docker Engine API v1.52](https://github.com/moby/moby/blob/master/api/docs/CHANGELOG.md#v152-api-changes)では、未設定の `Cmd` / `Entrypoint` はイメージ側の `Config` から省略される。診断は有効なイメージ `Config` 内の省略だけを空の既定値として扱い、稼働コンテナ側の項目欠落や不正な型は引き続き `UNKNOWN` とする。イメージの参照先が一致するかどうかは別項目で判定する。
- `--check-live-image-pins` は、イメージ参照以外の検査がすべて一致した場合に限り、backend/workerの現行ローカルイメージIDと `pull_policy: never` を仮の上書きとして [Composeの標準入力](https://docs.docker.com/compose/how-tos/multiple-compose-files/merge/) に渡す。候補ファイルは保存せず、起動・pull・buildは行わない。合成した設定にそれ以外の差分がないことと、両方のイメージIDをローカルで参照できることを `pin_candidate_*` の4項目で示す。
- 固定候補がすべてPASSでも、元の永続設定には固定が未適用なので `image_tag_matches` は変わらず、元設定の不一致があれば終了コードは引き続き `2` になる。候補のPASSはデプロイ承認や、実際に再作成できることの保証ではない。

このスクリプトは既存のNASチェックアウトに置かず、改ざん検証済みの固定GitHubコミットから一時ファイルへ取得した場合でも、次のように呼び出せる。

```bash
(
  set -euo pipefail
  audit_file=$(mktemp /tmp/radioflix-parity.XXXXXX.py)
  trap 'rm -f "$audit_file"' EXIT
  curl -fsSL --max-time 30 \
    'https://raw.githubusercontent.com/koolfox0130/radioflix/71caa0decbf0476acdc5de6a7ab99209ce7b479a/scripts/nas/runtime_parity.py' \
    -o "$audit_file"
  printf '%s  %s\n' '5ac209b805c8a7a8f24606399300d7b03885a302c3df74f2fa7900d9eba2050e' "$audit_file" | sha256sum -c
  python3 -I "$audit_file" --root /home/kool-fox/Share/Radio/radioflix --check-live-image-pins
)
```

診断コードの実行にはDocker inspectとCompose configの参照権限が必要。出力するチェック名と結果だけを共有し、`docker inspect` や `docker compose config` の生出力・環境値は共有しない。失敗時にコンテナを再作成したり、消失した一時ファイルを推測で補ったりしない。

この手順は、NAS上で一時ファイルへ診断コードを取得する以外にファイルを書き換えない。`NEEDS ACTION` が出た場合の終了コード `2` は、構成差分などで検査が通らなかったことを表し、再作成や予約設定の変更は行われない。起動設定が `DIFFERENT` / `UNKNOWN` のときは、保存済みの一時設定や安全に限定した追加情報を確認するまで、実際の起動引数を推測しない。

NASにこのPRのファイルが**安全な方法で反映されてから**、RadioFlixのリポジトリで次を実行する。

```bash
python3 -I scripts/nas/ingress_preflight.py --root .
```

検証済みのイメージダイジェストを指定した永続Composeオーバーレイが別途用意されている場合のみ、`--image-overlay` にそのパスを指定する。現状のベースComposeにはfrontendのイメージ固定がないので、ダイジェストを指定せず検査するとイメージ検査は意図的に失敗する。

このツールはコンテナ起動、予約・Timefreeの書き込み停止、公開ポートの候補設定、Tunnelネットワーク、backend/workerの**マウント先と読み取り専用モード**、参照元Composeの存在、backend/frontendのイメージ一致を確認する。**マウント元の実体、環境の全値、Linux権限、アクティブな予約・atキュー、バックアップの復元可能性までは検証しない**。全項目PASSでもデプロイを許可しないし、無条件にコンテナを再作成してはならない。

監査用SSHはroot管理の固定コマンド専用で、この新しいPythonツールを任意に起動する権限は与えない。実機での事前検査を自動化するには、別途レビュー・承認された限定的な読み取り経路が必要。

## 本番適用の停止条件

以下のいずれかが未確認なら、**NASのコンテナ再作成はしない**。

1. 消失した一時Composeを実コンテナの設定と突き合わせ、backend/workerが参照する**すべての**Composeファイルを永続パスで再構成できている。
2. frontend/backend/worker/gatewayの稼働イメージIDと完全な設定（mountの読み書き、user、group、権限、安全フラグ、network、環境キー）を候補と比較し、意図しない差分がない。
3. frontendとbackendそれぞれの単独再作成に対して、ロールバックできるイメージとCompose構成が確保されている。既存SQLite・rfriends3所有記録・現在の`at`キューの保全計画がある。
4. `docker compose config --format json`で、最終の両サービスの`ports=[]`、frontendの`radioflix-tunnel`接続、書き込みゲート0、worker disabledを検証した。**configの全文は環境や秘密情報を含み得るため外部に貼り付けない**。
5. メンテナンス中のCloudflare経由の動作確認と、想定外停止時に元へ戻す手段を用意した。戻した後にもLANの直接APIが公開される点は意識する。

適用時はバックアップ・事前検査の後、対象サービスだけを個別に再作成して確認する。`docker compose down`、全サービス一括再作成、依存するrfriends3ジョブの停止や録音予約操作は行わない。

## 切り戻し候補の読み取り専用比較

`runtime_parity.py --check-rollback-candidate` は、現在のfrontend・backend・workerのローカルイメージIDを固定し、frontendの既存の専用トンネルを維持した **ポート閉鎖前に戻す候補** をメモリ上に合成する。Composeの全体出力で、この限定した上書き以外に差分がないことを照合する。

- 対象3サービスの起動設定・環境・マウント元とモード・主なセキュリティ設定・ネットワークと、frontend/backendの公開バインド指定を実機と比較する。別プロジェクトや別サービスとして再作成する候補は受け入れない。
- トンネルが内部bridgeで、frontendとcloudflaredのみが参加していることを固定名のinspectで照合する。Cloudflare Accessの認証や、LAN・外部からの到達性は調べない。
- backend・worker・gatewayの書き込みゲート、workerの無効起動モードは候補および実機で確認する。対象は読み取りだけで、録音予約・データ・ソケットには触れない。
- `rollback_runtime_matches` は列挙した比較に限る。CPU/メモリ制限・tmpfs等を含めた全属性の一致や、復旧ファイルの永続化、バックアップの復元可能性は未検証。実機のバックアップは開かず `backup_restore_verified: false` と報告する。どの結果でも反映・再作成を承認しない。

このモードで共有するのは検査名と結果のみ。レビュー済みの固定コミット・SHA256を照合したスクリプトを使い、元の候補と同様に実機でファイルを保存せず確認できる。

## 検証済み切り戻しオーバーレイの保存候補（NAS未実施）

`runtime_parity.py --save-rollback-overlay <絶対パス.json>` は、従来の切り戻し比較がすべて PASS の場合だけ、現行ローカルイメージの固定と既存 frontend トンネル定義を、既存チェックアウト外に保存する任意モード。管理者が書き込み先を確認し、**別途保存を承認した後**に限る。書き込み先は一時ファイル領域ではない永続ストレージ上の、実行者所有の既存 0700 ディレクトリを用意する。既存ファイル・シンボリックリンクを上書きしない。

保存されるのは補助オーバーレイのみで、環境変数の値・録音/予約データ・Compose の展開済み全文は含まない。同じディレクトリの 0600 一時ファイルを、元と同じ順序の 3 個の Compose 入力に重ね、ファイルから再描画した構成が先に照合した候補と一致した場合に、上書きせず公開する。失敗または中断時に成功が出なければ、その候補は使わない。元の Compose 入力とその作業コンテキスト、ローカルイメージを別に保持し、作業直前にも再照合する。オーバーレイだけでは復旧できない。

これは保存と読み取り検証のみ。コンテナ操作・pull・build・予約処理を実行しない。worker のローカルイメージ情報は照合用に含めるが、worker は反映・切り戻しとも操作対象外。旧 worker の固定監査条件は変更しておらず、この保存で監査が通るとは扱わない。

## 実機で確認した範囲（2026-12-04 JST）

backend・workerとも、永続Composeの起動コマンドとエントリーポイントは稼働中の設定と一致した。workerのコマンドはイメージ既定値とは異なるが、永続Composeの指定は稼働中の値と一致している。元の `image_tag_matches` は両方とも `NEEDS ACTION` のまま。実機で読み取り専用の固定候補を合成した結果、その候補では4項目すべてPASSした。イメージ指定とpull方針以外の差分はなく、両方の稼働イメージをローカル参照できた。永続ファイルの作成・変更、再作成、予約操作はしていない。

同日、切り戻しの読み取り専用モードも実機で12項目すべてPASS。復旧候補の永続化やバックアップの確認はまだ行っていない。

## 既存の予約DBバックアップの隔離検査

`scripts/nas/backup_restore_probe.py --backup-dir <保存済みバックアップのディレクトリ>` は、過去の受け入れ試験で保存した日時付き予約DBのうち最新の候補を別の一時ディレクトリにコピーし、SQLiteの整合性と予約に必要なテーブルの存在を確認する。元のDBの行・パスは表示せず、保存ファイル名から読み取った日時と合否だけを出す。ライブのDockerボリュームや録音ファイルには接続しない。ファイルの異常・ジャーナルの残存・大きさ上限・候補の重複があれば、推測で検証を続けない。

ここでPASSしても確認できるのは**保存済みのコピーを開けたことだけ**。古いバックアップは本番の切り戻しに使わない。当日の予約DBのバックアップ、rfriends3の予約キューと録音、稼働設定を復旧できることは別途確認する。本番DBへの上書きはこのツールで行わない。

### 最新の予約DBを新規に保存する場合

明示的な `--create-current-backup` のときだけ、既存のバックアップ用ディレクトリに新規ファイルを1件作る。backend/worker/gatewayが稼働し、録音関連の書き込み停止とworkerの無効起動を維持し、backendとworkerが同じ予約DB用ボリュームを参照している場合に限る。その確認は保存の直前にも繰り返す。

稼働中backendでSQLiteのオンラインバックアップを読み取り専用接続から実行し、32 MiBと実行時間の上限を設ける。別の一時領域でコピーを開き、整合性と予約テーブルを確認後に、アクセス権0600の日時付きファイルとして公開する。既存ファイルがあれば上書きしない。検査に失敗したコピーは正式なバックアップとして保存しない。予約内容や保存先のパスは出力しない。GitHubや他のサービスにDBを送らない。

NASでの新規作成は管理者がこの範囲を確認してから実行する。コンテナの起動・停止・再作成、公開ポート変更、録音ファイル・rfriends3側の予約や録音キューの変更は行わない。このモードのPASSはRadioFlixの予約DBのみで、録音とrfriends3側の保全・本番反映の承認は別工程。

## 録音・rfriends3の保全は予約DBとは別

`scripts/nas/protected_mount_probe.py` は、コンテナのマウント情報だけを読み取り、録音・Timefree・既存予約へのRadioFlix側の参照が読み取り専用であること、rfriends3の設定・予約・atキューが別々の永続バインドであること、保護対象へ追加の書き込み可能なマウントがないことを確認する。録音や予約ファイルの中身は開かず、ホストパスは表示しない。これは分離の検査であり、別媒体へのバックアップ、復元、録音の実行中・開始直前でないことは別途確認する。

切り替え中はrfriends3・gateway・worker・cloudflaredを再作成しない。rfriends3の設定・予約・キューの整合性を保った保存と、録音の保管場所・別コピーを確認してから作業時間を決める。録音のHDD上での永続化やRAIDミラーだけは、別コピーを検査した結果の代わりにしない。

既存の固定監査にはworkerの起動時Compose参照を確認する項目がある。消失済みの一時参照が残る限り、この監査が全項目PASSになると仮定しない。監査の表示を合わせるために空の設定を置いたりworkerを再作成したりせず、扱いを別途レビューしてから本番計画を確定する。

## 変更対象外のコンテナの前後照合

`scripts/nas/protected_services_witness.py` は worker・gateway・rfriends3・cloudflared の 4 件について、コンテナとイメージ、起動時刻と再起動回数、マウント、接続ネットワークを Docker inspect で読み取り、照合用のハッシュだけを出す。秘密値・マウント元・旧ファイルパス・予約データは表示しない。作業直前に記録した値を各段階と切り戻し後の `--expect <ハッシュ>` に渡し、`protected_services.unchanged` が不一致なら次の段階に進まない。2 点間の一時的な変化や予約・録音状態、ポート閉鎖や書き込みゲートを証明するものではない。

旧 worker の起動時 Compose 参照の有無は別行で表示する。前後照合が PASS でも、旧参照が消えていれば `historical_worker_compose_files_present` は NEEDS ACTION のまま。これは **前後照合を独立して判定するため** であり、既存の固定鍵・監査・本番受け入れ条件を変更しない。旧設定は、真正と確認できる当時のファイルを発見した場合のみ、内容と適用範囲を別途レビューする。発見できなければ、変更対象外に限定した独立証拠をどの監査要件として認めるか別レビューが必要で、それまでは本番を停止する。見せかけのファイルを作らない。監査を通すためだけに worker を再作成しない。

## 旧 worker のイメージ固定の来歴（2026-12-05 調査）

- 当時の端末記録で、一時Composeファイルの生成と合成結果、その後の起動とイメージの確認を照合した。上書きは backend と Timefree worker の `image` だけで、起動引数・書き込みゲート・マウントの定義は含まれていなかった。起動後の worker イメージIDは、後日の読み取り専用インベントリの値と一致した。backend のイメージIDは後日の値と異なるので、当時の2サービス用上書きを現在の切り戻しにそのまま流用しない。
- 端末記録は生成時の指定と当時の起動を裏付けるが、元ファイルのハッシュや当時のベース設定一式の保存を示すものではない。現行の監査では旧参照を引き続き `NEEDS ACTION` と扱う。旧パスへの再作成や、固定監査の変更は行わない。
- 次にレビューするのは **frontend/backend のみ** を対象とする切り替え条件。現在の実機で、永続設定と現行のローカルイメージIDを使った候補、実稼働との一致、書き込み停止、切り戻し用の永続入力を再確認する。worker など4件の前後照合は変更範囲の確認に使い、旧参照の欠落を合格に置き換えない。この文書は現行の停止条件・受け入れ条件を変更せず、別の運用判断や本番作業を承認しない。

## 段階反映と切り戻しの計画（未承認・未実施）

この計画は既存の停止条件に追加する。実行手順の承認ではない。PRのmainへのマージ、NASへの反映、予約書き込みの有効化は、それぞれ別に承認を得る。

1. **再作成なしで反映前の証拠をそろえる。** NASの既存作業ツリーは上書きしない。ステージ用と切り戻し用を別の永続パスに用意する計画を立て、同じComposeプロジェクト名・作業ディレクトリ・入力ファイル順・環境変数の入力元で、実際に使うCompose版の出力を検証する。固定候補は保存済みではないので、当日も現行イメージIDと構成を再照合する。容量・権限・バックアップの復元手段を確認し、SQLiteは使用箇所と所有サービスを特定して整合性のある方法で保全する。録音ファイル、rfriends3の予約状態、`at` キューは読み取り専用で確認する。確認結果だけを共有し、設定の生出力や予約内容は共有しない。
2. **切り戻しを先に検証する。** frontend・backendについて、反映前の公開ポート・ネットワーク・マウント・環境・起動設定を再現し、元のローカルイメージで対象サービスだけを戻せることを確認する。旧コンテナが参照する消失済みのComposeファイルや可変タグを復旧手段にしない。変更中に稼働イメージを削除しない。切り戻しはアプリ構成を戻す操作で、録音やDBの巻き戻しではない。データ異常時に古いバックアップを自動で上書き復元しない。
3. **承認後はサービス単位で進める。** 両段階の停止条件を満たしたうえで、まずfrontendのみを対象とし、依存サービスを起動・再作成せず、build/pullもしない。既存のCloudflare Tunnel・Accessを変更せず、認証後のホーム・番組表・予約一覧と3001番の直接経路閉鎖を確認する。この段階では8001番は閉じておらず、アクセス保護が完了したとは扱わない。次にbackendだけを対象として8001番を閉じ、同じ公開URLと読み取り機能を再確認する。worker・gateway・rfriends3・cloudflaredは再作成しない。外部接続の確認は管理者の端末から行い、予約登録・変更・削除は実行しない。
4. **違いがあれば先に進まない。** 本番直前の再照合で差分が出る、新しい録音ジョブが動いている、想定外の依存先がある、対象外のコンテナが変化する、Access経由の確認に失敗する、または書き込み停止を維持できない場合は次段階へ進まない。適用済みなら、その段階の対象サービスのみ検証済みの構成で戻し、読み取り確認を行う。切り戻し後は復活した公開ポートを記録する。旧構成で戻せない、または録音・予約に異常がある場合は、他コンテナを再起動したりデータを復元したりせず停止して報告する。

GitHub Actionsの隔離テストでは、実際の公開ポート削除用オーバーレイを模擬サービスに適用する。各サービスの単独再作成、内部経路、localhostの公開解除、失敗を想定した切り戻し、模擬録音とSQLiteの保全を確認する。実機のCloudflare Access・録音ファイル・予約状態は使わない。

まだ未確認なのは、frontendを含む完全な稼働設定と復旧用Compose、バックアップの復元可能性、当日の予約・録音状態。今回の固定候補PASSだけでは本番再作成に進まない。

## 受け入れ条件

- 公開URLからAccess認証を経てホーム、番組表、予約一覧が動く。
- LANからNASの`3001`、`8001`へ直接TCP接続できない。IPv4／IPv6、その他の公開ドメインとリバースプロキシ迂回路は別途検査する。
- `radioflix-tunnel`には想定した2コンテナのみが参加する。
- `restricted-audit`が14項目すべてPASSする。これはDocker内部の検査であり、外部からの到達性を完全に証明するものではない。
- 録音予約とTimefree書き込みはどちらも無効のまま。実予約・毎週録音の運用試験は別工程。

このファイルとCompose候補は**未デプロイ**。NASへアクセスするGitHubの監査SSH鍵は読み取り専用のため、デプロイ権限に転用しない。
