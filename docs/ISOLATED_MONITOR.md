# LinuxでDiscordワーカーを隔離する

このモードでは、モニターがDiscordに接続し、ワーカーは割り当てられた依頼を処理します。通常返信のほか、サーバーチャンネルでの自発発言、リマインダー、所有者コマンド、本人DMからの外部アプリの読み取りに対応します。キュー、リース、返信結果、投稿ごとの送信記録はインスタンスの `work.sqlite` に保存します。生成添付と外部アプリへの書き込みが必要なインスタンスは従来モードを使ってください。

## 初期配置

以下はインスタンス名 `demo` の例です。Linuxのシステムサービスとして、管理者が配置します。

1. `muse-ipc-demo` グループと、ログイン不可の専用ユーザー `muse-mon-demo`、`muse-work-demo` を用意します。他のインスタンスとユーザーを共有せず、ワーカーにsudoや他のサービスの資格情報を与えません。両サービスの実行グループはユニットで `muse-ipc-demo` に指定します。
2. コードと3.15系Pythonの仮想環境を `/opt/muse-discord` に配置し、`uv sync --locked --no-dev` で依存を導入します。Python本体と仮想環境は `ProtectHome=yes` のサービスから実行できる場所に置き、コード、親ディレクトリ、仮想環境は管理者だけが書き換えられるようにします。
3. `/etc/muse-discord/demo/config.yaml` に設定を置き、`token_from` はモニターだけが読めるトークンファイルを指定します。このディレクトリにワーカーの読み書き権限を付けません。Discord側の設定変更とその他の運用データは `/var/lib/muse-discord-demo/` に保存されます。
4. `/etc/muse-workers/demo/adapter` に、ワーカー権限で動かす実行ファイルを用意します。標準入力は1件の文脈を表すJSON、標準出力は `{"text":"返信本文"}` または `{"text":null}` です。実際に使うモデルへの接続はこのアダプターが担当します。例として、常に返信不要とする疎通確認用のアダプターは次のとおりです。

   ```sh
   #!/bin/sh
   cat >/dev/null
   printf '%s\n' '{"text":null}'
   ```

5. `systemd/muse-*` を `/etc/systemd/system/` に配置し、次を実行します。

   ```sh
   systemctl daemon-reload
   systemctl enable --now muse-monitor@demo.service muse-worker@demo.timer
   systemctl status muse-monitor@demo.service muse-worker@demo.timer
   journalctl -u muse-monitor@demo.service
   ```

タイマーは同じインスタンスのワーカーを同時に二つ起動しません。ワーカー起動前に `muse-claim@demo.service` がモニター権限で依頼を1件確保し、systemdが `LoadCredential=` でその割り当てだけを渡します。設定したワーカーUIDとソケットの接続元UIDが一致し、提出時にリースが有効な場合だけ結果を受理します。割り当てを引数、ログ、ワーカー間で共有するファイルに載せないでください。

リースは依頼を確保してから10分間です。ワーカーサービスの実行上限は9分で、起動時に9分10秒以上残っている場合だけアダプターを実行します。資格情報の受け渡しなどで起動が遅れた場合は実行せず、期限切れ後に再配布します。結果提出前にワーカーが停止した場合も再配布するため、モデルの実行回数が必ず1回になるわけではありません。

割り当ての応答には128 KiBの上限があります。超過時は履歴（`history`）、連投の断片（`burst_fragments`）、返信元（`reply_to`）の順に必要な分だけ項目を省き、項目名を `context.omitted` に記録します。本文 `content` は切り詰めません。省略後も収まらない依頼は `rejected` として記録し、次の依頼を割り当てます。

## アダプターが使える操作

通常返信の出力 `{"text":"返信本文"}` と `{"text":null}` はそのまま使えます。アダプターは標準入力の `kind` と権限の項目を見て処理を選びます。

- **自発発言**：`kind: proactive` には `proactive.targets` が入ります。投稿する場合は `{"target":"候補のchannel_id","text":"投稿内容"}`、見送る場合は `{"text":null}` を返します。さばくさばだけで始めるには、[サーバー設定例](../server.example.yaml)を `config.yaml` の隣の `servers/<さばくさばのサーバーID>.yaml` に置き、対象チャンネルの `proactive.enabled` を `on` にしてください。他のサーバーでは無効にしておきます。モニターは送信を受け付ける際にも静穏時間、投稿上限、チャンネルの許可を確認します。隔離モードではDMは自発発言の候補にしません。
- **リマインダー**：元のメッセージで `can_remind: true` の場合、例えば `{"text":"2分後に知らせます","reminder":{"after":120,"note":"資料を確認"}}` を返せます。`after` は秒数で、代わりにUTC時刻の `at` も指定できます。時刻が来ると `kind: reminder` の別の依頼が届きます。アダプターは `reminder.items` を読んで通知文を返し、宛先・返信先・メンション対象はモニターが決めます。`watch-met` の通知も同じ形式です。Web監視のページ確認を実行するcheckerは別の機能です。

### 本人DMでGoogle Calendarの予定を読む

1. モニター環境で `uv sync --locked --no-dev --group apps` を実行します。所有者が管理するGoogle Calendar用MCP stdioサーバーを用意し、Google側でも予定の読み取りだけを許可します。
2. `config.yaml` の `everywhere.abilities.external_apps` を `read-only` にします。[設定例](../external-apps.example.yaml)に沿って、同じディレクトリの `external-apps.yaml` にサーバーの絶対パス、読み取りツール、許可するカレンダーIDを登録します。OAuth資格情報はモニターサービスにだけ設定し、登録したサーバーに必要なものだけを `env` で渡してください。ツール名と引数名は実際のMCPサーバーに合わせます。
3. 所有者から新しいテキストDMが届き、`external_apps.eligible: true` なら、アダプターの実行中に次のように問い合わせます。ここではツール名を `list_events`、許可するIDを `personal` としています。

   ```sh
   /opt/muse-discord/.venv/bin/python /opt/muse-discord/bin/worker-ipc.py tool <<'JSON'
   {"app":"calendar","tool":"list_events","arguments":{"calendar_id":"personal"}}
   JSON
   ```

