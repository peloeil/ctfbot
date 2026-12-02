# CTFBot

単一の CTF コミュニティ向け Discord bot。参加者募集、CTF 情報通知、チャンネル作成、期限付き管理者ロールなどを扱う。

開発時の制約と検証手順は [AGENTS.md](AGENTS.md) にある。挙動の詳細はコードとテスト、変更理由はコミットログを参照する。

## 機能

| 機能 | コマンド / 動作 | 有効になる条件 |
|---|---|---|
| CTF 募集 | `/ctfteam open・list・close・archive`、✅ リアクションで参加、自動終了・archive | `CTFTEAM_*` の 3 ID |
| CTFtime | `/ctftime`、月曜のイベント通知 | 通知は `CTFTIME_CHANNEL_ID` |
| AlpacaHack | `/alpaca add・del・list・daily・solve`、Daily 問題通知、日曜の solve 集計 | 通知は `ALPACAHACK_CHANNEL_ID` |
| times | `/times create` | `TIMES_CATEGORY_ID` |
| ユーティリティ | `/help`、`/perms`、`/roll` | 常時 |
| 一時昇格 | `/sudo`、`/unsudo`、期限切れロールの自動剥奪 | `ADMIN_ROLE_ID` と `SUDOER_ROLE_ID` |
| 監査ログ | Discord の監査ログを DB に保存し、管理者の操作を通知 | 常時（通知は `BOT_CHANNEL_ID`） |
| AI チャット | bot をメンションした投稿に返信 | `AI_CHAT_API_KEY` |
| 翻訳 | `/translate`、メッセージの右クリック「メッセージを翻訳」 | `TRANSLATE_API_URL` |
| VC 読み上げ | `/read join・leave・skip・stop・ban・unban・members・voice`、VC テキストチャットを VOICEVOX で読み上げ | `TTS_VOICEVOX_URL` |

`BOT_CHANNEL_ID` には、コマンド実行ログ、管理者操作の通知、sudo の自動剥奪、接続・停止を通知する。

## セットアップ

Python のバージョンは [.python-version](.python-version)、依存条件は [pyproject.toml](pyproject.toml) を参照する。

```bash
uv sync
cp .env.example .env
```

`.env` に `DISCORD_TOKEN` と `GUILD_ID` を設定し、使う機能の ID を追加する。各変数の意味と制約は [.env.example](.env.example) のコメントにある。不正な値があると bot は起動しない。

Discord 側の準備が済んだら、運用者が起動する。本番用の依存同期には `uv sync --no-dev` を使う。

```bash
uv run --no-dev --locked --env-file .env -m ctfbot
```

起動時に DB のスキーマを自動で移行する。bot が作っていない DB や、bot より新しいバージョンの DB を指定すると起動しない。

### Discord の準備

1. Developer Portal の Installation で `Guild Install` を有効にし、`Install Link` を `None` にする。
2. OAuth2 の scope に `bot` と `applications.commands` を選び、生成された URL から対象サーバーへ招待する。bot は 1 サーバー専用で、DM のコマンドには対応しない。
3. Bot の公開設定をオフにし、`Server Members Intent` を有効にする。VC 読み上げを使う場合は `Message Content Intent` も有効にする（TTS 有効時に Portal 側で無効だと起動に失敗する）。
4. 下記の権限を付与し、Bot のロールを操作対象のロール（募集ロール・管理者ロール）より上に置く。招待後は `/perms` で付与状態を確認できる。

サーバーの権限は、`@everyone` を「チャンネルを見る」「メッセージ履歴を読む」だけにし、投稿・VC 参加・コマンド利用はメンバーロールで許可する前提で作っている。メンバーロールは、既存メンバーの知り合いであることを確認してから手動で付与する。

#### 必要な Bot 権限

全機能を使う場合、Bot に以下の実効権限が必要。`@everyone` から継承できる権限は重ねて付与しなくてよい。

