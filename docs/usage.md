# 想定する使い方

[README に戻る](../README.md)

jigane は、利用者の手元の機械で動きます。想定する使い方は、GitHub の PR のレビューと、設計書のレビューの二つです。どちらも、jigane が出した指摘から利用者が選び、文面を書き出すところまでを受け持ちます。PR へのコメントと設計書の直しは利用者が行い、jigane は GitHub へ書き込みません。

## GitHub の PR のレビュー

PR の情報とコードの変更差分の二つを、方針、実装、セキュリティの三つの群でレビューします。PR の情報は gh で読み、レビューボットが行に付けたコメントも取得します。コードの変更差分はリポジトリを複製して差分を git で取り出します。

方針、実装、セキュリティの三つのレビューについては、「[方針、実装、セキュリティのレビュー](reviews.md#方針実装セキュリティのレビュー)」の節を参照してください。

通常の PR のレビューでは、利用者が GitHub 上でコードの差分を読み、どこに判断が要るかを自分で探してコメントを書きます。レビューボットを使うときは、ボットが指摘を PR へ直接書き込みます。

```mermaid
flowchart LR
    subgraph github["GitHub"]
        pr["PR<br/>本文、コミット、差分"]
        bot["レビューボット"]
    end
    reviewer(["利用者"])
    pr -- "差分を読む" --> reviewer
    reviewer -- "PR にレビューのコメントを書く" --> pr
    bot -- "指摘を PR に書き込む" --> pr
```

jigane を利用すると、利用者の機械で判断の地図を作り、選んだエージェント（Claude Code または Codex）で指摘を得て、利用者が選んだ指摘を利用者が PR に書きます。通常の PR のレビューとの違いは次の三つです。

- 差分を読む前に、判断の地図が差分のどこに人の判断が要るかを示します。
- jigane の指摘は PR に書き込まれず、利用者の機械に残ります。利用者が指摘を選び、文面を書き出してから PR に書きます。
- レビューボットのコメントは jigane が読み、変更がその指摘に対応しているかを方針の群で問います。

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

## 設計書のレビュー

設計書と、同じリポジトリにあるファイルの二つを、方針、実装、セキュリティの三つの群でレビューします。設計書は、jigane を呼んだ場所の git のリポジトリの中に置きます。同じリポジトリにあるファイルは、既定では `jigane design suggest` の候補すべてを読み、`--select` で選び直せます。検証メモなどの付属の文書は、`--with` で付けたときだけ読みます。

方針、実装、セキュリティの三つのレビューについては、「[方針、実装、セキュリティのレビュー](reviews.md#方針実装セキュリティのレビュー)」の節を参照してください。

通常の設計書のレビューでは、設計書を書く人が、設計書と同じリポジトリにあるファイルを読み比べ、どこに判断が要るかを自分で探して設計書を直します。

```mermaid
flowchart LR
    subgraph repo["利用者のリポジトリ"]
        doc["設計書"]
        files["同じリポジトリにあるファイル"]
        files ~~~ doc
    end
    author(["設計書を書く人"])
    doc -- "読む" --> author
    files -- "読み比べる" --> author
    author -- "設計書を直す" --> doc
```

jigane を利用すると、利用者の機械で判断の地図を作り、選んだエージェント（Claude Code または Codex）で指摘を得て、設計書を書く人が選んだ指摘をもとに設計書を直します。通常の設計書のレビューとの違いは次の三つです。

- 読み比べるファイルの候補を、`jigane design suggest` が設計書の名指しから挙げます。
- 読む前に、判断の地図がどこに人の判断が要るかを示します。
- jigane の指摘は設計書に書き込まれず、利用者の機械に残ります。設計書を書く人が指摘を選び、文面を書き出してから設計書を直します。

```mermaid
flowchart LR
    subgraph repo["利用者のリポジトリ"]
        doc["設計書"]
        files["同じリポジトリにあるファイル"]
        files ~~~ doc
    end
    subgraph jigane["jigane（利用者の機械）"]
        new["jigane new design-doc &lt;設計書のパス&gt;<br/>読むファイルは design suggest の候補"]
        map["判断の地図<br/>jigane show<br/>LLM を使わない"]
        run["jigane run &lt;レビュー&gt; macro、micro、security<br/>選んだ CLI を起動"]
        pick["指摘を選ぶ<br/>jigane pick、hold、object"]
        out["文面を書き出す<br/>jigane export-report"]
        new --> map --> run --> pick --> out
    end
    author(["設計書を書く人"])
    subgraph provider["選択したエージェントの送信先"]
        model["Anthropic または OpenAI"]
    end
    author -- "設計書を直す" --> doc
    doc -- "読む" --> new
    files -- "読む" --> new
    out -- "書き出した文面" --> author
    run -- "設計書と文脈" --> model
    model -- "指摘" --> run
    style jigane stroke-width:3px
```

データがどこへ送られるかは「[データの送り先と利用の条件](../README.md#データの送り先と利用の条件)」の節に、gh で呼ぶコマンドは「[jigane が呼ぶ gh のコマンド](data-destinations.md#jigane-が呼ぶ-gh-のコマンド)」の節にまとめています。

## レビュー設定の違い

| 操作 | Claude Code | Codex |
| --- | --- | --- |
| 担当モデルと推論量を決める | jigane が群、レビューの形、役、設計原則に応じて選びます | 同じ規則で、Codex 用のモデルと推論量を選びます |
| 1 回の起動に予算を指定する | jigane の起動前検査で使い、Claude Code CLI にも上限を渡します | jigane の起動前検査で使います |
| セキュリティレビューで MCP を使う | Claude Code が設定ファイルを読み、サーバに接続します | Codex CLI が登録先の stdio 実行ファイルを起動します |
| `usage` で費用を確認する | Claude Code CLI が報告した USD 額を表示します | Codex CLI が報告した使用量をモデル単価で USD に換算して表示します |

セキュリティ（`security`）で参照資料を使うには、`--mcps` でサーバを選びます。レビューの実行時は、選んだサーバが発見役の起動に必須です。[MCP の登録・対応コマンド・記録](security-mcp.md)

### 1 回の起動前検査の上限

両エージェントで `run`、`estimate`、`debug prompt` に `--max-budget-usd-per-call <USD>` を渡せます。有限で 0 より大きい値を指定します。既定の基準額は、方針の図が 0.36 USD、原則が 1 回 0.04 USD、設計書の形が 0.55 USD、実装とセキュリティが 0.5 USD です。

`run` は方針の各起動と、実装・セキュリティの発見役および検証役で、入力と出力の費用見込みが起動前検査の上限に達する場合に起動を見送ります。Codex で上限を明示した場合は担当モデルの単価で照合し、省略した場合は共通の基準単価での見送りを維持します。`estimate` は同じ上限の指定で初期起動の見送りを予告し、`debug prompt` はその指定で組み立てた初期起動の本文を表示します。

Claude Code では、実装とセキュリティで最後の一往復の余裕を上限から引き、起動前検査と CLI に渡す上限に反映します。CLI が費用を確認するのは往復の合間なので、実際の費用は上限を超えることがあります。Codex の上限は jigane の起動前検査に適用され、実行中の費用も上限を超えることがあります。群全体の費用には、シャードごとの発見役や、候補に応じて実行時に決まる検証役など、複数の起動が加わります。

### 非対話で 1 群を始めるときの上限

両エージェントで `debug run <レビュー名> <群> --yes --max-usd <USD>` を使います。`--yes` はレビュー資料の送信への同意です。`--max-usd` には有限で 0 より大きい値を指定します。同じエージェント、レビュー、群、MCP の指定で `estimate` を実行すると、比較に使う群の見込みを確認できます。選んだ MCP があれば、発見役の各起動についてサーバごとに一往復分を見込みに含めます。

群の見込みが上限を超えるか、有限の金額で見積もれない場合は、エージェントの認証照会や起動の前に停止します。見込みが上限以内なら、起動ごとの既定の上限で実行します。`--max-usd` は群を始めるかどうかの事前判定にだけ使います。実行時に決まる検証や MCP から取得する資料の量などによって、実行後に記録する額は見込みや指定額を超えることがあります。

## セットアップの詳細

作業ツリーから使うときは、`make setup`（Windows は `just setup`）の最初に選択します。保存済みの選択は維持します。未選択なら `JIGANE_AGENT=claude` または `JIGANE_AGENT=codex` で指定でき、指定が無く PATH 上の対応エージェントが一種類なら自動で選びます。候補が一意に決まらない場合は端末で質問し、CI などの非対話環境では依存のセットアップを続けて後から選択できます。セットアップが導入するのは jigane の依存と文法です。

Claude Code を選ぶと、jigane は起動前に `claude --version` を確認し、2.1.308 より古い場合や版を読み取れない場合は停止します。Windows の npm 版 `claude.cmd` は JSON 引数を安全に渡せないため、公式インストーラで `claude.exe` を導入します。[Windows の導入手順](https://code.claude.com/docs/en/setup#install-on-native-windows)

Codex の対応 OS は macOS と Linux です。macOS で動作を確認した版は `0.171.0-alpha.13` です。端末とデスクトップ版のどちらから起動しても、Codex CLI に保存した ChatGPT ログインを使います。

`jigane languages fetch python swift` のように言語を指定すると、その文法だけを取得します。非対話環境では、利用規約とプライバシーポリシーを確認して `jigane languages fetch --accept-terms` を実行します。[取得時の同意と文法の照合](data-destinations.md#文法の取得)

新しい版で作ったファイルを古い版で読み込むと、jigane は停止して更新を案内します。`uv tool upgrade jigane` または `pipx upgrade jigane` で更新してください。

## 名前の由来

地鉄は、日本刀の刀身の鋼の肌を指します。鑑賞と鑑定では、作られた時代や流派を見極める見どころとされます。