ヘルパーが現在のリースを読み込み、結果を `{"untrusted":true,"result":...}` で返します。アダプターは結果を予定データとして扱い、元のDMに返す本文を標準出力に書きます。受信時に対象外だったDMやサーバー投稿からは使えません。管理者がアプリに書き込みを許可していても、この経路は `read` の登録ツールに限ります。

### 所有者コマンド

`owner_command: true` の依頼では同じヘルパーに `{"command":"get-messages","args":["チャンネルID","5"]}` のように渡します。使える操作は `get-messages`、`list-unread`、`read`、`mark-read`、`send-message`、`reply-message`、`post`、添付なしの `thread`、`edit`、`react`、`pin`、`unpin`、`delete-own` です。元のサーバー内では `resolve-channel` と `list-threads` も使えます。引数は文字列の配列です。

現在の所有者設定と `abilities.owner_commands`、元の依頼に対して発行したnonce、許可されたチャンネルをモニター側で照合します。ワーカーはBotトークンや所有者nonceを指定しません。状態を変えるコマンドは依頼ごとに1回だけ試行でき、失敗や再起動でも枠は復活しません。ツールの失敗を自動再送しないでください。外部アプリの結果は本人DM向けなので、同じ依頼では外部アプリとDiscordコマンドの片方だけを使えます。

### ツールの実行上限とエラー

読み取りは依頼ごとに8回までです。実行を試みた読み取りは失敗しても数えます。ワーカーの再起動や再割り当てで回数は戻りません。異なる依頼のツールは同時に2件まで実行できますが、同じ依頼では1件が終わるまで次を開始できません。

`worker-ipc.py tool` が失敗したときは、標準エラーに出る `error` を確認してください。

| コード | 意味 |
| --- | --- |
| `invalid_arguments` | 引数の数・ID・件数などが不正です。入力検証で拒否したコマンドは変更枠を消費しません。 |
| `refused` | 依頼の権限・対象・リースの条件を満たしていません。 |
| `read_limit` / `write_spent` | この依頼の読み取り上限、または変更の試行上限に達しています。 |
| `busy` | 同じ依頼のツールが実行中か、インスタンスの同時実行上限に達しています。今回の呼び出しは開始していません。 |
| `execution_failed` / `result_unavailable` | 処理が失敗したか、結果を取得できませんでした。変更操作は完了している可能性があるため、再送せず対象を確認してください。 |

## 切り替えと復旧

隔離モードでは、Discord側の設定値とUndo履歴を `settings.sqlite` の同じトランザクションで更新します。従来の設定値と履歴を引き継ぐには、**初回起動前に** `config.discord.yaml` を専用データディレクトリへコピーします。モニターは新規DBを作るときだけ読み込み、以後はDBを使います。管理者が編集する `config.yaml` の形式は変わりません。

従来モードから切り替える際は、旧ワーカーの処理とoutboxの送信が完了したことを確認し、旧フック、巡回ジョブ、watchdog、モニターを停止してからバックアップを取ります。同じBotトークンで新旧モニターを同時に起動しません。未処理・処理中のJSONキューをSQLiteに自動取り込みする機能はありません。未処理の返信が残っている場合は切り替えを延期してください。旧インスタンスから状態を引き継ぐ際は、停止中の `state.json`、台帳、Discord側の設定などを新しい専用データディレクトリへコピーし、所有者をモニターに限定します。

サービス停止時は、新規割り当てと新規送信を止めます。Discordの応答を待てないまま終了しても、再起動後は投稿ごとの記録から再開します。結果不明のまま期限を過ぎた投稿は自動再送しません。所有者は次の読み取り専用クエリでチャンネルと依頼IDを確認できます。

```sh
sqlite3 -readonly /var/lib/muse-discord-demo/work.sqlite \
  "SELECT channel,id,reason FROM jobs WHERE status='unknown';"
```

`unknown` の未確認の投稿本文には自動削除期限がありません。対象チャンネルで送信の有無を確認するまでを保持期間の目安とし、確認後は次のSQLでその依頼の本文だけを消せます。`123456789` は上で確認した依頼IDに置き換えてください。`jobs` の行や送信記録は削除しないでください。依頼を再配布しないために使います。

```sh
sqlite3 /var/lib/muse-discord-demo/work.sqlite \
  "UPDATE parts SET body='null' WHERE receipt IS NULL AND job IN
   (SELECT id FROM jobs WHERE status='unknown' AND id='123456789');"
```

この操作は現行DBの本文欄を空にします。バックアップの保持期間は別途管理してください。

トークンを拒否されたときは終了コード3で停止し、systemdは自動再起動しません。トークンを直して `systemctl restart muse-monitor@demo` で再開してください。通常の停止には `systemctl stop muse-worker@demo.timer muse-worker@demo.service muse-monitor@demo.service` を使います。

巡回CLIはワーカーではなく信頼する起動側で実行します。同じインスタンス設定を指定し、管理者のジョブで `MUSE_DISCORD_PATROL_PROFILE` と操作を固定します。`patrol.toml` は `config.yaml` と同じディレクトリ、相対指定の既読DBは状態ディレクトリに置きます。ワーカーサービスに巡回用の資格情報を渡してはいけません。
