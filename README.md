# CTFBot

CTF コミュニティの Discord サーバーで動かしている bot。

コマンドの一覧は `/help` で見られる。各機能を有効にする設定は [.env.example](.env.example)、開発の決まりは [AGENTS.md](AGENTS.md) にある。

## 起動

```bash
uv sync --no-dev
cp .env.example .env   # 初回のみ。値を埋める
uv run --no-dev --locked --env-file .env -m ctfbot
```

- `.env` に不正な値があると起動しない。
- DB のスキーマは起動時に自動で移行する。bot より新しいバージョンの DB だと起動しない。
- Ctrl+C か SIGTERM（`systemctl stop` など）で止めると、`BOT_CHANNEL_ID` に停止を通知してから終了する。

## Discord 側の準備（作り直すとき）

1. Developer Portal の Installation で `Guild Install` を有効にし、`Install Link` を `None` にする。bot の公開設定はオフにする。
2. `Server Members Intent` を有効にする。VC 読み上げを使うなら `Message Content Intent` も有効にする。有効にしないと起動しない。
3. OAuth2 の scope に `bot` と `applications.commands` を選び、生成された URL から招待する。
4. 下の権限を付与し、bot のロールを募集ロール・管理者ロールより上に置く。付与状態は `/perms` で確認できる。

サーバーの権限は、`@everyone` を「チャンネルを見る」「メッセージ履歴を読む」だけにし、投稿・VC・コマンドはメンバーロールで許可する前提で作っている。

| 権限 | 用途 |
|---|---|
| View Channels / Read Message History / Send Messages / Embed Links / Add Reactions | 通知・応答・募集メッセージ |
| Send Messages in Threads / Create Public Threads / Create Private Threads / Send Voice Messages / Create Polls | archive したチャンネルでの禁止設定 |
| Manage Channels / Manage Roles | 募集・times のチャンネルとロール |
| View Audit Log | 監査ログの保存。この権限がないと監査ログのイベントを受け取れず、エラーも出ない |
| Connect / Speak / Video | CTF 用 VC の権限設定、VC 読み上げ |

チャンネルの権限を上書きするには、その権限を bot 自身も持っている必要がある。作成時はサーバー全体で、archive 時はサーバー全体か親カテゴリで持たせる。

### ロール

- `ADMIN_ROLE_ID`（`/sudo` で付く管理者ロール）と `SUDOER_ROLE_ID`（`/sudo` を使えるロール）は別のロールにする。
- 管理者ロールには「サーバー管理」権限を付ける。他人の募集の終了・archive と VC 読み上げの管理操作は、この権限で判定している。
- `ALPACAHACK_MENTION_ID` にロールを指定するなら、そのロールを「メンション可」にする。
- VC 読み上げが無効（Message Content Intent なし）だと、AI チャットは bot の管理ロールへのメンションに反応しないことがある。bot 本体へのメンションは常に届く。

## 手で対応すること

- **warning ログが 1 分おきに続く**: 募集の開始通知・終了・archive が失敗し、再試行を続けている。原因は bot の権限不足か、募集のチャンネル・ロール・archive カテゴリを手で消したことのどちらか。ログの内容に合わせて直す。
- **募集作成の途中で落ちた**: 作りかけのチャンネル・ロールが残ることがある。手動で消す。
- **監査ログの DB が大きくなった**: 自動削除はないので、期間を決めて手動で消す。
- **AlpacaHack の solve が全員 0 件になった**: サイト構造が変わった可能性がある。スクレイピングを直す。
- **AI チャットの利用が増えた**: `src/ctfbot/features/ai_chat.py` の `MAX_MONTHLY_REQUESTS` に 1 人あたりの月間上限を入れる（既定は無制限）。さくらの AI Engine 側の利用枠も確認する。

## 外部に送るデータ

- **AI チャット**: bot か bot の管理ロールをメンションした投稿の本文だけを、さくらの AI Engine に送る。質問と回答は DB にもログにも保存しない。
- **翻訳**: 本文はローカルの llama.cpp にだけ送り、保存しない。
- **VC 読み上げ**: 本文はローカルの VOICEVOX にだけ送る。bot は全メッセージの本文を受け取るが、読み上げるのは `/read join` した人の投稿だけで、本文はログに出さない。
- **AlpacaHack**: `/alpaca add` したユーザーの公開ページを取得する。

## ローカルのコンテナ

翻訳と VC 読み上げは podman のコンテナで動かす。bot は必要になったらコンテナを start し、しばらく使われなければ stop する。コンテナの作成と削除は手で行う。動かすには次の 3 つが要る。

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
- ENGINE のアクセスログには本文が残ることがあるので、外部に公開しない。
- メモリ使用量は、VVM（声のモデルのファイル）ごとにそれまで読み上げた文の最大長に応じて増え、止めるまで減らない。既定の設定（2 VVM、上限 100 文字）で最大約 2 GB になる。`TTS_SPEAKER_IDS` に声を加えるときは、すでに使っている VVM に入っている声から選ぶ。
- 声を加えるときは [VOICEVOX 利用規約](https://voicevox.hiroshiba.jp/term/)と各キャラクターの規約を確認する。bot は「VOICEVOX:キャラクター名」の表記しか出せないので、別の表記を求めるキャラクターは入れない。
