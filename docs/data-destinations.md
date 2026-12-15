# データの送り先

[README に戻る](../README.md)

jigane が外へ送る相手の一覧です。ここに無い相手へ、jigane が自分で接続することはありません。

`jigane run` と `jigane debug run` は、保存したエージェントの CLI を起動して、差分、PR の本文とレビューボットのコメント、図や表、周辺のファイルなどを送ります。`estimate` と `debug prompt` は手元で資料を組み立てます。認証と送信先はエージェントによって異なります。

## 送り先

| ホスト | 送るもの | 時機 | 口 |
| --- | --- | --- | --- |
| `github.com` | gh と git の取得の要求（ref と commit の SHA）と、gh と git の認証。文法の配布物の取得の要求 | `jigane new pr`、`jigane refresh`（gh と git）。`jigane languages fetch`（文法） | gh、git、tree-sitter-language-pack |
| `api.github.com` | リポジトリと PR の番号、gh の認証 | `jigane new pr`、`jigane refresh` | gh |
| `release-assets.githubusercontent.com` | 文法の配布物の取得の要求 | `jigane languages fetch` | tree-sitter-language-pack |
| （Claude Code が決める。通常は Anthropic） | レビュー資料、検証資料、出力スキーマ、Claude Code が読み取った資料 | `run` の端末同意後、または `debug run` の `--yes` による同意と上限照合後の各起動 | `claude -p` |
| `chatgpt.com` | レビュー資料、検証資料、出力スキーマ、許可した読み取りで得た資料 | `run` の端末同意後、または `debug run` の `--yes` による同意と上限照合後に、保存済みの ChatGPT ログインを確認できたとき | `codex exec` |
| （利用者が選ぶ MCP サーバ） | 資料の参照要求とサーバの道具への問い。取得した資料はレビュー資料と同じ送信先へ送ります | セキュリティの群で `--mcps <名前>` を指定した発見役の起動 | 選んだ CLI に登録したサーバ |

ホストの列が括弧で始まる行は、ホスト名を持ちません。送り先が jigane の外（claude の設定や利用者の MCP の設定）で決まるためです。

