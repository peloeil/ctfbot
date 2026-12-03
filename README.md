# CTFBot

CTF コミュニティの Discord サーバーで動かしている bot。

## 起動

```bash
cp .env.example .env   # 初回のみ
uv run --no-dev --locked --env-file .env -m ctfbot
```

## Discord 側の準備

1. Developer Portal の Installation で `Guild Install` を有効にし、`Install Link` を `None` にする。bot の公開設定はオフにする。
2. `Server Members Intent` を有効にする。VC 読み上げを使うなら `Message Content Intent` も有効にする。
3. OAuth2 の scope に `bot` と `applications.commands` を選び、生成された URL から招待する。
4. 下の権限を付与し、bot のロールを募集ロール・管理者ロールより上に置く。

| 権限 | 用途 |
|---|---|
| View Channels / Read Message History / Send Messages / Embed Links / Add Reactions | 通知・応答・募集メッセージ |
| Send Messages in Threads / Create Public Threads / Create Private Threads / Send Voice Messages / Create Polls | archive したチャンネルでの禁止設定 |
| Manage Channels / Manage Roles | 募集・times のチャンネルとロール |
| View Audit Log | 監査ログの保存 |
| Connect / Speak / Video | CTF 用 VC の権限設定、VC 読み上げ |

作成時の権限はサーバー全体で、archive 時の権限はサーバー全体か親カテゴリで bot に持たせる。

### ロール

- `ADMIN_ROLE_ID` と `SUDOER_ROLE_ID` は別のロールにする。
- 管理者ロールには「サーバー管理」権限を付ける。
- `ALPACAHACK_MENTION_ID` にロールを指定するなら、そのロールを「メンション可」にする。

## 手で対応すること

- **warning ログが 1 分おきに続く**: 募集の開始通知・終了・archive が失敗している。bot の権限か、手動で消した募集のチャンネル・ロール・archive カテゴリを直す。
- **募集作成の途中で落ちた**: 作りかけのチャンネル・ロールを手動で消す。
- **監査ログの DB が大きくなった**: 期間を決めて手動で消す。
- **AlpacaHack の solve が全員 0 件になった**: サイト構造の変更に合わせてスクレイピングを直す。
- **AI チャットの利用が増えた**: `src/ctfbot/features/ai_chat.py` の `MAX_MONTHLY_REQUESTS` に 1 人あたりの月間上限を入れる。さくらの AI Engine 側の利用枠も確認する。

## 外部に送るデータ

- **AI チャット**: bot か bot の管理ロールをメンションした投稿の本文だけを、さくらの AI Engine に送る。
- **翻訳**: 本文はローカルの llama.cpp にだけ送る。
- **VC 読み上げ**: `/read join` した人の投稿の本文を、ローカルの VOICEVOX にだけ送る。
- **AlpacaHack**: `/alpaca add` したユーザーの公開ページを取得する。

## ローカルのコンテナ

翻訳と VC 読み上げのコンテナは下のコマンドで作っておく。次の 3 つが要る。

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

`--threads` は物理コア数に合わせる。品質が足りなければ 2B / 8B に差し替え、`--memory` もモデルに合わせて増やす（8B Q4_K_M は約 9 GB）。ライセンスは [PLaMo Community License](https://plamo.preferredai.jp/info/plamo-community-license-ja)。

### VC 読み上げ（VOICEVOX ENGINE）

```bash
podman pull docker.io/voicevox/voicevox_engine:cpu-latest
podman create --name voicevox --restart no -p 127.0.0.1:50021:50021 docker.io/voicevox/voicevox_engine:cpu-latest
```

- ホストに ffmpeg と libopus が必要。
- `TTS_SPEAKER_IDS` に声を加えるときは、すでに使っている VVM（声のモデルのファイル）の声から選ぶ。VVM が増えるとメモリ使用量が増える。
- 声を加えるときは [VOICEVOX 利用規約](https://voicevox.hiroshiba.jp/term/)と各キャラクターの規約を確認する。「VOICEVOX:キャラクター名」以外の表記を求めるキャラクターは入れない。
