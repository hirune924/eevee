# Eevee の研究設計を見直した根拠

[ドキュメント一覧](../README.md) · 2026年12月15日 · [改訂後の設計](../research.md) · [改修前の探索戦略](research-strategy.md)

**今回の判断基準は、別の仕組みを足したときに、次の委任で初めてできることがあるか。** 例えば、まだ試していない有力な方法を選ぶには、調査の空白を見せる必要がある。一方、その空白を地図とWikiの両方で管理する必要はない。

<a id="sources"></a>

## 1. 参考プロジェクトで次の仕事に使われる情報

2026年12月15日に、前回と同じ固定版の7プロジェクトで、記録の書き手、次に読む箇所、選択への使われ方を再確認した。コードによる処理とAgentへの指示を分けて比較した。以下は該当経路の静的な読解で、実行性能の比較ではない。

| プロジェクトと該当箇所 | 何を書き、次にどう使うか | Eeveeでの採否 |
|---|---|---|
| Arbor [階層の指示](https://github.com/RUC-NLPIR/Arbor/blob/a633f56f2601387402194481e846e3375e822afa/src/coordinator/prompts.py#L478-L495)・[発案](https://github.com/RUC-NLPIR/Arbor/blob/a633f56f2601387402194481e846e3375e822afa/src/skills/idea_drafting.md#L39-L135)・[集約](https://github.com/RUC-NLPIR/Arbor/blob/a633f56f2601387402194481e846e3375e822afa/src/coordinator/tools/tree_ops.py#L564-L633)・[次の委任](https://github.com/RUC-NLPIR/Arbor/blob/a633f56f2601387402194481e846e3375e822afa/src/coordinator/tools/executor_run.py#L412-L427) | Coordinatorは上位に異なる戦略を置く。子の知見から祖先ごとにLLMで要約し、次のExecutorに祖先の知見を渡す | 上位に広い解法を置く。全祖先の文章を更新する処理は採らず、集計と重要な見立ての改訂を分ける |
| AIDE [Journal](https://github.com/WecoAI/aideml/blob/b39bb0e145e7785bcbc29e1b5d123f01d8f04c2c/aide/journal.py#L216-L239)・[発案と改善](https://github.com/WecoAI/aideml/blob/b39bb0e145e7785bcbc29e1b5d123f01d8f04c2c/aide/agent.py#L274-L317) | 動作したノードの計画・分析・評価値から読み出し時に要約を組み立て、発案・改善の入力にする | 試行から概要を作る。失敗や未判定も残し、毎回全件は送らない |
| AI Scientist v2 [要約](https://github.com/SakanaAI/AI-Scientist-v2/blob/e248f3b4cc49bf583d675087da232282754b1bdc/ai_scientist/treesearch/journal.py#L504-L548)・[並列作業への受け渡し](https://github.com/SakanaAI/AI-Scientist-v2/blob/e248f3b4cc49bf583d675087da232282754b1bdc/ai_scientist/treesearch/parallel_agent.py#L2070-L2139) | 動作した実験とバグのある実験を分けてLLMで要約し、後続の作業に渡す | 障害は修復に使う。独立した要約作成工程を重ねない |
| AI Scientist v3 [改訂条件の指示](https://github.com/SakanaAI/AI-Scientist-v3/blob/044f49632a10f5732af11d825e4eb27525e6200d/src/agents/skills/memory-log/SKILL.md#L61-L75)・[保存](https://github.com/SakanaAI/AI-Scientist-v3/blob/044f49632a10f5732af11d825e4eb27525e6200d/src/agents/skills/memory-log/scripts/append_memory.py#L350-L405)・[発案への入力](https://github.com/SakanaAI/AI-Scientist-v3/blob/044f49632a10f5732af11d825e4eb27525e6200d/src/prompts/idea.md#L36-L45) | 追記する記憶と改訂する結論を区別し、矛盾・分類追加・推奨の逆転・条件の変化で結論を直す。次の発案に自分と他の担当の結論を渡す | 改訂する条件を地図に使う。別の結論集や担当ごとの長期記憶は増やさない |
| CORAL [調査範囲の指示](https://github.com/Human-Agent-Society/CORAL/blob/0123dfb939b35228cf2c1fde224cd0561e727408/coral/template/skills/deep-research/SKILL.md#L30-L50)・[統合指示](https://github.com/Human-Agent-Society/CORAL/blob/0123dfb939b35228cf2c1fde224cd0561e727408/coral/hub/prompts/consolidate.md#L18-L38)・[方向転換](https://github.com/Human-Agent-Society/CORAL/blob/0123dfb939b35228cf2c1fde224cd0561e727408/coral/hub/prompts/pivot.md#L13-L35)・[グラフ生成](https://github.com/Human-Agent-Society/CORAL/blob/0123dfb939b35228cf2c1fde224cd0561e727408/coral/hub/notes.py#L598-L673) | 共有ノートで調査の穴と反証を整理し、停滞時に未着手の有力案を探すよう指示。ノートのリンクからグラフを作るコードもある | 未調査の問いを地図に残し、次の比較で拾う。分散した担当者のための索引、横断ノート、別の未解決一覧、グラフは導入しない |
| SwarmResearch [Shepherdの指示](https://github.com/SwarmResearch/SwarmResearch/blob/cfdcb71c85ed16e05536a8fce083b075a5e17b3c/.codex/skills/swarmresearch/SKILL.md#L24-L54)・[Explorerの指示](https://github.com/SwarmResearch/SwarmResearch/blob/cfdcb71c85ed16e05536a8fce083b075a5e17b3c/.codex/skills/swarmresearch-explorer/SKILL.md#L18-L35)・[Optimizerの指示](https://github.com/SwarmResearch/SwarmResearch/blob/cfdcb71c85ed16e05536a8fce083b075a5e17b3c/.codex/skills/swarmresearch-optimizer/SKILL.md#L17-L42) | 指揮側が親・担当・渡す文脈を選ぶ。担当は枝の事実を読み、自分で手法を決め、結果を残す | 独立発案と深掘りで初期情報を変える。閲覧制限、固定反復、各枝の別ファイルへの再記入は採らない |
| ShinkaEvolve [親選択の一方式](https://github.com/SakanaAI/ShinkaEvolve/blob/9de6a24642f91367ed25af3b3b91619610bbe28d/shinka/database/parents.py#L359-L415)・[推奨の生成](https://github.com/SakanaAI/ShinkaEvolve/blob/9de6a24642f91367ed25af3b3b91619610bbe28d/shinka/core/summarizer.py#L215-L285)・[入力への追加](https://github.com/SakanaAI/ShinkaEvolve/blob/9de6a24642f91367ed25af3b3b91619610bbe28d/shinka/core/sampler.py#L110-L134) | 成績と子の数から親の選択確率を求める方式がある。別経路で過去の結果から推奨案を作り、条件付きでプロンプトに加える | 投資の集中を判断材料にする。親の抽選、別の推薦器、全課題に共通のスコアは採らない |

補足として、[ScienceClawの成果物](https://github.com/lamm-mit/scienceclaw/blob/ef321293bc76c7d86119957e422ac55bd06bf4e2/artifacts/artifact.py#L511-L562) のハッシュと親参照、[MLE-benchの採点](https://github.com/openai/mle-bench/blob/3f3a50b15ed3a7362562dd3153bae373dde8f4d5/mlebench/grade.py#L52-L96) の提出物と採点結果の区別も確認した。Eeveeは既存の成果物管理と評価器を使う。

論文・記事からは [Inventa](https://arxiv.org/abs/2611.21847) の共有前の検証、[Google Co-Scientist](https://arxiv.org/html/2502.18864v1#S3.SS3.SSS6) の批評に共通する論点、[EviGraph](https://arxiv.org/abs/2608.04738) の根拠の弱い場所の特定、[Cursorの運用報告](https://cursor.com/blog/scaling-agents) の統合担当を減らした経験を参照した。これらは設計を点検する観点で、各方式のAgentやグラフを追加する根拠にはしていない。

### 同じ情報をどこで二度書いていたか

| 重なり | 現行の処理または前案 | 採用する境界 |
|---|---|---|
| 調査範囲と知識 | 地図の未解決点、親の要約、前案のWikiと結論集 | 現在の見立てを地図の該当箇所に集め、試行と出典を引用する |
| 選択と発注 | [判断の理由](../../eevee/research/strategy.py#L50-L61) と [委任の理由](../../eevee/research/engine.py#L146-L184) | 委任時に一度書く。既存判断を使う場合は版を指定する |
| 次に試したいこと | [Executorの提案とCoordinatorのレビュー](../../eevee/research/prompts.py) に加え、次の戦略判断を記録 | 提案と採用を区別する。既出の提案は引用でき、採用時だけ実行に結ぶ |
| 調査の発注 | Coordinatorの判断、集中時と応答終了時の自動委任 | 選択はCoordinatorに集める。サービスは候補・重複・未送達・処理の停止を知らせる |
| 投資状況 | [study_overview](../../eevee/research/context.py) と [Strategy.view](../../eevee/research/strategy.py) が別々に作業量を集計 | 同じ試行データを一度集計し、解法別とコードの起点別に切り替える |

**残すべき違いもある。** 仮説が表す予想とExecutorが実際に選んだ方法は異なり得る。自己報告と独立評価、観測とその解釈、他の担当からの提案と採用判断は突き合わせる価値がある。これらは出所を保つ。

## 2. 実際の記録から分かったこと

<a id="titanic"></a>

### 既存の地図から漏れた解法を選べるか

Titanic p3.8（`623d1661c5b740228f8f9873fcf07f24`）では、独立探索を始める際に基準診断・同行依存・個人モデル・特徴表現・汎化の5方向が既に渡っていた。独立担当が公開した計画は役割別混合、切符接頭辞、同行集団の重み付けへ移った。いずれも既存の個人予測に関わる。これは入力と計画の記録であり、初期情報が原因だったとは断定できない。p3.9では分野を先に考える指示が追加されており、同じ挙動が続くかは別途検証する。

このランの診断で、同行者を参照できない層は誤りの **174/232件（75%）** を占めた。同時に、当該層は評価対象の **997/1,426件（約70%）** を占める。誤り率は参照なしで約17.5%、参照ありで約13.5%。713人を再分割した延べ件数で、独立した1,426人ではない。

この差から直ちに「個人モデルに追加投資すれば多くの誤りを直せる」とは言えない。別モデルで入れ替わる誤り、既存の入力で区別できない事例、関係の定義を変えると参照できる事例を分けたい。例えば保存済みの予測があれば対応を比較し、誤りが共通なら別の情報表現・問題設定や関連研究の調査を優先候補に戻す。誤りが補完的なら組み合わせも比較する。これはレビュー上の対案であり、Titanic専用の選択規則にはしない。

試行「個人リスクの平滑効果を比較」では、判断 `smooth-personal-risk` の `reason` と試行の `reason` が共に、174件の誤り、平滑化とカテゴリ学習の比較、依存確認や学習費用を説明している。試行側には並行実験との違いもある。次版では判断本文を参照し、委任固有の条件だけ足せるようにする。

### 途中の知見が既に判断に使われていた

同じランの保存済みイベントを追った。位置はSQLiteの `events.seq`。

| 位置 | 記録 | 復元に必要なもの |
|---|---|---|
| 266 | 独立担当の計画第2版の変更理由に、基準1,194件に対して役割別1,190件、役割・等級別1,191件との記述 | 試行 `0595e828…` の計画第2版。Executorの暫定報告 |
| 379 | Coordinatorがこの数値を引用し、別の担当が提案した同機構の再実行を保留 | 判断 `subgroup-mixture-proposal` の根拠。正式報告待ちは別途記録されていた |
| 429 | 計画第3版に移り、直前の切符接頭辞の比較を記載 | 最新版だけから第2版の数値を復元できない |
| 510 / 511 / 513 | 独立担当が中断、研究が一時停止、別担当の中断記録が到着 | 最終報告・独立評価がない状態を保つ。一時停止時点より後の結果も再開時に拾う |

計画履歴は現行版にも残る。欠けているのは、その版への明示的な参照である。当時の判断は別担当の試行を `evidence`、独立担当の試行を `depends_on` に持つ。試行IDからどの計画の何を信じたかまでは確定できない。暫定報告は重複回避の理由にできるが、手法の効果を確定する根拠には昇格させない。

### 長期探索では記録の手間も評価対象になる

旧Titanic p3.6（`27822289fffe40cb9ae26c9df5165824`）では試行106件のうち105件が完了。完了時点で別の試行が委任済みかつ未決着だったものが83件あった。並行性は例外処理に回せない。

- `hypothesis.summarized` は238回、うちルートが93回。これは要約の保存イベント数で、専用のモデル呼び出し回数ではない。全祖先に毎回手書きの更新を求める前に、直近の差分と参照だけで同じ判断ができるか比較する。
- 今回は同じランで `synthesis_history` と現行の `synthesis` を合わせ、要約の版ごとに `evidence` の試行IDを重複除去した。238版で延べ843件、異なる試行IDは104件。例えば「六つの分割で繰り返す誤判定を調査」は2ノードの計17版に登場した。繰り返し参照される価値と、本文を毎回手で書く必要性は別に考える。この集計から無駄な要約の件数は推定できない。
- セッションIDのある88件を委任順に並べ、保存された `context` を同じ形式のJSONに変換した。文字数の中央値は最初の10件で13,157、最後の10件で約53,809。トークン数やp3.9の費用を示す値ではない。現在の [context.py](../../eevee/research/context.py) は既に短縮しているので、改訂後の比較基準はp3.9とする。
- 調査方法は読み取り専用。並行の判定は、他試行の `attempt.queued` より後、同試行の `observation_revision` より前に当該完了があること。文字数は `json.dumps(context, ensure_ascii=False, separators=(',', ':'))` の長さ。

<a id="cases"></a>

## 3. 改修前のコードで再現した境界条件

[既存テストの課題と一時ストア](../../tests/test_experiment_plans.py) を使い、外部Agentを起動せずに確認した。以下はp3.9の挙動で、初案の実装結果ではない。

| 操作 | 観測した挙動 | 次版で確かめること |
|---|---|---|
| 3分野・3解法を登録して仮説を作らず比較 | [compare_hypotheses](../../eevee/research/engine.py) の仮説は0件。戦略概要には分野がある | 仮説ゼロでも候補から調査を委任できる。比較のための架空の実験を作らない |
| 2分野に作業を配り、全解法の前提を同じ文にする | [decision_context](../../eevee/research/strategy.py) は注意を出すが、分野数を見る `independent_gap` は独立調査を自動提案しない | 分野数にかかわらず、共通前提を外す対案を比較に入れる。常に自動実行する必要はない |
| 未検討の提案9件を同時に登録 | 戦略概要は先頭6件。残りも記録にはある | 順番を変えても、後から届いた反証や有力案が未読のまま埋もれない |
| A・B待ちの判断を、両方の完了後にAだけ引用して更新 | [Strategy.view](../../eevee/research/strategy.py) の `new_results` が2件から0件に。Bは全体の未レビュー一覧には残る | 判断ごとにどの結果を検討したかが分かる。Bを別の判断で使っても元の判断の未検討は残る |
| 祖先要約の後に子のレビューを訂正 | [tree.py](../../eevee/research/tree.py) の `has_new_observations` は偽のまま。新観測の有無だけでは訂正が分からない | 訂正の影響を受ける要約を古いと表示。単なる表記修正で無関係な再実験を発生させない |
| 解法直下に作った仮説を別解法から参照 | [SolutionMap.mount](../../eevee/research/solution_map.py) では元の親が残る。別解法の判断による割り当ては拒否された | 相互参照と主所属の変更を明示的に区別する。分野をまたぐ比較も同じ仮説IDで委任できる |
| 調査済みの研究で、模擬Coordinatorが分野を追加し、次のターンで解法と判断を登録して委任前に応答を返す | [coordinate](../../eevee/research/engine.py) は両方の変更を保存したが、試行数が変わらないまま再判断が終わり、2ターン目の後に `incomplete` になった | 計画から委任へ進む途中と、作業をまったく選べなかった状態を区別する。地図の書き換えだけを繰り返すループにも入らない |

### 単純な規則でどこまで足りるか

メモリ上で規則だけを検査した。判断の意味と依存は手で与えたため、Agentが自発的に発見できるかは未検証。

1. **未レビュー**は、結果の版から対応するレビュー済みの版を差し引く。p3.6のイベントを順に読むと、12828で第76試行、12840でなし、13185で第77試行、13267で第78試行、13277でなし、最終位置で第105・106試行が残った。最終状態は保存済みの未レビュー一覧と一致した。
2. **再検討**は、各判断に届いた変更から、その判断で検討した変更を差し引く。A・B待ちとA・C待ちの二つの判断で、前者だけがAを処理した例を試した。A・B・Cの全6到着順で、前者にB、後者にA・Cが残った。各時点で検討済みの参照をJSONに保存して読み戻しても結果は同じだった。Aの訂正版を入力すると、両方に新版が残り、Aと無関係な判断には影響しなかった。実サービスの再起動試験は別途必要になる。
3. **波及**は、確定した参照の逆引きで始められる。同じ前提に二つの枝が明示的に依存すれば両方に届く。別名で結ばれていない場合は片方にしか届かなかった。[同期処理の例](../research.md#examples) では共通IDを最初から与えている。二つの枝が同じ前提に依存するとAgentが自力で気付けるかは未検証。

## 4. 採用しなかった案と残るリスク

| 案 | 長所 | 見送る理由 |
|---|---|---|
| 試行履歴とルート要約だけ | 更新が少ない | まだ一度も実験していない分野が見えにくい。上位で問題設定を疑う場所が必要 |
| 地図と独立したMarkdownの研究Wiki | ネイティブのファイル操作や横断検索が容易 | 実験レビュー、地図の解釈、Wikiの結論のどれを直すか曖昧になる。独立した作業コピーへの同期も必要 |
| 主張と関係を管理する知識グラフ | 大量の依存をたどり、訂正の影響先を絞れる | 最も難しいのは同じ前提に気付くこと。関係を正しく登録できると仮定するだけでは解決しない |
| 戦略書を独立させる | 将来の意図をまとめて読める | 実際の委任とずれやすい。まずは選んだ問い、保留理由、見直し条件、進行中の計画を同時に読めるようにする |

採用案でも、同じ誤りを繰り返す原因が別名で表現されていれば見落とし得る。地図に載った見立てに全員が引きずられる危険もある。独立した初稿や反例を次の比較に入れ、その後の委任が本当に変わるかを確認する。未登録の依存を自動発見できるとは仮定しない。

[最初の確認](../research.md#delivery) は序盤の実課題で行う。新設計を実Agentで動かした結果はまだない。

## 5. P4で確認した範囲

[結合テスト](../../tests/test_research_wiki.py) と [既存の計画共有テスト](../../tests/test_experiment_plans.py) で、仮説のない地図からの比較、未検討案の続き、複数の判断の結果待ち、途中計画の版、訂正前後の参照、主所属の変更、送信前の停止と再開を検査した。模擬Coordinatorが分野の登録、判断、委任を別々の応答で行えること、文面だけを繰り返し直しても自動委任しないことも確認対象にした。

一時台帳で動くビューアーでは、二つの枝が進行中の地図、根拠の訂正表示、引用時と現在のレビュー、試行詳細と仮説木への移動を確認した。これらの確認から、実モデルが有力な解法に投資できるようになったかは判断できない。
