# jigane（地鉄）

[![CI](https://github.com/kokiTakashiki/jigane/actions/workflows/ci.yml/badge.svg)](https://github.com/kokiTakashiki/jigane/actions/workflows/ci.yml)

jigane は、コードの変更や設計書をレビューする CLI です。まず、どこに人の判断が要るかを示す「判断の地図」を、手元で LLM を使わずに作ります。次に Claude Code または Codex がレビューし、利用者が採用する指摘を選びます。

名前の地鉄は、日本刀の刀身の鋼の肌を指します。鑑賞と鑑定では、作られた時代や流派を見極める見どころとされます。

## GitHub の PR をレビューする流れ

```mermaid
flowchart LR
    subgraph github["GitHub"]
        pr["PR<br/>本文、コミット、差分"]
        bot["レビューボット"]
    end
    subgraph jigane["jigane（利用者の機械）"]
        new["jigane new pr &lt;PR の URL&gt;<br/>gh と git で読むだけ"]
        map["判断の地図<br/>jigane show<br/>LLM を使わない"]
        run["jigane run &lt;レビュー&gt; macro、micro、security<br/>選んだ CLI を起動"]
        pick["指摘を選ぶ<br/>jigane pick、hold、object"]
        out["文面を書き出す<br/>jigane export-reply、export-report"]
        new --> map --> run --> pick --> out
    end
    reviewer(["利用者"])
    subgraph provider["選択したエージェントの送信先"]
        model["Anthropic または OpenAI"]
    end
    pr -- "差分とボットのコメントを読む" --> new
    out -- "書き出した文面" --> reviewer
    reviewer -- "PR にレビューのコメントを書く" --> pr
    bot -- "指摘を PR に書き込む" --> pr
    run -- "差分と文脈" --> model
    model -- "指摘" --> run
    style jigane stroke-width:3px
```

## 導入

Python 3.12〜3.14 と Git を用意し、jigane と言語解析用の文法をインストールします。

```bash
uv tool install jigane
jigane languages fetch
```

pipx を使う場合は、1行目を `pipx install jigane` に替えます。文法の取得時には、表示された利用規約とプライバシーポリシーを確認して同意します。

### Claude Code を使う場合

Claude Code CLI 2.1.308 以降で認証を設定し、`jigane select-agent claude` を実行します。Windows では公式インストーラで `claude.exe` を導入してください。[Windows の導入手順](https://code.claude.com/docs/en/setup#install-on-native-windows)

### Codex を使う場合

macOS と Linux では、`codex login` で ChatGPT にログインし、`jigane select-agent codex` を実行します。jigane は Codex CLI に保存した ChatGPT ログインを使います。

## レビューする

どちらのエージェントでも手順は共通です。たとえば、対象の Git リポジトリで直近のコミットを `payment` という名前でレビューするには、次のコマンドを使います。

```bash
jigane new range HEAD~1..HEAD --name payment
jigane estimate payment macro
jigane run payment macro
jigane show payment macro
```

`estimate` で資料の大きさと費用を確認できます。エージェントが未選択の場合、見積もりには Claude Code の割り当てを使います。`run` は保存したエージェントを使い、端末で送信に同意してから起動します。`show` で保存済みの指摘を読みます。方針は `macro`、実装は `micro`、セキュリティは `security` を指定して、1 群ずつ実行します。モデルと effort は起動ごとの割り当てで決まります。[モデルと effort](docs/commands.md#モデルと-effort)

GitHub の PR を調べる場合は GitHub CLI（`gh`）にログインし、最初の行を `jigane new pr <PR の URL>` に替えます。設計書なら `jigane new design-doc <設計書のパス>` です。以降のコマンドでは `payment` の代わりに `new` が表示したレビューの識別子を使います。

採用する指摘を番号で選び、レポートに書き出せます。たとえば `F1` を採用する場合は、次のようにします。

```bash
jigane pick payment F1
jigane export-report payment --template report --out review.md
```

## 文書の一覧

| 知りたいこと | 文書 |
| --- | --- |
| PR・設計書のレビュー手順、更新方法 | [使い方](docs/usage.md) |
| Claude Code と Codex の設定・予算・MCP の違い | [レビュー設定の比較表](docs/usage.md#レビュー設定の違い) |
| コマンドと引数、レビューに渡す文書の設定 | [コマンド一覧](docs/commands.md#コマンド一覧)・[リポジトリの文書を渡す](docs/commands.md#リポジトリの文書を渡す) |
| 方針・実装・セキュリティで調べる内容、指摘の読み方 | [レビューの内容](docs/reviews.md) |
| 見積もりと実行後の費用 | [jigane estimate](docs/commands.md#jigane-estimate)・[jigane run](docs/commands.md#jigane-run)・[起動の回数と費用](docs/cost.md) |
| セキュリティレビューの MCP 資料とエージェント別の登録方法、静的検査の取り込み | [MCP の設定](docs/security-mcp.md)・[SARIF の取り込み](docs/sarif.md) |
| 対応する言語と追加方法 | [言語の対応範囲](docs/adding-languages.md#組み込みの対応言語)・[言語の追加](docs/adding-languages.md) |
| インストール環境と配布物の確認 | [Python の対応バージョン](docs/python-versions.md)・[配布物の検証](docs/verify-distribution.md) |

## データの送り先と利用の条件

Codex CLI はレビュー資料を OpenAI の ChatGPT バックエンドに送ります。Claude Code は自身の設定先（通常は Anthropic）に送ります。モデルの利用には各サービスの契約と規約が適用されます。jigane は個人開発の非公式ツールです。Anthropic とも OpenAI とも提携しておらず、どちらの承認も受けていません。[データの送り先](docs/data-destinations.md)・[利用規約](TERMS.ja.md)・[プライバシーポリシー](PRIVACY.ja.md)・[Claude Code の契約と利用条件](https://code.claude.com/docs/en/legal-and-compliance)
