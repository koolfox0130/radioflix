# RadioFlix: NAS接続の承認付き自動化（読み取り専用・第1段階）

## 目的と現状

RadioFlixのビルド・テスト・PR作成はGitHub側で進められるが、クラウドの開発環境からNASのプライベートアドレスに直接SSH接続する経路はない。手作業で長いNASコマンドを繰り返さずに済むよう、GitHub-hosted runnerがTailscale経由でNASへ到達できるかを検証する。

`.github/workflows/nas-connectivity.yml` は **手動起動・`main`限定・指定GitHubユーザー限定**。実行対象は公開リポジトリのPRではなく、GitHub-hosted Ubuntu runnerのみ。NAS上ではコマンドを実行しない。Tailscaleへの一時参加、対象ノードへのping、NASのTCP/22ポート接続確認だけを行う。SSHログイン、Docker操作、ポート閉鎖、バックアップ、予約登録、録音書き込み、デプロイは行わない。

`radioflix-nas-readonly` GitHub Environmentが未設定、接続情報が欠けている、または明示的なarm値がない場合、Tailscaleへ接続する前に失敗する。**workflowの`environment:`記載だけでは承認ルールが有効にならない**。Environmentの保護ルールは、GitHubの管理画面で別途設定・確認すること。

## 初回のみ必要な管理者設定

1. [GitHub Environment設定](https://github.com/koolfox0130/radioflix/settings/environments)で`radioflix-nas-readonly`を作成し、必須レビュアー、`main`のみのデプロイブランチ制限を設定する。単独管理者運用の場合は、起動者自身のレビューを禁止すると承認できなくなる点に注意。保護ルールを保存した後に初めて下記のarm値を設定する。
2. [Tailscale管理画面](https://login.tailscale.com/admin/settings/trust-credentials)でGitHub Actions用の専用フェデレーション（OIDC）IDを用意する。issuerはGitHub ActionsのOIDC発行元、subjectは対象リポジトリとGitHub Environmentに限定する。例：`repo:koolfox0130/radioflix:environment:radioflix-nas-readonly`。許可するタグは`tag:radioflix-ci`、スコープは接続に必要な最小限（`auth_keys`）に絞る。
3. Tailscaleアクセス制御で、`tag:radioflix-ci`から**対象NASへのTCP/22だけ**を許可する。全ノード・全ポートへの許可は作らない。NASのTailscaleコンテナからホストSSHに到達できるかは未検証であり、TCP/22の確認が失敗したら構成調査が必要。
4. GitHub Environmentの**Variables**に次の4項目を登録する。値はチャットやPR本文へ貼らない。

   | Name | Value |
   | --- | --- |
   | `RADIOFLIX_TS_OIDC_CLIENT_ID` | TailscaleのフェデレーションIDのクライアントID |
   | `RADIOFLIX_TS_OIDC_AUDIENCE` | そのIDに設定したaudience |
   | `RADIOFLIX_NAS_TAILSCALE_IP` | NASのTailscale IPv4（`100.64.0.0/10`内） |
   | `RADIOFLIX_NAS_READONLY_ARMED` | 保護ルールを確認した**後**に`reviewed` |

5. このPRをレビュー・マージした後、[GitHub Actions](https://github.com/koolfox0130/radioflix/actions)で`NAS connectivity preflight (read-only)`を選び、`main`から手動起動する。Environmentのレビュアーが実行を承認してからネットワーク検査が始まる。実行結果はActionsのログとJob summaryに表示される。

Tailscale公式資料：[GitHub Action](https://tailscale.com/docs/integrations/github/github-action)、[Workload identity federation](https://tailscale.com/docs/features/workload-identity-federation)。GitHub公式資料：[Deployment environments](https://docs.github.com/en/actions/concepts/workflows-and-actions/deployment-environments)。

## セキュリティ境界と次の段階

- 認証はGitHub OIDCに基づくTailscaleの短命なIDを使用し、長期的なTailscale auth keyやNASパスワードをGitHubに保存しない。クライアントIDとaudienceは秘密鍵ではないが、ここでは環境変数として管理する。
- `workflow_dispatch`以外では起動しない。`main`以外、指定したGitHubユーザー以外はジョブを実行しない。公開PRのコードをNAS上のself-hosted runnerで実行しない。
- 例のTailscaleルールは最小権限の設計案であり、実際のACL・OIDCクレーム・Environment保護状態は今回確認できていない。これらが整うまで`RADIOFLIX_NAS_READONLY_ARMED`を設定しない。
- TCP/22の到達成功はSSH認証の成功や安全な本番デプロイを意味しない。次の段階では、専用の制約付きSSH認証、NASホスト鍵の固定、実機Compose差分、イメージ固定、バックアップ・切り戻し、承認付きデプロイを別途実装・試験する。
- NASの一時Composeファイル2件が欠落したままで、frontend/backendの直接公開ポートも残っている。現状のバックエンド／Timefreeワーカーをこのワークフローで再作成しない。
- `RFRIENDS_ENABLE_WRITES=0`、`RADIOFLIX_TIMEFREE_ENABLE_WRITES=0`、Timefree起動無効の安全境界を維持する。録音予約の書き込み有効化と実予約試験は別承認とする。

この文書やPRだけでは、本番NASへの操作権限やデプロイ承認を与えない。
