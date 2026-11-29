# RadioFlix の承認付きNASデプロイに向けた準備

## この段階で実行できること

`release-preflight.yml` は、成功済みの `main` のCIが発行したイメージを **SHA256ダイジェストで指定**し、予定のCompose構成が予約・Timefreeの書き込みを無効化していることを検証する。GitHub-hosted runnerで実行し、NASやrfriends3には接続しない。現時点では **デプロイできることを意味しない**。

検証対象となるComposeの順序は次のとおり。並び順は安全設定の優先順位に関係する。

1. `docker-compose.yml`（現行基本構成）
2. `docker-compose.rfriends.yml`（DBとGateway）
3. `docker-compose.timefree-disabled.yml`（Timefreeワーカー停止、読み取り専用）
4. `docker-compose.release.yml`（backend/frontendのイメージ固定、予約ゲート0）

リリース用overlayは `build` の定義やNASのボリューム設定を削除しない。実際にデプロイする段階では、どの既存Composeが有効かをNAS実機で確定し、`--no-build --no-deps` などで **backendとfrontendだけ**を対象にし、rfriends-gateway、timefree-worker、rfriends3を意図せず再作成しない方式を別途検証する。

## GitHub Actionsからの読み取り専用プリフライト

1. [Actions > CI](https://github.com/koolfox0130/radioflix/actions/workflows/ci.yml) で、`main` の `image-publish` が成功した実行の **Run ID** と40桁の **commit SHA** を控える。
2. [Release preflight](https://github.com/koolfox0130/radioflix/actions/workflows/release-preflight.yml) を開き、`Run workflow` からブランチ `main` を選ぶ。
3. `release_sha` に40桁のSHA、`ci_run_id` に該当実行番号を入力する。
4. 完了後、`radioflix-preflight-<SHA>` アーティファクトの `release-plan.json` を確認する。`ready_for_deployment` は `false`、`deployment_performed` も `false` であり、未解決の本番確認事項が記録される。

初回発行を参照する入力例（ローカルにGitHub CLIがある場合）:

```bash
gh workflow run release-preflight.yml --repo koolfox0130/radioflix --ref main \
  -f release_sha=1c6d103167b062ed9fdda08aebad6db63bc349f7 \
  -f ci_run_id=46213842270
```

このジョブは次を検証する。

- 入力の実行IDが `main` の成功済み `push` CIに属し、SHAと一致すること。
- ダウンロードした `release-images.json` に余分なフィールドがなく、backend/frontendが正しいGHCRリポジトリの `@sha256:...` 参照であること。
- Composeでbackend/frontendにそのdigest参照が入り、Gateway/Timefreeワーカーを含む4サービス構成であること。
- 予約とTimefreeの書き込みゲートが0、Timefreeの起動モードがdisabledで、録音・所有記録・Timefreeの読み取りマウントが維持されること。Gatewayの外部ポート公開がないこと。

CIの成功やGHCRへの発行だけでは、NASがGHCRを読み取れること、現在のComposeと一致すること、Cloudflare Accessに迂回経路がないことは保証されない。`release-plan.json` に資格情報・NASの環境変数・DB内容は含めない。

## NAS実機で確定する項目（読み取りのみ、別作業）

1. `docker compose ls` と各稼働コンテナのComposeラベルから、本番で用いているファイル、project名、設定済みoverride、イメージIDを記録する。Gitのファイルと同じだと推測しない。
2. backend/frontend/Gateway/Timefreeワーカーのマウント、ネットワーク、ポート、ゲート（`RFRIENDS_ENABLE_WRITES` と `RADIOFLIX_TIMEFREE_ENABLE_WRITES`）の有効値を確認する。トークン、Secret、全環境変数、atジョブ本文は出力しない。
3. NASからGHCRの2イメージを読めるか、アクセス権と認証方法を確認する。パッケージが非公開なら読み取り専用の資格情報をNASの保護されたストアで扱い、GitやActionsログには書かない。
4. `radioflix.kool-fox.com` のCloudflare Accessを通さない直IP・公開ポート・別ホスト経由で、予約APIを読めないことを外部回線とLANから確認する。基本Composeには `8001:8000` / `3001:3000` があるため、アクセス制御を確認しないまま書き込みを有効にしない。
5. SQLiteの整合性を保つオンラインバックアップと `rsv/.radioflix/` の所有記録をセットで保全し、atキューの識別子と照合する。単純なDBファイルの稼働中コピーや、予約ディレクトリの無差別上書きを復旧手順にしない。
6. 固定イメージでのCompose差分、バックアップからの隔離復元、read-onlyヘルスチェック、再起動、旧ダイジェストへの切り戻しを **隔離環境** で試す。旧バックエンドで新DBが読めることも確認する。

実機確認コマンド例（情報の閲覧だけ。秘密値は表示しない）:

```bash
docker compose ls
docker ps --format 'table {{.Names}}\t{{.Status}}\t{{.Image}}\t{{.Ports}}'

for container in radioflix-backend radioflix-rfriends-gateway-1 radioflix-timefree-worker-1; do
  printf '\n=== %s ===\n' "$container"
  docker inspect --format '{{.Image}}' "$container"
  docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$container" |
    grep -E '^(RFRIENDS_ENABLE_WRITES|RADIOFLIX_TIMEFREE_ENABLE_WRITES|RADIOFLIX_TIMEFREE_BOOT_MODE)=' || true
done
```

## 将来の本番デプロイ実装（今回未実装）

- GitHub Environment `radioflix-production` に `main` ブランチ制限と必須レビュアー、保護ルールのバイパス禁止を設定する。Environmentの名前をworkflowに書くだけでは承認ルールは自動設定されない。
- GitHub-hosted runnerからTailscale経由でNASへ接続する構成を検討する（OIDC federationとアクセス範囲を最小化する）。公開リポジトリにNASのself-hosted runnerを登録しない。接続経路と認証情報は本番専用の承認済みジョブにだけ与える。
- workflowを手動起動に限定し、同時実行を抑止する。preflight完了後、SQLite・所有記録のバックアップと現在のatキュー照合に失敗したら反映しない。
- 指定ダイジェストで対象サービスだけを更新し、読み取りAPI・画面・サービスを確認する。異常時は以前の固定イメージに戻す。DB復元が必要なら所有記録/atジョブの対応確認後に別の承認を取る。
- `RFRIENDS_ENABLE_WRITES=0`、`RADIOFLIX_TIMEFREE_ENABLE_WRITES=0` はデプロイ後も維持し、予約書き込み有効化や実録音は **別承認** にする。

実機での予約安全性と復旧は [rfriends3本番確認手順](rfriends-reservations-production.md) も参照。