| Discord の表示名 | 用途 |
|---|---|
| View Channels | 対象チャンネルの閲覧、VC 読み上げ対象のテキストチャットの受信 |
| Read Message History | 募集メッセージの取得、AI の元投稿への返信 |
| Send Messages | 募集・通知・応答、AI の返信 |
| Send Messages in Threads | スレッド内での応答、archive 時の投稿禁止設定 |
| Create Public Threads / Create Private Threads | archive 時のスレッド作成禁止設定 |
| Send Voice Messages | archive 時のボイスメッセージ禁止設定 |
| Create Polls | archive 時の投票作成禁止設定 |
| Embed Links | CTFtime・AlpacaHack・募集一覧の Embed |
| Add Reactions | 募集メッセージへの ✅ |
| Manage Channels | チャンネルの作成・移動・削除 |
| Manage Roles | ロールの作成・付与・剥奪・削除、チャンネル権限の設定 |
| View Audit Log | 監査ログイベントの受信 |
| Connect / Speak | CTF 用 VC の権限設定、VC 読み上げの接続と再生 |
| Video | CTF 用 VC の配信許可の設定 |

チャンネルの権限上書きに使う権限は、Bot 自身も持っている必要がある。チャンネル作成時はサーバー全体で、archive 時はサーバー全体か親カテゴリで持たせる（[チャンネル作成](https://docs.discord.com/developers/resources/guild#create-guild-channel)、[チャンネル変更](https://docs.discord.com/developers/resources/channel#modify-channel)）。

## 機能ごとの運用

### CTF 募集

- 投稿先チャンネル、CTF 用カテゴリ、archive 先カテゴリを用意し、`CTFTEAM_*` の 3 ID をすべて設定する。投稿先チャンネルはカテゴリの外にあってもよい。
- 終了した募集は 30 日後に自動で archive される。archive したチャンネルは全員が閲覧できる読み取り専用になり、募集ロールは削除される。
- ✅ を外してもロールは外れない。抜けたい人のロールは手動で外す。
- Discord 側の操作が権限不足などで失敗すると、1 分ごとに warning ログを出して再試行し続ける。ログが続くときは bot の権限を直す。
- 募集作成の途中で bot が落ちるなどして、チャンネルやロールが残った場合は手動で削除する。

### 一時昇格（sudo）

- 付与する管理者ロール（`ADMIN_ROLE_ID`）と、`/sudo` を実行できる sudoer ロール（`SUDOER_ROLE_ID`）を別々に用意する。
- 自動剥奪の対象は bot が `/sudo` で付与したロールだけ。手動で付けた管理者ロールには触れない。管理者ロールを常に持つメンバーは `/sudo` を使えない。
- bot の停止中や剥奪に失敗している間は、期限を過ぎてもロールが残る。復旧後に再試行される。

### 監査ログ

- 「監査ログを表示」権限がないと Discord がイベントを送らず、何も保存されない（エラーにもならない）。
- 保存するのは bot の稼働中に届いたエントリだけで、過去分は取り込まない。自動削除はないので、必要なら手動で削除する。
- `ADMIN_ROLE_ID` を持つメンバーの操作を通知する。ロールの有無はイベントを処理した時点で判定するので、操作の直後に `/unsudo` すると通知されない。

### CTFtime・AlpacaHack

- CTFtime は公開 API を `CTFTIME_USER_AGENT` で呼ぶ。AlpacaHack は `/alpaca add` で登録したユーザーの公開ページと Daily ページをスクレイピングする。
- AlpacaHack のサイト構造が変わると、エラーにならず solve 0 件として表示されることがある。
- 週次の solve 集計は日曜の `ALPACAHACK_SOLVE_TIME` に送るので、それ以降の solve は含まれない（`/alpaca solve` では見られる）。

### AI チャット

サーバー内で bot、または bot の管理ロール（参加時に Discord が作る同名のロール）を本文中でメンションすると、その投稿を OpenAI 互換のチャット補完 API に送って返信する。既定の接続先はさくらの AI Engine。

- 外部に送るのは、bot と管理ロールのメンションを除いた投稿本文だけ。本文中の他のメンションはそのまま送る。チャンネル履歴・返信先・作者情報・添付・埋め込み・スタンプは送らない。秘密情報は投稿しないよう周知する。
- 質問と回答は DB にもログにも残さない。記録するのは利用者ごとの月間利用回数と、回答時のメッセージ ID・利用者・チャンネルだけ。
- 1 人あたりの月間上限は `src/ctfbot/features/ai_chat.py` の `MAX_MONTHLY_REQUESTS` で切り替える（既定は無制限）。bot 側の上限はサービスの無償枠を保証しないので、契約プランと利用枠も確認する。
- Message Content Intent は不要。ただし管理ロールへのメンションは免除の対象と保証されていない。intent が無効な構成（TTS 無効時）では、反応しないことがある（[Discord の説明](https://docs.discord.com/developers/gateway/you-might-not-need-a-privileged-intent)）。

### 翻訳

結果は実行者にだけ表示する。本文はローカルの llama.cpp サーバーにだけ送り、DB にもログにも残さない（ログには文字数だけ残る）。

PLaMo 3 Translate 0.8B（GGUF Q4_K_M）を llama.cpp サーバーの podman コンテナで動かす。bot は最初の要求でコンテナを start し、最後の利用から 5 分で stop する。作成と削除は運用者が行う。モデルのライセンスは [PLaMo Community License](https://plamo.preferredai.jp/info/plamo-community-license-ja)（法人の商用利用は登録か契約が必要）。

```bash
mkdir -p ~/.local/share/plamo-3-translate
curl -L -o ~/.local/share/plamo-3-translate/plamo-3-translate-0.8b-Q4_K_M.gguf \
  https://huggingface.co/pfnet/plamo-3-translate-0.8b-GGUF/resolve/main/plamo-3-translate-0.8b-Q4_K_M.gguf
podman create --name plamo-translate --memory=2g \
  -p 127.0.0.1:8080:8080 \
  -v "$HOME/.local/share/plamo-3-translate:/models:ro" \
  ghcr.io/ggml-org/llama.cpp:server \
  --model /models/plamo-3-translate-0.8b-Q4_K_M.gguf \
  --host 0.0.0.0 --port 8080 \
  --ctx-size 4096 --threads 12 --parallel 1 --no-webui
```

`--threads` は物理コア数に合わせる。`--memory=2g` は、デスクトップと同居するときにメモリを使いすぎないための上限。品質を上げたい場合は `--model` を 2B / 8B に差し替える（8B Q4_K_M は約 9 GB）。

### VC 読み上げ

- 有効にすると、bot は guild の全メッセージ本文を受け取る。読み上げるのは、VC テキストチャットで `/read join` した人の投稿だけ。入室通知では、opt-in していない人の表示名も読む。ログに本文や表示名は出さない。
- VOICEVOX は本文をクエリ文字列で受け取るので、ENGINE やリバースプロキシのアクセスログに本文が残り得る。同じホストで動かし、外部に公開しない。
- ホストに ffmpeg と libopus が必要（ないと起動時に error ログを出し、`/read join` を断る）。

ENGINE は podman コンテナで動かす。bot は必要なときに `podman start` し、未使用が 300 秒続いたら `podman stop` する。コンテナの作成・削除・イメージ操作はしないので、事前に作っておく。

```bash
podman pull docker.io/voicevox/voicevox_engine:cpu-latest
podman create --name voicevox --restart no -p 127.0.0.1:50021:50021 docker.io/voicevox/voicevox_engine:cpu-latest
```

- `--restart no` にするのは、ホストの再起動で、使っていない ENGINE が起動しないようにするため。
- bot の実行ユーザーで rootless podman が動き（`/etc/subuid`・`/etc/subgid`）、そのユーザーでコンテナを作る。docker は docker グループが root 相当になるので使わない。
- 常駐させるなら `loginctl enable-linger <user>` を実行する（ログアウトでコンテナが止まるのを防ぐ）。bot プロセスの PATH に `podman` を通す。

**メモリ**: ENGINE は声のモデルを VVM ファイル単位で読み込み、停止まで解放しない。推論用のメモリは、VVM ごとに「それまでに合成した最も長い文」に合わせて膨らみ、縮まない。1 VVM あたりの RSS は 60 文字で約 0.6 GB、120 文字で約 1.1 GB、200 文字で約 2.2 GB（ENGINE 0.26.0 cpu の実測）。既定のプール（2 VVM、上限 100 文字）では最悪で約 2 GB になる。声を足すときは、なるべく既存の VVM に入っている声を選ぶ。

**クレジット**: [VOICEVOX 利用規約](https://voicevox.hiroshiba.jp/term/)に従い、bot が「VOICEVOX:キャラクター名」の表記を自動で生成して応答に出す。`TTS_SPEAKER_IDS` に声を足すときは各キャラクターの規約を確認し、別の表記を求めるキャラクター（例: もち子さん）は入れない。

## 接続・停止の通知

初回の接続時に接続通知を送る（再接続では送らない）。停止通知は Ctrl+C（SIGINT）で止めたときだけ送り、SIGTERM などでは送らない。