gh と git が `github.com` へ送るのは取得の要求と認証で、レビュー対象のコードは受け取るだけです。gh が呼ぶコマンドは「[jigane が呼ぶ gh のコマンド](#jigane-が呼ぶ-gh-のコマンド)」の節にあります。gh は `GH_HOST=github.com` に固定され、`GH_REPO` は渡されません。

文法の取得は `jigane languages fetch` のときだけです。レビューの実行のときには取得しません。

## Claude Code のレビュー

jigane は `claude -p` の標準入力にレビュー資料を渡します。認証とモデル API の接続先は Claude Code が扱います。Claude Code に保存したログインや、jigane を起動する環境に設定した `ANTHROPIC_API_KEY`、`CLAUDE_CODE_OAUTH_TOKEN` を利用できます。`ANTHROPIC_BASE_URL` は Claude Code に渡り、モデル API の接続先の設定に使われます。学習への利用とデータの保持期間は、接続先のサービスと契約・設定に従います。[Claude Code の認証](https://code.claude.com/docs/en/authentication)・[Claude Code のデータの扱い](https://code.claude.com/docs/en/data-usage)

Claude Code 2.1.308 では、作業ディレクトリのパスと OS を含む環境の節と、ログイン中のアカウントのメールアドレスが要求に加わることを確認しました。API キーで認証する場合もこの情報が加わります。観測条件と、jigane が渡す資料の一覧はセキュリティの方針に記載しています。[レビューの入力と Claude Code](../SECURITY.md#レビューの入力と-claude-code)

## Codex のレビュー

macOS と Linux では、`codex login` で ChatGPT にログインし、`jigane select-agent codex` で選択します。jigane はモデルへの送信前に `codex login status` で保存済みの ChatGPT ログインを確認します。`codex exec` には、接続先として ChatGPT の Codex バックエンド（`https://chatgpt.com/backend-api/codex`）、通信形式として `responses` を設定します。親環境の `OPENAI_API_KEY`、`OPENAI_BASE_URL`、プロキシ変数は Codex CLI に引き継ぎません。[Codex の認証](https://learn.chatgpt.com/docs/auth)

Codex を一時ディレクトリで起動します。追加のファイル読み取りを許す役には、jigane が内部の読み取り専用 MCP を用意し、対象の作業木に範囲を絞って資料を渡します。この読み取り経路は、利用者が `--mcps` で選ぶ参照サーバとは別に設定します。読み取り専用サンドボックスを選び、シェル、画像読み取り、サブエージェント、プラグイン、Web 検索を無効にします。利用者の設定ファイルと追加ルールを読み込まず、セッションを永続化しない設定で起動します。jigane はレビューの結果と実行の記録を通常のデータの置き場に保存します。

Codex のホームに `.env`、`AGENTS.md`、`AGENTS.override.md` のいずれかがある場合は、資料を送る前に停止します。Codex CLI がその環境設定や追加指示をレビューに持ち込むのを防ぐためです。既存の設定を使い分ける場合は、専用の `CODEX_HOME` を指定して `codex login` し、同じ環境で `jigane run` または `jigane debug run` を実行できます。

モデルと推論設定は起動の役で決まります。[モデルと effort](commands.md#モデルと-effort)

セキュリティの群で MCP を指定すると、Codex CLI は発見役で選んだローカルの stdio サーバを必須として起動します。選んだサーバの道具は個別の承認なしで使われ、取得した資料は同じ ChatGPT バックエンドへ送られます。[MCP の設定](security-mcp.md#codex-cli-に実行ファイルを渡す)

端末での同意と、非対話実行の `--yes --max-usd <額>` の条件はコマンドの説明を参照してください。[jigane run](commands.md#jigane-run)・[jigane debug](commands.md#jigane-debug)

報告された使用量はモデル別の公開 API 単価で USD に換算し、`cost_source: usage_priced` で記録します。応答モデルの報告があれば要求モデルと照合し、使用量が足りない場合は `unreported` を記録します。不明な費用を含む合計は `null` です。契約に基づく請求額は OpenAI 側で確認してください。

## 組織の管理フック

Claude Code の Team・Enterprise または Codex の組織ログインを確認できたとき、レビューの実行前に管理フックの案内を表示します。管理フックが動く場合、選んだ CLI から組織が指定した送信先にレビュー資料が渡ることがあります。管理フックの配布状況や接続先は案内に含まれません。 ログイン種別を照会できなかったときは、従来の送信前の表示になります。Codex のレビュー起動ではフックを無効にする設定を渡しますが、組織の管理設定で有効にできます。[Claude Code のサーバー管理設定](https://code.claude.com/docs/en/server-managed-settings)・[Codex の管理フック](https://learn.chatgpt.com/docs/hooks#managed-hooks-in-local-codex)

## 付随の送信

Claude Code は、プロンプトのほかに、使用の統計、誤りの報告、自動の更新の確かめ、機能の旗の取得などを送ることがあります。jigane は、起動する claude の環境に `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` を入れ、これらを止めます。利用者の環境に同じ変数が別の値で入っていても、jigane は 1 に上書きします。モデル API の送り先は次の節の環境変数で差し替えられます。MCP を指定した場合は選択したサーバへの接続も発生します。

## 環境変数による差し替え

次の変数は、該当する処理に利用者の環境の値が渡ります。

- `ANTHROPIC_BASE_URL`：claude の送り先
- `HTTPS_PROXY` などのプロキシの変数：claude、gh、git、文法の取得の接続
- `OTEL_*`：claude の OpenTelemetry の送り先
- `TREE_SITTER_LANGUAGE_PACK_MANIFEST_URL`：文法の取得先

Claude Code の子の環境から GitHub の資格情報を表す変数（`GH_TOKEN`、`GITHUB_TOKEN`、`GH_ENTERPRISE_TOKEN`、`GITHUB_ENTERPRISE_TOKEN`）を除きます。MCP を指定した場合も、Claude Code が引き継いだ環境で MCP 設定中の環境変数を解決します。

## ユーザーの設定ファイル

`~/.claude/settings.json` の `env` は、jigane が起動する claude には効きません。jigane は claude を `--restricted` で起動し、ユーザー、プロジェクト、ローカルの設定ファイルを読ませないためです。環境変数で送り先や付随の送信を変えるには、jigane を起動するシェルの環境に設定します。

## jigane が呼ぶ gh のコマンド

gh は利用者の認証で書き込みもできますが、jigane は読むだけで、書き込みません。呼ぶ形は次の三つに限り、コードの許可リストに合わない gh は起動する前にエラーにします。問い合わせ先は、環境変数 GH_HOST の値によらず github.com に固定し、GH_REPO は渡しません。

PR の情報を読みます。`jigane new pr` と、PR のレビューの `jigane refresh` が呼びます。

```bash
gh pr view <番号> -R <owner>/<repo> --json number,url,title,body,baseRefOid,headRefOid,author
```

リポジトリを複製します。`jigane new pr` と、PR のレビューの `jigane refresh` が、データの置き場にそのリポジトリのキャッシュが無いときに呼びます。

```bash
gh repo clone <owner>/<repo> <置き場> -- --bare --filter=blob:none
```

レビューボットのコメントを読みます。`jigane new pr` と、PR の先端のコミットが進んだときの PR のレビューの `jigane refresh` が呼びます。

```bash
gh api --method GET --paginate --slurp repos/<owner>/<repo>/pulls/<番号>/comments
```

このコマンドが読むのは、PR の行に付いたコメント（インラインコメント）だけです。このうち背景に入れるのは、レビューボットが書いた、行に付いたスレッドの先頭のコメントです。レビューボットとは、GitHub が Bot と示すアカウントと、`.jigane.toml` の `bots` に書いたアカウントです。本文は先頭の 2000 文字までを入れます。次のものは背景に入れません。

- スレッドへの返信。作者がボットの指摘に答えた返信（採否とその理由）も入りません。
- ファイル単位のコメントと、行を持たないコメント。
- 人が書いたインラインコメント。
- PR の会話のコメント（`gh pr comment` で書くもの）と、レビューの本文。このコマンドでは読みません。

## 文法の取得

言語の文法は `jigane languages fetch` のときに GitHub のリリースから取得し、記録した sha256 と照合します。レビューの実行のときには取得しません。取得する言語は名前で選べ、送り先は選んでも変わりません。取得の前の同意は「[導入](../README.md#導入)」の節に書いています。追加の言語の文法も、プラグインが宣言したパックの版と sha256 に合わなければ読み込みません。

文法の sha256 の記録がある platform は次のとおりです。

- `linux-aarch64`
- `linux-x86_64`
- `macos-arm64`
- `macos-x86_64`
- `windows-aarch64`
- `windows-x86_64`

記録の無い platform では照合できないため、組み込みの文法を読み込まずに止めます。その platform への対応は Issue で知らせてください。

文法は利用者の手元で取得します。各文法のライセンスは次のとおりです。文法の共有ライブラリは tree-sitter-language-pack 1.22.1（MIT、[LICENSE](https://github.com/xberg-io/tree-sitter-language-pack/blob/v1.22.1/LICENSE)）が配り、各文法の元の版は、そのタグ v1.22.1 の `crates/ts-pack-core/language_definitions.json` の `rev` に従います。共有ライブラリがその版から作られたことは、ビルドを再現しては確かめていません。

| 言語 | リポジトリ | 版（コミット） | ライセンス | LICENSE |
|---|---|---|---|---|
| python | [tree-sitter/tree-sitter-python](https://github.com/tree-sitter/tree-sitter-python) | `26855eabccb1` | MIT | [LICENSE](https://github.com/tree-sitter/tree-sitter-python/blob/26855eabccb19c6abf499fbc5b8dc7cc9ab8bc64/LICENSE) |
| java | [tree-sitter/tree-sitter-java](https://github.com/tree-sitter/tree-sitter-java) | `e10607b45ff7` | MIT | [LICENSE](https://github.com/tree-sitter/tree-sitter-java/blob/e10607b45ff745f5f876bfa3e94fbcc6b44bdc11/LICENSE) |
| swift | [alex-pinkus/tree-sitter-swift](https://github.com/alex-pinkus/tree-sitter-swift) | `d36d45270eae` | MIT | [LICENSE](https://github.com/alex-pinkus/tree-sitter-swift/blob/d36d45270eae98b197cb6d8f133ae43e3586b83c/LICENSE) |
| csharp | [tree-sitter/tree-sitter-c-sharp](https://github.com/tree-sitter/tree-sitter-c-sharp) | `8c0abe0b84a3` | MIT | [LICENSE](https://github.com/tree-sitter/tree-sitter-c-sharp/blob/8c0abe0b84a3681d3e6852ce2e2a1eecb4f731c5/LICENSE) |
| kotlin | [fwcd/tree-sitter-kotlin](https://github.com/fwcd/tree-sitter-kotlin) | `1852ea17b7f6` | MIT | [LICENSE](https://github.com/fwcd/tree-sitter-kotlin/blob/1852ea17b7f60fb3f9d84e0b1555d56b46b39fb1/LICENSE) |

この一覧の元の記録は [docs/grammar-licenses.json](grammar-licenses.json) です。配布物には同梱しません。pack の版と許可するライセンスとの一致は、試験が確かめます。
