# CTFBot

自分が管理する CTF コミュニティの Discord サーバー専用の bot。運用者は自分一人で、他のサーバーへの導入は想定しない。

機能とコマンドは `/help`（右クリックの「メッセージを翻訳」は出ない）、機能ごとの有効化条件は [.env.example](.env.example)、開発の決まりは [AGENTS.md](AGENTS.md) を見る。ここには、自分が運用で手を動かすときに必要なことだけを書く。

## 起動

```bash
uv sync --no-dev
cp .env.example .env   # 初回のみ。値を埋める
uv run --no-dev --locked --env-file .env -m ctfbot
```

- `.env` に不正な値があると起動しない。
- DB のスキーマは起動時に自動で移行する。bot より新しいバージョンの DB だと起動しない。
- 停止は SIGINT か SIGTERM で行う。どちらでも `BOT_CHANNEL_ID` に停止通知が出る。

## Discord 側の準備（作り直すとき）

1. Developer Portal の Installation で `Guild Install` を有効にし、`Install Link` を `None` にする。Bot の公開設定はオフにする。
2. `Server Members Intent` を有効にする。VC 読み上げを使うなら `Message Content Intent` も有効にする（無効のままだと起動に失敗する）。
3. OAuth2 の scope に `bot` と `applications.commands` を選び、生成された URL から招待する。
4. 下の権限を付与し、Bot のロールを募集ロール・管理者ロールより上に置く。付与状態は `/perms` で確認できる。

サーバーの権限は、`@everyone` を「チャンネルを見る」「メッセージ履歴を読む」だけにし、投稿・VC・コマンドはメンバーロールで許可する前提で作っている。

| 権限 | 用途 |
|---|---|
| View Channels / Read Message History / Send Messages / Embed Links / Add Reactions | 通知・応答・募集メッセージ |
| Send Messages in Threads / Create Public Threads / Create Private Threads / Send Voice Messages / Create Polls | archive したチャンネルでの禁止設定 |
| Manage Channels / Manage Roles | 募集・times のチャンネルとロール |
| View Audit Log | 監査ログの保存（ないと何も届かず、エラーにもならない） |
| Connect / Speak / Video | CTF 用 VC の権限設定、VC 読み上げ |

チャンネルの権限上書きに使う権限は Bot 自身も持っている必要がある。作成時はサーバー全体で、archive 時はサーバー全体か親カテゴリで持たせる。

ロールの設定:

- `ADMIN_ROLE_ID`（`/sudo` で付く管理者ロール）と `SUDOER_ROLE_ID`（`/sudo` を使えるロール）は別のロールにする。
- 管理者ロールには「サーバー管理」権限を付ける。他人の募集の終了・archive と VC 読み上げの管理操作は、この権限で判定している。
- `ALPACAHACK_MENTION_ID` にロールを指定するなら、そのロールを「メンション可」にする。
- VC 読み上げが無効（Message Content Intent なし）だと、AI チャットは bot の管理ロールへのメンションに反応しないことがある。bot 本体へのメンションは常に届く。

## 手で対応すること

- **warning ログが 1 分おきに続く**: 募集の開始通知・終了・archive が失敗し、再試行を続けている。原因は bot の権限不足、募集のチャンネルやロールを手で消した、archive カテゴリを消した、のいずれか。ログの内容に合わせて直す。
- **募集作成の途中で落ちた**: 作りかけのチャンネル・ロールが残ることがある。手動で消す。
- **bot が止まっていた**: 期限切れの sudo ロールは、復旧後に剥奪される。
- **監査ログの DB が大きくなった**: 自動削除はないので、期間を決めて手動で消す。
- **AlpacaHack の solve が全員 0 件になった**: サイト構造が変わった可能性がある。スクレイピングを直す。
- **AI チャットの利用が増えた**: `src/ctfbot/features/ai_chat.py` の `MAX_MONTHLY_REQUESTS` に 1 人あたりの月間上限を入れる（既定は無制限）。さくらの AI Engine 側の利用枠も確認する。

## 外部に出るもの（メンバーに聞かれたとき用）

- **AI チャット**: bot（か bot の管理ロール）をメンションした投稿の本文だけを、AI Engine に送る。履歴・返信先・作者・添付は送らない。質問と回答は DB にもログにも残さない。
- **翻訳**: ローカルの llama.cpp にだけ送る。本文は残さない。
- **VC 読み上げ**: ローカルの VOICEVOX にだけ送る。bot は全メッセージ本文を受け取るが、読むのは `/read join` した人の投稿だけ。本文はログに出さない。
- **AlpacaHack**: `/alpaca add` したユーザーの公開ページを見に行く。

## ローカルのコンテナ

翻訳と VC 読み上げは podman コンテナを使う。bot は必要なときに start し、使われなくなると stop する。作成と削除は自分で行う。前提は次の 3 つ。

- bot の実行ユーザーで rootless podman が動くこと。
- 常駐させるなら `loginctl enable-linger <user>` を実行しておくこと。
- bot の PATH に `podman` が通っていること。

### 翻訳（PLaMo 3 Translate）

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

`--threads` は物理コア数に合わせる。品質が足りなければ 2B / 8B に差し替える（8B Q4_K_M は約 9 GB）。ライセンスは [PLaMo Community License](https://plamo.preferredai.jp/info/plamo-community-license-ja)。

### VC 読み上げ（VOICEVOX ENGINE）

```bash
podman pull docker.io/voicevox/voicevox_engine:cpu-latest
podman create --name voicevox --restart no -p 127.0.0.1:50021:50021 docker.io/voicevox/voicevox_engine:cpu-latest
```

- ホストに ffmpeg と libopus が必要。
- ENGINE のアクセスログには本文が残り得るので、外部に公開しない。
- メモリは、VVM ごとに最長の文に合わせて膨らみ、停止まで縮まない。既定（2 VVM、上限 100 文字）で最悪約 2 GB。声を足すときは、既存の VVM に入っている声から選ぶ。
- 声を足すときは [VOICEVOX 利用規約](https://voicevox.hiroshiba.jp/term/)と各キャラクターの規約を確認する。bot は「VOICEVOX:キャラクター名」の表記しか出せないので、別の表記を求めるキャラクターは入れない。
